"""voicetype - voice typing for Hyprland/Waybar.

Records a short utterance with PipeWire, sends it to Deepgram or to an OpenAI
model through OpenRouter, and falls back to a local whisper.cpp + Vulkan build
when the cloud path is unavailable.  Text is pasted into the focused Wayland
window (clipboard + one paste keystroke) and left on the clipboard as a
recovery path.

No third-party Python packages are required.
"""

__version__ = "1.0"
