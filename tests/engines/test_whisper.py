import types

from voicetype.engines import whisper
from voicetype.config import load_config
from voicetype.errors import EngineError
from voicetype.engines.whisper import WhisperCppEngine


def _cfg(tmp_path, monkeypatch):
    cfg = load_config(tmp_path / "missing.toml")
    monkeypatch.setenv("VOICETYPE_WHISPER_BIN", "")
    return cfg


def test_binary_and_available_resolution(tmp_path, monkeypatch):
    whisper_dir = tmp_path / "whisper"
    cfg = _cfg(tmp_path, monkeypatch)
    cfg["engine"]["whisper_cpp"]["model"] = str(tmp_path / "model.bin")
    engine = WhisperCppEngine(cfg)
    monkeypatch.setattr(whisper, "WHISPER_DIR", whisper_dir)
    monkeypatch.setattr(whisper.shutil, "which", lambda name: None)
    assert engine.binary() is None
    assert engine.available() is False

    local = whisper_dir / "bin" / "whisper-cli"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\n")
    model = tmp_path / "model.bin"
    model.write_bytes(b"model")
    assert engine.binary() == str(local)
    assert engine.model_path() == model
    assert engine.available() is True

    monkeypatch.setenv("VOICETYPE_WHISPER_BIN", str(local))
    assert engine.binary() == str(local)


def test_env_sets_library_path(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    engine = WhisperCppEngine(cfg)
    whisper_dir = tmp_path / "whisper"
    for sub in ("bin", "lib"):
        (whisper_dir / sub).mkdir(parents=True)
    monkeypatch.setattr(whisper, "WHISPER_DIR", whisper_dir)
    env = engine._env()
    assert str(whisper_dir / "bin") in env["LD_LIBRARY_PATH"]
    assert str(whisper_dir / "lib") in env["LD_LIBRARY_PATH"]


def test_has_speech_variants(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    whisper_dir = tmp_path / "whisper"
    binary = whisper_dir / "bin" / "whisper-vad-speech-segments"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"vad")
    cfg["engine"]["whisper_cpp"]["vad_model"] = str(vad_model)
    monkeypatch.setattr(whisper, "WHISPER_DIR", whisper_dir)
    engine = WhisperCppEngine(cfg)

    cfg["audio"]["vad_gate"] = False
    assert engine.has_speech(tmp_path / "a.wav") is True
    cfg["audio"]["vad_gate"] = True

    monkeypatch.setattr(
        whisper,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout="Detected 0 speech segments", stderr=""),
    )
    assert engine.has_speech(tmp_path / "a.wav") is False

    monkeypatch.setattr(
        whisper,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout="Detected 2 speech segments", stderr=""),
    )
    assert engine.has_speech(tmp_path / "a.wav") is True

    monkeypatch.setattr(
        whisper,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout="nothing", stderr=""),
    )
    assert engine.has_speech(tmp_path / "a.wav") is True

    def failing(*a, **k):
        raise OSError("missing")

    monkeypatch.setattr(whisper, "run", failing)
    assert engine.has_speech(tmp_path / "a.wav") is True


def test_probe_reports_backend_and_failure(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    engine = WhisperCppEngine(cfg)
    monkeypatch.setattr(whisper, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(whisper, "write_silence_wav", lambda *a, **k: None)
    monkeypatch.setattr(whisper, "ensure_dirs", lambda: None)
    monkeypatch.setattr(engine, "_run", lambda *a, **k: ("", "vulkan enabled", False))
    ok, backend, elapsed = engine.probe()
    assert ok is True
    assert backend == "Vulkan"
    assert elapsed >= 0

    monkeypatch.setattr(engine, "_run", lambda *a, **k: (_ for _ in ()).throw(EngineError("bad")))
    ok, backend, _ = engine.probe()
    assert ok is False
    assert "bad" in backend


def test_transcribe_delegates_to_run(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    engine = WhisperCppEngine(cfg)
    monkeypatch.setattr(engine, "_run", lambda *a, **k: ("clean text", "", False))
    assert engine.transcribe(tmp_path / "a.wav") == "clean text"


def test_cancel_terminates_running_process():
    cfg = load_config()
    engine = WhisperCppEngine(cfg)

    class Proc:
        def __init__(self):
            self.terminated = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

    proc = Proc()
    engine._proc = proc
    engine.cancel_current()
    assert proc.terminated is True
