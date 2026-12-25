import urllib.parse

import pytest

from voicetype.engines import deepgram
from voicetype.config import load_config
from voicetype.engines.deepgram import DeepgramEngine, DeepgramStream
from voicetype.errors import EngineError
from voicetype.engines.http import HttpResult
from voicetype.engines.websocket import WebSocketClosed


class FakeWS:
    def __init__(self, messages):
        self.messages = list(messages)
        self.closed = False

    def recv_message(self, check=None):
        if not self.messages:
            raise WebSocketClosed()
        item = self.messages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def _cfg(tmp_path, endpointing=None):
    cfg = load_config(tmp_path / "missing.toml")
    if endpointing is not None:
        cfg["engine"]["deepgram"]["endpointing_ms"] = endpointing
    return cfg


def test_stream_url_builds_expected_params(tmp_path):
    cfg = _cfg(tmp_path)
    engine = DeepgramEngine(cfg)
    stream = DeepgramStream(engine, "key", cfg)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(stream._url()).query)
    assert query["model"] == ["nova-3"]
    assert query["sample_rate"] == ["16000"]
    assert query["encoding"] == ["linear16"]
    assert query["endpointing"] == ["2000"]
    assert query["language"] == ["en"]
    assert "interim_results" in query


def test_stream_url_endpointing_variants(tmp_path):
    for value, expected in ((0, "false"), ("false", "false"), ("bad", "2000"), (500, "500")):
        cfg = _cfg(tmp_path, value)
        engine = DeepgramEngine(cfg)
        stream = DeepgramStream(engine, "key", cfg)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(stream._url()).query)
        assert query["endpointing"] == [expected]


def test_receive_loop_collects_final_segments_and_ignores_interim(tmp_path):
    cfg = _cfg(tmp_path)
    stream = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    messages = [
        (1, b'{"type":"Results","is_final":false,"channel":{"alternatives":[{"transcript":"skip"}]}}'),
        (1, b'{"type":"Results","is_final":true,"channel":{"alternatives":[{"transcript":"hello"}]}}'),
        (2, b"binary ignored"),
        (1, b'{"type":"Results","channel":{"alternatives":[{"transcript":"world"}]}}'),
        (1, b'{"type":"Metadata"}'),
    ]
    stream._stop_sent.set()
    ws = FakeWS(messages)
    stream._receive_loop(ws)
    assert stream._segments == ["hello", "world"]
    assert stream._done.is_set()
    assert stream._error is None
    assert ws.closed is True


def test_receive_loop_reports_stream_error(tmp_path):
    cfg = _cfg(tmp_path)
    stream = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    stream._receive_loop(FakeWS([(1, b'{"type":"Error","description":"rate limit"}')]))
    assert stream._error is not None
    assert "rate limit" in str(stream._error)


def test_receive_loop_unexpected_close_sets_error(tmp_path):
    cfg = _cfg(tmp_path)
    stream = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    stream._receive_loop(FakeWS([]))
    assert stream._error is not None
    assert "closed unexpectedly" in str(stream._error)


def test_finish_returns_clean_text_and_abort_errors(tmp_path):
    cfg = _cfg(tmp_path)
    stream = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    stream._segments.extend(["hello", "world"])
    stream._done.set()
    assert stream.finish(timeout=0.1) == "hello world"

    aborted = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    aborted.abort("cancelled")
    with pytest.raises(EngineError, match="cancelled"):
        aborted.finish(timeout=0.1)

    timed = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    timed._done.wait = lambda timeout: False
    with pytest.raises(EngineError, match="timed out"):
        timed.finish(timeout=0.1)


def test_stream_feed_ignores_aborted_or_finished(tmp_path):
    cfg = _cfg(tmp_path)
    stream = DeepgramStream(DeepgramEngine(cfg), "key", cfg)
    stream.feed(b"")
    stream.abort()
    while not stream._queue.empty():
        stream._queue.get_nowait()
    stream.feed(b"data")
    assert stream._queue.empty()


def test_deepgram_engine_streaming_gate(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["engine"]["deepgram"]["streaming"] = False
    engine = DeepgramEngine(cfg)
    assert engine.start_stream() is None

    cfg["engine"]["deepgram"]["streaming"] = True
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    cfg["engine"]["deepgram"]["api_key_file"] = str(tmp_path / "absent")
    engine = DeepgramEngine(cfg)
    assert engine.start_stream() is None

    monkeypatch.setenv("DEEPGRAM_API_KEY", "key")
    engine = DeepgramEngine(cfg)
    monkeypatch.setattr(deepgram, "uses_proxy_for_url", lambda scheme, host: True)
    assert engine.start_stream() is None

    monkeypatch.setattr(deepgram, "uses_proxy_for_url", lambda scheme, host: False)

    class FakeStream:
        def __init__(self, eng, key, c):
            self.started = False

        def start(self):
            self.started = True
            return self

    monkeypatch.setattr(deepgram, "DeepgramStream", FakeStream)
    stream = engine.start_stream()
    assert isinstance(stream, FakeStream)
    assert stream.started is True


def test_deepgram_transcribe_success_and_errors(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "key")
    engine = DeepgramEngine(cfg)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")

    class FakeHTTP:
        def __init__(self, result):
            self.result = result
            self.calls = []

        def request(self, method, path, headers, body):
            self.calls.append((method, path, headers, body))
            return self.result

    body = b'{"results":{"channels":[{"alternatives":[{"transcript":"hi there"}]}]}}'
    fake = FakeHTTP(HttpResult(200, body, {}))
    monkeypatch.setattr(engine, "http", lambda: fake)
    assert engine.transcribe(wav) == "hi there"
    assert fake.calls[0][0] == "POST"
    assert "/v1/listen?" in fake.calls[0][1]
    assert fake.calls[0][2]["Authorization"] == "Token key"

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(500, b"fail", {})))
    with pytest.raises(EngineError, match="HTTP 500"):
        engine.transcribe(wav)

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(200, b"not json", {})))
    with pytest.raises(EngineError, match="invalid JSON"):
        engine.transcribe(wav)

    monkeypatch.setattr(engine, "http", lambda: FakeHTTP(HttpResult(200, b"{}", {})))
    with pytest.raises(EngineError, match="unexpected Deepgram response"):
        engine.transcribe(wav)
