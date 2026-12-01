#!/usr/bin/env python3
"""
gen-dip-tuning.py: the per-sensor pass-2 (DIP) tuning titan_camera loads,
/lib/firmware/titan/dip-<sensor>.bin, from a phone's own vendor libraries,
by running the stock HAL's code in emulation.

The tables are MediaTek's and the sensor vendors' (in the stock
libCamera_<sensor>mipiraw_*.so and libcam.hal3a.v3.so), so the project
doesn't ship them: the driver's built-in dip_tuning.h is neutral (an
identity colour matrix, a straight gamma, no noise reduction or sharpening).
On the phone, titan-vendor-files makes the same files at first boot without
emulation, redoing what the HAL does (userspace/titan-vendor, dip.rs); this
is how that was worked out, and the reference it's checked against:

    gen-dip-tuning.py --vendor VENDOR/lib64 [--system SYSTEM/lib64] [-o DIR] [--no-nbc]

writes DIR/dip-ov16880.bin and DIR/dip-ov8865.bin (titan_camera.c,
dip_tuning_load, has the format). (modules/camera/tools/ in the
repository, with the emulator it uses, emu_hal.py; tools/camera/ in the
working tree.)

  --vendor  the vendor partition's lib64 (libCamera_ov16880mipiraw_*.so,
            libCamera_ov8865mipiraw_*.so, libcam.hal3a.v3.so)
  --system  the system partition's lib64 (its libc++.so), for the noise
            reduction and sharpening tables only
  --no-nbc  skip noise reduction and sharpening (they need Unicorn: pip
            install unicorn); the driver then leaves them off

What it takes (docs/camera.md, "Pass 2"):

  udm  demosaic: the first 20 words of <sensor>mipiraw_UDM_0040 (OV16880)
       and _UDM_0080 (OV8865), from the Scene_Preview library
  ccm  colour: the first matrix of _CCM_0000 / _CCM_0001 (Scene_Capture: the
       six words after its 4-word header), plus two fixed control words
  ggm  gamma: _GMA_0001's first curve, 192 words of B | G << 10 | R << 20
  nbc  noise reduction (NBC/ANR): the stock ISP_MGR_NBC::apply run in
       emulation (emu_hal.py) on the middle ANR table, as
       {register offset, value} pairs; and for each ISO step (ISO_STEPS) the
       ANR tables of the two neighbouring ISO levels blended by the stock
       SmoothANR first, the driver taking the step nearest its gain
  seee sharpening (SEEE's EE): the same, from the EE tables (SmoothEE,
       ISP_MGR_SEEE::apply), one set and a set per ISO step

The result is yours: keep it local, like the libraries it came from.
"""
import argparse
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def first(*paths):
    return next((p for p in paths if os.path.exists(p)), paths[0])


# laid out as in the repository (modules/camera/tools/, emu_hal.py beside
# it) or the working tree (tools/camera/, tools/re/emu_hal.py)
EMU_DIR = first(HERE, os.path.join(HERE, "..", "re"))
DIP_DIR = first(os.path.join(HERE, "..", "dip"),
                os.path.join(HERE, "..", "..", "modules", "camera", "dip"))

# index 0 rear, 1 front: sensor, UDM symbol, CCM symbol
SENSORS = [("ov16880", "UDM_0040", "CCM_0000"),
           ("ov8865", "UDM_0080", "CCM_0001")]
# the HAL's fixed words after the matrix (the same for both sensors)
CCM_CONTROL = (0x1FBE0419, 0x1CE729CE)


def elf_symbols(path):
    """{name: bytes} of an AArch64 shared library's defined data symbols"""
    d = open(path, "rb").read()
    if d[:4] != b"\x7fELF" or d[4] != 2:
        sys.exit("%s: not a 64-bit ELF" % path)
    phoff, shoff = struct.unpack_from("<QQ", d, 0x20)
    phentsize, phnum, shentsize, shnum = struct.unpack_from("<HHHH", d, 0x36)
    loads = []
    for i in range(phnum):
        kind, _, off, va, _, filesz = struct.unpack_from("<IIQQQQ", d, phoff + i * phentsize)
        if kind == 1:                           # PT_LOAD
            loads.append((va, off, filesz))
    secs = [struct.unpack_from("<IIQQQQIIQQ", d, shoff + i * shentsize) for i in range(shnum)]
    dynsym = next(s for s in secs if s[1] == 11)  # SHT_DYNSYM
    strtab = secs[dynsym[6]][4]
    out = {}
    for k in range(dynsym[5] // 24):
        name, _, _, shndx, value, size = struct.unpack_from("<IBBHQQ", d, dynsym[4] + k * 24)
        if not size or not shndx:
            continue
        for va, off, filesz in loads:
            if va <= value < va + filesz:
                n = d[strtab + name:d.index(b"\0", strtab + name)].decode()
                out[n] = d[value - va + off:value - va + off + size]
                break
    return out


def words(b):
    return list(struct.unpack_from("<%dI" % (len(b) // 4), b))


def lib(vendor, sensor, scene):
    path = os.path.join(vendor, "libCamera_%smipiraw_%s.so" % (sensor, scene))
    if not os.path.exists(path):
        sys.exit("%s not found (is --vendor the vendor partition's lib64?)" % path)
    return elf_symbols(path)


def nbc_tables(vendor, system):
    """{sensor: [(offset, value)]} from the stock ISP_MGR_NBC::apply"""
    sys.path.insert(0, EMU_DIR if os.path.exists(os.path.join(EMU_DIR, "emu_hal.py"))
                    else os.path.join(HERE, "..", "re"))
    try:
        from emu_hal import Hal
    except ImportError as e:
        sys.exit("noise reduction needs Unicorn (pip install unicorn), or use --no-nbc: %s" % e)
    hal3a = os.path.join(vendor, "libcam.hal3a.v3.so")
    libcxx = os.path.join(system, "libc++.so")
    for p in (hal3a, libcxx):
        if not os.path.exists(p):
            sys.exit("%s not found (use --system, or --no-nbc)" % p)
    sym = {
        "ggm_inst": "_ZN13NSIspTuningv311ISP_MGR_GGM11getInstanceEN11NSIspTuning12ESensorDev_TE",
        "ggm_put": "_ZN13NSIspTuningv311ISP_MGR_GGM3putIN11NSIspTuning15ISP_NVRAM_GGM_TEEERS0_RKT_",
        "inst": "_ZN13NSIspTuningv311ISP_MGR_NBC11getInstanceEN11NSIspTuning12ESensorDev_TE",
        "put": "_ZN13NSIspTuningv311ISP_MGR_NBC3putIN11NSIspTuning15ISP_NVRAM_ANR_TEEERS0_RKT_",
        "apply": "_ZN13NSIspTuningv311ISP_MGR_NBC5applyEN11NSIspTuning13EIspProfile_TEPV13_dip_x_reg_t_",
    }
    out = {}
    for sensor, _, _ in SENSORS:
        h = Hal(verbose=False)
        h.lenient = True
        h.load(libcxx)
        h.load(hal3a)
        h.start()
        # the 3A sensor map is empty without the full HAL: dev <-> idx return 0
        for name in ("_ZN6NS3Av317mapSensorDevToIdxEi", "_ZN6NS3Av317mapSensorIdxToDevEi"):
            h.uc.mem_write(h.sym(name), struct.pack("<II", 0x52800000, 0xD65F03C0))
        regs = h.malloc(0x6000)                # a DIP register image
        h.w32(regs + 0x04, 0x60)               # YUV_EN: NBC 5, NBC2 6
        h.w32(regs + 0x0C, 0x20)               # RGB_EN: LCE 5 (NBC reads it)
        pre = lib(vendor, sensor, "Scene_Preview")
        # apply() reads the gamma: seed GGM with the real one
        gma = pre["%smipiraw_GMA_0001" % sensor]
        buf = h.malloc(len(gma))
        h.uc.mem_write(buf, gma)
        h.call(h.sym(sym["ggm_put"]), h.call(h.sym(sym["ggm_inst"]), 0), buf)
        anr = sorted(n for n in pre if n.startswith("%smipiraw_NBC_ANR_" % sensor))
        table = pre[anr[len(anr) // 2]]        # a mid-ISO table
        mgr = h.call(h.sym(sym["inst"]), 0)
        buf = h.malloc(len(table) + 0x400)
        h.uc.mem_write(buf, table)
        h.call(h.sym(sym["put"]), mgr, buf)
        before = bytes(h.uc.mem_read(regs, 0x6000))
        h.call(h.sym(sym["apply"]), mgr, 0, regs)
        after = bytes(h.uc.mem_read(regs, 0x6000))
        out[sensor] = [(i, struct.unpack_from("<I", after, i)[0]) for i in range(0, 0x6000, 4)
                       if before[i:i + 4] != after[i:i + 4]]
        print("%s: noise reduction from %s, %d registers" % (sensor, anr[len(anr) // 2],
                                                             len(out[sensor])), file=sys.stderr)
    return out


# the ISO steps of the noise reduction and sharpening: half stops over what the sensors'
# gain reaches (1x-15.5x, taken as ISO 100-1550); beyond the last the last is used
ISO_STEPS = (100, 141, 200, 283, 400, 566, 800, 1131, 1600)


def iso_levels(vendor, sensor):
    """the tuning's ISO levels (Paramctrl::map_ISO_index2value: a count at 0x108 of the ISP
    NVRAM, CAMERA_DATA_TYPE 0, then the values), one ANR table each"""
    from emu_hal import Hal
    h = Hal(verbose=False)
    h.lenient = True
    lib = h.load(os.path.join(vendor, "%s_mipi_raw_tuning.so" % sensor))
    h.start()
    fn = h.sym(next(n for n in lib.exports if "impGetDefaultData" in n))
    size = 0x4c4b40
    buf = h.malloc(size)
    h.call(fn, 0, 0, buf, size)
    n, = struct.unpack("<H", bytes(h.uc.mem_read(buf + 0x108, 2)))
    return list(struct.unpack("<%dh" % n, bytes(h.uc.mem_read(buf + 0x10a, 2 * n))))


def _hal(vendor, system, sensor, pre):
    """libcam.hal3a in emulation, ready for the ISP managers (the sensor map stubbed, GGM
    seeded with the real gamma: NBC's apply reads it)"""
    from emu_hal import Hal
    h = Hal(verbose=False)
    h.lenient = True
    h.load(os.path.join(system, "libc++.so"))
    h.load(os.path.join(vendor, "libcam.hal3a.v3.so"))
    h.start()
    for name in ("_ZN6NS3Av317mapSensorDevToIdxEi", "_ZN6NS3Av317mapSensorIdxToDevEi"):
        h.uc.mem_write(h.sym(name), struct.pack("<II", 0x52800000, 0xD65F03C0))
    gma = pre["%smipiraw_GMA_0001" % sensor]
    buf = h.malloc(len(gma))
    h.uc.mem_write(buf, gma)
    h.call(h.sym("_ZN13NSIspTuningv311ISP_MGR_GGM3putIN11NSIspTuning15ISP_NVRAM_GGM_TEEERS0_RKT_"),
           h.call(h.sym("_ZN13NSIspTuningv311ISP_MGR_GGM11getInstanceEN11NSIspTuning12ESensorDev_TE"), 0), buf)
    return h


# per module: the table name, the blend (Smooth*: real, upper and lower ISO, three zooms,
# then the tables upper/upper-zoom, lower/upper-zoom, upper/lower-zoom, lower/lower-zoom),
# the manager, its put and apply, the DIP enables it reads, and the registers it owns
ISO_MODULES = {
    "nbc": dict(
        table="NBC_ANR",
        smooth="_Z9SmoothANRRKN11NSIspTuning19ISP_NVRAM_ANR_INT_TERNS_15ISP_NVRAM_ANR_TE",
        inst="_ZN13NSIspTuningv311ISP_MGR_NBC11getInstanceEN11NSIspTuning12ESensorDev_TE",
        put="_ZN13NSIspTuningv311ISP_MGR_NBC3putIN11NSIspTuning15ISP_NVRAM_ANR_TEEERS0_RKT_",
        apply="_ZN13NSIspTuningv311ISP_MGR_NBC5applyEN11NSIspTuning13EIspProfile_TEPV13_dip_x_reg_t_",
        cam_info=False, enables={0x04: 0x60, 0x0C: 0x20}, span=(0, 0x6000)),
    "seee": dict(
        table="EE",
        smooth="_Z8SmoothEERKN11NSIspTuning18ISP_NVRAM_EE_INT_TERNS_14ISP_NVRAM_EE_TE",
        inst="_ZN13NSIspTuningv312ISP_MGR_SEEE11getInstanceEN11NSIspTuning12ESensorDev_TE",
        put="_ZN13NSIspTuningv312ISP_MGR_SEEE3putIN11NSIspTuning14ISP_NVRAM_EE_TEEERS0_RKT_",
        apply="_ZN13NSIspTuningv312ISP_MGR_SEEE5applyERKN11NSIspTuning13RAWIspCamInfoEPV13_dip_x_reg_t_",
        cam_info=True, enables={0x04: 0x100}, span=(0x4000, 0x6000)),
}


def iso_tables(vendor, system, module):
    """{sensor: (offsets, [values per ISO_STEPS step])}: the module's stock tables blended for
    each ISO step as the HAL does (its Smooth* between the two neighbouring levels' tables),
    then its ISP manager's put and apply; the same register list at every step"""
    sys.path.insert(0, EMU_DIR if os.path.exists(os.path.join(EMU_DIR, "emu_hal.py"))
                    else os.path.join(HERE, "..", "re"))
    m = ISO_MODULES[module]
    out = {}
    for sensor, _, _ in SENSORS:
        isos = iso_levels(vendor, sensor)
        pre = lib(vendor, sensor, "Scene_Preview")
        names = sorted(n for n in pre if n.startswith("%smipiraw_%s_" % (sensor, m["table"])))
        if len(names) != len(isos) or isos[0] <= 0:
            sys.exit("%s: %d %s tables for %d ISO levels" % (sensor, len(names), m["table"], len(isos)))
        size = len(pre[names[0]])
        h = _hal(vendor, system, sensor, pre)
        smooth = h.sym(m["smooth"])
        mgr = h.call(h.sym(m["inst"]), 0)
        cam = h.malloc(0x4000)                 # RAWIspCamInfo: zeros (no bypass)
        images = []
        for iso in ISO_STEPS:
            hi = max(next((k for k, v in enumerate(isos) if v >= iso), len(isos) - 1), 1)
            lo = hi - 1
            inp = h.malloc(0x18 + 4 * size)
            blended = h.malloc(size + 0x40)
            h.uc.mem_write(inp, struct.pack("<6I", min(iso, isos[-1]), isos[hi], isos[lo], 100, 100, 100))
            for i, k in enumerate((hi, lo, hi, lo)):
                h.uc.mem_write(inp + 0x18 + i * size, pre[names[k]])
            h.call(smooth, inp, blended)
            regs = h.malloc(0x6000)            # a DIP register image
            for off, v in m["enables"].items():
                h.w32(regs + off, v)
            h.call(h.sym(m["put"]), mgr, blended)
            before = bytes(h.uc.mem_read(regs, 0x6000))
            if m["cam_info"]:
                h.call(h.sym(m["apply"]), mgr, cam, regs)
            else:
                h.call(h.sym(m["apply"]), mgr, 0, regs)
            images.append((before, bytes(h.uc.mem_read(regs, 0x6000))))
        lo_, hi_ = m["span"]
        offs = sorted({i for b, a in images for i in range(lo_, hi_, 4) if b[i:i + 4] != a[i:i + 4]})
        vals = [[struct.unpack_from("<I", a, i)[0] for i in offs] for _, a in images]
        out[sensor] = (offs, vals)
        print("%s: %s at ISO %s (levels %s), %d registers" % (
            sensor, module, "/".join(map(str, ISO_STEPS)), "/".join(map(str, isos[:6])) + "...",
            len(offs)), file=sys.stderr)
    return out


def seee_tables(vendor, system):
    """{sensor: [(offset, value)]} from the stock ISP_MGR_SEEE::apply (edge enhancement)"""
    sys.path.insert(0, EMU_DIR if os.path.exists(os.path.join(EMU_DIR, "emu_hal.py"))
                    else os.path.join(HERE, "..", "re"))
    from emu_hal import Hal
    out = {}
    for sensor, _, _ in SENSORS:
        h = Hal(verbose=False)
        h.lenient = True
        h.load(os.path.join(system, "libc++.so"))
        h.load(os.path.join(vendor, "libcam.hal3a.v3.so"))
        h.start()
        for name in ("_ZN6NS3Av317mapSensorDevToIdxEi", "_ZN6NS3Av317mapSensorIdxToDevEi"):
            h.uc.mem_write(h.sym(name), struct.pack("<II", 0x52800000, 0xD65F03C0))
        regs = h.malloc(0x6000)
        h.w32(regs + 0x04, 0x100)              # YUV_EN: SEEE 8
        pre = lib(vendor, sensor, "Scene_Preview")
        ee = sorted(n for n in pre if n.startswith("%smipiraw_EE_" % sensor))
        table = pre[ee[len(ee) // 2]]          # a mid-ISO table
        mgr = h.call(h.sym("_ZN13NSIspTuningv312ISP_MGR_SEEE11getInstanceEN11NSIspTuning12ESensorDev_TE"), 0)
        buf = h.malloc(len(table) + 0x400)
        h.uc.mem_write(buf, table)
        h.call(h.sym("_ZN13NSIspTuningv312ISP_MGR_SEEE3putIN11NSIspTuning14ISP_NVRAM_EE_TEEERS0_RKT_"),
               mgr, buf)
        cam = h.malloc(0x4000)                 # RAWIspCamInfo: zeros (no bypass)
        before = bytes(h.uc.mem_read(regs, 0x6000))
        h.call(h.sym("_ZN13NSIspTuningv312ISP_MGR_SEEE5applyERKN11NSIspTuning13RAWIspCamInfoEPV13_dip_x_reg_t_"),
               mgr, cam, regs)
        after = bytes(h.uc.mem_read(regs, 0x6000))
        # YUV_EN is the driver's; the SEEE block is 0x46c4 (control: EE 1, SE 0) to 0x473c
        out[sensor] = [(i, struct.unpack_from("<I", after, i)[0]) for i in range(0x4000, 0x6000, 4)
                       if before[i:i + 4] != after[i:i + 4]]
        print("%s: edge enhancement from %s, %d registers" % (sensor, ee[len(ee) // 2],
                                                              len(out[sensor])), file=sys.stderr)
    return out


def tdip(udm, ccm, ggm, nbc, seee, nbc_iso, seee_iso):
    """titan_camera's dip-<sensor>.bin: "TDIP", version 1, the counts, then the tables"""
    w = [0x50494454, 1, len(nbc), len(seee), len(ISO_STEPS), len(nbc_iso[0]), len(seee_iso[0]), 0]
    w += udm + ccm + ggm
    for o, v in nbc + seee:
        w += [o, v]
    w += list(ISO_STEPS)
    for regs, vals in (nbc_iso, seee_iso):
        w += regs
        for row in vals:
            w += row
    return struct.pack("<%dI" % len(w), *w)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vendor", required=True)
    ap.add_argument("--system")
    ap.add_argument("-o", "--output", default=".", help="directory for dip-<sensor>.bin")
    ap.add_argument("--no-nbc", action="store_true")
    a = ap.parse_args()
    system = a.system or os.path.join(os.path.dirname(a.vendor.rstrip("/")), "..", "system", "lib64")

    none = {s: [] for s, _, _ in SENSORS}
    nbc = none if a.no_nbc else nbc_tables(a.vendor, system)
    seee = none if a.no_nbc else seee_tables(a.vendor, system)
    iso = {m: ({s: ([], []) for s, _, _ in SENSORS} if a.no_nbc else iso_tables(a.vendor, system, m))
           for m in ("nbc", "seee")}
    os.makedirs(a.output, exist_ok=True)
    for sensor, udm, ccm in SENSORS:
        pre = lib(a.vendor, sensor, "Scene_Preview")
        cap = lib(a.vendor, sensor, "Scene_Capture")
        data = tdip(words(pre["%smipiraw_%s" % (sensor, udm)])[:20],
                    words(cap["%smipiraw_%s" % (sensor, ccm)])[4:10] + list(CCM_CONTROL),
                    words(pre["%smipiraw_GMA_0001" % sensor])[:192],
                    nbc[sensor], seee[sensor], iso["nbc"][sensor], iso["seee"][sensor])
        path = os.path.join(a.output, "dip-%s.bin" % sensor)
        with open(path, "wb") as f:
            f.write(data)
        print("wrote %s (%d bytes)" % (path, len(data)), file=sys.stderr)


if __name__ == "__main__":
    main()
