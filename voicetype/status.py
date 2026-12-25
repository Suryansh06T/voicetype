"""Human-readable status and Waybar payload rendering."""

from __future__ import annotations

from typing import Any

from .client import read_state
from .config import CLOUD_ENGINES, ENGINE_LABELS, fallback_engines, primary_engine
from .runtime import daemon_alive


def _state_engine_ready(state: dict[str, Any], name: str) -> bool:
    if name == "deepgram":
        return bool(state.get("deepgram_configured"))
    if name == "openrouter":
        return bool(state.get("openrouter_configured"))
    if name == "whisper_cpp":
        return bool(state.get("whisper_ready"))
    return False


def _state_engine_cooldown(state: dict[str, Any], name: str) -> int:
    if name == "deepgram":
        return int(state.get("deepgram_cooldown", 0) or 0)
    if name == "openrouter":
        return int(state.get("openrouter_cooldown", 0) or 0)
    return 0


def _fallback_names(state: dict[str, Any]) -> list[str]:
    return fallback_engines({"engine": {"fallback": state.get("fallback", ["whisper_cpp"])}})


def _engine_readiness_suffix(state: dict[str, Any], name: str) -> str:
    if _state_engine_ready(state, name):
        return ""
    return " (not ready)" if name == "whisper_cpp" else " (no key)"


def _primary_info(state: dict[str, Any]) -> tuple[str, str, bool, int]:
    primary = primary_engine({"engine": {"primary": state.get("primary", "deepgram")}})
    label = ENGINE_LABELS.get(primary, primary)
    ready = bool(state.get("primary_configured"))
    if "primary_configured" not in state:
        ready = _state_engine_ready(state, primary)
    cooldown = _state_engine_cooldown(state, primary)
    return primary, label, ready, cooldown


def _primary_suffix(name: str, ready: bool) -> str:
    if name not in CLOUD_ENGINES:
        return ""
    return " (key set)" if ready else " (no key)"


def _fallback_summary(state: dict[str, Any]) -> str:
    return ", ".join(
        ENGINE_LABELS.get(name, name) + _engine_readiness_suffix(state, name)
        for name in _fallback_names(state)
    ) or "none"


def _latency_suffix(state: dict[str, Any]) -> str:
    latency = state.get("last_latency_ms")
    if latency is None:
        return ""
    return f" · {float(latency):.0f} ms"


def _waybar_head(
    state: dict[str, Any], primary: str, primary_ready: bool
) -> tuple[str, str, str]:
    st = state.get("state", "idle")
    last_engine = state.get("last_engine")
    text = "\U000f036c"
    if st == "preparing":
        klass = "preparing"
        if state.get("audio_fallback"):
            head = "Headset not connected — using internal mic"
        else:
            head = "Switching headset to HFP…"
    elif st == "recording":
        klass = "recording"
        head = "Recording… release to transcribe"
    elif st == "transcribing":
        text = "⋯"
        klass = "transcribing"
        head = "Transcribing…"
    elif st == "error":
        text = "\U000f036d"
        klass = "error"
        head = "Error"
    else:
        klass = (
            "fallback"
            if (last_engine and last_engine != primary) or not primary_ready
            else "idle"
        )
        head = "Voice typing — idle"
    return text, klass, head


def _waybar_tooltip(
    state: dict[str, Any],
    head: str,
    primary: str,
    primary_label: str,
    primary_ready: bool,
    cooldown: int,
) -> str:
    last_engine = state.get("last_engine")
    lines = [
        head,
        "Toggle ALT+Space · Hold F9",
        "Primary: " + primary_label + _primary_suffix(primary, primary_ready),
        "Fallback: " + _fallback_summary(state),
    ]
    if state.get("audio_device"):
        lines.append("Mic: " + str(state["audio_device"]))
    if state.get("audio_fallback"):
        lines.append("Mic fallback: " + str(state.get("audio_fallback_reason", ""))[:300])
    if cooldown:
        lines.append(f"{primary_label} cooldown: {cooldown}s")
    if state.get("last_error"):
        lines.append("Last error: " + str(state["last_error"])[:300])
    if last_engine:
        label = ENGINE_LABELS.get(str(last_engine), str(last_engine))
        line = f"Last: {label} · {state.get('last_chars', 0)} chars"
        lines.append(line + _latency_suffix(state))
    if state.get("last_fallback_reason"):
        lines.append("Fallback: " + str(state["last_fallback_reason"])[:300])
    return "\n".join(lines)


def waybar_payload() -> dict[str, str]:
    if not daemon_alive():
        return {
            "text": "\U000f036d",
            "class": "offline",
            "tooltip": "voicetype daemon is not running\nRun: voicetype daemon",
        }
    state = read_state()
    if not state:
        return {
            "text": "\U000f036d",
            "class": "offline",
            "tooltip": "voicetype state unavailable",
        }
    primary, primary_label, primary_ready, cooldown = _primary_info(state)
    text, klass, head = _waybar_head(state, primary, primary_ready)
    tooltip = _waybar_tooltip(
        state, head, primary, primary_label, primary_ready, cooldown
    )
    return {"text": text, "class": klass, "tooltip": tooltip}


def status_text(state: dict[str, Any]) -> str:
    primary, primary_label, primary_ready, cooldown = _primary_info(state)
    lines = [
        f"state: {state.get('state')}",
        f"daemon: running (pid {state.get('pid')})",
        "primary: " + primary_label + _primary_suffix(primary, primary_ready),
        "fallback: " + _fallback_summary(state),
    ]
    if state.get("audio_device"):
        lines.append(f"mic: {state['audio_device']}")
    if state.get("audio_fallback"):
        lines.append(
            "mic fallback: internal (" + str(state.get("audio_fallback_reason", ""))[:300] + ")"
        )
    if cooldown:
        lines.append(f"{primary_label} cooldown: {cooldown}s")
    if state.get("last_engine"):
        engine = str(state["last_engine"])
        line = (
            f"last engine: {ENGINE_LABELS.get(engine, engine)}"
            f" ({state.get('last_chars', 0)} chars)"
        )
        lines.append(line + _latency_suffix(state))
    if state.get("last_fallback_reason"):
        lines.append(f"last fallback reason: {state['last_fallback_reason']}")
    if state.get("last_error"):
        lines.append(f"last error: {state['last_error']}")
    return "\n".join(lines)
