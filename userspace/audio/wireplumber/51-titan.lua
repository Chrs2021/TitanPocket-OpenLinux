-- SPDX-License-Identifier: GPL-2.0-or-later
-- Titan Pocket, Linux 6.12, WirePlumber 0.4 (Debian 12; 0.5 reads wireplumber.conf.d/51-titan.conf):
-- the sound card's nodes from its UCM profile
-- (/usr/share/alsa/ucm2/conf.d/titanpocket, docs/audio.md "PipeWire on the UCM profile").
--
-- WirePlumber's ALSA monitor reads the profile and makes one node per PCM, which these
-- rules give the names and settings the rest of the system knows:
--   DL1 (hw:0,0)  titan-speaker     the loudspeaker, or the earpiece (its two ports);
--                                   the limiter (pipewire.conf.d/60-titan-limiter.conf)
--                                   plays into it and is the default sink
--   DL2 (hw:0,1)  titan-headphones  the headphones; available with the jack
--                                   (titan-headphones makes it the default on a plug)
--   UL1 (hw:0,2)  titan-mic         the microphones, the headset's with the jack
-- What the AFE needs on every one: no mmap (it plays silence), 48 kHz, 4 x 1024-frame
-- periods (16 KB: above the 8 KB that would put the buffer in the AFE's SRAM, garbled).
-- Volume stays in software: the hardware levels are titan-headphones' (the amp's gain for the
-- speaker, the codec's for the headphones) and titan-ims' (the earpiece in a call).
--
-- To go back to the hand-made speaker sink (before 2026-11-27): set titan_ucm to false here
-- and rename /etc/pipewire/pipewire.conf.d/50-titan-speaker.conf.direct to .conf.

local titan_ucm = false

if not titan_ucm then
  alsa_monitor.enabled = false
  return
end

local afe = {
  ["api.alsa.disable-mmap"] = true,
  ["api.alsa.period-size"]  = 1024,
  ["api.alsa.period-num"]   = 4,
  ["audio.format"]          = "S16LE",
  ["audio.rate"]            = 48000,
}

local function with(t)
  local r = {}
  for k, v in pairs(afe) do r[k] = v end
  for k, v in pairs(t) do r[k] = v end
  return r
end

-- a node of the card by its PCM device (WirePlumber copies the card's api.alsa.card.*
-- properties onto its nodes), or by the UCM device string, or the card's name
local function pcm(dev)
  return {
    { { "api.alsa.card.id", "equals", "titanpocket" }, { "alsa.device", "equals", dev } },
    { { "api.alsa.path", "matches", "*titanpocket," .. dev } },
    { { "alsa.card_name", "equals", "titanpocket" }, { "alsa.device", "equals", dev } },
  }
end

-- the card: its UCM profile, software volume, the best profile and ports chosen
table.insert(alsa_monitor.rules, {
  matches = {
    { { "api.alsa.card.id", "equals", "titanpocket" } },
    { { "alsa.card_name", "equals", "titanpocket" } },
  },
  apply_properties = {
    ["api.alsa.use-acp"]     = true,
    ["api.alsa.use-ucm"]     = true,
    ["api.alsa.soft-mixer"]  = true,
    ["api.acp.auto-profile"] = true,
    ["api.acp.auto-port"]    = true,
  },
})

table.insert(alsa_monitor.rules, {
  matches = pcm("0"),
  apply_properties = with({
    ["node.name"]        = "titan-speaker",
    ["node.description"] = "Loudspeaker (direct)",
    ["priority.driver"]  = 2000,
    ["priority.session"] = 2000,
  }),
})

table.insert(alsa_monitor.rules, {
  matches = pcm("1"),
  apply_properties = with({
    ["node.name"]        = "titan-headphones",
    ["node.description"] = "Headphones",
    ["device.icon-name"] = "audio-headphones",
    -- below the limiter's 2100: not the default while unplugged (titan-headphones makes it
    -- the default on a plug)
    ["priority.driver"]  = 1500,
    ["priority.session"] = 1500,
  }),
})

table.insert(alsa_monitor.rules, {
  matches = pcm("2"),
  apply_properties = with({
    ["node.name"]        = "titan-mic",
    ["node.description"] = "Microphone",
  }),
})
