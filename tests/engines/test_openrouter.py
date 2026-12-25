import pytest

from voicetype.config import load_config
from voicetype.errors import EngineError
from voicetype.engines.http import HttpResult
from voicetype.engines.openrouter import OpenRouterEngine


def _engine(tmp_path, monkeypatch):
    cfg = load_config(tmp_path / "missing.toml")
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    return cfg, OpenRouterEngine(cfg)


def test_multipart_includes_fields_and_file(tmp_path, monkeypatch):
    cfg, engine = _engine(tmp_path, monkeypatch)
    engine.ecfg["keyterms"] = "one"
    engine.ecfg["prompt"] = "prompt text"
    body, boundary = engine._multipart(b"WAVDATA")
    assert boundary.startswith("----voicetype")
    assert b'name="model"' in body
    assert b'name="language"' in body
    assert b'name="prompt"' in body
    assert b'name="keyterms"' in body
    assert b'WAVDATA' in body
    assert body.endswith(f"--{boundary}--\r\n".encode())


def test_multipart_expands_keyterm_list(tmp_path, monkeypatch):
    _cfg, engine = _engine(tmp_path, monkeypatch)
    engine.ecfg["keyterms"] = ["alpha", "beta"]
    body, _ = engine._multipart(b"x")
    assert body.count(b'name="keyterms"') == 2


def test_transcribe_success_and_errors(tmp_path, monkeypatch):
    _cfg, engine = _engine(tmp_path, monkeypatch)
    wav = tmp_path / "audio.wav"
    wav.write_bytes(b"WAV")

    class FakeHTTP:
        def __init__(self, result):
            self.result = result

        def request(self, method, path, headers, body):
            assert method == "POST"
            assert path == "/audio/transcriptions"
            assert headers["Authorization"] == "Bearer key"
            return self.result

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(200, b'{"text":"hello"}', {})))
    assert engine.transcribe(wav) == "hello"

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(400, b"bad", {})))
    with pytest.raises(EngineError, match="HTTP 400"):
        engine.transcribe(wav)

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(200, b"nope", {})))
    with pytest.raises(EngineError, match="invalid JSON"):
        engine.transcribe(wav)

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(200, b'{"other":1}', {})))
    with pytest.raises(EngineError, match="unexpected OpenRouter response"):
        engine.transcribe(wav)
