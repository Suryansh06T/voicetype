# voicetype

Deepgram or OpenRouter voice typing for Hyprland + Waybar, with a local
`whisper.cpp`/Vulkan fallback.

Hold a key, speak, release: the transcript is pasted into the focused window in
one shot, and left on the clipboard so it is never lost.

```
record → Deepgram nova-3 (live WebSocket) or OpenRouter (REST)
           ├─ success → paste text (clipboard + Ctrl+V)
           ├─ 10 s timeout/failure → local whisper.cpp + Vulkan → paste text
           └─ both failed → Waybar error + notification
```

Deepgram audio is streamed as raw linear16 PCM over WebSocket while you speak,
so only the tail of the utterance is finalized after release. The daemon and
cloud TLS connection are kept warm. The microphone stream exists only while
the hotkey is held. Hotkeys use a ~5 ms shell client (`voicetype-trigger`)
instead of starting Python on every key event.

## Features

- Toggle-to-talk: `ALT+SPACE`
- Alternate toggle: `SUPER+ALT+SPACE`
- Hold-to-talk: `F9` (single key, no modifier release ambiguity)
- Cancel: `SUPER+ALT+ESCAPE`
- Waybar mic icon with `idle`, `recording`, `transcribing`, `fallback`,
  `error`, and `offline` states
- Deepgram `nova-3` or OpenRouter `openai/gpt-transcribe` primary; local
  `whisper.cpp` fallback
- Auth/quota errors trigger a per-engine cooldown instead of delaying every
  utterance
- Warm HTTP keep-alive, IPv4 preference, and a warm TLS handshake
- `voicetype-trigger` hotkey client (~5 ms) instead of a Python process per
  key press/release
- Internal-mic and Bluetooth-HFP capture profiles via `voicetype mic`
- No Python third-party packages
- Audio is deleted after transcription
- Cloud keys are stored in `0600` files, or read from `DEEPGRAM_API_KEY` /
  `OPENROUTER_API_KEY`

## Install

Requires Python 3.11+ (standard library only).

```bash
cd ~/Runestone/Projects/voicetype
./install.sh
```

The installer:

1. creates `~/.config/voicetype/config.toml`,
2. downloads `ggml-base.en.bin` (~148 MB),
3. builds a local GPU-enabled `whisper.cpp` into
   `~/.local/share/voicetype/whisper` if `whisper-cli` is not already on
   `PATH`,
4. installs `~/.local/bin/voicetype` and the `voicetype-trigger` hotkey client.

No root is needed for the local build. If you prefer Arch packages:

```bash
sudo pacman -S whisper-cpp ggml-vulkan
```

`voicetype` will use `whisper-cli` from `PATH` when present.

## Development

The runtime is a Python package under `voicetype/` (`engines/` for
transcription backends, `capture/` for audio/Bluetooth/typing, plus the daemon
and CLI modules). `bin/voicetype` is the shell launcher symlinked by
`install.sh`. Runtime code uses only the Python standard library.

Run the test suite with pytest:

```bash
python3 -m pytest -q
```

## Cloud keys

The app works without a key, using local whisper only. To enable a cloud
engine:

```bash
voicetype key set                 # active cloud primary (Deepgram or OpenRouter)
voicetype key set openrouter      # explicitly set the OpenRouter key
voicetype key status              # shows both
voicetype doctor --online
```

The keys are written to `~/.config/voicetype/deepgram.key` and
`~/.config/voicetype/openrouter.key` with mode `600`. `DEEPGRAM_API_KEY` and
`OPENROUTER_API_KEY` in the environment take precedence.

OpenRouter’s speech-to-text endpoint accepts OpenAI-style multipart uploads.
The default model is `openai/gpt-transcribe` for quality; use
`openai/whisper-large-v3-turbo` for the fast/cheap option. OpenRouter’s STT
endpoint does not support the chat router’s `:nitro`, `order`, `sort`, or
`allow_fallbacks` controls, so use plain model IDs.

Audio is sent to Deepgram or OpenRouter only while that cloud engine is
active; the local fallback never leaves the machine.

## Hyprland

Add the block from [`hypr/voicetype.conf`](hypr/voicetype.conf) to
`~/.config/hypr/hyprland.conf`:

```conf
exec-once = /home/tomato/.local/bin/voicetype daemon

# Toggle
bind = ALT, SPACE, exec, /home/tomato/.local/bin/voicetype-trigger toggle

# Alternate toggle
bind = SUPER ALT, SPACE, exec, /home/tomato/.local/bin/voicetype-trigger toggle

# Hold-to-talk: single key
bind  = , F9, exec, /home/tomato/.local/bin/voicetype-trigger start
bindr = , F9, exec, /home/tomato/.local/bin/voicetype-trigger stop

# Cancel
bind = SUPER ALT, ESCAPE, exec, /home/tomato/.local/bin/voicetype-trigger cancel
```

`voicetype-trigger` sends the JSON command straight to the daemon socket using
`nc -U`, `ncat -U`, or `socat`, and falls back to the Python CLI if the daemon
is not running. The Python CLI still works for every command; it just costs
~100 ms of interpreter startup per key event.

Use the absolute path. Hyprland started by a display manager often has a
minimal `PATH` that does not include `~/.local/bin`; a relative `voicetype`
command will fail silently from `exec-once` and key binds.

Then:

```bash
hyprctl reload
```

`ALT+SPACE` and `F9` are grabbed globally by Hyprland, so applications will
not see them. If `F9` conflicts with an app, change the two hold binds to
another single non-modifier key.

## Waybar

Add `"custom/voicetype"` to `modules-right` in your Waybar config, for example:

```json
"modules-right": [
  "tray",
  "custom/powerctl",
  "cpu",
  "network",
  "bluetooth",
  "custom/voicetype",
  "pulseaudio",
  "battery"
]
```

Add the module from [`waybar/voicetype.jsonc`](waybar/voicetype.jsonc) and
append [`waybar/voicetype.css`](waybar/voicetype.css).

- Left click: toggle recording
- Right click: cancel
- Middle click: edit the config in Kitty/nvim

The daemon signals `SIGRTMIN+8` to Waybar so the icon updates immediately;
the 10-second interval is only a fallback (the old 1-second poll started a
Python process every second).

## CLI

```bash
voicetype start | stop | toggle | cancel
voicetype status [--json]
voicetype waybar
voicetype test 4 [--engine whisper_cpp|deepgram|openrouter]
voicetype transcribe file.wav [--engine whisper_cpp|deepgram|openrouter]
voicetype doctor [--online]
voicetype key set|status|clear [deepgram|openrouter]
voicetype engine [deepgram|openrouter|whisper_cpp]
voicetype mic [internal|headset]
voicetype release [suspend|off|disconnect]
voicetype claim
voicetype restart
voicetype daemon [--replace]
```

`voicetype start/stop/toggle/cancel` auto-start the daemon if it is not
running, so shortcuts work after a daemon crash. `voicetype engine <name>`
rewrites only the `primary` line in the config and restarts the daemon.
`voicetype mic internal|headset` switches the capture profile and restarts;
`voicetype-trigger <cmd>` is the fast hotkey client and uses the same commands.

## Microphone profiles

The recommended daily profile is the **internal mic for capture** and the
headset for output (pin it with `voicetype mic internal`; with the shipped
`device = ""` default, PipeWire's default source is used). That removes the
Bluetooth HFP profile switch from the start path: start is ~0.1 s instead of
~0.7–1.2 s, and the headset stays in A2DP.

```bash
voicetype mic internal   # internal capture, HFP off, model VAD always
voicetype mic headset    # Bluetooth capture, HFP on, fast VAD auto
voicetype mic            # show the active profile and standby device
```

The headset HFP switching code remains in the daemon as an optional capture
profile; `voicetype mic headset` re-enables it and `voicetype mic internal`
returns. `audio.headset_device` remembers the Bluetooth source, and
`audio.internal_device` remembers the laptop source.

If the internal mic sounds clipped, lower the source gain. On this laptop 50%
clipped badly and 35% measured clean:

```bash
wpctl set-volume @DEFAULT_AUDIO_SOURCE@ 0.35
```

The headset mic still has the better close-talk SNR; use `mic headset` when
accuracy matters more than the HFP start delay. Wait for the Waybar “recording”
cue before speaking in that profile.

## Bluetooth release

When the headset mic is used, the card is switched to HFP for the recording
and back to A2DP afterwards. A multipoint headset may stay latched to the
laptop, so the phone can no longer play through it. Release it manually when
you switch to the phone:

```bash
voicetype release off         # recommended: close the A2DP profile
voicetype release disconnect  # full Bluetooth disconnect
voicetype release suspend     # best-effort; active laptop streams can defeat it
voicetype claim               # reconnect and restore A2DP for laptop audio
```

`voicetype release` defaults to `off`. If the headset is disconnected, the
next recording uses the laptop mic immediately; run `voicetype claim` (or set
`audio.bluetooth_reconnect = true`) to reconnect the headset for recording.

## Configuration

`~/.config/voicetype/config.toml`:

```toml
[engine]
primary = "deepgram"        # or "openrouter" / "whisper_cpp"
fallback = ["whisper_cpp"]
fallback_enabled = true
deepgram_cooldown_seconds = 300
openrouter_cooldown_seconds = 300

[engine.deepgram]
base_url = "https://api.deepgram.com"
model = "nova-3"
language = "en"
smart_format = true
punctuate = true
streaming = true           # live WebSocket while recording; false = REST upload
endpointing_ms = 2000      # segment on pauses this long (0 = never); 10ms default hurts quality
timeout_seconds = 10       # then fall back to local whisper.cpp
api_key_file = "~/.config/voicetype/deepgram.key"
api_key_env = "DEEPGRAM_API_KEY"

[engine.openrouter]
base_url = "https://openrouter.ai/api/v1"
model = "openai/gpt-transcribe"   # or openai/whisper-large-v3-turbo
language = "en"
prompt = ""
keyterms = []
timeout_seconds = 60
api_key_file = "~/.config/voicetype/openrouter.key"
api_key_env = "OPENROUTER_API_KEY"

[engine.whisper_cpp]
model = "~/.local/share/voicetype/models/ggml-base.en.bin"
language = "en"
threads = 6
use_gpu = true
prewarm = true
suppress_nst = true
no_speech_threshold = 0.6
vad = true
vad_model = "~/.local/share/voicetype/models/ggml-silero-v6.2.0.bin"
vad_threshold = 0.5
prompt = ""
timeout_seconds = 120

[audio]
# Internal capture is the low-latency profile. `voicetype mic headset` sets
# device to headset_device and turns HFP on; `voicetype mic internal` returns.
device = "alsa_input.pci-0000_05_00.6.analog-stereo"
internal_device = "alsa_input.pci-0000_05_00.6.analog-stereo"
headset_device = "bluez_input.B0:38:E2:64:B2:D7"
sample_rate = 16000
channels = 1
max_seconds = 600
min_seconds = 0.3
stop_tail_ms = 40            # keep the last consonant; 0 = minimum latency
vad_gate = true
vad_gate_cloud = "always"    # `mic internal` uses always; `mic headset` uses auto
silence_peak = 100
speech_peak = 4000
vad_min_speech_ms = 200
bluetooth_switch = false     # `mic headset` turns this on
bluetooth_hfp_profile = "headset-head-unit"
bluetooth_switch_timeout = 4.0
bluetooth_settle_seconds = 0.5
bluetooth_fallback_internal = true
bluetooth_reconnect = false
bluetooth_connect_timeout = 5.0

[typing]
method = "paste"          # paste | wtype | auto
paste_min_chars = 40      # auto: paste at or above this length, else wtype
terminal_paste_key = "ctrl+shift+v"
append_space = true
timeout_seconds = 30

[ui]
notifications = "errors"   # all | errors | none
waybar_signal = 8
show_fallback_notification = true
fallback_notify_seconds = 300

[http]
# Broken IPv6 routes can add seconds to the first request; keep this true
# unless you are on an IPv6-only network.
prefer_ipv4 = true
```

After editing the config:

```bash
voicetype restart
```

### Bluetooth headset microphone

If `audio.device` is a `bluez_input.*` source and `bluetooth_switch = true`,
voicetype:

1. saves the card's current A2DP profile,
2. switches to `headset-head-unit` (mSBC; CVSD fallback),
3. records from the HFP source,
4. restores the saved A2DP profile after recording stops.

The Waybar icon shows a yellow “preparing” state during the profile switch.
This is the trade-off for using the headset mic: the headset leaves A2DP while
recording, so output drops to mono call quality and music may glitch. If the
headset is not connected, voicetype records from the laptop mic immediately
(`audio.internal_device`, or the PipeWire default source) and the tooltip shows
the fallback. A failed switch falls back the same way. Set
`audio.bluetooth_reconnect = true` if you want each recording to try to
reconnect a paired headset first.

To go back to the internal mic permanently:

```toml
device = "alsa_input.pci-0000_05_00.6.analog-stereo"
bluetooth_switch = false
```

To switch engines:

```bash
voicetype engine openrouter   # OpenAI models via OpenRouter
voicetype engine deepgram     # back to Deepgram
voicetype engine whisper_cpp  # local only
```

To switch to local-only permanently, set `[engine] primary = "whisper_cpp"` and
`fallback_enabled = false`.

For better local accuracy, download `ggml-small.en.bin` and point
`engine.whisper_cpp.model` at it:

```bash
curl -fL -o ~/.local/share/voicetype/models/ggml-small.en.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.en.bin
```

## Troubleshooting

```bash
voicetype doctor --online
voicetype test 4
tail -f ~/.local/state/voicetype/daemon.log
```

- **No Waybar icon**: check that `custom/voicetype` is in `modules-right` and
  that `voicetype waybar` prints JSON. Use an absolute `exec` path in the
  Waybar module; Waybar inherits Hyprland's minimal `PATH`.
- **Nothing happens after login / shortcuts do nothing**: Hyprland cannot
  resolve `voicetype-trigger`/`voicetype`. Use absolute
  `/home/tomato/.local/bin/...` paths in the Hyprland and Waybar configs.
  Verify with:
  ```bash
  tr '\0' '\n' < /proc/$(pgrep -x Hyprland)/environ | grep '^PATH='
  env -i PATH="<that PATH>" command -v voicetype
  ```
  The second command must print the binary path, not fail.
- **Daemon offline**: `voicetype restart`; check the daemon log.
- **No mic**: `pactl list short sources`; set `audio.device` to a node name.
- **Bluetooth headset mic is silent**: A2DP is output-only. Use a
  `bluez_input.*` device with `bluetooth_switch = true` (automatic HFP), or
  switch the card manually:
  ```bash
  pactl set-card-profile bluez_card.B0_38_E2_64_B2_D7 headset-head-unit
  # fallback: headset-head-unit-cvsd
  pactl list short sources | grep bluez
  ```
  Then set `audio.device = "bluez_input.B0:38:E2:64:B2:D7"` and restart.
  Output quality will drop while the headset is in HFP.
- **Microphone stays at call quality after recording**: the A2DP restore
  failed. Check:
  ```bash
  pactl -f json list cards | jq '.[] | select(.name|startswith("bluez_card")) | .active_profile'
  ```
  Restore manually with `pactl set-card-profile <card> a2dp-sink-sbc_xq`.
- **Vulkan fails**: the local engine retries on CPU automatically. `doctor`
  reports the backend. Rebuild with `JOBS=2 ./scripts/build-whisper.sh`.
- **Short words are missed**: lower `audio.vad_min_speech_ms` (for example,
  `100`) or raise the microphone volume. Set `audio.vad_gate = false` to
  disable the pre-engine gate entirely.
- **Internal mic is noisy or clips**: lower the source gain, e.g.
  `wpctl set-volume @DEFAULT_AUDIO_SOURCE@ 0.35`, and keep
  `audio.vad_gate_cloud = "always"` for the internal profile. If room noise
  still triggers transcription, use `voicetype mic headset` or add a PipeWire
  noise-suppression filter.
- **High latency**: check the timing log line in
  `~/.local/state/voicetype/daemon.log` (`release→text`, `paste`, and engine
  request time). The daemon warms the cloud connection at startup; the first
  request after a restart can still be slower. If the mic is a Bluetooth
  headset, the HFP profile switch dominates start latency; use
  `audio.internal_device` for a low-latency test.
- **Deepgram is slow / times out**: its IPv6/NAT64 route may be broken on your
  network. `http.prefer_ipv4 = true` is the default. Check with
  `curl -4` vs `curl -6` to `api.deepgram.com`.
- **OpenRouter 401/403**: `voicetype key set openrouter` with a valid key, then
  `voicetype restart`. Confirm the key with `voicetype key status openrouter`.
- **OpenRouter model errors**: use plain model IDs; the STT endpoint does not
  accept `:nitro` or chat-router controls. Try
  `openai/whisper-large-v3-turbo` if `openai/gpt-transcribe` is unavailable.
- **Text does not appear**: the transcript goes to the focused Wayland window.
  If nothing has focus, it is still on the clipboard — press `Ctrl+V` yourself.
  Terminals ignore `Ctrl+V`; `typing.terminal_paste_key` (default
  `ctrl+shift+v`) is used when the focused class looks like a terminal. For
  apps that reject synthetic paste, set `typing.method = "wtype"`.

## Privacy

- Recordings are written under `$XDG_RUNTIME_DIR/voicetype` and deleted after
  transcription.
- Transcript text is not written to the state file or logs. The most recent
  transcript is left on the clipboard by design, so a missed paste can be
  recovered; it is replaced on the next dictation.
- Deepgram or OpenRouter receives audio only when it is the active engine.
  Local fallback audio never leaves the machine.
- OpenRouter requests include the model, language, optional prompt/keyterms,
  and the WAV audio. No transcript text is added to the request.

## Uninstall

```bash
voicetype cancel
voicetype restart >/dev/null 2>&1 || true
rm -f ~/.local/bin/voicetype ~/.local/bin/voicetype-trigger
rm -rf ~/.config/voicetype ~/.local/share/voicetype ~/.local/state/voicetype
```

Then remove the Hyprland block and the Waybar module/CSS.
