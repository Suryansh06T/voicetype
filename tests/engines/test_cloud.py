import time

import pytest

from voicetype.engines.cloud import CloudEngine
from voicetype.config import load_config
from voicetype.errors import EngineError
from voicetype.engines.http import WarmHTTP


class _Engine(CloudEngine):
    SECTION = "deepgram"
    LABEL = "Deepgram"
    DEFAULT_BASE_URL = "https://api.deepgram.com"
    COOLDOWN_KEY = "deepgram_cooldown_seconds"


def _cfg(tmp_path, key_file=None):
    cfg = load_config(tmp_path / "missing.toml")
    if key_file:
        cfg["engine"]["deepgram"]["api_key_file"] = str(key_file)
    return cfg


def test_key_resolution_env_and_file(tmp_path, monkeypatch):
    key_file = tmp_path / "key"
    key_file.write_text("filekey\n")
    cfg = _cfg(tmp_path, key_file)
    engine = _Engine(cfg)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    assert engine.key() == "filekey"
    assert engine.configured() is True
    assert engine.masked_key() == "set (…ekey)"
    assert engine.env_var() == "DEEPGRAM_API_KEY"

    monkeypatch.setenv("DEEPGRAM_API_KEY", "envkey")
    assert engine.key() == "envkey"


def test_missing_key_and_short_masking(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, tmp_path / "absent")
    engine = _Engine(cfg)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    assert engine.key() is None
    assert engine.configured() is False
    assert engine.masked_key() == "not set"
    with pytest.raises(EngineError, match="API key not set"):
        engine._check_key()

    monkeypatch.setenv("DEEPGRAM_API_KEY", "ab")
    assert engine.masked_key() == "set (…ab)"


def test_cooldown_failure_reset_and_success(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["engine"]["deepgram_cooldown_seconds"] = 60
    engine = _Engine(cfg)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "secret")
    engine.mark_failure("network")
    assert engine.cooldown_remaining() > 0
    with pytest.raises(EngineError, match="cooling down"):
        engine._check_key()
    engine.reset()
    assert engine.cooldown_remaining() == 0
    assert engine._check_key() == "secret"
    engine.cooldown_until = time.time() + 30
    engine.mark_success()
    assert engine.cooldown_remaining() == 0


def test_http_uses_default_base_url_and_closes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    engine = _Engine(cfg)
    monkeypatch.setattr("voicetype.engines.cloud.WarmHTTP", lambda base, timeout, prefer: WarmHTTP(base, timeout, prefer))
    conn = engine.http()
    assert conn.base_url == "https://api.deepgram.com"
    assert conn.prefer_ipv4 is True
    assert engine.http() is conn
    engine.close()
    assert engine._http is None
