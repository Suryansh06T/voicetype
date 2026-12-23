#!/usr/bin/env bash
set -euo pipefail

echo "stopping voicetype"
voicetype cancel >/dev/null 2>&1 || true
pidfile="${XDG_RUNTIME_DIR:-/tmp}/voicetype/daemon.pid"
if [[ -f "$pidfile" ]]; then
  kill "$(cat "$pidfile")" 2>/dev/null || true
  sleep 0.5
fi

rm -f "$HOME/.local/bin/voicetype" "$HOME/.local/bin/voicetype-trigger"
rm -rf "$HOME/.config/voicetype" "$HOME/.local/share/voicetype" "$HOME/.local/state/voicetype"

echo "removed voicetype binaries, config, models and logs"
echo "remove the Hyprland block and Waybar module/CSS manually."
