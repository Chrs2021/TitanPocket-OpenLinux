#!/usr/bin/env python3
"""Give a boot image the AVB footer LK needs (docs/mainline.md, "What LK needs before it hands
over", point 4), or check that it has one.

LK boot loops on an image without one, unlocked or not: it never hands over and the watchdog
resets the phone (2026-11-28: two images patched by hand lost theirs and looped). magiskboot
keeps the stock image's (tools/mainline/mkboot.sh repacks from it); an image put together any
other way needs this. The footer is the stock Android one: its vbmeta (avbtool 1.1.0, Unihertz's
Android 11 build) right after the image's last section, at a 4 KiB boundary, and the 64-byte
"AVBf" footer at the end of the partition pointing at it. Its hash doesn't match our kernel; the
phone is unlocked (orange state), so LK only needs it to be there and well formed.

    tools/mainline/avb-footer.py IMAGE [OUT]   add it (OUT: write there instead of in place)
    tools/mainline/avb-footer.py --check IMAGE  exit 1 if it has none
"""
import struct
import sys

STOCK = "backups/boot_device_magisk_20261010.img"
FOOTER = 64
BLOCK = 4096


def sections_end(d):
    """the end of the header's sections (kernel, ramdisk, second, recovery dtbo, dtb)"""
    if d[:8] != b"ANDROID!":
        sys.exit("not an Android boot image")
    ks, _, rs, _, ss = struct.unpack_from("<5I", d, 8)
    page = struct.unpack_from("<I", d, 36)[0]
    hv = struct.unpack_from("<I", d, 40)[0]
    if hv != 2:
        sys.exit(f"header version {hv}: only 2 is handled")
    rec = struct.unpack_from("<I", d, 1632)[0]
    dtb = struct.unpack_from("<I", d, 1648)[0]
    pg = lambda n: (n + page - 1) // page * page
    return page + pg(ks) + pg(rs) + pg(ss) + pg(rec) + pg(dtb)


def footer(d):
    f = d[-FOOTER:]
    if f[:4] != b"AVBf":
        return None
    size, voff, vsize = struct.unpack_from(">QQQ", f, 12)
    return size, voff, vsize


def stock_vbmeta():
    d = open(STOCK, "rb").read()
    size, voff, vsize = footer(d)
    v = d[voff:voff + vsize]
    assert v[:4] == b"AVB0", "the stock image's vbmeta isn't where its footer says"
    return d[-FOOTER:], v


def main():
    if sys.argv[1:2] == ["--check"]:
        d = open(sys.argv[2], "rb").read()
        f = footer(d)
        end = sections_end(d)
        ok = f is not None and f[0] == end and d[f[1]:f[1] + 4] == b"AVB0"
        print(f"{sys.argv[2]}: {'AVB footer ok' if ok else 'NO usable AVB footer (LK will boot loop)'}")
        sys.exit(0 if ok else 1)
    src = sys.argv[1]
    dst = sys.argv[2] if len(sys.argv) > 2 else src
    d = bytearray(open(src, "rb").read())
    end = sections_end(d)
    foot, v = stock_vbmeta()
    voff = (end + BLOCK - 1) // BLOCK * BLOCK
    if voff + len(v) > len(d) - FOOTER:
        sys.exit("no room for the vbmeta before the footer")
    # everything after the sections starts clean: the vbmeta, then zeros, then the footer
    d[end:] = bytes(len(d) - end)
    d[voff:voff + len(v)] = v
    f = bytearray(foot)
    struct.pack_into(">QQQ", f, 12, end, voff, len(v))
    d[-FOOTER:] = f
    open(dst, "wb").write(d)
    print(f"{dst}: AVB footer: image {end:#x}, vbmeta {voff:#x}+{len(v):#x}")


if __name__ == "__main__":
    main()
