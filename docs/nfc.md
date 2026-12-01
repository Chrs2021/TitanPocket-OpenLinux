# NFC (STMicro ST21NFC)

Status (2026-10-12): the controller initializes and reports its identity;
NDEF read works for NFC Forum Type 2 / Type 4 / Type 5 tags, NDEF write for
Type 2 (NTAG / MIFARE Ultralight), and the phone can act as a Type 4 tag
holding a URL (`emulate-url`). The NFC app (the NFC app, Rust, in the app
drawer) and a terminal UI (`titan-nfc tui`) drive it. MIFARE Classic dumping
(`classic-dump`, below) is gone from titan-nfc: the Flipper does that.
**Needs on-device testing with real tags.**

## Hardware and driver

An **STMicro ST21NFC** controller on I2C, driven by ST's character-device
driver already built into the BSP kernel: `drivers/misc/mediatek/nfc/
st21nfc/`, `CONFIG_NFC_CHIP_SUPPORT=y`, device node `/dev/st21nfc`. The
driver is a thin pipe to the chip's NCI interface:

| Operation | Behaviour |
|---|---|
| `write()` | sends one complete NCI packet over I2C |
| `read()` | when the controller's IRQ line is high, returns an NCI packet (3-byte header then its announced payload); with no IRQ pending it returns `0x7E` filler bytes |
| `poll()` | readable while the IRQ line is high |
| `ioctl PULSE_RESET` (`0xEA02`) | double low pulse on the reset line |
| `ioctl SET_POLARITY_HIGH` (`0xEA05`) | level-triggered IRQ (what ST's HAL selects) |

The chip keeps its factory **RF configuration** (antenna tuning, RF
parameters): `titan-nfc info` shows config CRC `A5 5E`, matching the value
in the vendor file `st21nfc_conf.txt`, so the Android-written tuning is
intact and we don't reconfigure the analog front end.

## On Linux 6.12 (2026-11-03)

The chip is an ST21NFC that speaks NCI 2.0 (ST's `st21nfc` family), not
the HCI/SHDLC ST21NFCA that upstream's `st21nfca` drives; upstream's
`st-nci` would need the kernel NFC stack and a different userspace. So
6.12 gets a small driver of our own with ST's character-device interface,
`modules/nfc/linux612/st21nfc.c` (built with `modules/nfc/build612.sh`,
installed to the module tree's `updates/` and loaded by its DT node):
read, write, poll and the `PULSE_RESET` / polarity ioctls as above, so
`titan-nfc` runs unchanged.

Wiring (vendor tree and stock dtbo, now in the board DTS on `i2c_3`):
I2C address 0x08 (`4-0008`), VEN on GPIO19, IRQ on GPIO20 (level high
while the controller has a packet), the 26 MHz reference from the
MT6358's XO buffer 3 (`DCXO_CW00` bit 8, through its set/clear views
0x78a/0x78c; the vendor's software-controlled `CLK_BUF_NFC`).

**Power.** Without a driver the controller was left as LK set it: VEN
driven high, the controller awake since boot with an unread
`CORE_RESET_NTF` (reading the bus returned `60 00 1F`) and its IRQ
raised, the clock buffer off. The driver holds VEN low (hibernate) and
the buffer off from probe and whenever `/dev/st21nfc` is closed; opening
it turns the buffer on and raises VEN. Measured on the battery gauge
(USB unplugged, 60 s per state, a wakelock held): stray 118 mA, driver
loaded 120, device open 120, closed 119: all within the gauge's noise,
so the stray state costs less than about 2 mA. Checked: `titan-nfc info`
reports NCI 2.0 and config CRC `A5 5E` (the factory RF tuning, as on
4.14); after it closes VEN is low and the buffer off again; at boot the
driver loads at about 6 s and hibernates the controller. A tag:
`titan-nfc poll` found an NFC-A card (SAK 0x08, MIFARE Classic 1K, a
4-byte UID) through the driver's poll and IRQ, and VEN went low again
when it exited. (NDEF does not apply to MIFARE Classic; `classic-dump`
is its path, not tried on 6.12.)

## titan-nfc

`userspace/titan-nfc/` (Rust, one dependency: `crossterm` for the UI),
static aarch64-musl binary built by `userspace/titan-nfc/build.sh`. Modules:

| File | Role |
|---|---|
| `nci.rs` | NCI transport: reset-with-retry, packet framing, segmentation/reassembly, command→response matching |
| `rf.rs` | RF discovery map + poll, activation parsing (NFC-A/B/F/V), data exchange on the static RF connection |
| `tags.rs` | NDEF over Type 2 (READ 0x30 / WRITE 0xA2), Type 4 (ISO 7816 APDUs), Type 5 (ISO 15693 read) |
| `ndef.rs` | NDEF record parse (URI, Text, Smart Poster, MIME) and build (URI, Text) |
| `tui.rs` | interactive terminal UI (worker thread owns the controller; UI thread renders + reads keys) |

### Commands

```sh
titan-nfc info            # reset + init, print NCI version, manufacturer, config CRC
titan-nfc poll [secs]     # wait for a tag: type, UID, SAK, NDEF
titan-nfc read [secs]     # wait for a tag and print its NDEF records
titan-nfc dump [secs]     # hex dump a Type 2 tag's pages
titan-nfc write-url URL   # tap a tag to write a URL NDEF record
titan-nfc write-text TEXT # tap a tag to write a text NDEF record
titan-nfc tui             # interactive UI (needs a terminal)
```

`TITAN_NFC_TRACE=1` prints every NCI packet (`> ` sent, `< ` received).

`classic-dump` authenticates each sector of a MIFARE Classic card and dumps
its blocks. Keys come from the `keys` argument, else `$TITAN_NFC_KEYS`, else
the card's factory key. The image ships the proxmark/Flipper default-key list
(2475 keys) at `/usr/local/share/titan-nfc/mf_classic_dict.nfc`;
`/etc/profile.d/titan-nfc.sh` points `TITAN_NFC_KEYS` at it for login shells,
and the GTK app sets it explicitly. Card size comes from the SAK
(`TITAN_NFC_CARD=mini|1k|2k|4k` overrides). MIFARE Classic is kept **out** of
the general polling discovery map (the ST21NFC rejects proto `0x80` there,
see below); `classic-dump` reaches the card through its own path.

### The terminal UI

`titan-nfc tui` is the terminal front end. A worker thread
keeps the controller in discovery; pick a mode, tap a card, watch the
result:

- `r` read NDEF · `d` dump pages · `u` write a URL · `t` write text · `q` quit
- the chosen mode runs on the next tap (as phone NFC does: choose write, then tap)
- top: controller status; middle: the tag (type, UID, SAK) and the result;
  bottom: an event log and the key legend

Needs a real terminal (raw mode); over SSH use `ssh -tt`.

### Init sequence (`info`)

`PULSE_RESET` ioctl → wait for the controller to boot (it NAKs I2C until
ready) → `CORE_RESET_CMD` (keep config) → `CORE_INIT_CMD`. NCI 2.0 puts the
version in `CORE_RESET_NTF` and the max control-packet payload in
`CORE_INIT_RSP`; NCI 1.0 puts both in the responses. This phone reports
**NCI 2.0**, manufacturer STMicroelectronics.

### Reader flow (`poll` / `read` / `tui`)

`RF_DISCOVER_MAP_CMD` maps T2T/T3T/T5T to the Frame interface and ISO-DEP to
the ISO-DEP interface; `RF_DISCOVER_CMD` polls NFC-A/B/F/V. On
`RF_INTF_ACTIVATED_NTF` the tag's protocol, tech, UID and (NFC-A) SAK are
parsed. Frames go out as NCI data on connection 0; with the Frame interface
the controller appends a status byte, checked and stripped. After handling a
tag the UI sends `RF_DEACTIVATE` (discovery) so the next tap is detected.

## Card emulation (Type 4 tag)

`titan-nfc emulate-url URL [SECONDS]` makes the phone answer as an NFC Forum
**Type 4 tag** holding one URL NDEF record, so a reader (including an iPhone's
background tag reading, XS and later) reads it like any tag. Implemented in
`src/emulate.rs`:
- **Listen setup** (`start_listen`): `CORE_SET_CONFIG` with NFC-A listen
  params (`LA_BIT_FRAME_SDD`, `LA_PLATFORM_CONFIG` = not NFC-DEP,
  `LA_SEL_INFO` = `0x20` to advertise ISO-DEP, a 4-byte `LA_NFCID1`) and
  `RF_FIELD_INFO` on; **`RF_SET_LISTEN_MODE_ROUTING`** routing NFC-A
  technology and the ISO-DEP protocol to the host (NFCEE `0x00`) — without
  the routing table the controller never answered the reader's select;
  `RF_DISCOVER_MAP` ISO-DEP in listen mode to the ISO-DEP interface;
  `RF_DISCOVER` listening on NFC-A passive (`0x80`).
- **The tag** (`Type4`): answers SELECT (by the NDEF AID
  `D2760000850101`, then the CC file `E103` and NDEF file `E104`) and READ
  BINARY. The files are read-only (UPDATE BINARY returns a security-status
  error). The capability container advertises MLe `0x0080` and no write
  access.
- The loop logs `RF_FIELD_INFO_NTF` (field on/off) and
  `RF_INTF_ACTIVATED_NTF`, then relays each command APDU on connection 0 to
  the tag and sends the response APDU back.

**Verified (2026-10-26):** an iPhone on the home screen, held to the top of
the phone, ran the full Type 4 read 14 times in a minute (SELECT AID → CC →
NDEF file → read length → read the 22-byte message). The field-info trace
shows its field coming and going as it was moved. Whether iOS then shows the
URL as a notification banner is iOS's decision (needs the screen on and
unlocked); the NFC exchange itself completes.

This is tag emulation for **reading by** another device, not peer-to-peer
(NFC-DEP), which iOS has never supported. It gives "tap the phone to an
iPhone to offer a link" — e.g. a download URL for a file the phone serves
over Wi-Fi — without AWDL or Apple certificates (see
airdrop.md).

### NameDrop is not reachable this way

NameDrop (iOS 17+) is NFC-*initiated*, but by Apple's proprietary
**Enhanced Contactless Polling (ECP)** and the **`OSE.VAS.01`** applet (the
same VAS mechanism as Apple Wallet): the tap passes a small encrypted
proximity token, then hands off to AWDL (keyed on SHA-256 hashes of the
users' Apple IDs / phone numbers), TLS, and a biometric Share/Receive UI.
Measured here (`emulate-url` with `TITAN_NFC_TRACE=1`, iPhone brought in for
NameDrop): the iPhone selected **only** the standard NDEF application
(`D2760000850101`) and read us as an ordinary tag — it never selected
`OSE.VAS.01`, i.e. never escalated to VAS. The iPhone decides whether to
escalate during ECP polling, before the applet select.

ECP (Apple's Enhanced Contactless Polling, reverse-engineered by kormax,
github.com/kormax/apple-enhanced-contactless-polling) is a custom frame the
**reader** emits during polling (header `6A`, version, payload, CRC). The
NameDrop trigger is an ECP frame type `05` subtype `00`, TCI `01 00 01`,
carrying the initiator's 6-byte BLE MAC; the peer reads that raw frame to
learn where to bring up the BLE/AWDL link. So triggering or observing
NameDrop would need either to **emit** a custom frame in the polling loop
(reader) or to **observe** raw frames before selection (listener, the
Android-15 "observe mode"). The ST21NFC driver
(`drivers/misc/mediatek/nfc/st21nfc/`) is a raw NCI pipe with only
power-control ioctls (reset, IRQ polarity, wakeup, eSE, recovery); NCI hides
the RF layer, and this controller exposes no observe mode or raw-poll-frame
command (its one proprietary NCI group is a power monitor). kormax's PoCs are
on bare reader chips (PN532, PN5180, ST25R3916, MFRC522) with direct RF
access, which a sealed NFCC like this one doesn't give. And the NFC frame is
only the doorbell: the transfer is still AWDL + Apple-ID identity + the
Apple-only UI. The reachable equivalent is the URL→vCard tap above.

## The controller's NFC mode (2026-11-21)

On 2026-11-21 every `RF_DISCOVER` was rejected (`41 03 01 01`), reader polling
included, although `titan-nfc poll` had read a card on 6.12 on 2026-11-03.
The controller was otherwise healthy (NCI 2.0, the reset notifications, factory
RF configuration CRC `A5 5E`), the 26 MHz buffer came on with the device
(`DCXO_CW00` 0x4E1D -> 0x4F1D), and a configuration reset (`CORE_RESET` type 0)
changed nothing. ST's **`PROP_NFC_MODE_SET` on** (`2F 02 02 02 01`, which ST's
Android stack sends at every start and miromraz/stnfc documents as the radio's
enable) fixed it: the controller answered `4F 02 01 00`, reset itself
(`CORE_RESET_NTF` trigger `A0`), and discovery was accepted. The last byte of
`CORE_RESET_NTF`'s manufacturer information went from `00` to `01`, and it
stays `01` across a hardware reset and power-off: the NFC mode is kept by the
controller. What turned it off is not known. `titan-nfc` (and titan-nfc-emu) now check
that byte after every reset and send the command when it reads `00`
(`nci::st_nfc_mode_off`); checked by switching the mode off
(`2F 02 02 02 00`): `titan-nfc poll` turned it back on and discovery was
accepted.

## Listen mode beyond ISO-DEP (2026-11-21)

Measured with a Flipper Zero as the reader (NFC, Read), the phone listening on
NFC-A with a 4-byte synthetic UID:

- **UID**: `LA_NFCID1` is honoured. The Flipper read "ISO14443-3A, UID
  04 11 22 33" (the default is a random UID, `LA_NFCID1 = 08 00 00 00`).
- **Discovery map**: any entry for protocol `0x80` (MIFARE Classic) is rejected
  in listen mode too (status `01`), whichever interface it names. Type 2
  (`0x02`) in listen mode is accepted on the Frame interface and on the
  proprietary interface `0x90`.
- **With ISO-DEP in the map as well**, nothing after anticollision reached the
  host (21 field events, no activation): the controller answers the
  anticollision itself and keeps the rest.
- **Type 2 alone** (Frame or `0x90`): the controller activates to the host
  (`61 05 .. 81 01|90 02 80 ...`: listen, NFC-A passive, protocol T2T) and
  forwards the reader's first frame, the Flipper's `30 00` (READ page 0)
  with status `00`, 1-6 ms after activation. Unanswered, it is followed by
  `RF_DEACTIVATE_NTF` (sleep) about 4 ms later. So host Type 2 emulation has
  its frames; an answer must come within a few ms.
- **SAK**: `LA_SEL_INFO 0x08` is accepted but does not put `SAK 0x08` on the
  air: the Flipper saw an unknown 3A card, not a Classic one, and sent
  Ultralight commands, not `AUTH`. A Classic reader decides on the SAK, so
  without a way to set it, no Classic authentication arrives to answer.
  Beyond that, Crypto1 encrypts the parity bits and the card's nonce goes out
  without a CRC, which the Frame interface computes itself; neither was
  reachable to test.
- **Secure elements**: with NFC mode on, `NFCEE_DISCOVER` lists three, all
  disabled: `0x81` and `0x83`, UICCs (the two SIM slots over SWP; their TLV
  `03`, value `02`), and `0x10`, the controller's own **NDEF-NFCEE**: a Type 4
  NDEF tag kept inside the controller (protocol APDU, TLV type `04`, value
  `00 20 00 00 3B 01`). AOSP's NFC stack (`packages/modules/Nfc`,
  `libnfc-nci/src/nfa/ee/nfa_ee_act.cc`) names TLV `04` `NFCEE_TYPE_NDEF`
  ("supports NDEF storage") and routes the NDEF-NFCEE at `0x10` by default
  (`DEFAULT_NDEF_NFCEE_ROUTE`); it enables it, then reads and writes the tag
  with APDUs (select the NDEF application, the CC file `E103`, the NDEF file
  `E104`; `nfa/ndefnfcee/t4t/`). The TLV's value isn't parsed there; its `3B`
  matches AOSP's power-state mask for that tag (switched on and off, screen
  on locked, screen off) but that reading is unconfirmed. (With the mode off
  `NFCEE_DISCOVER` answered `SEMANTIC_ERROR`.) Phones that
  emulate MIFARE Classic do it this way: a SIM or eSE with a Classic applet
  supplies the UID, ATQA and SAK and runs the card over SWP, so it would need
  such a SIM; none was tried.

## Security keys (2026-11-24)

Browsers on Linux talk to FIDO security keys (passkeys, two-factor keys) over USB HID only
(Chromium; our WebKitGTK apps through their own WebAuthn layer), not over NFC. `titan-nfc fido-bridge` (`src/fido.rs`, run by `titan-fido-nfc.service`) fills
that gap. It creates a virtual FIDO HID device through `/dev/uhid` (usage page 0xF1D0, 64-byte
reports; USB IDs 1209:0001, pid.codes' private-use pair), and relays what the browser sends it
to a key held against the phone's back:

- CTAPHID_CBOR (CTAP 2) goes as NFCCTAP_MSG APDUs (`80 10`), chained in 255-byte blocks; `61xx`
  answers are collected with GET RESPONSE; `9100` (the key still working) with
  NFCCTAP_GETRESPONSE, a keepalive "processing" to the browser each time.
- CTAPHID_MSG (CTAP 1 / U2F) goes as the same APDU in short form. A key without CTAP 2
  (NFCCTAP_MSG refused with 6D00) gets "invalid command" back for CTAP 2 requests, so the
  browser falls back to U2F. The applet's version string doesn't decide it: a YubiKey 5 says
  "U2F_V2" and speaks CTAP 2.
- INIT, PING, WINK, LOCK and CANCEL are answered by the bridge itself.

Before each request the FIDO applet is selected (AID `A0 00 00 06 47 2F 00 01`); a card without
it (a bank or transit card) is ignored and polling goes on. While no key is in the field the
browser gets a keepalive "touch needed" every 100 ms, so its prompt stays up. A request waits
60 s for a key, a U2F one 0.4 s (U2F expects "presence needed" and asks again). A key that
leaves mid-request is waited for and the request sent again.

**Power.** The NFC controller is opened when a request comes and closed after 5 idle seconds;
the driver powers it down while closed. The bridge itself runs only when needed (2026-11-24): it
exits 30 s after its last request, taking its virtual key with it, and isn't started at boot.
`titan-fido-nfc.path` starts it again when `/run/titan-fido-nfc/wake` is written (the directory
`root:browser 0770`, from `tmpfiles.d/titan-fido-nfc.conf`); titan-webauthn writes it when a site
asks for a passkey and waits up to 1.5 s for the virtual key. Checked on the phone: with the
bridge off, no hidraw device; a write to the wake file started it and the device appeared within
2 s; it logged "idle 30 s, exiting until needed" 30 s after starting (19:35:13 to 19:35:43). A
browser that doesn't write the wake file (Chromium) finds no NFC key until something else has
started the bridge. The driver lets one program at a time have the controller: during a request the NFC
app gets `EBUSY`, and the bridge waits while another program has it.

**Security.** The key does all the cryptography and its own user checks; the browser hashes the
site into each request (the origin check), as with a USB key. The bridge only relays bytes: it
keeps nothing and logs only what kind of thing happened, never request or answer contents.
Only the browser group can open the device: `70-titan-fido.rules` gives FIDO hidraw nodes
(`ID_SECURITY_TOKEN=1`, from systemd's `60-fido-id.rules`) to the `browser` group, for USB keys
as well. The service runs with no capabilities, no network, a read-only system, and only
`/dev/uhid` and `/dev/st21nfc` in its device list.

**Tested** (on the phone, 2026-11-24, no key yet): the device appears as `/dev/hidraw0`,
`root:browser 0660`, `ID_FIDO_TOKEN=1`. A script playing the browser got INIT (channel 1,
capabilities WINK and CBOR) and PING answers. Its getInfo opened the controller and drew 11
keepalives in 1.5 s (status 2, touch needed). CANCEL answered `0x2D` (keepalive cancel), and
the controller closed again 5 s after the last request. Unit tests cover the HID framing,
chaining, GET RESPONSE, NFCCTAP_GETRESPONSE, cancel and the U2F conversion.
**With a real key** (2026-11-24): a YubiKey over NFC registered and signed in on webauthn.io,
through our WebKitGTK WebAuthn layer. Its FIDO applet answers SELECT with "U2F_V2" yet speaks
CTAP 2, so the bridge always tries NFCCTAP_MSG and answers "invalid command" only when the key
refuses it (6D00). Not tried in Chromium.

## Not done

- **MIFARE Classic on-device test.** `classic-dump` is in the active binary
  and the GTK app, but has not yet been run against a real card.
  **Finding:** the ST21NFC rejects protocol `0x80` (MIFARE Classic) in
  `RF_DISCOVER_MAP` (`RF_DISCOVER_MAP_RSP` status `0x01`) — an early build
  that put `0x80` in the *general* polling map broke all NFC ("controller
  stopped"), so MIFARE must stay out of that map and be reached on its own
  path. Still open: MIFARE **write**, and reading sectors whose keys are not
  in the dictionary.
- NDEF **write** for Type 4 and Type 5.
- Card emulation **write** (a reader updating our NDEF) and emulating Type 2
  or other tag types; peer-to-peer (NFC-DEP; iOS never supported it).
- Sharing a file: serve it over Wi-Fi and share its URL (the app's Share
  mode takes any URL already).
