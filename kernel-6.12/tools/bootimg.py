#!/usr/bin/env python3
"""Pack the Titan Pocket's Android v2 boot image from scratch: the header LK expects, written
from the values below rather than repacked from the phone's own boot image (mkboot.sh does that
with magiskboot when the phone's image is at hand; a release build, on a machine that has never
seen the phone, uses this). The kernel goes in as given (Image.gz), the ramdisk is gzipped
(as the stock image's is) unless it already is, and the device tree is wrapped in the Android DT
table LK reads (magic 0xd7b7ab1e: a 32-byte header, one 32-byte entry, then the FDT). Sections
are page-aligned and the image is padded with zeros to the boot partition's size, ready for
avb-footer.py. The header's id is the SHA-1 mkbootimg and magiskboot write.

The values are the stock image's (Unihertz, Android 11): page 2048, base 0x40000000, kernel at
+0x80000, ramdisk at +0x15000000, tags and dtb at +0x14000000, second at 0, os_version 11.0.0,
patch level 2021-12, cmdline "bootopt=64S3,32N2,64N2 buildvariant=user" (CMDLINE_BASE), to which
the caller's options are appended. With the same inputs this writes the bytes magiskboot's repack
does, the ramdisk's gzip stream apart (checked against kernel #21's images, 2026-12-05).

    tools/mainline/bootimg.py --kernel Image.gz --ramdisk ramdisk.cpio --dtb board.dtb \
        [--cmdline "OPTIONS"] OUT
"""
import argparse
import gzip
import hashlib
import struct
import sys

PAGE = 2048
KERNEL_ADDR = 0x40080000
RAMDISK_ADDR = 0x55000000
SECOND_ADDR = 0
TAGS_ADDR = 0x54000000
DTB_ADDR = 0x54000000
OS_VERSION = 0x1600015c        # 11.0.0, 2021-12
CMDLINE_BASE = "bootopt=64S3,32N2,64N2 buildvariant=user"
PARTITION = 32 * 1024 * 1024   # the boot partition: avb-footer.py puts its footer at the end
HEADER_SIZE = 1660             # v2


def dt_table(fdt):
    hdr = struct.pack(">8I", 0xd7b7ab1e, 0x40 + len(fdt), 0x20, 0x20, 1, 0x20, 2048, 0)
    ent = struct.pack(">8I", len(fdt), 0x40, 0, 0, 0, 0, 0, 0)
    return hdr + ent + fdt


def pad(b):
    return b + b"\0" * (-len(b) % PAGE)


def pack(kernel, ramdisk, dtb, cmdline):
    sha = hashlib.sha1()
    for blob in (kernel, ramdisk, b"", b"", dtb):      # second and recovery dtbo are empty
        sha.update(blob)
        sha.update(struct.pack("<I", len(blob)))
    full = cmdline.encode()
    if len(full) >= 512 + 1024:
        sys.exit(f"cmdline too long ({len(full)} bytes)")
    hdr = struct.pack("<8s10I", b"ANDROID!", len(kernel), KERNEL_ADDR, len(ramdisk), RAMDISK_ADDR,
                      0, SECOND_ADDR, TAGS_ADDR, PAGE, 2, OS_VERSION)
    hdr += b"\0" * 16                                     # name
    hdr += full[:512].ljust(512, b"\0")
    hdr += sha.digest().ljust(32, b"\0")
    hdr += full[512:].ljust(1024, b"\0")
    hdr += struct.pack("<IQIIQ", 0, 0, HEADER_SIZE, len(dtb), DTB_ADDR)
    assert len(hdr) == HEADER_SIZE
    img = pad(hdr) + pad(kernel) + pad(ramdisk) + pad(dtb)
    if len(img) > PARTITION - 64 * 1024:
        sys.exit(f"image too big for the boot partition ({len(img)} bytes)")
    return img + b"\0" * (PARTITION - len(img))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--kernel", required=True)
    p.add_argument("--ramdisk", required=True)
    p.add_argument("--dtb", required=True)
    p.add_argument("--cmdline", default="", help="appended to the stock command line")
    p.add_argument("out")
    a = p.parse_args()
    kernel = open(a.kernel, "rb").read()
    ramdisk = open(a.ramdisk, "rb").read()
    if ramdisk[:2] != b"\x1f\x8b":
        ramdisk = gzip.compress(ramdisk, 9, mtime=0)
    dtb = open(a.dtb, "rb").read()
    if dtb[:4] != b"\xd7\xb7\xab\x1e":
        dtb = dt_table(dtb)
    cmdline = CMDLINE_BASE + (" " + a.cmdline.strip() if a.cmdline.strip() else "")
    open(a.out, "wb").write(pack(kernel, ramdisk, dtb, cmdline))


if __name__ == "__main__":
    main()
