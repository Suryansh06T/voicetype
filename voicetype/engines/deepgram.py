"""Deepgram streaming and REST transcription engine."""

from __future__ import annotations

import json
import queue
import threading
import urllib.parse
from pathlib import Path

from .cloud import CloudEngine
from ..config import Config, DEEPGRAM_BASE_URL, DEFAULT_KEY_FILE
from ..errors import EngineError
from .http import engine_http_error, uses_proxy_for_url
from ..runtime import LOGGER
from ..text import clean_text
from .websocket import WebSocket, WebSocketClosed

DEFAULT_ENDPOINTING_MS = 2000


class DeepgramStream:
    """Live Deepgram session fed by the recorder while the user speaks."""

    def __init__(self, engine: DeepgramEngine, key: str, cfg: Config):
        self.engine = engine
        self.cfg = cfg
        self.ecfg = engine.ecfg
        self.key = key
        self.timeout = float(engine.timeout)
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._done = threading.Event()
        self._stop_sent = threading.Event()
        self._aborted = threading.Event()
        self._finished = False
        self._error: EngineError | None = None
        self._abort_reason: str | None = None
        self._segments: list[str] = []
        self._segments_lock = threading.Lock()
        self._ws: WebSocket | None = None
        self._sender: threading.Thread | None = None
        self._receiver: threading.Thread | None = None

    def start(self) -> DeepgramStream:
        self._sender = threading.Thread(
            target=self._send_loop, name="deepgram-sender", daemon=True
        )
        self._sender.start()
        return self

    def feed(self, chunk: bytes) -> None:
        if not chunk or self._aborted.is_set() or self._finished:
            return
        self._queue.put(chunk)

    def _url(self) -> str:
        parts = urllib.parse.urlsplit(
            str(self.ecfg.get("base_url") or DEEPGRAM_BASE_URL)
        )
        scheme = "wss" if (parts.scheme or "https").lower() in ("https", "wss") else "ws"
        host = parts.hostname or "api.deepgram.com"
        port = parts.port
        netloc = host
        if port:
            netloc = f"{host}:{port}"
        path = (parts.path.rstrip("/") or "") + "/v1/listen"
        audio_cfg = self.cfg.get("audio", {})
        params: dict[str, str] = {
            "model": str(self.ecfg.get("model", "nova-3")),
            "encoding": "linear16",
            "sample_rate": str(int(audio_cfg.get("sample_rate", 16000))),
            "channels": str(int(audio_cfg.get("channels", 1))),
            "smart_format": str(bool(self.ecfg.get("smart_format", True))).lower(),
            "punctuate": str(bool(self.ecfg.get("punctuate", True))).lower(),
            "interim_results": "false",
        }
        # Deepgram defaults to 10 ms endpointing for live streams, which
        # finalizes and drops context after almost every word.  Since we only
        # use the final transcript after key release, wait for a longer pause
        # so segments stay coherent and formatting has context.
        endpointing = self.ecfg.get("endpointing_ms", DEFAULT_ENDPOINTING_MS)
        if isinstance(endpointing, str) and endpointing.strip().lower() == "false":
            params["endpointing"] = "false"
        else:
            try:
                endpointing_ms = int(endpointing)
            except (TypeError, ValueError):
                endpointing_ms = DEFAULT_ENDPOINTING_MS
            params["endpointing"] = (
                str(endpointing_ms) if endpointing_ms > 0 else "false"
            )
        language = self.ecfg.get("language")
        if language:
            params["language"] = str(language)
        return urllib.parse.urlunsplit(
            (scheme, netloc, path, urllib.parse.urlencode(params), "")
        )

    def _set_error(self, exc: Exception) -> None:
        error = exc if isinstance(exc, EngineError) else EngineError(str(exc))
        with self._segments_lock:
            if self._error is None:
                self._error = error
        self._done.set()

    def _open_stream_socket(self) -> WebSocket:
        prefer_ipv4 = bool(self.cfg.get("http", {}).get("prefer_ipv4", True))
        ws = WebSocket(self._url(), self.timeout, prefer_ipv4=prefer_ipv4)
        ws.connect({"Authorization": f"Token {self.key}"})
        return ws

    def _send_queued_audio(self, ws: WebSocket) -> bool:
        while True:
            chunk = self._queue.get()
            if chunk is None:
                break
            if self._aborted.is_set() or self._error is not None:
                return False
            ws.send_binary(chunk)
        if self._aborted.is_set() or self._error is not None:
            return False
        self._stop_sent.set()
        ws.send_text(json.dumps({"type": "CloseStream"}))
        return True

    def _send_loop(self) -> None:
        ws: WebSocket | None = None
        receiver_started = False
        try:
            ws = self._open_stream_socket()
            if self._aborted.is_set():
                ws.close()
                return
            self._ws = ws
            self._receiver = threading.Thread(
                target=self._receive_loop,
                args=(ws,),
                name="deepgram-receiver",
                daemon=True,
            )
            self._receiver.start()
            receiver_started = True
            self._send_queued_audio(ws)
        except (EngineError, WebSocketClosed, OSError, ValueError) as exc:
            if not self._aborted.is_set():
                self._set_error(exc)
        finally:
            if not receiver_started:
                if ws is not None:
                    ws.close()
                if self._aborted.is_set() or self._error is not None:
                    self._done.set()

    def _receive_json(self, ws: WebSocket) -> dict[str, object] | None:
        opcode, payload = ws.recv_message(
            check=lambda: self._aborted.is_set() or self._error is not None
        )
        if opcode != 0x1:
            return None
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineError("invalid JSON from Deepgram stream") from exc
        return data if isinstance(data, dict) else None

    def _handle_result(self, data: dict[str, object]) -> None:
        if data.get("is_final", True) is False:
            return
        channel = data.get("channel")
        alternatives = channel.get("alternatives") if isinstance(channel, dict) else None
        if not isinstance(alternatives, list) or not alternatives:
            return
        alternative = alternatives[0] if isinstance(alternatives[0], dict) else {}
        transcript = str(alternative.get("transcript") or "")
        if transcript.strip():
            with self._segments_lock:
                self._segments.append(transcript)

    def _handle_message(self, data: dict[str, object]) -> bool:
        message_type = data.get("type")
        if message_type == "Results":
            self._handle_result(data)
        elif message_type == "Metadata":
            return self._stop_sent.is_set()
        elif message_type == "Error":
            detail = (
                data.get("description")
                or data.get("message")
                or "Deepgram stream error"
            )
            raise EngineError(str(detail))
        return False

    def _receive_loop(self, ws: WebSocket) -> None:
        try:
            while not self._aborted.is_set() and self._error is None:
                data = self._receive_json(ws)
                if data is not None and self._handle_message(data):
                    break
        except WebSocketClosed:
            if not self._aborted.is_set() and not self._stop_sent.is_set():
                self._set_error(EngineError("Deepgram stream closed unexpectedly"))
        except (EngineError, OSError, ValueError, TypeError) as exc:
            if not self._aborted.is_set():
                self._set_error(exc)
        finally:
            ws.close()
            self._done.set()

    def finish(self, timeout: float | None = None) -> str:
        if timeout is None:
            timeout = self.timeout
        timeout = max(0.1, float(timeout))
        self._finished = True
        self._queue.put(None)
        if not self._done.wait(timeout):
            reason = f"stream timed out after {timeout:g}s"
            self.abort(reason)
            raise EngineError(reason, cooldown=False, retryable=True)
        if self._aborted.is_set():
            raise EngineError(
                self._abort_reason or "stream aborted",
                cooldown=False,
                retryable=False,
            )
        if self._error is not None:
            raise self._error
        with self._segments_lock:
            transcript = " ".join(self._segments)
        return clean_text(transcript)

    def abort(self, reason: str | None = None) -> None:
        if reason and self._abort_reason is None:
            self._abort_reason = reason
        self._aborted.set()
        self._finished = True
        self._queue.put_nowait(None)
        ws = self._ws
        if ws is not None:
            ws.close()
        self._done.set()


class DeepgramEngine(CloudEngine):
    SECTION = "deepgram"
    LABEL = "Deepgram"
    DEFAULT_KEY = DEFAULT_KEY_FILE
    DEFAULT_BASE_URL = DEEPGRAM_BASE_URL
    COOLDOWN_KEY = "deepgram_cooldown_seconds"

    def streaming_enabled(self) -> bool:
        return bool(self.ecfg.get("streaming", True))

    def start_stream(self) -> DeepgramStream | None:
        if not self.streaming_enabled():
            return None
        if not self.configured() or self.cooldown_remaining() > 0:
            return None
        try:
            key = self._check_key()
        except EngineError:
            return None
        parts = urllib.parse.urlsplit(
            str(self.ecfg.get("base_url") or DEEPGRAM_BASE_URL)
        )
        ws_scheme = "wss" if (parts.scheme or "https").lower() in ("https", "wss") else "ws"
        proxy_scheme = "https" if ws_scheme == "wss" else "http"
        if uses_proxy_for_url(proxy_scheme, parts.hostname or ""):
            LOGGER.debug("proxy detected; using Deepgram REST instead of streaming")
            return None
        return DeepgramStream(self, key, self.cfg).start()

    def transcribe(self, wav_path: Path) -> str:
        key = self._check_key()

        params: dict[str, str] = {
            "model": str(self.ecfg.get("model", "nova-3")),
            "smart_format": str(bool(self.ecfg.get("smart_format", True))).lower(),
            "punctuate": str(bool(self.ecfg.get("punctuate", True))).lower(),
        }
        language = self.ecfg.get("language")
        if language:
            params["language"] = str(language)
        path = "/v1/listen?" + urllib.parse.urlencode(params)

        try:
            wav_bytes = Path(wav_path).read_bytes()
        except OSError as exc:
            raise EngineError(f"cannot read audio: {exc}") from exc

        result = self.http().request(
            "POST",
            path,
            {
                "Authorization": f"Token {key}",
                "Content-Type": "audio/wav",
                "Accept": "application/json",
            },
            wav_bytes,
        )
        if result.status >= 400:
            raise engine_http_error(result)

        try:
            data = json.loads(result.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineError("invalid JSON from Deepgram") from exc

        try:
            transcript = data["results"]["channels"][0]["alternatives"][0]["transcript"]
        except (KeyError, IndexError, TypeError) as exc:
            raise EngineError("unexpected Deepgram response") from exc

        self.mark_success()
        return clean_text(transcript)
