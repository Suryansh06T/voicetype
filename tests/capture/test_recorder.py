import io
import types

import pytest

from voicetype.capture import recorder
from voicetype.config import load_config
from voicetype.errors import EngineError
from voicetype.capture.recorder import Recorder


def _cfg(tmp_path):
    cfg = load_config(tmp_path / "missing.toml")
    cfg["audio"]["vad_gate"] = False
    return cfg


def test_available_checks_pw_record(monkeypatch):
    rec = Recorder(load_config())
    monkeypatch.setattr(recorder.shutil, "which", lambda name: "/usr/bin/pw-record")
    assert rec.available() is True
    monkeypatch.setattr(recorder.shutil, "which", lambda name: None)
    assert rec.available() is False


def test_default_internal_source_parses_pactl(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = Recorder(cfg)
    monkeypatch.setattr(
        recorder,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            stdout="Default Source: bluez_input.X\nDefault Source: alsa_input.mic\n"
        ),
    )
    assert rec.default_internal_source() == "alsa_input.mic"

    monkeypatch.setattr(recorder, "run", lambda *a, **k: types.SimpleNamespace(stdout=""))
    assert rec.default_internal_source() == ""


def test_resolve_internal_device_prefers_configured(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["audio"]["internal_device"] = "alsa_input.explicit"
    rec = Recorder(cfg)
    monkeypatch.setattr(recorder, "bluetooth_source_names", lambda: ["alsa_input.explicit", "bluez_input.X"])
    assert rec.resolve_internal_device() == "alsa_input.explicit"

    cfg["audio"]["internal_device"] = "missing"
    monkeypatch.setattr(rec, "default_internal_source", lambda: "alsa_input.default")
    monkeypatch.setattr(recorder, "bluetooth_source_names", lambda: ["alsa_input.default"])
    assert rec.resolve_internal_device() == "alsa_input.default"


def test_prepare_device_non_bluetooth_is_noop(tmp_path):
    cfg = _cfg(tmp_path)
    rec = Recorder(cfg)
    rec._prepare_device(None)
    assert rec.target_device == ""
    assert rec.fallback_used is False


def test_prepare_device_falls_back_when_headset_disconnected(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["audio"]["device"] = "bluez_input.AA:BB"
    rec = Recorder(cfg)
    monkeypatch.setattr("voicetype.capture.bluetooth_session.find_card", lambda card: None)
    monkeypatch.setattr(rec, "resolve_internal_device", lambda: "alsa_input.mic")
    rec._prepare_device(None)
    assert rec.fallback_used is True
    assert rec.target_device == "alsa_input.mic"
    assert "not connected" in rec.fallback_reason


def test_prepare_device_without_internal_fallback_raises(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["audio"]["device"] = "bluez_input.AA:BB"
    cfg["audio"]["bluetooth_fallback_internal"] = False
    rec = Recorder(cfg)
    monkeypatch.setattr("voicetype.capture.bluetooth_session.find_card", lambda card: None)
    with pytest.raises(EngineError, match="Bluetooth mic unavailable"):
        rec._prepare_device(None)


def test_start_failure_cleans_up(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = Recorder(cfg)
    monkeypatch.setattr(recorder, "RAW_PATH", tmp_path / "rec.raw")
    monkeypatch.setattr(recorder, "WAV_PATH", tmp_path / "rec.wav")
    monkeypatch.setattr(recorder, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(recorder, "ensure_dirs", lambda: None)
    monkeypatch.setattr(rec, "_prepare_device", lambda gen: None)
    monkeypatch.setattr(recorder, "popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no pw-record")))
    with pytest.raises(OSError, match="no pw-record"):
        rec.start()
    assert rec._state.starting is False
    assert rec._state.proc is None


def test_stop_encodes_wav_and_restores(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = Recorder(cfg)
    raw_path = tmp_path / "rec.raw"
    wav_path = tmp_path / "rec.wav"
    raw_path.write_bytes(b"\x00\x00" * 100)
    monkeypatch.setattr(recorder, "RAW_PATH", raw_path)
    monkeypatch.setattr(recorder, "WAV_PATH", wav_path)
    monkeypatch.setattr(recorder, "raw_to_wav", lambda r, w, rate, channels: 1.25)
    restored = []
    monkeypatch.setattr(rec._bt, "start_restore", lambda: restored.append(True))

    class Proc:
        def poll(self):
            return None

        def send_signal(self, sig):
            self.sig = sig

        def wait(self, timeout=None):
            return 0

    rec._state.proc = Proc()
    rec._state.raw_fh = io.BytesIO()
    rec._state.err_fh = io.BytesIO()
    path, duration = rec.stop()
    assert path == wav_path
    assert duration == 1.25
    assert restored == [True]
    assert rec._state.proc is None


def test_stop_without_recording_raises(tmp_path):
    rec = Recorder(_cfg(tmp_path))
    with pytest.raises(EngineError, match="not recording"):
        rec.stop()


def test_error_text_and_close_files(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = Recorder(cfg)
    monkeypatch.setattr(recorder, "RUNTIME_DIR", tmp_path)
    (tmp_path / "recorder.err").write_text("line one\nline two\nline three\nline four\n")
    rec._state.err_fh = io.BytesIO()
    text = rec._error_text()
    assert "line four" in text
    assert "line one" not in text

    closed = []

    class FH:
        def close(self):
            closed.append(True)

    rec._state.raw_fh = FH()
    rec._state.err_fh = FH()
    rec._close_files()
    assert len(closed) == 2
    assert rec._state.raw_fh is None and rec._state.err_fh is None


def test_cancel_capture_removes_files(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    rec = Recorder(cfg)
    raw_path = tmp_path / "rec.raw"
    wav_path = tmp_path / "rec.wav"
    raw_path.write_bytes(b"x")
    wav_path.write_bytes(b"y")
    monkeypatch.setattr(recorder, "RAW_PATH", raw_path)
    monkeypatch.setattr(recorder, "WAV_PATH", wav_path)
    rec.cancel_capture()
    assert not raw_path.exists()
    assert not wav_path.exists()
