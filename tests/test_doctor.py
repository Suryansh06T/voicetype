import argparse
from pathlib import Path

from voicetype import doctor
from voicetype.config import load_config
from voicetype.errors import EngineError


def _cfg(tmp_path):
    cfg = load_config(tmp_path / "missing.toml")
    cfg["audio"]["vad_gate"] = False
    return cfg


def test_checks_line(capsys):
    doctor._Checks.line("ok", "fine")
    assert "[ok] fine" in capsys.readouterr().out


def test_check_tools_reports_found_and_missing(monkeypatch, capsys):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("pw-record", "nc") else None)
    c = doctor._Checks()
    doctor._check_tools(c)
    out = capsys.readouterr().out
    assert "pw-record: /usr/bin/pw-record" in out
    assert "notify-send: missing" in out
    assert "hotkey transport: nc" in out


def test_check_whisper_ok_and_failure(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    model = tmp_path / "model.bin"
    model.write_bytes(b"m")
    binary = tmp_path / "whisper-cli"

    class FakeWhisper:
        def __init__(self, cfg):
            pass

        def binary(self):
            return str(binary)

        def model_path(self):
            return model

        def probe(self):
            return True, "Vulkan", 0.2

    monkeypatch.setattr(doctor, "WhisperCppEngine", FakeWhisper)
    cfg["engine"]["whisper_cpp"]["model"] = str(model)
    cfg["engine"]["whisper_cpp"]["vad_model"] = str(model)
    c = doctor._Checks()
    doctor._check_whisper(cfg, c)
    assert c.local_ready is True
    assert "local engine: Vulkan" in capsys.readouterr().out


def test_check_audio_and_capture_profile(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    cfg["audio"]["device"] = "alsa_input.mic"
    monkeypatch.setattr(
        doctor,
        "_run_text",
        lambda cmd, timeout: "Default Source: alsa_input.mic\n" if cmd == ["pactl", "info"] else "alsa_input.mic\n",
    )
    c = doctor._Checks()
    doctor._check_audio(cfg, c)
    doctor._check_capture_profile(cfg, c)
    out = capsys.readouterr().out
    assert "default source: alsa_input.mic" in out
    assert "audio device: alsa_input.mic" in out
    assert "capture profile: internal (alsa_input.mic)" in out


def test_check_audio_warns_for_bluez_default_and_errors(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(doctor, "_run_text", lambda cmd, timeout: "Default Source: bluez_input.X\n")
    c = doctor._Checks()
    doctor._check_audio(cfg, c)
    assert "pin audio.device" in capsys.readouterr().out

    monkeypatch.setattr(doctor, "_run_text", lambda cmd, timeout: (_ for _ in ()).throw(OSError("pactl missing")))
    c = doctor._Checks()
    doctor._check_audio(cfg, c)
    assert "pactl missing" in capsys.readouterr().out


def test_check_bluetooth_branches(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    cfg["audio"]["device"] = "bluez_input.AA_BB"
    c = doctor._Checks()
    monkeypatch.setattr(doctor, "find_card", lambda card: None)
    doctor._check_bluetooth(cfg, c)
    assert "not found" in capsys.readouterr().out

    monkeypatch.setattr(
        doctor,
        "find_card",
        lambda card: {"name": card, "active_profile": "a2dp-sink", "profiles": {"headset-head-unit": {}}},
    )
    monkeypatch.setattr(doctor, "bluetooth_source_names", lambda: ["bluez_input.AA_BB"])
    monkeypatch.setattr(doctor, "_run_text", lambda cmd, timeout: "bluez_input.AA_BB\n")
    doctor._check_bluetooth(cfg, c)
    out = capsys.readouterr().out
    assert "bluetooth: connected, active profile a2dp-sink" in out
    assert "bluetooth HFP: headset-head-unit" in out
    assert "internal fallback: not configured" in out

    cfg["audio"]["internal_device"] = "alsa_input.mic"
    doctor._check_bluetooth(cfg, c)
    assert "internal fallback: alsa_input.mic" in capsys.readouterr().out

    monkeypatch.setattr(doctor, "find_card", lambda card: None)
    doctor._check_bluetooth(cfg, c)
    assert "not found" in capsys.readouterr().out


def test_check_cloud_and_helpers(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)

    class FakeEngine:
        def __init__(self, cfg, configured=True, fail=False):
            self.ecfg = {"model": "m", "base_url": "u"}
            self._configured = configured
            self._fail = fail

        def configured(self):
            return self._configured

        def masked_key(self):
            return "set (…1234)"

        def transcribe(self, wav_path) -> str:
            if self._fail:
                raise EngineError("denied")
            return ""

    engines = {
        "deepgram": FakeEngine(cfg, True),
        "openrouter": FakeEngine(cfg, True, fail=True),
    }
    monkeypatch.setattr(doctor, "create_cloud_engine", lambda c, name: engines[name])
    monkeypatch.setattr(doctor, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(doctor, "write_silence_wav", lambda *a, **k: None)
    cfg["engine"]["primary"] = "whisper_cpp"
    c = doctor._Checks()
    ready = doctor._check_cloud(cfg, c, online=True)
    out = capsys.readouterr().out
    assert ready["deepgram"] is True
    assert ready["deepgram"] is True and ready["openrouter"] is False
    assert "Deepgram online: request accepted" in out
    assert c.online_failed is True


def test_process_environment_path_and_read_text(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_run_text", lambda cmd, timeout: "")
    assert doctor._process_environment_path("Hyprland") is None
    monkeypatch.setattr(doctor, "_run_text", lambda cmd, timeout: "1")
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"FOO=bar\0PATH=/usr/bin\0")
    assert doctor._process_environment_path("Hyprland") == "/usr/bin"

    missing = tmp_path / "missing"
    assert doctor._read_text(missing) is None

    path = tmp_path / "text"
    path.write_text("hello")
    assert doctor._read_text(path) == "hello"


def test_check_integrations_reports_config_state(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".config" / "waybar").mkdir(parents=True)
    (home / ".config" / "hypr").mkdir(parents=True)
    monkeypatch.setattr(doctor, "HOME", home)
    hypr_text = "bind = ALT, SPACE, exec, voicetype-trigger start\nexec-once = voicetype daemon\n"
    waybar_text = '"exec": "voicetype waybar"'
    monkeypatch.setattr(doctor, "_process_environment_path", lambda proc: None)
    c = doctor._Checks()
    doctor._check_integrations(c, hypr_text, waybar_text)
    out = capsys.readouterr().out
    assert "voicetype binds configured" in out
    assert "Hyprland not running" in out
    assert "waybar not running" in out

    monkeypatch.setattr(doctor, "_process_environment_path", lambda proc: "/usr/bin")
    monkeypatch.setattr(doctor.shutil, "which", lambda name, path=None: None)
    c = doctor._Checks()
    doctor._check_integrations(c, hypr_text, waybar_text)
    assert c.config_failed is True
    assert "not found in Hyprland PATH" in capsys.readouterr().out


def test_cmd_doctor_orchestrates_and_returns_status(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(doctor, "load_config", lambda: cfg)
    monkeypatch.setattr(doctor, "_check_tools", lambda c: None)
    monkeypatch.setattr(doctor, "_check_whisper", lambda cfg, c: setattr(c, "local_ready", True))
    monkeypatch.setattr(doctor, "_check_audio", lambda cfg, c: None)
    monkeypatch.setattr(doctor, "_check_capture_profile", lambda cfg, c: None)
    monkeypatch.setattr(doctor, "_check_bluetooth", lambda cfg, c: None)
    monkeypatch.setattr(doctor, "_check_cloud", lambda cfg, c, online: {"deepgram": True})
    monkeypatch.setattr(doctor, "_check_daemon", lambda c: None)
    monkeypatch.setattr(doctor, "_check_integrations", lambda c, h, w: None)
    monkeypatch.setattr(doctor, "_read_text", lambda p: "custom/voicetype")
    assert doctor.cmd_doctor(argparse.Namespace(online=False)) == 0
    out = capsys.readouterr().out
    assert "voicetype doctor" in out
    assert "waybar: custom/voicetype configured" in out

    monkeypatch.setattr(doctor, "_check_whisper", lambda cfg, c: None)
    monkeypatch.setattr(doctor, "_check_cloud", lambda cfg, c, online: {"deepgram": False})
    assert doctor.cmd_doctor(argparse.Namespace(online=False)) == 1

    monkeypatch.setattr(doctor, "_check_cloud", lambda cfg, c, online: {"deepgram": True})
    monkeypatch.setattr(doctor, "_check_daemon", lambda c: setattr(c, "config_failed", True))
    assert doctor.cmd_doctor(argparse.Namespace(online=False)) == 1
