#!/usr/bin/env python3
"""Give a boot image the AVB footer LK needs (docs/mainline.md, "What LK needs before it hands
over", point 4), or check that it has one.

LK boot loops on an image without one, unlocked or not: it never hands over and the watchdog
resets the phone (2026-11-28: two images patched by hand lost theirs and looped). An unlocked LK
(orange state) only needs the footer there and well formed: it doesn't check the hash or a
signature. By default this writes our own, unsigned one (algorithm NONE: no key, no signature),
as avbtool's add_hash_footer --algorithm NONE does, byte for byte with the same salt; it boots
(kernel #20 on the phone, 2026-12-01, flashed and two reboots). The vbmeta goes right after the
image's last section, at a 4 KiB boundary, with one hash descriptor (partition "boot", SHA-256
of the salt and the image), and the 64-byte "AVBf" footer at the end of the partition points at
it. --stock puts in the stock Android one instead (Unihertz's signed vbmeta from the phone's
original boot image), as before 2026-12-01.

    tools/mainline/avb-footer.py IMAGE [OUT]          add ours (OUT: write there, not in place)
    tools/mainline/avb-footer.py --stock IMAGE [OUT]  add the stock one
    tools/mainline/avb-footer.py --check IMAGE        exit 1 if it has none
"""
import hashlib
import os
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


def own_vbmeta(image, salt, release=b"posidian avb-footer"):
    """an unsigned vbmeta (algorithm NONE) with one hash descriptor for the image"""
    name = b"boot"
    digest = hashlib.sha256(salt + image).digest()
    body = struct.pack(">Q32sIIII60x", len(image), b"sha256", len(name), len(salt), len(digest), 0)
    body += name + salt + digest
    body += bytes(-len(body) % 8)
    desc = struct.pack(">QQ", 2, len(body)) + body          # tag 2: hash descriptor
    aux = desc + bytes(-len(desc) % 64)
    hdr = struct.pack(">4sIIQQIQQQQQQQQQQQII", b"AVB0", 1, 0, 0, len(aux), 0,
                      0, 0, 0, 0, len(desc), 0, len(desc), 0, 0, len(desc), 0, 0, 0)
    hdr += release.ljust(48, b"\0")[:48]
    hdr += bytes(256 - len(hdr))
    return hdr + aux


def main():
    args = sys.argv[1:]
    if args[:1] == ["--check"]:
        d = open(args[1], "rb").read()
        f = footer(d)
        end = sections_end(d)
        ok = f is not None and f[0] == end and d[f[1]:f[1] + 4] == b"AVB0"
        print(f"{args[1]}: {'AVB footer ok' if ok else 'NO usable AVB footer (LK will boot loop)'}")
        sys.exit(0 if ok else 1)
    stock = args[:1] == ["--stock"]
    if stock:
        args = args[1:]
    salt = None
    if args[:1] == ["--salt"]:           # for comparing with avbtool's output
        salt, args = bytes.fromhex(args[1]), args[2:]
    src = args[0]
    dst = args[1] if len(args) > 1 else src
    d = bytearray(open(src, "rb").read())
    end = sections_end(d)
    if stock:
        foot, v = stock_vbmeta()
    else:
        foot = b"AVBf" + struct.pack(">II", 1, 0) + bytes(FOOTER - 12)
        v = own_vbmeta(bytes(d[:end]), salt or os.urandom(32))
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
    print(f"{dst}: AVB footer ({'stock' if stock else 'ours, unsigned'}): image {end:#x}, "
          f"vbmeta {voff:#x}+{len(v):#x}")


if __name__ == "__main__":
    main()
