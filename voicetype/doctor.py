"""Environment and integration diagnostics."""

from __future__ import annotations

import argparse
import contextlib
import re
import shutil
import sys
from pathlib import Path

from .audio import write_silence_wav
from .capture.bluetooth import (
    BluetoothProfileError,
    bluetooth_card_from_source,
    bluetooth_source_names,
    find_card,
)
from .command import SubprocessError, TimeoutExpired, run
from .config import (
    APP,
    DEFAULT_VAD_MODEL,
    ENGINE_LABELS,
    HOME,
    PID_PATH,
    PROBE_SECONDS,
    RUNTIME_DIR,
    Config,
    expand_path,
    load_config,
)
from .engines.registry import create_cloud_engine
from .errors import EngineError
from .runtime import daemon_alive
from .engines.whisper import WhisperCppEngine

PACTL_CHECK_TIMEOUT = 5.0
PGREP_TIMEOUT = 3.0
TAIL_CHARS = 300


class _Checks:
    def __init__(self) -> None:
        self.local_ready = False
        self.online_failed = False
        self.config_failed = False

    @staticmethod
    def line(status: str, text: str) -> None:
        print(f"[{status}] {text}")


def _check_tools(c: _Checks) -> None:
    for name in ("pw-record", "wtype", "notify-send", "pactl", "wl-copy", "hyprctl"):
        found = shutil.which(name)
        c.line("ok" if found else "warn", f"{name}: {found or 'missing'}")
    trigger_tools = [name for name in ("nc", "ncat", "socat") if shutil.which(name)]
    c.line(
        "ok" if trigger_tools else "warn",
        "hotkey transport: "
        + (", ".join(trigger_tools) if trigger_tools else "none (Python client fallback)"),
    )


def _check_whisper(cfg: Config, c: _Checks) -> None:
    whisper = WhisperCppEngine(cfg)
    binary = whisper.binary()
    model = whisper.model_path()
    c.line("ok" if binary else "fail", f"whisper-cli: {binary or 'not found'}")
    c.line("ok" if model.exists() else "fail", f"whisper model: {model}")
    vad_model = expand_path(cfg["engine"]["whisper_cpp"].get("vad_model", DEFAULT_VAD_MODEL))
    c.line("ok" if vad_model.exists() else "warn", f"VAD model: {vad_model}")
    if not (binary and model.exists()):
        return
    probe_ok, backend, elapsed = whisper.probe()
    if probe_ok:
        c.local_ready = True
        c.line("ok", f"local engine: {backend} ({elapsed:.2f}s)")
    else:
        c.line("fail", f"local engine: {backend}")


def _run_text(cmd: list[str], timeout: float) -> str:
    return run(cmd, capture_output=True, text=True, timeout=timeout).stdout


def _check_audio(cfg: Config, c: _Checks) -> None:
    try:
        info = _run_text(["pactl", "info"], PACTL_CHECK_TIMEOUT)
        source = ""
        for raw_line in info.splitlines():
            if raw_line.startswith("Default Source:"):
                source = raw_line.split(":", 1)[1].strip()
        c.line("ok", f"default source: {source or 'unknown'}")
        sources = _run_text(["pactl", "list", "short", "sources"], PACTL_CHECK_TIMEOUT)
        configured = str(cfg["audio"].get("device", "") or "").strip()
        if configured:
            if configured in sources:
                c.line("ok", f"audio device: {configured}")
            elif configured.startswith("bluez_input."):
                c.line("warn", f"audio device: {configured} (not found; will fall back to internal)")
            else:
                c.line("fail", f"audio device: {configured} (not found)")
        elif source.startswith("bluez_input."):
            c.line(
                "warn",
                "audio device: default is a Bluetooth A2DP source; "
                "pin audio.device if recording is silent",
            )
    except (OSError, SubprocessError, TimeoutExpired, ValueError) as exc:
        c.line("warn", f"default source: {exc}")


def _check_capture_profile(cfg: Config, c: _Checks) -> None:
    mic_device = str(cfg["audio"].get("device", "") or "").strip()
    if not mic_device:
        mic_mode = "default source"
    elif mic_device.startswith("bluez_input."):
        mic_mode = "headset"
    else:
        mic_mode = "internal"
    c.line(
        "ok",
        f"capture profile: {mic_mode}" + (f" ({mic_device})" if mic_device else ""),
    )
    headset_device = str(cfg["audio"].get("headset_device", "") or "").strip()
    if headset_device:
        c.line("ok", f"headset standby: {headset_device}")


def _report_bluetooth_card(info: dict[str, object], c: _Checks) -> None:
    active = str(info.get("active_profile", "") or "")
    profiles = info.get("profiles", {}) or {}
    hfp = [p for p in profiles if str(p).startswith("headset-head-unit")]
    c.line("ok", f"bluetooth: connected, active profile {active}")
    c.line(
        "ok" if hfp else "warn",
        "bluetooth HFP: " + (", ".join(hfp) if hfp else "none available"),
    )


def _report_bluetooth_source(cfg: Config, active: str, configured: str, c: _Checks) -> None:
    if bool(cfg["audio"].get("bluetooth_switch", True)):
        c.line("ok", "bluetooth mic: automatic HFP switching enabled")
    else:
        c.line("warn", "bluetooth mic: automatic HFP switching disabled")
    names = bluetooth_source_names()
    src_found = configured in names or any(n.startswith(configured + ".") for n in names)
    if active.startswith("headset-head-unit"):
        c.line("ok", f"bluetooth source: {configured}")
    elif src_found:
        c.line("ok", "bluetooth source: present (switches to HFP while recording)")
    else:
        c.line("warn", "bluetooth source: not present; will fall back to internal")


def _check_bluetooth(cfg: Config, c: _Checks) -> None:
    configured = str(cfg["audio"].get("device", "") or "").strip()
    if not configured.startswith("bluez_input."):
        return
    try:
        card = bluetooth_card_from_source(configured)
        info = find_card(card)
        if not info:
            c.line("warn", f"bluetooth: card {card or '?'} not found (headset disconnected?)")
            c.line("warn", "bluetooth mic: will fall back to internal")
            return
        active = str(info.get("active_profile", "") or "")
        _report_bluetooth_card(info, c)
        _report_bluetooth_source(cfg, active, configured, c)
        _check_internal_fallback(cfg, c)
    except (BluetoothProfileError, OSError, SubprocessError, TimeoutExpired, ValueError) as exc:
        c.line("warn", f"bluetooth: {exc}")


def _check_internal_fallback(cfg: Config, c: _Checks) -> None:
    internal = str(cfg["audio"].get("internal_device", "") or "").strip()
    if not internal:
        c.line("warn", "internal fallback: not configured")
        return
    sources_text = _run_text(["pactl", "list", "short", "sources"], PACTL_CHECK_TIMEOUT)
    found = internal in sources_text
    c.line(
        "ok" if found else "warn",
        f"internal fallback: {internal}" + ("" if found else " (not found)"),
    )


def _check_cloud(cfg: Config, c: _Checks, *, online: bool) -> dict[str, bool]:
    primary = str(cfg["engine"].get("primary", "deepgram"))
    cloud_engines = {
        name: create_cloud_engine(cfg, name)
        for name in ("deepgram", "openrouter")
    }
    cloud_ready = {"deepgram": False, "openrouter": False}
    for name, engine in cloud_engines.items():
        label = ENGINE_LABELS.get(name, name)
        if engine.configured():
            cloud_ready[name] = True
            c.line("ok", f"{label} key: {engine.masked_key()}")
            if name == "openrouter":
                c.line("ok", f"{label} model: {engine.ecfg.get('model')}")
                c.line("ok", f"{label} endpoint: {engine.ecfg.get('base_url')}")
        else:
            marker = " (primary)" if name == primary else ""
            c.line("warn", f"{label} key: not set{marker}")

    if online:
        if primary in cloud_engines:
            targets = [primary]
        else:
            targets = [name for name in ("deepgram", "openrouter") if cloud_ready[name]]
        for name in targets:
            label = ENGINE_LABELS.get(name, name)
            if not cloud_ready[name]:
                c.line("warn", f"{label} online: skipped (no key)")
                continue
            silence = RUNTIME_DIR / f"doctor-{name}-silence.wav"
            write_silence_wav(silence, PROBE_SECONDS)
            try:
                cloud_engines[name].transcribe(silence)
                c.line("ok", f"{label} online: request accepted")
            except EngineError as exc:
                cloud_ready[name] = False
                c.online_failed = True
                c.line("fail", f"{label} online: {exc}")
            finally:
                with contextlib.suppress(OSError):
                    silence.unlink()
    return cloud_ready


def _check_daemon(c: _Checks) -> None:
    if daemon_alive():
        try:
            pid = PID_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            pid = "unknown"
        c.line("ok", f"daemon: running (pid {pid})")
    else:
        c.line("warn", "daemon: not running (auto-starts on first shortcut)")


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        _Checks.line("warn", f"{path.name} config: {exc}")
        return None


def _process_environment_path(comm: str) -> str | None:
    try:
        pids = _run_text(["pgrep", "-x", comm], PGREP_TIMEOUT).split()
        if not pids:
            return None
        raw = Path(f"/proc/{pids[0]}/environ").read_bytes()
        for item in raw.split(b"\0"):
            if item.startswith(b"PATH="):
                return item[5:].decode("utf-8", "replace")
    except (OSError, SubprocessError, TimeoutExpired, ValueError):
        return None
    return None


def _check_hyprland_path(c: _Checks, hypr_text: str, abs_cmd: str) -> None:
    hypr_path = _process_environment_path("Hyprland")
    if hypr_path is None:
        c.line("warn", "hyprland path: Hyprland not running")
        return
    if abs_cmd in hypr_text:
        exists = Path(abs_cmd).exists()
        c.line("ok" if exists else "fail", "hyprland path: absolute voicetype path")
        c.config_failed = c.config_failed or not exists
    elif "voicetype" in hypr_text:
        found = shutil.which("voicetype", path=hypr_path)
        c.line("ok" if found else "fail", "hyprland path: " + (found or "voicetype not found in Hyprland PATH"))
        c.config_failed = c.config_failed or not found
    else:
        c.line("warn", "hyprland path: no voicetype commands found")
    _check_hyprland_exec(c, hypr_text, abs_cmd)


def _check_hyprland_exec(c: _Checks, hypr_text: str, abs_cmd: str) -> None:
    exec_line = next(
        (
            ln for ln in hypr_text.splitlines()
            if ln.strip().startswith("exec-once") and "voicetype" in ln
        ),
        "",
    )
    if exec_line and abs_cmd not in exec_line:
        c.line("fail", "hyprland exec-once: use absolute voicetype path")
        c.config_failed = True
    elif exec_line:
        c.line("ok", "hyprland exec-once: absolute voicetype path")


def _check_waybar_path(c: _Checks, waybar_text: str, abs_cmd: str) -> None:
    waybar_path = _process_environment_path("waybar")
    if waybar_path is None:
        c.line("warn", "waybar path: waybar not running")
        return
    if abs_cmd in waybar_text:
        exists = Path(abs_cmd).exists()
        c.line("ok" if exists else "fail", "waybar path: absolute voicetype path")
        c.config_failed = c.config_failed or not exists
        return
    if re.search(r'"exec"\s*:\s*"voicetype waybar"', waybar_text):
        found = shutil.which("voicetype", path=waybar_path)
        c.line("ok" if found else "fail", "waybar path: " + (found or "voicetype not found in Waybar PATH"))
        c.config_failed = c.config_failed or not found
        return
    c.line("warn", "waybar path: no custom/voicetype exec found")


def _check_integrations(c: _Checks, hypr_text: str, waybar_text: str) -> None:
    binds_ok = "voicetype-trigger start" in hypr_text or "voicetype start" in hypr_text
    c.line(
        "ok" if binds_ok else "warn",
        "hyprland: voicetype binds " + ("configured" if binds_ok else "not configured"),
    )
    abs_cmd = str(HOME / ".local" / "bin" / "voicetype")
    _check_hyprland_path(c, hypr_text, abs_cmd)
    _check_waybar_path(c, waybar_text, abs_cmd)


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config()
    checks = _Checks()
    print(f"{APP} doctor")
    print(f"python: {sys.version.split()[0]} ({sys.executable})")
    _check_tools(checks)
    _check_whisper(cfg, checks)
    _check_audio(cfg, checks)
    _check_capture_profile(cfg, checks)
    _check_bluetooth(cfg, checks)
    cloud_ready = _check_cloud(cfg, checks, online=bool(args.online))
    _check_daemon(checks)

    waybar_cfg = HOME / ".config" / "waybar" / "config"
    waybar_text = _read_text(waybar_cfg)
    if waybar_text is not None:
        configured = "custom/voicetype" in waybar_text
        checks.line(
            "ok" if configured else "warn",
            "waybar: custom/voicetype " + ("configured" if configured else "not configured"),
        )
    hypr_cfg = HOME / ".config" / "hypr" / "hyprland.conf"
    hypr_text = _read_text(hypr_cfg)
    if hypr_text is None:
        checks.line("warn", "hyprland config unavailable")
    _check_integrations(checks, hypr_text or "", waybar_text or "")

    if checks.online_failed or checks.config_failed:
        return 1
    return 0 if (checks.local_ready or any(cloud_ready.values())) else 1
