"""Configuration schema, filesystem paths, and atomic persistence helpers."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import stat
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

Config = dict[str, Any]

APP = "voicetype"
HOME = Path.home()
CONFIG_DIR = HOME / ".config" / APP
CONFIG_PATH = CONFIG_DIR / "config.toml"
DATA_DIR = HOME / ".local" / "share" / APP
MODEL_DIR = DATA_DIR / "models"
WHISPER_DIR = DATA_DIR / "whisper"
STATE_DIR = HOME / ".local" / "state" / APP
LOG_PATH = STATE_DIR / "daemon.log"
_runtime_root = os.environ.get("XDG_RUNTIME_DIR")
RUNTIME_BASE = (
    Path(_runtime_root)
    if _runtime_root
    else Path(tempfile.gettempdir()) / f"{APP}-{os.getuid()}"
)
RUNTIME_DIR = RUNTIME_BASE / APP
SOCKET_PATH = RUNTIME_DIR / "daemon.sock"
PID_PATH = RUNTIME_DIR / "daemon.pid"
LOCK_PATH = RUNTIME_DIR / "daemon.lock"
STATE_PATH = RUNTIME_DIR / "state.json"
RAW_PATH = RUNTIME_DIR / "recording.raw"
WAV_PATH = RUNTIME_DIR / "recording.wav"
DEFAULT_MODEL = MODEL_DIR / "ggml-base.en.bin"
DEFAULT_KEY_FILE = CONFIG_DIR / "deepgram.key"
DEFAULT_OPENROUTER_KEY_FILE = CONFIG_DIR / "openrouter.key"

DEFAULT_PRIMARY_ENGINE = "deepgram"
DEFAULT_FALLBACK_ENGINE = "whisper_cpp"
DEEPGRAM_BASE_URL = "https://api.deepgram.com"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_VAD_MODEL = "~/.local/share/voicetype/models/ggml-silero-v6.2.0.bin"
PROBE_SECONDS = 0.5

DEFAULTS = {
    "engine": {
        "primary": DEFAULT_PRIMARY_ENGINE,
        "fallback": [DEFAULT_FALLBACK_ENGINE],
        "fallback_enabled": True,
        "deepgram_cooldown_seconds": 300,
        "openrouter_cooldown_seconds": 300,
        "deepgram": {
            "base_url": DEEPGRAM_BASE_URL,
            "model": "nova-3",
            "language": "en",
            "smart_format": True,
            "punctuate": True,
            "streaming": True,
            "endpointing_ms": 2000,
            "timeout_seconds": 10,
            "api_key_file": "~/.config/voicetype/deepgram.key",
            "api_key_env": "DEEPGRAM_API_KEY",
        },
        "openrouter": {
            "base_url": OPENROUTER_BASE_URL,
            "model": "openai/gpt-transcribe",
            "language": "en",
            "prompt": "",
            "keyterms": [],
            "timeout_seconds": 60,
            "api_key_file": "~/.config/voicetype/openrouter.key",
            "api_key_env": "OPENROUTER_API_KEY",
        },
        "whisper_cpp": {
            "model": "~/.local/share/voicetype/models/ggml-base.en.bin",
            "language": "en",
            "threads": 6,
            "use_gpu": True,
            "prewarm": True,
            "prompt": "",
            "suppress_nst": True,
            "no_speech_threshold": 0.6,
            "vad": True,
            "vad_model": DEFAULT_VAD_MODEL,
            "vad_threshold": 0.5,
            "timeout_seconds": 120,
        },
    },
    "audio": {
        "device": "",
        "internal_device": "",
        # Bluetooth source kept for `voicetype mic headset`; unused while the
        # capture device points at the internal mic.
        "headset_device": "",
        "sample_rate": 16000,
        "channels": 1,
        "max_seconds": 600,
        "min_seconds": 0.3,
        # Keep capturing briefly after release so the last consonant is not clipped.
        "stop_tail_ms": 40,
        "vad_gate": True,
        # auto: skip the model VAD for clearly loud speech; still gate silence.
        # always: run the model VAD for every cloud utterance.
        # never: only use the cheap peak check.
        "vad_gate_cloud": "auto",
        "silence_peak": 100,
        "speech_peak": 4000,
        "vad_min_speech_ms": 200,
        "bluetooth_switch": True,
        "bluetooth_hfp_profile": "headset-head-unit",
        "bluetooth_switch_timeout": 4.0,
        "bluetooth_settle_seconds": 0.5,
        "bluetooth_fallback_internal": True,
        # Try to reconnect a paired-but-disconnected headset before recording.
        # Off by default: a headset that is out of range would stall recording
        # for several seconds; the internal mic is used instead.
        "bluetooth_reconnect": False,
        "bluetooth_connect_timeout": 5.0,
    },
    "typing": {
        "method": "paste",
        "paste_min_chars": 40,
        "terminal_paste_key": "ctrl+shift+v",
        "append_space": True,
        "timeout_seconds": 30,
    },
    "ui": {
        "notifications": "errors",
        "waybar_signal": 8,
        "show_fallback_notification": True,
        "fallback_notify_seconds": 300,
    },
    "http": {
        # Prefer IPv4 for cloud requests. Broken IPv6 routes (notably NAT64)
        # can otherwise add seconds to the first request.
        "prefer_ipv4": True,
    },
}

ENGINE_LABELS = {
    "deepgram": "Deepgram",
    "openrouter": "OpenRouter",
    "whisper_cpp": "local whisper.cpp",
}

CLOUD_ENGINES = ("deepgram", "openrouter")

ENGINE_KEY_FILES = {
    "deepgram": DEFAULT_KEY_FILE,
    "openrouter": DEFAULT_OPENROUTER_KEY_FILE,
}


def primary_engine(cfg: Config) -> str:
    return str(cfg["engine"].get("primary", DEFAULT_PRIMARY_ENGINE))


def fallback_engines(cfg: Config) -> list[str]:
    fallback = cfg["engine"].get("fallback", [DEFAULT_FALLBACK_ENGINE])
    if isinstance(fallback, str):
        fallback = [fallback]
    if not isinstance(fallback, list):
        fallback = [DEFAULT_FALLBACK_ENGINE]
    return [str(name) for name in fallback]


def expand_path(value: str | Path) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


def deep_merge(base: Config, override: Config) -> Config:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(config_path: Path | None = None) -> Config:
    path = config_path or CONFIG_PATH
    cfg = copy.deepcopy(DEFAULTS)
    if path.exists():
        try:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
            cfg = deep_merge(cfg, data)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"cannot read {path}: {exc}") from exc
    return cfg


def _ensure_private_runtime_dirs() -> None:
    for path in (RUNTIME_BASE, RUNTIME_DIR):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"unsafe runtime directory: {path}")
        os.chmod(path, 0o700)


def ensure_dirs() -> None:
    for path in (CONFIG_DIR, DATA_DIR, MODEL_DIR, STATE_DIR):
        path.mkdir(parents=True, exist_ok=True)
    _ensure_private_runtime_dirs()
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        # Best effort: config dir permissions may be controlled by the parent.
        return


def _atomic_write(
    path: Path,
    write: Callable[[TextIO], None],
    mode: int,
) -> None:
    ensure_dirs()
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            write(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def atomic_write_json(path: Path, data: Config, mode: int = 0o600) -> None:
    def write(fh: TextIO) -> None:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    _atomic_write(path, write, mode)


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    _atomic_write(path, lambda fh: fh.write(text), mode)


def read_json(path: Path) -> Config | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None
