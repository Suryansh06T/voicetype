"""Settings-related CLI commands: API keys, engine, and microphone profile."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import sys
from pathlib import Path

from ..capture.bluetooth import bluetooth_source_names
from ..client import restart_daemon, send_command
from ..engines.cloud import CloudEngine
from ..config import (
    CLOUD_ENGINES,
    CONFIG_PATH,
    DEFAULT_KEY_FILE,
    ENGINE_KEY_FILES,
    ENGINE_LABELS,
    Config,
    atomic_write_text,
    ensure_dirs,
    expand_path,
    load_config,
)
from .config_edit import replace_config_value, set_primary_in_config
from ..engines.registry import create_cloud_engine
from ..capture.recorder import Recorder


def _key_engine(cfg: Config, name: str) -> CloudEngine:
    if name not in ("deepgram", "openrouter"):
        raise ValueError(f"unknown engine: {name}")
    return create_cloud_engine(cfg, name)


def _key_file(cfg: Config, name: str) -> Path:
    default = ENGINE_KEY_FILES.get(name, DEFAULT_KEY_FILE)
    return expand_path(cfg["engine"][name].get("api_key_file", default))


def _key_status(cfg: Config, requested: str | None) -> int:
    names = [requested] if requested else ["deepgram", "openrouter"]
    for name in names:
        engine = _key_engine(cfg, name)
        key_file = _key_file(cfg, name)
        label = ENGINE_LABELS.get(name, name)
        print(f"{label} key: {engine.masked_key()}")
        print(f"  key file: {key_file}")
        if key_file.exists() and key_file.stat().st_mode & 0o077:
            print("  warning: key file is readable by other users; run chmod 600")
        print(f"  env override: {engine.env_var()}")
    primary = str(cfg["engine"].get("primary", "deepgram"))
    print(f"primary: {ENGINE_LABELS.get(primary, primary)}")
    return 0


def _key_set(name: str, key_file: Path, label: str) -> int:
    try:
        key = getpass.getpass(f"{label} API key: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("", file=sys.stderr)
        return 1
    if not key:
        print("empty key; nothing changed", file=sys.stderr)
        return 1
    ensure_dirs()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(key_file, key + "\n", 0o600)
    with contextlib.suppress(RuntimeError, OSError):
        send_command("reset-engine", autostart=False)
    print(f"{label} key saved to {key_file}")
    return 0


def _key_clear(key_file: Path, label: str) -> int:
    with contextlib.suppress(FileNotFoundError):
        key_file.unlink()
    with contextlib.suppress(RuntimeError, OSError):
        send_command("reset-engine", autostart=False)
    print(f"{label} key cleared")
    return 0


def cmd_key(args: argparse.Namespace) -> int:
    cfg = load_config()
    action = args.action
    requested = getattr(args, "engine", None)
    if action == "status":
        return _key_status(cfg, requested)

    primary = str(cfg["engine"].get("primary", "deepgram"))
    default_name = primary if primary in CLOUD_ENGINES else "deepgram"
    name = requested or default_name
    label = ENGINE_LABELS.get(name, name)
    key_file = _key_file(cfg, name)
    if action == "set":
        return _key_set(name, key_file, label)
    if action == "clear":
        return _key_clear(key_file, label)
    return 1


def cmd_engine(args: argparse.Namespace) -> int:
    cfg = load_config()
    current = str(cfg["engine"].get("primary", "deepgram"))
    if not args.engine:
        label = ENGINE_LABELS.get(current, current)
        engine = _key_engine(cfg, current) if current in CLOUD_ENGINES else None
        suffix = ""
        if engine is not None:
            suffix = " (key set)" if engine.configured() else " (no key)"
        print(f"primary: {label}{suffix}")
        return 0

    name = args.engine
    if name not in ENGINE_LABELS:
        print(f"unknown engine: {name}", file=sys.stderr)
        return 1
    ensure_dirs()
    text, mode = _read_config_file()
    atomic_write_text(CONFIG_PATH, set_primary_in_config(text, name), mode)
    print(f"primary = {name}")

    if name in CLOUD_ENGINES:
        engine = _key_engine(cfg, name)
        if not engine.configured():
            label = ENGINE_LABELS.get(name, name)
            print(
                f"warning: {label} key not set; recordings will fall back to "
                f"local whisper. Run: voicetype key set {name}",
                file=sys.stderr,
            )
    return restart_daemon()


def _find_internal_source(cfg: Config) -> str:
    configured = str(cfg["audio"].get("internal_device", "") or "").strip()
    names = bluetooth_source_names()
    if configured and (not names or configured in names):
        return configured
    recorder = Recorder(cfg)
    resolved = recorder.resolve_internal_device()
    if resolved:
        return resolved
    return recorder.default_internal_source()


def _find_headset_source(cfg: Config) -> str:
    configured = str(cfg["audio"].get("headset_device", "") or "").strip()
    names = [
        name for name in bluetooth_source_names()
        if name.startswith("bluez_input.")
    ]
    if configured:
        for name in names:
            if name == configured or name.startswith(configured + "."):
                return configured
    return names[0] if names else ""


def _print_mic_status(cfg: Config) -> None:
    acfg = cfg["audio"]
    device = str(acfg.get("device", "") or "").strip()
    if device.startswith("bluez_input."):
        mode = "headset"
    elif not device:
        mode = "default"
    else:
        mode = "internal"
    suffix = f" ({device})" if device else ""
    print(f"capture: {mode}{suffix}")
    print(f"internal device: {acfg.get('internal_device') or '(auto)'}")
    print(f"headset device: {acfg.get('headset_device') or '(auto)'}")
    print(
        "bluetooth switch: "
        + ("on" if bool(acfg.get("bluetooth_switch", True)) else "off")
    )


def _mic_profile_updates(cfg: Config, target: str) -> dict[str, object] | None:
    acfg = cfg["audio"]
    if target == "internal":
        internal = _find_internal_source(cfg)
        if not internal:
            print(
                "no internal capture source found; set audio.internal_device",
                file=sys.stderr,
            )
            return None
        # The internal mic is noisier; run the model VAD every time.  The
        # headset profile below keeps the faster peak-only path for loud speech.
        updates: dict[str, object] = {
            "device": internal,
            "bluetooth_switch": False,
            "vad_gate_cloud": "always",
        }
        if not str(acfg.get("internal_device", "") or "").strip():
            updates["internal_device"] = internal
        print(f"capture: internal ({internal})")
        return updates
    if target == "headset":
        headset = _find_headset_source(cfg)
        if not headset:
            print(
                "headset mic not connected; connect it or run: voicetype claim",
                file=sys.stderr,
            )
            return None
        updates = {
            "device": headset,
            "bluetooth_switch": True,
            "vad_gate_cloud": "auto",
        }
        if not str(acfg.get("headset_device", "") or "").strip():
            updates["headset_device"] = headset
        print(f"capture: headset ({headset})")
        return updates
    print(f"unknown mic profile: {target}", file=sys.stderr)
    return None


def _read_config_file() -> tuple[str, int]:
    if CONFIG_PATH.exists():
        text = CONFIG_PATH.read_text(encoding="utf-8")
        mode = os.stat(CONFIG_PATH).st_mode & 0o777
        return text, mode
    return "", 0o644


def cmd_mic(args: argparse.Namespace) -> int:
    cfg = load_config()
    target = getattr(args, "target", None)
    if not target:
        _print_mic_status(cfg)
        return 0
    updates = _mic_profile_updates(cfg, target)
    if updates is None:
        return 1
    ensure_dirs()
    text, mode = _read_config_file()
    for key, value in updates.items():
        text = replace_config_value(text, "audio", key, value)
    atomic_write_text(CONFIG_PATH, text, mode)
    return restart_daemon()


