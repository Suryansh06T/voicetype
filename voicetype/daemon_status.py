"""Daemon state snapshot and persistence helpers."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from .config import ENGINE_LABELS, STATE_PATH, Config, atomic_write_json, fallback_engines, primary_engine
from .engines.registry import engine_ready
from .runtime import notify, signal_waybar

NOTIFY_TAIL_CHARS = 300


def engine_metadata(cfg: Config, transcriber: Any) -> dict[str, Any]:
    primary = primary_engine(cfg)
    return {
        "deepgram_configured": transcriber.deepgram.configured(),
        "deepgram_cooldown": transcriber.deepgram.cooldown_remaining(),
        "openrouter_configured": transcriber.openrouter.configured(),
        "openrouter_cooldown": transcriber.openrouter.cooldown_remaining(),
        "whisper_ready": transcriber.whisper.available(),
        "primary": primary,
        "primary_label": ENGINE_LABELS.get(primary, primary),
        "primary_configured": engine_ready(transcriber, primary),
        "fallback": fallback_engines(cfg),
    }


@dataclass
class DaemonStatus:
    state: str = "idle"
    since: float = field(default_factory=time.time)
    started_at: float | None = None
    last_engine: str | None = None
    last_chars: int = 0
    last_latency_ms: float | None = None
    last_error: str | None = None
    last_fallback_reason: str | None = None
    notify_times: dict[str, float] = field(
        default_factory=lambda: {"fallback": 0.0, "mic": 0.0}
    )

    def snapshot(
        self, cfg: Config, transcriber: Any, recorder: Any
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "state": self.state,
            "pid": os.getpid(),
            "since": self.since,
            "started_at": self.started_at,
            "recording_seconds": (
                round(max(0.0, time.time() - self.started_at), 1)
                if self.state == "recording" and self.started_at
                else 0
            ),
            "last_engine": self.last_engine,
            "last_chars": self.last_chars,
            "last_latency_ms": self.last_latency_ms,
            "last_error": self.last_error,
            "last_fallback_reason": self.last_fallback_reason,
            "audio_device": recorder.target_device,
            "audio_fallback": recorder.fallback_used,
            "audio_fallback_reason": recorder.fallback_reason,
        }
        data.update(engine_metadata(cfg, transcriber))
        return data

    def write_state(self, cfg: Config, transcriber: Any, recorder: Any) -> None:
        atomic_write_json(STATE_PATH, self.snapshot(cfg, transcriber, recorder))
        signal_waybar(cfg)

    def set_state(
        self,
        state: str,
        cfg: Config,
        transcriber: Any,
        recorder: Any,
        **fields: Any,
    ) -> None:
        self.state = state
        self.since = time.time()
        for key, value in fields.items():
            setattr(self, key, value)
        if state != "recording":
            self.started_at = None
        self.write_state(cfg, transcriber, recorder)

    def notify_mic_fallback(self, cfg: Config, recorder: Any) -> None:
        now = time.time()
        interval = float(cfg["ui"].get("fallback_notify_seconds", 300))
        if now - self.notify_times["mic"] < interval:
            return
        self.notify_times["mic"] = now
        notify(
            cfg,
            "voicetype",
            "Using internal mic\n" + (recorder.fallback_reason or "")[:NOTIFY_TAIL_CHARS],
            "low",
        )

    def maybe_notify_fallback(
        self, cfg: Config, errors: list[str], engine: str
    ) -> None:
        if not errors or not cfg["ui"].get("show_fallback_notification", True):
            return
        if all("key not set" in err for err in errors):
            return
        primary = primary_engine(cfg)
        if engine == primary:
            return
        primary_label = ENGINE_LABELS.get(primary, primary)
        used_label = ENGINE_LABELS.get(engine, engine)
        now = time.time()
        interval = float(cfg["ui"].get("fallback_notify_seconds", 300))
        if now - self.notify_times["fallback"] < interval:
            return
        self.notify_times["fallback"] = now
        notify(
            cfg,
            "voicetype",
            f"{primary_label} unavailable; used {used_label}\n"
            + "; ".join(errors)[:NOTIFY_TAIL_CHARS],
            "low",
        )
