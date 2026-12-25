"""Recording state-transition helpers for the daemon."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

from .daemon_processing import cleanup_audio
from .config import DEFAULTS, primary_engine
from .engines.deepgram import DeepgramStream
from .runtime import LOGGER, notify

if TYPE_CHECKING:
    from .daemon import Daemon


def begin_prepare(daemon: Daemon) -> tuple[int, dict[str, Any] | None]:
    rt = daemon._rt
    status = daemon.status
    with rt.lock:
        if status.state == "preparing":
            return 0, {"ok": False, "error": "already preparing"}
        if status.state == "recording":
            # Safety net for hold mode when the release event is missed:
            # pressing the hold key again stops the recording.
            return 0, daemon.stop_recording(reason="start-while-recording")
        if status.state == "transcribing":
            return 0, {"ok": False, "error": "busy transcribing"}
        rt.prepare_cancel.clear()
        rt.prepare_token += 1
        token = rt.prepare_token
        status.state = "preparing"
        status.since = time.time()
        status.started_at = None
        status.last_error = None
        status.last_fallback_reason = None
    daemon.write_state()
    return token, None


def start_deepgram_stream(daemon: Daemon) -> DeepgramStream | None:
    primary = primary_engine(daemon.cfg)
    if primary != "deepgram":
        return None
    try:
        return daemon.transcriber.deepgram.start_stream()
    except Exception as exc:  # noqa: BLE001 - stream setup is best effort
        LOGGER.warning("could not start Deepgram stream: %s", exc)
        return None


def publish_prepared_stream(
    daemon: Daemon, token: int, stream: DeepgramStream | None
) -> DeepgramStream | None:
    rt = daemon._rt
    with rt.lock:
        valid = (
            token == rt.prepare_token
            and daemon.status.state == "preparing"
            and not rt.prepare_cancel.is_set()
        )
        if valid and stream is not None:
            rt.stream = stream
    if stream is None:
        return None
    if not valid:
        stream.abort()
        return None
    LOGGER.info("Deepgram stream started")
    return stream


def handle_start_error(
    daemon: Daemon,
    token: int,
    stream: DeepgramStream | None,
    exc: Exception,
) -> dict[str, Any]:
    rt = daemon._rt
    status = daemon.status
    daemon._release_stream(stream)
    if stream is not None:
        stream.abort()
    canceled = rt.prepare_cancel.is_set()
    with rt.lock:
        current = token == rt.prepare_token and status.state == "preparing"
    if not current:
        # A newer command owns the recorder now; don't touch its state.
        return {"ok": True, "state": status.state, "note": "superseded"}
    daemon.recorder.cancel_capture()
    if canceled:
        daemon.set_state("idle")
        LOGGER.info("cancelled during HFP preparation")
        return {"ok": True, "state": "idle", "note": "cancelled"}
    daemon.set_state("error", last_error=str(exc))
    notify(daemon.cfg, "voicetype error", f"Could not start recording: {exc}", "critical")
    return {"ok": False, "error": str(exc)}


def auto_stop(daemon: Daemon) -> None:
    with daemon._rt.lock:
        if daemon.status.state != "recording":
            return
    LOGGER.info("max recording duration reached")
    daemon.stop_recording(reason="max duration")


def _teardown_prepared_start(
    daemon: Daemon, gen: int, stream: DeepgramStream | None
) -> None:
    daemon.recorder.cancel_capture(gen)
    daemon._release_stream(stream)
    if stream is not None:
        stream.abort()


def finish_start(
    daemon: Daemon,
    token: int,
    gen: int,
    stream: DeepgramStream | None,
) -> dict[str, Any]:
    rt = daemon._rt
    status = daemon.status
    with rt.lock:
        canceled = rt.prepare_cancel.is_set()
        current = token == rt.prepare_token and status.state == "preparing"
        if current and not canceled:
            rt.session += 1
            rt.cancel.clear()
            status.last_error = None
            status.last_fallback_reason = None
            status.last_latency_ms = None
            status.started_at = time.time()
            status.state = "recording"
            status.since = time.time()
            rt.timer = threading.Timer(
                float(daemon.cfg["audio"].get("max_seconds", DEFAULTS["audio"]["max_seconds"])),
                auto_stop,
                args=(daemon,),
            )
            rt.timer.daemon = True
            rt.timer.start()
    if not current:
        # Superseded while starting; only this generation's capture is torn
        # down, so a newer recording is untouched.
        _teardown_prepared_start(daemon, gen, stream)
        return {"ok": True, "state": status.state, "note": "superseded"}
    if canceled:
        _teardown_prepared_start(daemon, gen, stream)
        daemon.set_state("idle")
        LOGGER.info("cancelled during HFP preparation")
        return {"ok": True, "state": "idle", "note": "cancelled"}
    daemon.write_state()
    if daemon.recorder.fallback_used:
        status.notify_mic_fallback(daemon.cfg, daemon.recorder)
    if daemon.cfg["ui"].get("notifications") == "all":
        notify(daemon.cfg, "voicetype", "Listening…", "low")
    return {"ok": True, "state": "recording"}


def abort_preparing(daemon: Daemon) -> dict[str, Any]:
    rt = daemon._rt
    with rt.lock:
        stream = rt.stream
        rt.stream = None
    if stream is not None:
        stream.abort()
    daemon.recorder.cancel_capture()
    LOGGER.info("cancelled during HFP preparation")
    # The start thread moves the state to idle once it has unwound.
    return {"ok": True, "state": "preparing", "note": "cancelled before recording"}


def discard_short(daemon: Daemon) -> dict[str, Any]:
    rt = daemon._rt
    with rt.lock:
        stream = rt.stream
        rt.stream = None
    if stream is not None:
        stream.abort()
    cleanup_audio()
    daemon.set_state("idle")
    return {"ok": True, "state": "idle", "note": "too short"}


def finish_stop(daemon: Daemon, reason: str) -> dict[str, Any]:
    rt = daemon._rt
    status = daemon.status
    short_recording = False
    with rt.lock:
        if status.state != "recording":
            return {"ok": False, "error": f"not recording (state={status.state})", "code": "not_recording"}
        if rt.timer:
            rt.timer.cancel()
            rt.timer = None
        stop_started = time.monotonic()
        try:
            wav_path, duration = daemon.recorder.stop()
        except Exception as exc:  # noqa: BLE001 - surface recording failures
            stream = rt.stream
            rt.stream = None
            if stream is not None:
                stream.abort()
            status.last_error = str(exc)
            daemon.set_state("error", last_error=str(exc))
            notify(daemon.cfg, "voicetype error", f"Recording failed: {exc}", "critical")
            return {"ok": False, "error": str(exc)}
        min_seconds = float(daemon.cfg["audio"].get("min_seconds", DEFAULTS["audio"]["min_seconds"]))
        if duration < min_seconds:
            LOGGER.info("discarding %.2fs recording (min %.2fs)", duration, min_seconds)
            short_recording = True
        else:
            session = rt.session
            stream = rt.stream
            status.state = "transcribing"
            status.since = time.time()
            status.started_at = None
    if short_recording:
        return discard_short(daemon)
    daemon.write_state()
    LOGGER.info("transcribing %.2fs audio (%s)", duration, reason)
    worker = threading.Thread(
        target=daemon._process,
        args=(session, wav_path, duration, stop_started, stream),
        daemon=True,
    )
    rt.worker = worker
    worker.start()
    return {"ok": True, "state": "transcribing", "duration": round(duration, 2)}
