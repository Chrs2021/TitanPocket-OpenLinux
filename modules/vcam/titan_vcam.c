// SPDX-License-Identifier: GPL-2.0
/*
 * titan_vcam: MJPEG camera nodes filled from userspace, for Android in
 * Waydroid (docs/camera.md, "Android").
 *
 * Android 13's external camera HAL, the one Waydroid runs, takes V4L2
 * capture devices with MJPEG (or Z16 depth) only. The phone's camera node
 * (titan_camera) gives raw Bayer and the hardware ISP's YUYV behind a media
 * graph, so Android finds no camera. Each device here is a plain capture
 * node that offers MJPEG at its camera's sizes; a feeder process (titan-vcam)
 * learns from a control node when Android starts and stops streaming, runs
 * the real camera at the asked size while it does, and writes JPEG frames
 * into the control node, which completes them as V4L2 buffers.
 *
 * Per camera N (0 rear, 1 front):
 * - /dev/videoX, "titan-vcam rear|front": the capture node;
 * - /dev/titan-vcamN: the control node, one opener (the feeder).
 *   read() blocks until the stream state changed since the last read, then
 *   gives struct titan_vcam_state (four little-endian u32s): streaming,
 *   width, height, frames per second. poll() reports POLLIN then.
 *   write() hands one JPEG frame; with no queued buffer the frame is dropped
 *   (as a camera drops one), and while not streaming write() fails with
 *   EAGAIN.
 *
 * Buffers are videobuf2 scatter-gather on a platform device of our own.
 * The CPU fills them, so each one is cleaned to memory before it completes
 * (a sync for the device cleans on arm64, whatever the direction): the
 * dequeue's sync for a capture buffer invalidates the cache, which would
 * otherwise throw away whatever of the frame was still in it.
 */
#include <linux/dma-mapping.h>
#include <linux/fs.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/platform_device.h>
#include <linux/poll.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <media/v4l2-device.h>
#include <media/v4l2-fh.h>
#include <media/v4l2-ioctl.h>
#include <media/videobuf2-dma-sg.h>
#include <media/videobuf2-v4l2.h>

#define VCAM_N		2
#define VCAM_MIN_BUFS	2

static const char *const vcam_names[VCAM_N] = { "rear", "front" };

/*
 * The sizes libcamera gives as YUYV from the hardware ISP (its titan-camera
 * patch): each sensor's binned mode, and that mode scaled down by the
 * resizer (titan_camera.c crz_sizes). The feeder scales nothing.
 */
static const struct v4l2_frmsize_discrete vcam_sizes[VCAM_N][2] = {
	{ { 960, 720 }, { 2336, 1752 } },	/* rear */
	{ { 816, 612 }, { 1632, 1224 } },	/* front */
};

/* the rates offered at every size; the HAL keeps those its config allows */
static const struct v4l2_fract vcam_intervals[] = {
	{ 1, 30 }, { 1, 15 }, { 2, 15 }, { 1, 5 },
};

struct titan_vcam_state {
	__le32 streaming;
	__le32 width;
	__le32 height;
	__le32 fps;
};

struct vcam_buf {
	struct vb2_v4l2_buffer vb;
	struct list_head list;
};

struct vcam {
	int index;
	struct platform_device *pdev;
	struct v4l2_device v4l2;
	struct video_device vdev;
	struct vb2_queue queue;
	struct mutex lock;		/* the V4L2 node and its queue */
	spinlock_t qlock;		/* bufs, streaming, the state counter */
	struct list_head bufs;
	bool streaming;
	u32 width, height;
	struct v4l2_fract interval;
	u32 sequence;
	unsigned int state_seq;		/* bumped at each start and stop */
	wait_queue_head_t state_wq;
	char misc_name[16];
	struct miscdevice misc;
	atomic_t misc_open;
	unsigned int read_seq;		/* the feeder's last read state_seq */
};

static u32 vcam_sizeimage(u32 w, u32 h)
{
	/* a JPEG of a camera frame stays far below one byte per pixel */
	return PAGE_ALIGN(w * h);
}

static void vcam_snap(struct vcam *v, u32 *w, u32 *h)
{
	const struct v4l2_frmsize_discrete *s =
		v4l2_find_nearest_size(vcam_sizes[v->index], ARRAY_SIZE(vcam_sizes[0]), width, height, *w, *h);

	*w = s->width;
	*h = s->height;
}

static void vcam_fill_fmt(struct vcam *v, struct v4l2_pix_format *p, u32 w, u32 h)
{
	vcam_snap(v, &w, &h);
	p->width = w;
	p->height = h;
	p->pixelformat = V4L2_PIX_FMT_MJPEG;
	p->field = V4L2_FIELD_NONE;
	p->bytesperline = 0;
	p->sizeimage = vcam_sizeimage(w, h);
	p->colorspace = V4L2_COLORSPACE_JPEG;
	p->ycbcr_enc = V4L2_YCBCR_ENC_DEFAULT;
	p->quantization = V4L2_QUANTIZATION_DEFAULT;
	p->xfer_func = V4L2_XFER_FUNC_DEFAULT;
	p->flags = 0;
}

static void vcam_state_changed(struct vcam *v)
{
	v->state_seq++;
	wake_up_interruptible(&v->state_wq);
}

/* videobuf2 */

static int vcam_queue_setup(struct vb2_queue *q, unsigned int *nbufs, unsigned int *nplanes,
			    unsigned int sizes[], struct device *alloc_devs[])
{
	struct vcam *v = vb2_get_drv_priv(q);
	u32 size = vcam_sizeimage(v->width, v->height);

	if (*nplanes)
		return *nplanes == 1 && sizes[0] >= size ? 0 : -EINVAL;
	*nplanes = 1;
	sizes[0] = size;
	return 0;
}

static int vcam_buf_prepare(struct vb2_buffer *vb)
{
	struct vcam *v = vb2_get_drv_priv(vb->vb2_queue);

	if (vb2_plane_size(vb, 0) < vcam_sizeimage(v->width, v->height))
		return -EINVAL;
	return 0;
}

static void vcam_buf_queue(struct vb2_buffer *vb)
{
	struct vcam *v = vb2_get_drv_priv(vb->vb2_queue);
	struct vcam_buf *b = container_of(to_vb2_v4l2_buffer(vb), struct vcam_buf, vb);
	unsigned long flags;

	spin_lock_irqsave(&v->qlock, flags);
	list_add_tail(&b->list, &v->bufs);
	spin_unlock_irqrestore(&v->qlock, flags);
}

static void vcam_return_all(struct vcam *v, enum vb2_buffer_state state)
{
	struct vcam_buf *b, *n;
	unsigned long flags;

	spin_lock_irqsave(&v->qlock, flags);
	list_for_each_entry_safe(b, n, &v->bufs, list) {
		list_del(&b->list);
		vb2_buffer_done(&b->vb.vb2_buf, state);
	}
	spin_unlock_irqrestore(&v->qlock, flags);
}

static int vcam_start_streaming(struct vb2_queue *q, unsigned int count)
{
	struct vcam *v = vb2_get_drv_priv(q);
	unsigned long flags;

	spin_lock_irqsave(&v->qlock, flags);
	v->sequence = 0;
	v->streaming = true;
	vcam_state_changed(v);
	spin_unlock_irqrestore(&v->qlock, flags);
	return 0;
}

static void vcam_stop_streaming(struct vb2_queue *q)
{
	struct vcam *v = vb2_get_drv_priv(q);
	unsigned long flags;

	spin_lock_irqsave(&v->qlock, flags);
	v->streaming = false;
	vcam_state_changed(v);
	spin_unlock_irqrestore(&v->qlock, flags);
	vcam_return_all(v, VB2_BUF_STATE_ERROR);
}

static const struct vb2_ops vcam_vb2_ops = {
	.queue_setup = vcam_queue_setup,
	.buf_prepare = vcam_buf_prepare,
	.buf_queue = vcam_buf_queue,
	.start_streaming = vcam_start_streaming,
	.stop_streaming = vcam_stop_streaming,
	.wait_prepare = vb2_ops_wait_prepare,
	.wait_finish = vb2_ops_wait_finish,
};

/* V4L2 ioctls */

static int vcam_querycap(struct file *file, void *fh, struct v4l2_capability *cap)
{
	struct vcam *v = video_drvdata(file);

	strscpy(cap->driver, "titan_vcam", sizeof(cap->driver));
	snprintf(cap->card, sizeof(cap->card), "Titan Pocket %s camera", vcam_names[v->index]);
	snprintf(cap->bus_info, sizeof(cap->bus_info), "platform:titan-vcam.%d", v->index);
	return 0;
}

static int vcam_enum_fmt(struct file *file, void *fh, struct v4l2_fmtdesc *f)
{
	if (f->index)
		return -EINVAL;
	f->pixelformat = V4L2_PIX_FMT_MJPEG;
	f->flags = V4L2_FMT_FLAG_COMPRESSED;
	return 0;
}

static int vcam_g_fmt(struct file *file, void *fh, struct v4l2_format *f)
{
	struct vcam *v = video_drvdata(file);

	vcam_fill_fmt(v, &f->fmt.pix, v->width, v->height);
	return 0;
}

static int vcam_try_fmt(struct file *file, void *fh, struct v4l2_format *f)
{
	vcam_fill_fmt(video_drvdata(file), &f->fmt.pix, f->fmt.pix.width, f->fmt.pix.height);
	return 0;
}

static int vcam_s_fmt(struct file *file, void *fh, struct v4l2_format *f)
{
	struct vcam *v = video_drvdata(file);

	if (vb2_is_busy(&v->queue))
		return -EBUSY;
	vcam_try_fmt(file, fh, f);
	v->width = f->fmt.pix.width;
	v->height = f->fmt.pix.height;
	return 0;
}

static int vcam_enum_framesizes(struct file *file, void *fh, struct v4l2_frmsizeenum *fs)
{
	struct vcam *v = video_drvdata(file);

	if (fs->pixel_format != V4L2_PIX_FMT_MJPEG || fs->index >= ARRAY_SIZE(vcam_sizes[0]))
		return -EINVAL;
	fs->type = V4L2_FRMSIZE_TYPE_DISCRETE;
	fs->discrete = vcam_sizes[v->index][fs->index];
	return 0;
}

static bool vcam_size_known(struct vcam *v, u32 w, u32 h)
{
	int i;

	for (i = 0; i < ARRAY_SIZE(vcam_sizes[0]); i++)
		if (vcam_sizes[v->index][i].width == w && vcam_sizes[v->index][i].height == h)
			return true;
	return false;
}

static int vcam_enum_frameintervals(struct file *file, void *fh, struct v4l2_frmivalenum *fi)
{
	if (fi->pixel_format != V4L2_PIX_FMT_MJPEG || !vcam_size_known(video_drvdata(file), fi->width, fi->height) ||
	    fi->index >= ARRAY_SIZE(vcam_intervals))
		return -EINVAL;
	fi->type = V4L2_FRMIVAL_TYPE_DISCRETE;
	fi->discrete = vcam_intervals[fi->index];
	return 0;
}

static int vcam_g_parm(struct file *file, void *fh, struct v4l2_streamparm *p)
{
	struct vcam *v = video_drvdata(file);

	if (p->type != V4L2_BUF_TYPE_VIDEO_CAPTURE)
		return -EINVAL;
	memset(&p->parm.capture, 0, sizeof(p->parm.capture));
	p->parm.capture.capability = V4L2_CAP_TIMEPERFRAME;
	p->parm.capture.timeperframe = v->interval;
	p->parm.capture.readbuffers = VCAM_MIN_BUFS;
	return 0;
}

static int vcam_s_parm(struct file *file, void *fh, struct v4l2_streamparm *p)
{
	struct vcam *v = video_drvdata(file);
	struct v4l2_fract *t = &p->parm.capture.timeperframe;
	u64 want, best_d = U64_MAX;
	int i, best = 0;

	if (p->type != V4L2_BUF_TYPE_VIDEO_CAPTURE)
		return -EINVAL;
	if (t->numerator && t->denominator) {
		/* the nearest offered interval, compared in microseconds */
		want = div_u64(1000000ULL * t->numerator, t->denominator);
		for (i = 0; i < ARRAY_SIZE(vcam_intervals); i++) {
			u64 us = div_u64(1000000ULL * vcam_intervals[i].numerator,
					 vcam_intervals[i].denominator);
			u64 d = us > want ? us - want : want - us;

			if (d < best_d) {
				best_d = d;
				best = i;
			}
		}
		v->interval = vcam_intervals[best];
	}
	return vcam_g_parm(file, fh, p);
}

static int vcam_enum_input(struct file *file, void *fh, struct v4l2_input *in)
{
	if (in->index)
		return -EINVAL;
	in->type = V4L2_INPUT_TYPE_CAMERA;
	strscpy(in->name, "Camera", sizeof(in->name));
	return 0;
}

static int vcam_g_input(struct file *file, void *fh, unsigned int *i)
{
	*i = 0;
	return 0;
}

static int vcam_s_input(struct file *file, void *fh, unsigned int i)
{
	return i ? -EINVAL : 0;
}

static const struct v4l2_ioctl_ops vcam_ioctl_ops = {
	.vidioc_querycap = vcam_querycap,
	.vidioc_enum_fmt_vid_cap = vcam_enum_fmt,
	.vidioc_g_fmt_vid_cap = vcam_g_fmt,
	.vidioc_try_fmt_vid_cap = vcam_try_fmt,
	.vidioc_s_fmt_vid_cap = vcam_s_fmt,
	.vidioc_enum_framesizes = vcam_enum_framesizes,
	.vidioc_enum_frameintervals = vcam_enum_frameintervals,
	.vidioc_g_parm = vcam_g_parm,
	.vidioc_s_parm = vcam_s_parm,
	.vidioc_enum_input = vcam_enum_input,
	.vidioc_g_input = vcam_g_input,
	.vidioc_s_input = vcam_s_input,
	.vidioc_reqbufs = vb2_ioctl_reqbufs,
	.vidioc_create_bufs = vb2_ioctl_create_bufs,
	.vidioc_prepare_buf = vb2_ioctl_prepare_buf,
	.vidioc_querybuf = vb2_ioctl_querybuf,
	.vidioc_qbuf = vb2_ioctl_qbuf,
	.vidioc_dqbuf = vb2_ioctl_dqbuf,
	.vidioc_expbuf = vb2_ioctl_expbuf,
	.vidioc_streamon = vb2_ioctl_streamon,
	.vidioc_streamoff = vb2_ioctl_streamoff,
};

static const struct v4l2_file_operations vcam_fops = {
	.owner = THIS_MODULE,
	.open = v4l2_fh_open,
	.release = vb2_fop_release,
	.read = vb2_fop_read,
	.poll = vb2_fop_poll,
	.mmap = vb2_fop_mmap,
	.unlocked_ioctl = video_ioctl2,
};

/* the control node */

static struct vcam *misc_vcam(struct file *file)
{
	struct miscdevice *m = file->private_data;

	return container_of(m, struct vcam, misc);
}

static int vcam_ctl_open(struct inode *inode, struct file *file)
{
	struct vcam *v = misc_vcam(file);

	if (atomic_cmpxchg(&v->misc_open, 0, 1))
		return -EBUSY;
	/* the first read reports the current state */
	v->read_seq = v->state_seq - 1;
	return nonseekable_open(inode, file);
}

static int vcam_ctl_release(struct inode *inode, struct file *file)
{
	atomic_set(&misc_vcam(file)->misc_open, 0);
	return 0;
}

static bool vcam_state_new(struct vcam *v)
{
	return READ_ONCE(v->state_seq) != v->read_seq;
}

static ssize_t vcam_ctl_read(struct file *file, char __user *buf, size_t len, loff_t *ppos)
{
	struct vcam *v = misc_vcam(file);
	struct titan_vcam_state s;
	unsigned long flags;
	int ret;

	if (len < sizeof(s))
		return -EINVAL;
	if (!vcam_state_new(v)) {
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		ret = wait_event_interruptible(v->state_wq, vcam_state_new(v));
		if (ret)
			return ret;
	}
	mutex_lock(&v->lock);
	spin_lock_irqsave(&v->qlock, flags);
	v->read_seq = v->state_seq;
	s.streaming = cpu_to_le32(v->streaming);
	spin_unlock_irqrestore(&v->qlock, flags);
	s.width = cpu_to_le32(v->width);
	s.height = cpu_to_le32(v->height);
	s.fps = cpu_to_le32(v->interval.numerator ?
			    DIV_ROUND_CLOSEST(v->interval.denominator, v->interval.numerator) : 30);
	mutex_unlock(&v->lock);
	if (copy_to_user(buf, &s, sizeof(s)))
		return -EFAULT;
	return sizeof(s);
}

static ssize_t vcam_ctl_write(struct file *file, const char __user *buf, size_t len, loff_t *ppos)
{
	struct vcam *v = misc_vcam(file);
	struct vcam_buf *b = NULL;
	struct vb2_buffer *vb;
	unsigned long flags;
	void *dst;

	if (!len)
		return 0;
	spin_lock_irqsave(&v->qlock, flags);
	if (!v->streaming) {
		spin_unlock_irqrestore(&v->qlock, flags);
		return -EAGAIN;
	}
	if (!list_empty(&v->bufs)) {
		b = list_first_entry(&v->bufs, struct vcam_buf, list);
		list_del(&b->list);
	}
	spin_unlock_irqrestore(&v->qlock, flags);
	if (!b)
		return len;	/* nothing queued: the frame is dropped */

	vb = &b->vb.vb2_buf;
	dst = vb2_plane_vaddr(vb, 0);
	if (!dst || len > vb2_plane_size(vb, 0)) {
		vb2_set_plane_payload(vb, 0, 0);
		vb2_buffer_done(vb, VB2_BUF_STATE_ERROR);
		return dst ? -EFBIG : -ENOMEM;
	}
	if (copy_from_user(dst, buf, len)) {
		vb2_set_plane_payload(vb, 0, 0);
		vb2_buffer_done(vb, VB2_BUF_STATE_ERROR);
		return -EFAULT;
	}
	/* to memory before the dequeue's invalidate (see the top) */
	dma_sync_sgtable_for_device(&v->pdev->dev, vb2_dma_sg_plane_desc(vb, 0), DMA_FROM_DEVICE);
	vb2_set_plane_payload(vb, 0, len);
	vb->timestamp = ktime_get_ns();
	b->vb.field = V4L2_FIELD_NONE;
	b->vb.sequence = v->sequence++;
	vb2_buffer_done(vb, VB2_BUF_STATE_DONE);
	return len;
}

static __poll_t vcam_ctl_poll(struct file *file, poll_table *wait)
{
	struct vcam *v = misc_vcam(file);

	poll_wait(file, &v->state_wq, wait);
	return vcam_state_new(v) ? EPOLLIN | EPOLLRDNORM : 0;
}

static const struct file_operations vcam_ctl_fops = {
	.owner = THIS_MODULE,
	.open = vcam_ctl_open,
	.release = vcam_ctl_release,
	.read = vcam_ctl_read,
	.write = vcam_ctl_write,
	.poll = vcam_ctl_poll,
};

/* setup */

static void vcam_destroy(struct vcam *v)
{
	if (v->misc.minor != MISC_DYNAMIC_MINOR)
		misc_deregister(&v->misc);
	if (video_is_registered(&v->vdev))
		vb2_video_unregister_device(&v->vdev);
	if (v->v4l2.dev)
		v4l2_device_unregister(&v->v4l2);
	kfree(v);
}

/*
 * One platform device per camera, bound to this driver: the V4L2 core takes
 * names and module references from the device's driver (an unbound device
 * oopsed in v4l2_device_register).
 */
static int vcam_probe(struct platform_device *pdev)
{
	struct vcam *v;
	struct vb2_queue *q;
	int index = pdev->id;
	int ret;

	if (index < 0 || index >= VCAM_N)
		return -EINVAL;
	ret = dma_coerce_mask_and_coherent(&pdev->dev, DMA_BIT_MASK(64));
	if (ret)
		return ret;
	v = kzalloc(sizeof(*v), GFP_KERNEL);
	if (!v)
		return -ENOMEM;
	v->index = index;
	v->pdev = pdev;
	v->misc.minor = MISC_DYNAMIC_MINOR;	/* not registered yet */
	mutex_init(&v->lock);
	spin_lock_init(&v->qlock);
	INIT_LIST_HEAD(&v->bufs);
	init_waitqueue_head(&v->state_wq);
	v->width = vcam_sizes[index][0].width;
	v->height = vcam_sizes[index][0].height;
	v->interval = vcam_intervals[0];

	ret = v4l2_device_register(&pdev->dev, &v->v4l2);
	if (ret)
		goto err;

	q = &v->queue;
	q->type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	q->io_modes = VB2_MMAP | VB2_READ;
	q->drv_priv = v;
	q->buf_struct_size = sizeof(struct vcam_buf);
	q->ops = &vcam_vb2_ops;
	q->mem_ops = &vb2_dma_sg_memops;
	q->timestamp_flags = V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC;
	q->min_queued_buffers = 1;
	q->lock = &v->lock;
	q->dev = &pdev->dev;
	ret = vb2_queue_init(q);
	if (ret)
		goto err;

	snprintf(v->vdev.name, sizeof(v->vdev.name), "titan-vcam %s", vcam_names[index]);
	v->vdev.fops = &vcam_fops;
	v->vdev.ioctl_ops = &vcam_ioctl_ops;
	v->vdev.release = video_device_release_empty;
	v->vdev.v4l2_dev = &v->v4l2;
	v->vdev.queue = q;
	v->vdev.lock = &v->lock;
	v->vdev.device_caps = V4L2_CAP_VIDEO_CAPTURE | V4L2_CAP_STREAMING | V4L2_CAP_READWRITE;
	video_set_drvdata(&v->vdev, v);
	ret = video_register_device(&v->vdev, VFL_TYPE_VIDEO, -1);
	if (ret)
		goto err;

	snprintf(v->misc_name, sizeof(v->misc_name), "titan-vcam%d", index);
	v->misc.name = v->misc_name;
	v->misc.fops = &vcam_ctl_fops;
	v->misc.mode = 0600;
	ret = misc_register(&v->misc);
	if (ret) {
		v->misc.minor = MISC_DYNAMIC_MINOR;
		goto err;
	}
	platform_set_drvdata(pdev, v);
	dev_info(&pdev->dev, "%s camera: %s, control %s\n", vcam_names[index],
		 video_device_node_name(&v->vdev), v->misc_name);
	return 0;
err:
	vcam_destroy(v);
	return ret;
}

static void vcam_remove(struct platform_device *pdev)
{
	vcam_destroy(platform_get_drvdata(pdev));
}

static struct platform_driver vcam_driver = {
	.probe = vcam_probe,
	.remove = vcam_remove,
	.driver = {
		.name = "titan-vcam",
	},
};

static struct platform_device *vcam_pdevs[VCAM_N];

static void titan_vcam_exit(void)
{
	int i;

	for (i = VCAM_N - 1; i >= 0; i--) {
		if (!IS_ERR_OR_NULL(vcam_pdevs[i]))
			platform_device_unregister(vcam_pdevs[i]);
		vcam_pdevs[i] = NULL;
	}
	platform_driver_unregister(&vcam_driver);
}

static int __init titan_vcam_init(void)
{
	int i, ret;

	ret = platform_driver_register(&vcam_driver);
	if (ret)
		return ret;
	for (i = 0; i < VCAM_N; i++) {
		vcam_pdevs[i] = platform_device_register_simple("titan-vcam", i, NULL, 0);
		if (IS_ERR(vcam_pdevs[i])) {
			ret = PTR_ERR(vcam_pdevs[i]);
			titan_vcam_exit();
			return ret;
		}
		if (!platform_get_drvdata(vcam_pdevs[i])) {
			/* the probe failed: say so instead of loading without the camera */
			titan_vcam_exit();
			return -ENODEV;
		}
	}
	return 0;
}

module_init(titan_vcam_init);
module_exit(titan_vcam_exit);

MODULE_DESCRIPTION("Titan Pocket: MJPEG camera nodes fed from userspace, for Android");
MODULE_LICENSE("GPL");
