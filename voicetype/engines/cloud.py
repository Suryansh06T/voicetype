"""Shared cloud transcription engine behavior."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

from ..config import Config, DEFAULT_KEY_FILE, expand_path
from ..errors import EngineError
from .http import WarmHTTP
from ..runtime import LOGGER


class CloudEngine:
    """Shared key, cooldown, and warm-connection handling for cloud STT."""

    SECTION = ""
    LABEL = ""
    DEFAULT_KEY = DEFAULT_KEY_FILE
    DEFAULT_BASE_URL = ""
    COOLDOWN_KEY = ""
    DEFAULT_COOLDOWN_SECONDS = 300
    DEFAULT_TIMEOUT_SECONDS = 30

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ecfg: dict[str, object] = cfg["engine"][self.SECTION]
        self.cooldown_until = 0.0
        self.last_key_hash: str | None = None
        self._http: WarmHTTP | None = None
        self._http_lock = threading.Lock()
        self.cooldown_seconds = int(
            cfg["engine"].get(self.COOLDOWN_KEY, self.DEFAULT_COOLDOWN_SECONDS)
            or self.DEFAULT_COOLDOWN_SECONDS
        )
        self.timeout = float(
            self.ecfg.get("timeout_seconds", self.DEFAULT_TIMEOUT_SECONDS)
        )

    def env_var(self) -> str:
        """Name of the optional environment variable overriding the key file."""
        return str(self.ecfg.get("api_key_env") or "")

    @property
    def label(self) -> str:
        return self.LABEL

    # -- key handling -------------------------------------------------------
    def key(self) -> str | None:
        env_name = self.env_var()
        env_value = os.environ.get(env_name, "").strip() if env_name else ""
        if env_value:
            return env_value
        key_file = expand_path(self.ecfg.get("api_key_file", self.DEFAULT_KEY))
        try:
            value = key_file.read_text(encoding="utf-8").strip()
            mode = key_file.stat().st_mode & 0o777
        except OSError:
            return None
        if mode & 0o077:
            LOGGER.warning("%s is readable by other users (mode %o)", key_file, mode)
        return value or None

    def configured(self) -> bool:
        return self.key() is not None

    def transcribe(self, wav_path: Path) -> str:
        raise NotImplementedError

    def masked_key(self) -> str:
        key = self.key()
        if not key:
            return "not set"
        return f"set (…{key[-4:]})"

    def cooldown_remaining(self) -> int:
        return max(0, int(self.cooldown_until - time.time()))

    def reset(self) -> None:
        self.cooldown_until = 0.0
        self.last_key_hash = None

    def mark_success(self) -> None:
        self.cooldown_until = 0.0

    def mark_failure(self, reason: object) -> None:
        """Skip this cloud engine after a failure that fell back to local."""
        self.cooldown_until = time.time() + self.cooldown_seconds
        LOGGER.warning(
            "%s disabled for %ss after fallback: %s",
            self.LABEL, self.cooldown_seconds, reason,
        )

    def _check_key(self) -> str:
        key = self.key()
        if not key:
            raise EngineError("API key not set", cooldown=False, retryable=False)

        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        if self.last_key_hash and self.last_key_hash != key_hash:
            self.reset()
        self.last_key_hash = key_hash

        remaining = self.cooldown_remaining()
        if remaining > 0:
            raise EngineError(
                f"cooling down for {remaining}s", cooldown=False, retryable=False
            )
        return key

    # -- transport ----------------------------------------------------------
    def http(self) -> WarmHTTP:
        with self._http_lock:
            if self._http is None:
                base_url = str(self.ecfg.get("base_url") or self.DEFAULT_BASE_URL)
                prefer_ipv4 = bool(
                    self.cfg.get("http", {}).get("prefer_ipv4", True)
                )
                self._http = WarmHTTP(base_url, self.timeout, prefer_ipv4)
            return self._http

    def warm(self) -> None:
        if self.configured():
            self.http().warm()

    def close(self) -> None:
        with self._http_lock:
            if self._http is not None:
                self._http.close()
                self._http = None
