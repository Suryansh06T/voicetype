"""Post-recording processing helpers for the daemon."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING

from .config import ENGINE_LABELS, RAW_PATH, WAV_PATH
from .engines.deepgram import DeepgramStream
from .runtime import LOGGER, MS_PER_SECOND, notify
from .typing import type_text

if TYPE_CHECKING:
    from .daemon import Daemon


def cleanup_audio() -> None:
    for path in (RAW_PATH, WAV_PATH):
        with contextlib.suppress(OSError):
            path.unlink()


def is_process_cancelled(daemon: Daemon, session: int) -> bool:
    rt = daemon._rt
    return session != rt.session or rt.cancel.is_set()


def handle_process_failure(
    daemon: Daemon,
    session: int,
    stream: DeepgramStream | None,
    stop_started: float,
    exc: Exception,
) -> None:
    daemon._release_stream(stream)
    if is_process_cancelled(daemon, session):
        LOGGER.info("transcription cancelled")
        cleanup_audio()
        return
    message = str(exc)
    LOGGER.error("transcription failed: %s", message)
    daemon.status.last_latency_ms = round((time.monotonic() - stop_started) * MS_PER_SECOND)
    daemon.set_state("error", last_error=message)
    notify(daemon.cfg, "voicetype error", message, "critical")
    cleanup_audio()


def finish_no_text(
    daemon: Daemon,
    duration: float,
    engine: str | None,
    errors: list[str],
    stop_started: float,
) -> None:
    status = daemon.status
    LOGGER.info("no speech detected (%.2fs)", duration)
    status.last_engine = engine
    status.last_fallback_reason = "; ".join(errors) if errors else None
    status.last_chars = 0
    status.last_error = None
    status.last_latency_ms = round((time.monotonic() - stop_started) * MS_PER_SECOND)
    daemon.set_state("idle")
    if daemon.cfg["ui"].get("notifications") == "all":
        notify(daemon.cfg, "voicetype", "No speech detected", "low")
    if engine is not None:
        status.maybe_notify_fallback(daemon.cfg, errors, engine)
    cleanup_audio()


def finish_with_text(
    daemon: Daemon,
    text: str,
    engine: str,
    errors: list[str],
    stop_started: float,
) -> None:
    status = daemon.status
    paste_started = time.monotonic()
    try:
        type_text(text, daemon.cfg)
    except Exception as exc:  # noqa: BLE001 - surface typing failures
        LOGGER.error("typing failed: %s", exc)
        status.last_latency_ms = round((time.monotonic() - stop_started) * MS_PER_SECOND)
        daemon.set_state("error", last_error=f"Typing failed: {exc}")
        notify(daemon.cfg, "voicetype error", f"Typing failed: {exc}", "critical")
        cleanup_audio()
        return
    paste_ms = (time.monotonic() - paste_started) * MS_PER_SECOND
    status.last_engine = engine
    status.last_chars = len(text)
    status.last_error = None
    status.last_fallback_reason = "; ".join(errors) if errors else None
    status.last_latency_ms = round((time.monotonic() - stop_started) * MS_PER_SECOND)
    daemon.set_state("idle")
    LOGGER.info(
        "typed %d chars via %s (release→text %.0f ms, paste %.0f ms)",
        len(text), engine, status.last_latency_ms, paste_ms,
    )
    if daemon.cfg["ui"].get("notifications") == "all":
        engine_label = ENGINE_LABELS.get(engine, engine)
        notify(
            daemon.cfg, "voicetype",
            f"Transcribed {len(text)} chars via {engine_label}", "low",
        )
    status.maybe_notify_fallback(daemon.cfg, errors, engine)
    cleanup_audio()
