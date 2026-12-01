# Keyboard touchpad

The keyboard's touch surface (used on Android for scrolling and cursor
movement) is a **Synaptics RMI4** controller. We drive it with the mainline
RMI4 stack plus a small board glue driver.

| | |
|---|---|
| Bus / address | i2c6, **0x20** (the stock dtbo's `cap_tkpd@21` node is a red herring) |
| Interrupt | EINT 2 (GPIO 2), level low — from the stock `touch_pad` dtbo node |
| Reset | GPIO 9, active low |
| RMI4 functions | F34 flash (page 0), F01 control (page 0), **F12 2D** (page 0), F54 analog (page 1), F55 sensor tuning (page 3) |
| Glue driver | `drivers/input/misc/titanpocket-touchpad.c` (`CONFIG_INPUT_TITANPOCKET_TOUCHPAD`) |
| Core driver | `drivers/input/rmi4` (`RMI4_CORE`, `RMI4_I2C`, `RMI4_2D_SENSOR`, `RMI4_F11`, `RMI4_F12`) |
| Input device | `Synaptics 63022-001` (product id from F01), `INPUT_PROP_POINTER` |

## How it was found

1. Stock symbols showed `drivers/misc/mediatek/agold/touchpad/` (`mtk_pad.c`,
   a clone of MediaTek's touch-panel framework) on top of
   `synaptics_1403/` (Synaptics DSX driver).
2. `pad_probe` only builds the input device (720x360 multitouch).
3. Stock `synaptics_rmi4_probe` reads `rst-gpio`/`int-gpio` from DT (absent in
   the dtbo; only printed), then does
   `agold_gpio_set(9, 1); msleep(200); agold_gpio_set(9, 0); msleep(20);
   agold_gpio_set(9, 1); msleep(200);` and maps the IRQ from the
   `mediatek,touch_pad` node.
4. On our kernel GPIO 9 was an output driven low. Releasing it by hand
   (`devmem` on the GPIO data register) made a device appear at 0x20
   (`i2cdetect -y -r 6`), and reading the RMI4 Page Description Table
   (descending from 0xE9 on each page) gave the function list above.

## What the glue driver does

Binds `compatible = "mediatek,touch_pad"`, maps its interrupt, replays the
stock reset pulse, and instantiates `rmi4_i2c` at 6-0020 with
`rmi_device_platform_data.sensor_pdata.sensor_type = rmi_sensor_touchpad`, so
the input device is reported as an indirect pointer (touchpad) rather than a
touchscreen. Probe is asynchronous because the reset pulse sleeps ~420 ms.

## Verified behaviour

Swiping for 15 s gave ~310 interrupts and 2,243 input events across 8
touches: multitouch slots with tracking IDs, `ABS_MT_POSITION_X/Y` covering
101–683 / 120–360 (stock reported the surface as 720x360), pressure,
touch major/minor, plus `BTN_TOUCH` and `BTN_TOOL_FINGER`. Recording:
`logs/touchpad_events.bin` (raw `struct input_event`, 24 bytes each).

## F55 must stay disabled

With `CONFIG_RMI4_F55=y` the probe fails: right after the F55 handler probes
(page 3), the PDT read of the next entry (0x03E3) is NAKed (`-121`) and the
whole RMI4 device is torn down. Byte reads of the same address work later, so
it is transient after F55's own register access. F55 (sensor electrode
mapping) is not needed for reporting touches.

## Phantom touches: the controller's baseline (2026-11-21, 6.12)

With nothing touching the pad, the controller itself reports "finger" objects
(F12 object type 1) at the corners and the x = 0 edge of its own coordinate
space: raw x 720, y 0 with z ~219, and x 0 (y 0, 34 or 299) with z 60-110.
They show for one report (~11 ms) and come back every 2-4 reports, so evdev
sees a new tracking ID each time: 723 such touches in a 90 s hands-off
capture (USB in), and 78 % of direct reads of the F12 data registers
(0x06, page 0; polled at ~140 Hz for 5 s) held one with USB unplugged, so
the charger is not the cause. The kernel passes them through unchanged. Real
fingers never reach those coordinates (x 101-683, y 120-360 above). The pad
also interrupts every ~11 ms while they last, which keeps the CPU busy.

A fresh baseline clears them: after an F01 soft reset (command register 0x1b
= 0x01) the data registers held no object in 680 reads. But the RMI4 core did
not notice a reset it hadn't issued (no F01 interrupt, the chip left
unconfigured), and the pad sent nothing more until the driver was rebound
(`echo 1-0020 > /sys/bus/i2c/drivers/rmi4_i2c/unbind`, then `bind`; the
probe resets the chip and configures it, and the device comes back as the
same `event3`). After the rebind it was silent when idle and worked
normally when used. Mainline's probe already soft-resets once at boot, so the baseline
goes bad later; what triggers it is not known yet (candidates: the phone
held or set down while the controller adapts, suspend/resume, USB plug
events). The stock driver had a calibration call (`agold_touchpad_enable_cali`)
that we never replaced.

PDT on page 0 (read from 0xEE down): F34 (query 0x1c, ctrl 0x08), F01 (query
0x20, command 0x1b, control 0x0c, data 0x04), F12 (query 0x3d, control 0x12,
data 0x06; 4 objects of 8 bytes: type, x lo/hi, y lo/hi, z, wx, wy).

### The fix in the driver (2026-12-01)

`syna,phantom-guard` on the F12 node (`drivers/input/rmi4/rmi_f12.c`): the F12
driver watches its own reports for a ghost and re-baselines the controller by
probing the transport device again (`device_reprobe` on the I2C client, from a
work item that owns itself, since the probe replaces the F12 function). A
ghost is a spot in the edge band (x within 60 of either side, y within 40 of
the top) that holds a contact in at least a quarter of the reports over 3 s,
and in at least 10 of them, all within 4 mm of where it was first seen; a spot
without a contact for 2 s is forgotten. The re-baseline waits until no contact
away from the edges has been seen for 1 s, and happens at most 6 times in
10 minutes, at least 30 s apart; each is logged with the ghost's spot
("phantom touch at (x, y): re-baselining"). These are the rules userspace's
`titan-padguard` used (its unbind and bind of `rmi4_i2c`), which the driver
replaces.

## Manual bring-up / debugging

```sh
# release reset by hand (bit 9 of GPIO data register 0)
v=$(devmem 0x10005100 32); devmem 0x10005100 32 $(( v | 0x200 ))
i2cdetect -y -r 6                   # 0x20 should appear
i2cset -f -y 6 0x20 0xff 0          # select RMI4 page 0
i2cget -f -y 6 0x20 0xee            # 0x34 = first PDT entry is F34
grep -i rmi /proc/interrupts; cat /proc/bus/input/devices
```

## Not done yet

- Gestures/modes the stock driver had (`pad_switch_*_mode`, wake gesture,
  calibration via `agold_touchpad_enable_cali`).
- Suspend/resume coordination with the keyboard (stock resumes the pad from
  the AW9523 key handler when `touchpad_flag` is set).
- F54 (needs V4L2), F34 firmware update and F55 are not enabled.
- Pointer feel under a desktop (speed, palm handling) still needs tuning.
- Calibration as the stock driver did it (`agold_touchpad_enable_cali`): phantom
  touches are cleared by re-baselining instead (below).

## Desktop use (libinput)

libinput sees a 65×28 mm internal touchpad: tap-to-click, two-finger and
edge scrolling, adaptive acceleration. Because the surface is the keyboard
itself, **disable-while-typing** matters: brushing the keys while typing
would otherwise move the pointer. DWT needs the keyboard to be tagged as an
internal keyboard (udev rule + libinput quirk, see
[aw9523-keyboard.md](aw9523-keyboard.md)). `libinput debug-events --verbose`
then logs `dwt activated with Synaptics 63022-001<->aw9523-key`.

**Pressure quirk**: a normal finger reports pressure ~190/255 (recorded:
10th percentile 90, median 190). libinput treats touchpad touches above 130
as palms by default (for any device with `ABS_MT_PRESSURE`), so it ignored
almost every swipe. `/etc/libinput/local-overrides.quirks` sets
`AttrPalmPressureThreshold=0` (pressure-based palm detection off) and
`AttrPressureRange=40:25` for `Synaptics 63022-001`. Check it with
`libinput quirks list /dev/input/event3`; compositors read it when the
device is added (restart Weston). Under our own compositor (the compositor) the
pad is scroll-only, read straight from evdev as a pointing stick: rest a thumb
and lean it; libinput's pointer events from it are ignored there.
