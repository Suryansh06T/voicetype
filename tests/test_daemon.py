import json
import types
from pathlib import Path

import pytest

from voicetype import daemon as daemon_mod
from voicetype import daemon_status as daemon_status_mod
from voicetype import daemon_server as daemon_server_mod
from voicetype import daemon_processing as daemon_processing_mod
from voicetype import daemon_recording as daemon_recording_mod
from voicetype.daemon_status import DaemonStatus
from voicetype.config import load_config
from voicetype.daemon import Daemon
from voicetype.errors import EngineError


def _cfg(tmp_path):
    cfg = load_config(tmp_path / "missing.toml")
    cfg["audio"]["vad_gate"] = False
    return cfg


def _daemon(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(daemon_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(daemon_status_mod, "atomic_write_json", lambda path, data: None)
    monkeypatch.setattr(daemon_status_mod, "signal_waybar", lambda cfg: None)
    monkeypatch.setattr(daemon_status_mod, "notify", lambda *a, **k: None)
    return Daemon(), cfg


def test_snapshot_and_engine_flags(tmp_path, monkeypatch):
    d, _cfg_obj = _daemon(tmp_path, monkeypatch)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k")
    snapshot = d.snapshot()
    assert snapshot["state"] == "idle"
    assert snapshot["primary"] == "deepgram"
    assert snapshot["deepgram_configured"] is True
    assert snapshot["primary_label"] == "Deepgram"

    d.set_state("recording", last_engine="deepgram", last_chars=4)
    assert d.status.state == "recording"
    assert d.status.started_at is None
    d.set_state("idle")
    assert d.status.state == "idle"


def test_handle_commands(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(d.transcriber.deepgram, "reset", lambda: setattr(d.transcriber.deepgram, "cooldown_until", 0.0))
    assert d.handle("status")["snapshot"]["state"] == "idle"
    assert d.handle("reset-engine") == {"ok": True}
    assert d.handle("shutdown") == {"ok": True}
    assert d._rt.shutdown.is_set()
    result = d.handle("bogus")
    assert result["ok"] is False
    assert "unknown command" in result["error"]


def test_start_recording_and_cancel(tmp_path, monkeypatch):
    d, cfg = _daemon(tmp_path, monkeypatch)
    cfg["engine"]["primary"] = "whisper_cpp"
    states = []
    monkeypatch.setattr(d, "write_state", lambda: states.append(d.status.state))

    started = {}

    class FakeRecorder:
        fallback_used = True
        fallback_reason = "using mic"
        target_device = "alsa_input.mic"

        def start(self, sink=None):
            started["sink"] = sink
            return 7

        def cancel_capture(self, gen=None):
            started["cancelled"] = gen

    d.recorder = FakeRecorder()
    monkeypatch.setattr(daemon_recording_mod, "notify", lambda *a, **k: None)
    result = d.start_recording()
    assert result == {"ok": True, "state": "recording"}
    assert d.status.state == "recording"
    assert "recording" in states
    d._rt.timer.cancel()
    d.cancel_session()
    assert d.status.state == "idle"
    assert started.get("cancelled") is None


def test_stop_recording_too_short(tmp_path, monkeypatch):
    d, cfg = _daemon(tmp_path, monkeypatch)
    cfg["engine"]["primary"] = "whisper_cpp"
    monkeypatch.setattr(d, "write_state", lambda: None)

    class FakeRecorder:
        fallback_used = False
        fallback_reason = ""
        target_device = ""

        def start(self, sink=None):
            return 1

        def stop(self):
            return Path("/tmp/x.wav"), 0.1

        def cancel_capture(self, gen=None):
            return None

    d.recorder = FakeRecorder()
    monkeypatch.setattr(daemon_processing_mod, "RAW_PATH", tmp_path / "rec.raw")
    monkeypatch.setattr(daemon_processing_mod, "WAV_PATH", tmp_path / "rec.wav")
    d.start_recording()
    d._rt.timer.cancel()
    result = d.stop_recording()
    assert result["state"] == "idle"
    assert result["note"] == "too short"


def test_stop_recording_starts_worker(tmp_path, monkeypatch):
    d, cfg = _daemon(tmp_path, monkeypatch)
    cfg["engine"]["primary"] = "whisper_cpp"
    monkeypatch.setattr(d, "write_state", lambda: None)
    processed = []

    class FakeRecorder:
        fallback_used = False
        fallback_reason = ""
        target_device = ""

        def start(self, sink=None):
            return 2

        def stop(self):
            return Path("/tmp/x.wav"), 1.5

        def cancel_capture(self, gen=None):
            return None

    class ImmediateThread:
        def __init__(self, target, args, daemon=None):
            self.target = target
            self.args = args

        def start(self):
            processed.append(self.args)

    import threading as real_threading

    d.recorder = FakeRecorder()
    monkeypatch.setattr(d, "_process", lambda *a: processed.append(a))
    monkeypatch.setattr(
        daemon_recording_mod,
        "threading",
        types.SimpleNamespace(Thread=ImmediateThread, Timer=real_threading.Timer),
    )
    d.start_recording()
    d._rt.timer.cancel()
    result = d.stop_recording()
    assert result["state"] == "transcribing"
    assert processed


def test_run_transcription_stream_success_and_fallback(tmp_path, monkeypatch):
    d, cfg = _daemon(tmp_path, monkeypatch)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")

    class Stream:
        def __init__(self, text=None, fail=None, aborted=False):
            self.text = text
            self.fail = fail
            self.abort_called = False

        def finish(self, timeout=None):
            if self.fail:
                raise self.fail
            return self.text

        def abort(self):
            self.abort_called = True

    class DeepgramStub:
        timeout = 1

        def __init__(self):
            self.events = []

        def mark_success(self):
            self.events.append("success")

        def mark_failure(self, reason):
            self.events.append(("failure", str(reason)))

    d.transcriber = types.SimpleNamespace(
        deepgram=DeepgramStub(),
        whisper=types.SimpleNamespace(has_speech=lambda p: True),
        transcribe_with_fallback=lambda p, skip=(): ("local", "whisper_cpp", ["err"]),
        has_speech=lambda p, chain: True,
    )
    stream = Stream(text="hello")
    assert d._run_transcription(wav, stream) == ("hello", "deepgram", [])
    assert stream.abort_called is True
    assert "success" in d.transcriber.deepgram.events

    failing = Stream(fail=EngineError("network", cooldown=True))
    text, engine, errors = d._run_transcription(wav, failing)
    assert (text, engine) == ("local", "whisper_cpp")
    assert any("network" in e for e in errors)
    assert any(isinstance(e, tuple) for e in d.transcriber.deepgram.events)

    d.transcriber.has_speech = lambda p, chain: False
    empty = Stream(text="")
    text, engine, errors = d._run_transcription(wav, empty)
    assert (text, engine) == ("", "deepgram")
    assert errors == []


def test_run_transcription_surfaces_combined_errors(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    wav = tmp_path / "a.wav"

    class Stream:
        def finish(self, timeout=None):
            raise EngineError("stream fail")

        def abort(self):
            return None

    def fail_transcribe(wav_path, skip=()):
        raise EngineError("all failed")

    d.transcriber = types.SimpleNamespace(
        deepgram=types.SimpleNamespace(mark_failure=lambda e: None, timeout=1),
        whisper=types.SimpleNamespace(has_speech=lambda p: True),
        transcribe_with_fallback=fail_transcribe,
        has_speech=lambda p, chain: True,
    )
    with pytest.raises(EngineError) as excinfo:
        d._run_transcription(wav, Stream())
    assert "stream fail" in str(excinfo.value)
    assert "all failed" in str(excinfo.value)


def test_process_pipeline_types_text(tmp_path, monkeypatch):
    d, cfg = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(d, "write_state", lambda: None)
    monkeypatch.setattr(d, "_run_transcription", lambda wav, stream: ("hello", "deepgram", []))
    monkeypatch.setattr(daemon_processing_mod, "cleanup_audio", lambda: None)
    typed = []
    monkeypatch.setattr(daemon_processing_mod, "type_text", lambda text, cfg: typed.append(text))
    monkeypatch.setattr(daemon_recording_mod, "notify", lambda *a, **k: None)
    d._process(0, tmp_path / "a.wav", 1.0, 0.0)
    assert d.status.last_engine == "deepgram"
    assert d.status.last_chars == 5
    assert typed == ["hello"]
    assert d.status.state == "idle"

    # Cancelled session is dropped without typing.
    d._rt.session = 2
    d._process(0, tmp_path / "a.wav", 1.0, 0.0)
    assert typed == ["hello"]


def test_process_error_and_empty_paths(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(d, "write_state", lambda: None)
    monkeypatch.setattr(daemon_recording_mod, "notify", lambda *a, **k: None)
    monkeypatch.setattr(daemon_processing_mod, "cleanup_audio", lambda: None)
    monkeypatch.setattr(d, "_run_transcription", lambda wav, stream: (_ for _ in ()).throw(RuntimeError("boom")))
    d._process(0, tmp_path / "a.wav", 1.0, 0.0)
    assert d.status.state == "error"
    assert "boom" in d.status.last_error

    monkeypatch.setattr(d, "_run_transcription", lambda wav, stream: ("", None, []))
    d._process(0, tmp_path / "a.wav", 1.0, 0.0)
    assert d.status.state == "idle"
    assert d.status.last_chars == 0


def test_output_encoding_error_path(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(d, "write_state", lambda: None)
    monkeypatch.setattr(daemon_recording_mod, "notify", lambda *a, **k: None)
    monkeypatch.setattr(daemon_processing_mod, "cleanup_audio", lambda: None)
    monkeypatch.setattr(d, "_run_transcription", lambda wav, stream: ("hello", "deepgram", []))
    monkeypatch.setattr(daemon_processing_mod, "type_text", lambda text, cfg: (_ for _ in ()).throw(RuntimeError("no wtype")))
    d._process(0, tmp_path / "a.wav", 1.0, 0.0)
    assert d.status.state == "error"
    assert "Typing failed" in d.status.last_error


def test_handle_connection_invalid_and_valid(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(d, "handle", lambda cmd: {"ok": True, "cmd": cmd})

    class Conn:
        def __init__(self, data):
            self.data = data
            self.sent = b""
            self.closed = False

        def settimeout(self, timeout):
            return None

        def recv(self, n):
            chunk, self.data = self.data[:n], self.data[n:]
            return chunk

        def sendall(self, data):
            self.sent += data

        def close(self):
            self.closed = True

    bad = Conn(b"{bad json}\n")
    daemon_server_mod.handle_connection(d, bad)
    assert json.loads(bad.sent) == {"ok": False, "error": "invalid JSON"}
    assert bad.closed is True

    good = Conn(b'{"cmd":"status"}\n')
    daemon_server_mod.handle_connection(d, good)
    assert json.loads(good.sent) == {"ok": True, "cmd": "status"}


def test_acquire_lock_and_shutdown(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    for name in ("LOCK_PATH", "PID_PATH", "SOCKET_PATH", "STATE_PATH"):
        monkeypatch.setattr(daemon_server_mod, name, tmp_path / name.lower())
    monkeypatch.setattr(daemon_server_mod, "ensure_dirs", lambda: None)
    assert daemon_server_mod.acquire_lock(d._rt) is True
    other, _ = _daemon(tmp_path, monkeypatch)
    assert daemon_server_mod.acquire_lock(other._rt) is False
    d.shutdown()
    assert d._rt.lock_fh is None
    assert d._rt.shutdown.is_set()


def test_cleanup_audio_removes_files(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    raw = tmp_path / "a.raw"
    wav = tmp_path / "a.wav"
    raw.write_bytes(b"x")
    wav.write_bytes(b"y")
    monkeypatch.setattr(daemon_processing_mod, "RAW_PATH", raw)
    monkeypatch.setattr(daemon_processing_mod, "WAV_PATH", wav)
    daemon_processing_mod.cleanup_audio()
    assert not raw.exists() and not wav.exists()


def test_notification_throttling(tmp_path, monkeypatch):
    from voicetype import daemon_status as ds
    cfg = _cfg(tmp_path)
    cfg["ui"]["fallback_notify_seconds"] = 300
    notifications = []
    monkeypatch.setattr(ds, "notify", lambda *a, **k: notifications.append(a))
    status = DaemonStatus()
    recorder = types.SimpleNamespace(fallback_reason="headset off")
    status.notify_mic_fallback(cfg, recorder)
    status.notify_mic_fallback(cfg, recorder)
    assert len(notifications) == 1
    status.maybe_notify_fallback(cfg, ["Deepgram: network"], "whisper_cpp")
    status.maybe_notify_fallback(cfg, ["Deepgram: network"], "whisper_cpp")
    assert len(notifications) == 2
    status.maybe_notify_fallback(cfg, ["Deepgram: API key not set"], "whisper_cpp")
    assert len(notifications) == 2
    cfg["engine"]["primary"] = "whisper_cpp"
    status.notify_times["fallback"] = 0.0
    status.maybe_notify_fallback(cfg, ["whisper_cpp: error"], "whisper_cpp")
    assert len(notifications) == 2


def test_prepare_rejects_busy_states(tmp_path, monkeypatch):
    d, _ = _daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(d, "write_state", lambda: None)
    d.status.state = "preparing"
    assert d.start_recording() == {"ok": False, "error": "already preparing"}
    d.status.state = "transcribing"
    assert d.start_recording() == {"ok": False, "error": "busy transcribing"}
    d.status.state = "preparing"
    d._rt.prepare_cancel.clear()
    d.recorder = types.SimpleNamespace(cancel_capture=lambda gen=None: None)
    result = d.stop_recording()
    assert result["note"] == "cancelled before recording"
