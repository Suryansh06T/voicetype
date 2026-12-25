#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_HOME="$HOME/.local/share/voicetype"
MODEL_DIR="$APP_HOME/models"
MODEL="$MODEL_DIR/ggml-base.en.bin"
MODEL_URL="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin"
VAD_MODEL="$MODEL_DIR/ggml-silero-v6.2.0.bin"
VAD_URL="https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v6.2.0.bin"
CONFIG_DIR="$HOME/.config/voicetype"
CONFIG="$CONFIG_DIR/config.toml"
BIN_DIR="$HOME/.local/bin"
WHISPER_BIN="$APP_HOME/whisper/bin/whisper-cli"

mkdir -p "$APP_HOME" "$MODEL_DIR" "$CONFIG_DIR" "$BIN_DIR" \
         "$HOME/.local/state/voicetype" "$HOME/.local/share/voicetype/models"

echo "==> installing voicetype"

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "error: voicetype requires Python 3.11 or newer" >&2
  exit 1
fi

missing=0
for cmd in pw-record wtype wl-copy notify-send; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "    warning: $cmd is missing"
    missing=1
  fi
done
if ! command -v pactl >/dev/null 2>&1; then
  echo "    warning: pactl is missing (PipeWire/PulseAudio tools)"
  missing=1
fi
if ! command -v nc >/dev/null 2>&1 \
   && ! command -v ncat >/dev/null 2>&1 \
   && ! command -v socat >/dev/null 2>&1; then
  echo "    warning: nc/ncat/socat is missing (hotkey trigger will fall back to Python)"
fi

if [[ ! -f "$CONFIG" ]]; then
  install -m 644 "$REPO_DIR/config.example.toml" "$CONFIG"
  echo "    config: $CONFIG"
else
  echo "    config: $CONFIG (kept existing)"
fi

if [[ ! -s "$MODEL" ]]; then
  echo "==> downloading ggml-base.en.bin (~148 MB)"
  tmp="$(mktemp "$MODEL_DIR/.model.XXXXXX")"
  curl -fL --progress-bar -o "$tmp" "$MODEL_URL"
  mv "$tmp" "$MODEL"
else
  echo "    model: $MODEL"
fi

if [[ ! -s "$VAD_MODEL" ]]; then
  echo "==> downloading Silero VAD model (~1 MB)"
  tmp="$(mktemp "$MODEL_DIR/.vad.XXXXXX")"
  curl -fL --progress-bar -o "$tmp" "$VAD_URL"
  mv "$tmp" "$VAD_MODEL"
else
  echo "    VAD model: $VAD_MODEL"
fi

if ! command -v whisper-cli >/dev/null 2>&1 && [[ ! -x "$WHISPER_BIN" ]]; then
  echo "==> whisper-cli not found; building local whisper.cpp"
  JOBS="${JOBS:-2}" "$REPO_DIR/scripts/build-whisper.sh"
else
  echo "    whisper: $(command -v whisper-cli 2>/dev/null || echo "$WHISPER_BIN")"
fi

ln -sfn "$REPO_DIR/bin/voicetype" "$BIN_DIR/voicetype"
chmod +x "$REPO_DIR/bin/voicetype" "$REPO_DIR/voicetype-trigger"
ln -sfn "$REPO_DIR/voicetype-trigger" "$BIN_DIR/voicetype-trigger"
echo "    command: $BIN_DIR/voicetype"
echo "    hotkey client: $BIN_DIR/voicetype-trigger"

cat <<'EOF'

==> next steps
1. Add the Hyprland block from hypr/voicetype.conf to ~/.config/hypr/hyprland.conf.
   Keep the absolute /home/tomato/.local/bin/voicetype path: Hyprland started by
   a display manager often does not have ~/.local/bin in PATH.
2. Add "custom/voicetype" to modules-right in ~/.config/waybar/config, add the
   module from waybar/voicetype.jsonc, and append waybar/voicetype.css.
3. Add a cloud key (optional; local fallback works without one):
       voicetype key set              # active cloud primary
       voicetype key set openrouter   # explicitly OpenAI models via OpenRouter
   Switch the primary engine with:
       voicetype engine openrouter    # or: voicetype engine deepgram
   Switch capture profile with:
       voicetype mic internal         # low-latency laptop mic
       voicetype mic headset          # Bluetooth HFP mic
4. Reload and test:
       hyprctl reload
       pkill -x waybar; hyprctl dispatch exec /usr/bin/waybar
       voicetype doctor --online
       voicetype test 4

Shortcuts: toggle ALT+SPACE, hold F9, alternate toggle SUPER+ALT+SPACE,
cancel SUPER+ALT+ESCAPE.
EOF

if [[ "$missing" -ne 0 ]]; then
  echo
  echo "Some optional dependencies are missing. On Arch:"
  echo "  sudo pacman -S pipewire pipewire-pulse wtype wl-clipboard libnotify"
fi
