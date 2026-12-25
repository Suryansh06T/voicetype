"""Long-running daemon: command server and recording state machine."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .config import Config, load_config
from .daemon_recording import (
    abort_preparing,
    begin_prepare,
    finish_start,
    finish_stop,
    handle_start_error,
    publish_prepared_stream,
    start_deepgram_stream,
)
from .daemon_server import RuntimeState, run_daemon, shutdown_daemon
from .daemon_processing import (
    cleanup_audio,
    finish_no_text,
    finish_with_text,
    handle_process_failure,
    is_process_cancelled,
)
from .daemon_status import DaemonStatus
from .engines.deepgram import DeepgramStream
from .errors import EngineError
from .capture.recorder import Recorder
from .runtime import LOGGER, MS_PER_SECOND
from .engines.transcriber import Transcriber


class Daemon:
    def __init__(self) -> None:
        self.cfg: Config = load_config()
        self.transcriber = Transcriber(self.cfg)
        self.recorder = Recorder(self.cfg)
        self.status = DaemonStatus()
        self._rt = RuntimeState()

    def snapshot(self) -> dict[str, Any]:
        return self.status.snapshot(self.cfg, self.transcriber, self.recorder)

    def write_state(self) -> None:
        self.status.write_state(self.cfg, self.transcriber, self.recorder)

    def set_state(self, state: str, **fields: Any) -> None:
        self.status.set_state(state, self.cfg, self.transcriber, self.recorder, **fields)

    def _release_stream(self, stream: DeepgramStream | None) -> None:
        if stream is None:
            return
        with self._rt.lock:
            if self._rt.stream is stream:
                self._rt.stream = None

    def start_recording(self) -> dict[str, Any]:
        token, early = begin_prepare(self)
        if early is not None:
            return early
        stream = publish_prepared_stream(self, token, start_deepgram_stream(self))
        try:
            gen = self.recorder.start(
                sink=stream.feed if stream is not None else None
            )
        except Exception as exc:  # noqa: BLE001 - command boundary
            return handle_start_error(self, token, stream, exc)
        return finish_start(self, token, gen, stream)

    def stop_recording(self, reason: str = "released") -> dict[str, Any]:
        rt = self._rt
        with rt.lock:
            if self.status.state == "preparing":
                rt.prepare_cancel.set()
                preparing = True
            elif self.status.state == "recording":
                preparing = False
            else:
                return {"ok": False, "error": f"not recording (state={self.status.state})", "code": "not_recording"}
        if preparing:
            return abort_preparing(self)
        return finish_stop(self, reason)

    def _run_transcription(
        self, wav_path: Path, stream: DeepgramStream | None = None
    ) -> tuple[str, str | None, list[str]]:
        errors: list[str] = []
        stream_used = stream is not None
        if stream is not None:
            started = time.monotonic()
            try:
                text = stream.finish(timeout=self.transcriber.deepgram.timeout)
            except Exception as exc:  # noqa: BLE001 - stream finish boundary
                message = str(exc)
                errors.append(f"Deepgram: {message}")
                LOGGER.info(
                    "Deepgram stream failed after %.0f ms: %s",
                    (time.monotonic() - started) * MS_PER_SECOND,
                    message,
                )
                if self._rt.cancel.is_set():
                    raise
                if not isinstance(exc, EngineError) or exc.cooldown:
                    self.transcriber.deepgram.mark_failure(exc)
            else:
                elapsed_ms = (time.monotonic() - started) * MS_PER_SECOND
                if text:
                    self.transcriber.deepgram.mark_success()
                    LOGGER.info("Deepgram stream transcribed in %.0f ms", elapsed_ms)
                    return text, "deepgram", errors
                LOGGER.info("Deepgram stream returned no text after %.0f ms", elapsed_ms)
                if not self.transcriber.has_speech(wav_path, ["deepgram"]):
                    LOGGER.info("Deepgram returned no text and VAD found no speech; stopping")
                    return "", "deepgram", errors
                errors.append("Deepgram: empty transcript")
            finally:
                stream.abort()
        skip = {"deepgram"} if stream_used else set()
        try:
            text, engine, fallback_errors = self.transcriber.transcribe_with_fallback(
                wav_path, skip=skip
            )
        except EngineError as exc:
            if errors:
                raise EngineError("; ".join(errors + [str(exc)])) from exc
            raise
        return text, engine, errors + list(fallback_errors)

    def _process(
        self,
        session: int,
        wav_path: Path,
        duration: float,
        stop_started: float,
        stream: DeepgramStream | None = None,
    ) -> None:
        try:
            text, engine, errors = self._run_transcription(wav_path, stream)
        except Exception as exc:  # noqa: BLE001 - worker boundary
            handle_process_failure(self, session, stream, stop_started, exc)
            return
        self._release_stream(stream)
        if is_process_cancelled(self, session):
            LOGGER.info("transcription cancelled")
            cleanup_audio()
            return
        if not text:
            finish_no_text(self, duration, engine, errors, stop_started)
            return
        finish_with_text(self, text, engine or "", errors, stop_started)

    def cancel_session(self) -> dict[str, Any]:
        rt = self._rt
        with rt.lock:
            rt.session += 1
            rt.cancel.set()
            rt.prepare_cancel.set()
            rt.prepare_token += 1
            if rt.timer:
                rt.timer.cancel()
                rt.timer = None
            stream = rt.stream
            rt.stream = None
            self.recorder.cancel_capture()
            self.transcriber.whisper.cancel_current()
            cleanup_audio()
            self.status.last_error = None
            self.set_state("idle")
        if stream is not None:
            stream.abort()
        LOGGER.info("cancelled")
        return {"ok": True, "state": "idle"}

    def handle(self, cmd: str) -> dict[str, Any]:
        if cmd == "start":
            return self.start_recording()
        if cmd == "stop":
            return self.stop_recording()
        if cmd == "toggle":
            with self._rt.lock:
                state = self.status.state
            if state in ("recording", "preparing"):
                return self.stop_recording(reason="toggle")
            return self.start_recording()
        if cmd == "cancel":
            return self.cancel_session()
        if cmd == "status":
            return {"ok": True, "snapshot": self.snapshot()}
        if cmd == "reset-engine":
            self.transcriber.deepgram.reset()
            self.transcriber.openrouter.reset()
            self.write_state()
            return {"ok": True}
        if cmd == "shutdown":
            self._rt.shutdown.set()
            return {"ok": True}
        return {"ok": False, "error": f"unknown command: {cmd}"}

    def run(self) -> int:
        return run_daemon(self)

    def shutdown(self) -> None:
        shutdown_daemon(self)
