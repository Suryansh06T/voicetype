import pytest

from voicetype.engines import transcriber as transcriber_mod
from voicetype.engines.cloud import CloudEngine
from voicetype.config import load_config
from voicetype.errors import EngineError
from voicetype.engines.transcriber import Transcriber


def _cfg(tmp_path):
    cfg = load_config(tmp_path / "missing.toml")
    cfg["engine"]["primary"] = "deepgram"
    cfg["engine"]["fallback"] = ["whisper_cpp"]
    cfg["audio"]["vad_gate"] = False
    return cfg


def test_engine_chain_respects_force_and_dedupes(tmp_path):
    cfg = _cfg(tmp_path)
    transcriber = Transcriber(cfg)
    assert transcriber.engine_chain("openrouter") == ["openrouter"]
    assert transcriber.engine_chain() == ["deepgram", "whisper_cpp"]
    cfg["engine"]["fallback"] = ["deepgram", "whisper_cpp", "whisper_cpp"]
    assert transcriber.engine_chain() == ["deepgram", "whisper_cpp"]
    cfg["engine"]["fallback"] = "whisper_cpp"
    assert transcriber.engine_chain() == ["deepgram", "whisper_cpp"]


def test_has_speech_peak_gate_and_cloud_modes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["audio"]["vad_gate"] = True
    cfg["audio"]["silence_peak"] = 100
    cfg["audio"]["speech_peak"] = 4000
    transcriber = Transcriber(cfg)
    monkeypatch.setattr(transcriber_mod, "wav_peak", lambda path: 10)
    assert transcriber.has_speech(tmp_path / "a.wav", ["deepgram"]) is False

    monkeypatch.setattr(transcriber_mod, "wav_peak", lambda path: 5000)
    called = []
    monkeypatch.setattr(transcriber.whisper, "has_speech", lambda path: called.append(path) or True)
    assert transcriber.has_speech(tmp_path / "a.wav", ["deepgram"]) is True
    assert called == []

    cfg["audio"]["vad_gate_cloud"] = "never"
    assert transcriber.has_speech(tmp_path / "a.wav", ["deepgram"]) is True
    cfg["audio"]["vad_gate_cloud"] = "always"
    monkeypatch.setattr(transcriber_mod, "wav_peak", lambda path: 200)
    assert transcriber.has_speech(tmp_path / "a.wav", ["deepgram"]) is True
    assert len(called) == 1


def test_transcribe_with_fallback_success_and_fallback(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    transcriber = Transcriber(cfg)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "key")
    calls = []
    monkeypatch.setattr(transcriber.deepgram, "transcribe", lambda p: "cloud")
    monkeypatch.setattr(transcriber.whisper, "transcribe", lambda p: "local")
    assert transcriber.transcribe_with_fallback(tmp_path / "a.wav") == ("cloud", "deepgram", [])

    def fail(p):
        calls.append(p)
        raise EngineError("cloud down")

    monkeypatch.setattr(transcriber.deepgram, "transcribe", fail)
    text, engine, errors = transcriber.transcribe_with_fallback(tmp_path / "a.wav")
    assert (text, engine) == ("local", "whisper_cpp")
    assert any("cloud down" in e for e in errors)
    assert calls


def test_transcribe_no_engines_and_no_speech(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    transcriber = Transcriber(cfg)
    with pytest.raises(EngineError, match="no transcription engine available"):
        transcriber.transcribe_with_fallback(tmp_path / "a.wav", skip=("deepgram", "whisper_cpp"))

    cfg["audio"]["vad_gate"] = True
    monkeypatch.setattr(transcriber_mod, "wav_peak", lambda path: 0)
    assert transcriber.transcribe_with_fallback(tmp_path / "a.wav") == ("", None, [])


def test_transcribe_empty_cloud_uses_vad_and_stops(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["audio"]["vad_gate"] = False
    transcriber = Transcriber(cfg)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "key")
    monkeypatch.setattr(transcriber.deepgram, "transcribe", lambda p: "")
    monkeypatch.setattr(transcriber.whisper, "has_speech", lambda p: False)
    text, engine, errors = transcriber.transcribe_with_fallback(tmp_path / "a.wav")
    assert text == ""
    assert engine is None
    assert any("empty transcript" in e for e in errors)


def test_transcribe_cloud_not_configured_and_unknown_engine(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["engine"]["fallback_enabled"] = False
    cfg["audio"]["vad_gate"] = False
    transcriber = Transcriber(cfg)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    cfg["engine"]["deepgram"]["api_key_file"] = str(tmp_path / "absent")
    with pytest.raises(EngineError, match="API key not set"):
        transcriber.transcribe_with_fallback(tmp_path / "a.wav")

    monkeypatch.setattr(transcriber, "engine_chain", lambda force=None: ["nope"])
    with pytest.raises(EngineError, match="unknown engine"):
        transcriber.transcribe_with_fallback(tmp_path / "a.wav")


def test_warm_and_close_cloud_engines(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    transcriber = Transcriber(cfg)

    class StubCloud(CloudEngine):
        SECTION = "deepgram"
        LABEL = "Stub"

        def __init__(self, cfg):
            super().__init__(cfg)
            self.events = []

        def warm(self):
            self.events.append("warm")

        def close(self):
            self.events.append("close")

    stub = StubCloud(cfg)
    transcriber.engines["deepgram"] = stub
    transcriber.warm()
    transcriber.close()
    assert stub.events == ["warm", "close"]
