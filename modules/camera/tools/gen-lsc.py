#!/usr/bin/env python3
"""
gen-lsc.py: make the lens shading tables titan_camera loads
(/lib/firmware/titan/lsc-<sensor>.bin) from your own phone's vendor libraries.

The tables are MediaTek's and the module vendors' (the stock
<sensor>_mipi_raw_tuning.so hands them out as its shading NVRAM default), so
the project doesn't ship them; run this against the libraries from your
phone's vendor partition:

    gen-lsc.py --vendor VENDOR/lib64 [-o OUTDIR]

  --vendor  the vendor partition's lib64 (<sensor>_mipi_raw_tuning.so)
  -o        where to write lsc-ov16880.bin and lsc-ov8865.bin (default
            out/firmware/titan); copy them to the phone's /lib/firmware/titan/

How (docs/camera.md, "Lens shading"): the tuning library's
RAWSensorInfo::impGetDefaultData runs in Unicorn (tools/re/emu_hal.py) for
CAMERA_DATA_TYPE 2, the shading NVRAM: a 16-byte header (the calibration
image's width << 16 | grid points << 8 | grid points, then its height at word
3), then the HAL's LUTs, 0x6000 bytes apart (LscNvramImp::getLut), each the
hardware's coefficient table for 16 x 16 blocks; three are filled, one a
light. The output: a 32-byte header

    "TLSC", version 1, tables, bytes a table, calibration width, height,
    grid points a side, 0

and the tables. Needs Unicorn and Capstone (pip install unicorn capstone).
The result is yours: keep it local, like the libraries it came from.
"""
import argparse
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for d in (HERE, os.path.join(HERE, "..", "re")):
    if os.path.exists(os.path.join(d, "emu_hal.py")):
        sys.path.insert(0, d)

SENSORS = ("ov16880", "ov8865")
SHADING = 2             # CAMERA_DATA_TYPE_ENUM: the shading NVRAM
LUT_OFF, LUT_STEP, LUTS = 0x10, 0x6000, 4
TABLE = 16 * 16 * 96    # 16 x 16 blocks, 96 bytes a block


def shading_nvram(vendor, sensor):
    """the tuning library's shading NVRAM default, by running its getter"""
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    from emu_hal import Hal

    # the shading data is a constant the getter copies; the libCamera_* libraries
    # the library's other constructors read from aren't needed (and the front
    # sensor's twenty don't fit emu_hal's address space)
    h = Hal(verbose=False)
    lib = h.load(os.path.join(vendor, "%s_mipi_raw_tuning.so" % sensor))
    h.start()
    fn = h.sym(next(n for n in lib.exports if "impGetDefaultData" in n))
    # the size it checks the caller's against: a table of words by type,
    # the first adrp + add of the function
    page = tbl = None
    for ins in Cs(CS_ARCH_ARM64, CS_MODE_ARM).disasm(bytes(h.uc.mem_read(fn, 0x40)), fn):
        if ins.mnemonic == "adrp" and page is None:
            page = int(ins.op_str.split("#")[1], 16)
        elif ins.mnemonic == "add" and page is not None:
            tbl = page + int(ins.op_str.split("#")[1], 16)
            break
    size, = struct.unpack("<I", bytes(h.uc.mem_read(tbl + 4 * SHADING, 4)))
    buf = h.malloc(size)
    if h.call(fn, 0, SHADING, buf, size) & 0xffffffff:
        sys.exit("%s: the shading data getter failed" % sensor)
    return bytes(h.uc.mem_read(buf, size))


def pack(nv):
    w = struct.unpack_from("<4I", nv, 0)
    cal_w, grid, cal_h = w[2] >> 16, w[2] & 0xff, w[3]
    if grid != 17 or (w[2] >> 8) & 0xff != 17:
        sys.exit("unexpected shading grid %#x" % w[2])
    tables = []
    for i in range(LUTS):
        t = nv[LUT_OFF + i * LUT_STEP:LUT_OFF + i * LUT_STEP + TABLE]
        if any(t):
            tables.append(t)
    head = struct.pack("<4s7I", b"TLSC", 1, len(tables), TABLE, cal_w, cal_h, grid, 0)
    return head + b"".join(tables), (cal_w, cal_h, len(tables))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vendor", required=True)
    ap.add_argument("-o", default=os.path.join(ROOT, "out", "firmware", "titan"))
    ap.add_argument("--sensor", choices=SENSORS, help=argparse.SUPPRESS)
    a = ap.parse_args()
    os.makedirs(a.o, exist_ok=True)
    if not a.sensor:
        # one emulator a process (emu_hal maps fixed addresses)
        import subprocess
        for s in SENSORS:
            subprocess.run([sys.executable, __file__, "--vendor", a.vendor, "-o", a.o,
                            "--sensor", s], check=True)
        return
    for s in (a.sensor,):
        data, (cw, ch, n) = pack(shading_nvram(a.vendor, s))
        path = os.path.join(a.o, "lsc-%s.bin" % s)
        open(path, "wb").write(data)
        print("%s: %d tables, calibrated at %dx%d -> %s" % (s, n, cw, ch, path))


if __name__ == "__main__":
    main()
