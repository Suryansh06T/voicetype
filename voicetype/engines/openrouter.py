"""OpenRouter-hosted OpenAI transcription engine."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .cloud import CloudEngine
from ..config import APP, DEFAULT_OPENROUTER_KEY_FILE, OPENROUTER_BASE_URL
from ..errors import EngineError
from .http import engine_http_error
from ..text import clean_text


class OpenRouterEngine(CloudEngine):
    SECTION = "openrouter"
    LABEL = "OpenRouter"
    DEFAULT_KEY = DEFAULT_OPENROUTER_KEY_FILE
    DEFAULT_BASE_URL = OPENROUTER_BASE_URL
    COOLDOWN_KEY = "openrouter_cooldown_seconds"

    def _multipart(self, wav_bytes: bytes) -> tuple[bytes, str]:
        boundary = "----voicetype" + os.urandom(12).hex()
        chunks: list[bytes] = []

        def add_field(name: str, value: str) -> None:
            chunks.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        chunks.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; '
                'filename="audio.wav"\r\n'
                "Content-Type: audio/wav\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(wav_bytes)
        chunks.append(b"\r\n")

        add_field("model", str(self.ecfg.get("model", "openai/gpt-transcribe")))
        language = str(self.ecfg.get("language", "") or "").strip()
        if language:
            add_field("language", language)
        prompt = str(self.ecfg.get("prompt", "") or "").strip()
        if prompt:
            add_field("prompt", prompt)
        keyterms = self.ecfg.get("keyterms") or []
        if isinstance(keyterms, str):
            keyterms = [keyterms]
        for term in keyterms:
            term = str(term).strip()
            if term:
                add_field("keyterms", term)
        add_field("response_format", "json")

        chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
        return b"".join(chunks), boundary

    def transcribe(self, wav_path: Path) -> str:
        key = self._check_key()

        try:
            wav_bytes = wav_path.read_bytes()
        except OSError as exc:
            raise EngineError(f"cannot read audio: {exc}") from exc

        body, boundary = self._multipart(wav_bytes)
        result = self.http().request(
            "POST",
            "/audio/transcriptions",
            {
                "Authorization": f"Bearer {key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
                "X-Title": APP,
            },
            body,
        )
        if result.status >= 400:
            raise engine_http_error(result)

        try:
            data = json.loads(result.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineError("invalid JSON from OpenRouter") from exc

        if not isinstance(data, dict) or "text" not in data:
            raise EngineError("unexpected OpenRouter response")

        self.mark_success()
        return clean_text(str(data.get("text") or ""))
