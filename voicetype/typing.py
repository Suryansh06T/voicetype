"""Keyboard and clipboard text injection helpers."""

from __future__ import annotations

import json
import shutil
import tempfile
import time

from .command import DEVNULL, PIPE, SubprocessError, TimeoutExpired, run
from .config import Config
from .errors import EngineError
from .runtime import LOGGER


# Window classes where a plain Ctrl+V does nothing. Hyprland reports the lower
# case class from `hyprctl activewindow`; terminals expect Ctrl+Shift+V instead.
TERMINAL_CLASSES = {
    "kitty",
    "alacritty",
    "foot",
    "wezterm",
    "org.wezfurlong.wezterm",
    "ghostty",
    "com.mitchellh.ghostty",
    "konsole",
    "org.gnome.terminal",
    "gnome-terminal",
    "xterm",
    "urxvt",
    "st",
}

# wl-copy forks before it owns the selection, so the paste keystroke can land
# while the clipboard is still empty.
PASTE_SETTLE_SECONDS = 0.05
HYPRCTL_TIMEOUT_SECONDS = 2.0
WL_COPY_MIN_TIMEOUT_SECONDS = 5.0
PASTE_ATTEMPTS = 2
ERROR_TAIL_CHARS = 200


def active_window_class() -> str:
    """Return the focused window's class, or "" when unavailable."""
    if not shutil.which("hyprctl"):
        return ""
    try:
        proc = run(
            ["hyprctl", "-j", "activewindow"],
            timeout=HYPRCTL_TIMEOUT_SECONDS,
            stdout=PIPE,
            stderr=DEVNULL,
        )
    except (OSError, SubprocessError):
        LOGGER.debug("hyprctl activewindow failed", exc_info=True)
        return ""
    if proc.returncode != 0:
        return ""
    try:
        data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("class") or "").strip().lower()


def combo_args(combo: str) -> list[str]:
    """Translate "ctrl+shift+v" into wtype modifier/key arguments."""
    parts = [part.strip().lower() for part in combo.split("+") if part.strip()]
    if len(parts) < 2:
        return []
    args: list[str] = []
    for mod in parts[:-1]:
        args += ["-M", mod]
    args += ["-k", parts[-1]]
    for mod in reversed(parts[:-1]):
        args += ["-m", mod]
    return args


def paste_key(cfg: Config) -> str:
    if active_window_class() in TERMINAL_CLASSES:
        configured = str(cfg["typing"].get("terminal_paste_key", "") or "").strip()
        return configured or "ctrl+shift+v"
    return "ctrl+v"


def clipboard_type(text: str, cfg: Config, timeout: float) -> None:
    """Put text on the clipboard and paste it in one shot.

    The transcript is left on the clipboard on purpose: if the paste lands in
    the wrong place, the text is still recoverable.
    """
    if not shutil.which("wl-copy"):
        raise EngineError("wl-copy not found for clipboard paste")
    if not shutil.which("wtype"):
        raise EngineError("wtype not found for clipboard paste")
    try:
        # wl-copy forks, and the selection-owning child inherits our stderr.
        # A pipe would never reach EOF and run() would block until timeout, so
        # hand it a regular file instead (unlinked at creation, safe to share).
        with tempfile.TemporaryFile() as err:
            copy = run(
                ["wl-copy"],
                input=text.encode("utf-8"),
                timeout=(
                    min(timeout, WL_COPY_MIN_TIMEOUT_SECONDS)
                    if timeout > 0
                    else WL_COPY_MIN_TIMEOUT_SECONDS
                ),
                stdout=DEVNULL,
                stderr=err,
            )
            err.seek(0)
            copy_error = err.read().decode(errors="replace")
    except TimeoutExpired as exc:
        raise EngineError("wl-copy timed out") from exc
    if copy.returncode != 0:
        detail = f": {copy_error[:ERROR_TAIL_CHARS]}" if copy_error else ""
        raise EngineError(f"wl-copy failed (exit {copy.returncode}){detail}")

    args = ["wtype"] + combo_args(paste_key(cfg))
    if len(args) == 1:
        raise EngineError("invalid paste shortcut")
    last_error = ""
    for _ in range(PASTE_ATTEMPTS):
        time.sleep(PASTE_SETTLE_SECONDS)
        try:
            paste = run(
                args,
                timeout=timeout,
                stdout=DEVNULL,
                stderr=PIPE,
            )
        except TimeoutExpired as exc:
            raise EngineError("clipboard paste timed out") from exc
        if paste.returncode == 0:
            return
        last_error = paste.stderr.decode(errors="replace")[:ERROR_TAIL_CHARS]
    raise EngineError(f"wtype paste failed: {last_error}")


def wtype_text(text: str, timeout: float) -> None:
    try:
        proc = run(
            ["wtype", "-"],
            input=text.encode("utf-8"),
            timeout=timeout,
            stdout=DEVNULL,
            stderr=PIPE,
        )
    except TimeoutExpired as exc:
        raise EngineError("wtype timed out") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace")[:ERROR_TAIL_CHARS]
        raise EngineError(f"wtype failed: {stderr}")


def _paste_with_fallback(text: str, cfg: Config, timeout: float) -> None:
    try:
        clipboard_type(text, cfg, timeout)
    except EngineError as exc:
        if not shutil.which("wtype"):
            raise
        LOGGER.warning("%s; falling back to wtype", exc)
        wtype_text(text, timeout)


def _auto_type(text: str, cfg: Config, timeout: float) -> None:
    min_chars = int(cfg["typing"].get("paste_min_chars", 40) or 0)
    if len(text) >= min_chars and shutil.which("wl-copy") and shutil.which("wtype"):
        try:
            clipboard_type(text, cfg, timeout)
            return
        except EngineError as exc:
            LOGGER.warning("%s; falling back to wtype", exc)
    if not shutil.which("wtype"):
        if shutil.which("wl-copy"):
            clipboard_type(text, cfg, timeout)
            return
        raise EngineError("wtype not found")
    try:
        wtype_text(text, timeout)
    except EngineError as exc:
        if not shutil.which("wl-copy"):
            raise
        LOGGER.warning("%s; falling back to clipboard paste", exc)
        clipboard_type(text, cfg, timeout)


def _wtype_only(text: str, timeout: float) -> None:
    if not shutil.which("wtype"):
        raise EngineError("wtype not found")
    wtype_text(text, timeout)


def type_text(text: str, cfg: Config) -> None:
    text = text or ""
    typing_cfg = cfg["typing"]
    if typing_cfg.get("append_space", True) and text and not text[-1:].isspace():
        text += " "
    if not text:
        return
    method = str(typing_cfg.get("method", "paste")).strip().lower()
    timeout = float(typing_cfg.get("timeout_seconds", 30))
    if method in ("paste", "clipboard"):
        _paste_with_fallback(text, cfg, timeout)
    elif method == "auto":
        _auto_type(text, cfg, timeout)
    else:
        _wtype_only(text, timeout)
