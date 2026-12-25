import argparse
import json
from pathlib import Path

import pytest

from voicetype import cli
from voicetype import config
from voicetype.settings import config_edit
from voicetype.settings import settings_cli
from voicetype.capture.bluetooth import BluetoothProfileError
from voicetype.errors import EngineError


def _cfg(tmp_path):
    cfg = config.load_config(tmp_path / "missing.toml")
    cfg["engine"]["deepgram"]["api_key_file"] = str(tmp_path / "deepgram.key")
    cfg["engine"]["openrouter"]["api_key_file"] = str(tmp_path / "openrouter.key")
    return cfg


def test_toml_value_and_replace_preserve_comments():
    assert config_edit.toml_value(True) == "true"
    assert config_edit.toml_value(False) == "false"
    assert config_edit.toml_value(3) == "3"
    assert config_edit.toml_value(1.5) == "1.5"
    assert config_edit.toml_value('a"b\\c') == '"a\\"b\\\\c"'

    text = '# top\n[engine]\nprimary = "deepgram" # keep me\n\n[ui]\nwaybar_signal = 8\n'
    updated = config_edit.replace_config_value(text, "engine", "primary", "openrouter")
    assert 'primary = "openrouter" # keep me' in updated
    assert "# top" in updated

    commented_header = config_edit.replace_config_value(
        '[audio] # daily profile\ndevice = ""\n', "audio", "device", "alsa"
    )
    assert commented_header == '[audio] # daily profile\ndevice = "alsa"\n'

    inserted = config_edit.replace_config_value(text, "engine", "fallback_enabled", False)
    assert "fallback_enabled = false" in inserted
    assert inserted.index("fallback_enabled") < inserted.index("[ui]")

    added_section = config_edit.replace_config_value("[ui]\nx = 1\n", "http", "prefer_ipv4", True)
    assert "[http]\nprefer_ipv4 = true\n" in added_section
    assert config_edit.replace_config_value("", "engine", "primary", "deepgram") == '[engine]\nprimary = "deepgram"\n'
    assert config_edit.set_primary_in_config(text, "deepgram") == text


def test_build_parser_and_main_dispatch(monkeypatch, capsys):
    parser = cli.build_parser()
    assert parser.prog == "voicetype"
    assert parser.parse_args(["start"]).command == "start"
    assert parser.parse_args(["status", "--json"]).json is True
    assert parser.parse_args([]).command is None

    monkeypatch.setattr(cli, "cmd_control", lambda cmd: 3)
    assert cli.main(["start"]) == 3
    assert cli.main([]) == 0
    assert "usage:" in capsys.readouterr().out


def test_cmd_control_success_retry_and_failure(monkeypatch, capsys):
    responses = iter([{"ok": False, "error": "not recording", "code": "not_recording"}, {"ok": True, "state": "idle"}])
    monkeypatch.setattr(cli, "send_command", lambda cmd: next(responses))
    assert cli.cmd_control("stop") == 0
    assert '"ok": true' in capsys.readouterr().out

    monkeypatch.setattr(cli, "send_command", lambda cmd: {"ok": False, "error": "bad"})
    assert cli.cmd_control("start") == 1
    assert "bad" in capsys.readouterr().err

    monkeypatch.setattr(cli, "send_command", lambda cmd: (_ for _ in ()).throw(RuntimeError("offline")))
    assert cli.cmd_control("start") == 1
    assert "offline" in capsys.readouterr().err


def test_cmd_release_and_claim(monkeypatch, capsys):
    cfg = _cfg(Path("/tmp"))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "release_bluetooth", lambda cfg, mode: {"ok": True, "released": mode})
    assert cli.cmd_release(argparse.Namespace(mode="off")) == 0
    assert '"released": "off"' in capsys.readouterr().out

    monkeypatch.setattr(
        cli, "release_bluetooth", lambda cfg, mode: (_ for _ in ()).throw(BluetoothProfileError("nope"))
    )
    assert cli.cmd_release(argparse.Namespace(mode="off")) == 1
    assert "nope" in capsys.readouterr().err

    monkeypatch.setattr(cli, "claim_bluetooth", lambda cfg: {"ok": True, "claimed": True})
    assert cli.cmd_claim(argparse.Namespace()) == 0
    assert '"claimed": true' in capsys.readouterr().out

    monkeypatch.setattr(cli, "claim_bluetooth", lambda cfg: (_ for _ in ()).throw(EngineError("fail")))
    assert cli.cmd_claim(argparse.Namespace()) == 1


def test_cmd_test_and_transcribe(monkeypatch, capsys, tmp_path):
    cfg = _cfg(tmp_path)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "RAW_PATH", tmp_path / "raw")
    monkeypatch.setattr(cli, "WAV_PATH", wav)
    monkeypatch.setattr(cli, "record_for", lambda seconds, cfg: wav)

    class FakeTranscriber:
        def __init__(self, cfg):
            self.closed = False

        def transcribe_with_fallback(self, wav_path, force=None, skip=()):
            return "hello", "deepgram", ["warn"]

        def close(self):
            self.closed = True

    monkeypatch.setattr(cli, "Transcriber", FakeTranscriber)
    assert cli.cmd_test(argparse.Namespace(seconds=1.0, engine=None)) == 0
    out = capsys.readouterr()
    assert "engine: Deepgram" in out.out
    assert "fallback errors: warn" in out.err

    wav.write_bytes(b"x")
    assert cli.cmd_transcribe(argparse.Namespace(file=str(wav), engine="deepgram")) == 0
    assert "hello" in capsys.readouterr().out

    assert cli.cmd_transcribe(argparse.Namespace(file=str(tmp_path / "missing.wav"), engine=None)) == 1
    assert "file not found" in capsys.readouterr().err

    monkeypatch.setattr(cli, "record_for", lambda seconds, cfg: (_ for _ in ()).throw(EngineError("mic fail")))
    assert cli.cmd_test(argparse.Namespace(seconds=1.0, engine=None)) == 1
    assert "recording failed" in capsys.readouterr().err

    class FailingTranscriber(FakeTranscriber):
        def transcribe_with_fallback(self, wav_path, force=None, skip=()):
            raise EngineError("boom")

    monkeypatch.setattr(cli, "Transcriber", FailingTranscriber)
    monkeypatch.setattr(cli, "record_for", lambda seconds, cfg: wav)
    assert cli.cmd_test(argparse.Namespace(seconds=1.0, engine=None)) == 1
    assert "transcription failed" in capsys.readouterr().err


def test_cmd_status_offline_and_running(monkeypatch, capsys):
    monkeypatch.setattr(cli, "daemon_alive", lambda: False)
    assert cli.cmd_status(argparse.Namespace(json=True)) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "offline"
    assert cli.cmd_status(argparse.Namespace(json=False)) == 0
    assert "daemon: not running" in capsys.readouterr().out

    monkeypatch.setattr(cli, "daemon_alive", lambda: True)
    monkeypatch.setattr(cli, "read_state", lambda: None)
    assert cli.cmd_status(argparse.Namespace(json=True)) == 1
    assert "state is unavailable" in capsys.readouterr().err

    monkeypatch.setattr(cli, "read_state", lambda: {"state": "idle", "pid": 1})
    monkeypatch.setattr(cli, "status_text", lambda state: "rendered")
    assert cli.cmd_status(argparse.Namespace(json=False)) == 0
    assert "rendered" in capsys.readouterr().out


def test_cmd_waybar_uses_payload(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("bad config")))
    monkeypatch.setattr(cli, "waybar_payload", lambda: {"text": "x", "class": "idle"})
    assert cli.cmd_waybar(argparse.Namespace()) == 0
    assert json.loads(capsys.readouterr().out) == {"text": "x", "class": "idle"}


def test_cmd_key_status_set_clear(monkeypatch, tmp_path, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(settings_cli, "load_config", lambda: cfg)
    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    monkeypatch.setattr(settings_cli, "send_command", lambda *a, **k: {"ok": True})
    monkeypatch.setenv("DEEPGRAM_API_KEY", "")

    assert settings_cli.cmd_key(argparse.Namespace(action="status", engine=None)) == 0
    out = capsys.readouterr().out
    assert "Deepgram key: not set" in out
    assert "env override: DEEPGRAM_API_KEY" in out

    answers = iter(["secretkey"])
    monkeypatch.setattr(settings_cli.getpass, "getpass", lambda prompt: next(answers))
    assert settings_cli.cmd_key(argparse.Namespace(action="set", engine="deepgram")) == 0
    key_file = tmp_path / "deepgram.key"
    assert key_file.read_text() == "secretkey\n"
    assert key_file.stat().st_mode & 0o777 == 0o600

    assert settings_cli.cmd_key(argparse.Namespace(action="clear", engine="deepgram")) == 0
    assert not key_file.exists()

    monkeypatch.setattr(settings_cli.getpass, "getpass", lambda prompt: "")
    assert settings_cli.cmd_key(argparse.Namespace(action="set", engine="deepgram")) == 1

    monkeypatch.setattr(settings_cli.getpass, "getpass", lambda prompt: (_ for _ in ()).throw(EOFError()))
    assert settings_cli.cmd_key(argparse.Namespace(action="set", engine="deepgram")) == 1

    assert settings_cli.cmd_key(argparse.Namespace(action="bogus", engine="deepgram")) == 1


def test_key_engine_and_key_file_helpers(tmp_path):
    cfg = _cfg(tmp_path)
    assert settings_cli._key_engine(cfg, "deepgram").label == "Deepgram"
    assert settings_cli._key_engine(cfg, "openrouter").label == "OpenRouter"
    with pytest.raises(ValueError):
        settings_cli._key_engine(cfg, "whisper_cpp")
    assert settings_cli._key_file(cfg, "deepgram") == tmp_path / "deepgram.key"
    cfg["engine"]["openrouter"]["api_key_file"] = "~/openrouter.key"
    assert settings_cli._key_file(cfg, "openrouter").name == "openrouter.key"


def test_cmd_engine_show_and_switch(monkeypatch, tmp_path, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(settings_cli, "load_config", lambda: cfg)
    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "")

    assert settings_cli.cmd_engine(argparse.Namespace(engine=None)) == 0
    assert "primary: Deepgram (no key)" in capsys.readouterr().out

    assert settings_cli.cmd_engine(argparse.Namespace(engine="bogus")) == 1
    assert "unknown engine" in capsys.readouterr().err

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[engine]\nprimary = "deepgram" # comment\n')
    monkeypatch.setattr(settings_cli, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(settings_cli, "restart_daemon", lambda: 0)
    assert settings_cli.cmd_engine(argparse.Namespace(engine="openrouter")) == 0
    assert 'primary = "openrouter" # comment' in cfg_path.read_text()
    out = capsys.readouterr()
    assert "primary = openrouter" in out.out
    assert "warning" in out.err


def test_cmd_mic_listing_and_profiles(monkeypatch, tmp_path, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(settings_cli, "load_config", lambda: cfg)
    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    monkeypatch.setattr(settings_cli, "restart_daemon", lambda: 0)

    assert settings_cli.cmd_mic(argparse.Namespace(target=None)) == 0
    assert "capture: default" in capsys.readouterr().out

    assert settings_cli.cmd_mic(argparse.Namespace(target="bogus")) == 1
    assert "unknown mic profile" in capsys.readouterr().err

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[audio]\ndevice = ""\n')
    monkeypatch.setattr(settings_cli, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(settings_cli, "_find_internal_source", lambda c: "alsa_input.mic")
    monkeypatch.setattr(settings_cli, "_find_headset_source", lambda c: "bluez_input.AA")
    assert settings_cli.cmd_mic(argparse.Namespace(target="internal")) == 0
    text = cfg_path.read_text()
    assert 'device = "alsa_input.mic"' in text
    assert "bluetooth_switch = false" in text
    assert 'vad_gate_cloud = "always"' in text

    monkeypatch.setattr(settings_cli, "_find_internal_source", lambda c: "")
    assert settings_cli.cmd_mic(argparse.Namespace(target="internal")) == 1

    cfg["audio"]["headset_device"] = "bluez_input.AA"
    assert settings_cli.cmd_mic(argparse.Namespace(target="headset")) == 0
    assert 'device = "bluez_input.AA"' in cfg_path.read_text()

    monkeypatch.setattr(settings_cli, "_find_headset_source", lambda c: "")
    assert settings_cli.cmd_mic(argparse.Namespace(target="headset")) == 1


def test_find_sources(monkeypatch, tmp_path):
    monkeypatch.setattr(settings_cli, "bluetooth_source_names", lambda: ["alsa_input.mic", "bluez_input.AA"])

    class FakeRecorder:
        def __init__(self, cfg):
            pass

        def resolve_internal_device(self):
            return ""

        def default_internal_source(self):
            return "alsa_input.mic"

    monkeypatch.setattr(settings_cli, "Recorder", FakeRecorder)
    cfg = _cfg(tmp_path)
    assert settings_cli._find_internal_source(cfg) == "alsa_input.mic"
    cfg["audio"]["headset_device"] = "bluez_input.AA"
    assert settings_cli._find_headset_source(cfg) == "bluez_input.AA"
    cfg["audio"]["headset_device"] = ""
    assert settings_cli._find_headset_source(cfg) == "bluez_input.AA"
    monkeypatch.setattr(settings_cli, "bluetooth_source_names", lambda: [])
    assert settings_cli._find_headset_source(cfg) == ""


def test_cmd_daemon_replace_and_restart(monkeypatch, capsys):
    monkeypatch.setattr(cli, "send_command", lambda *a, **k: {"ok": True})
    exited = []
    monkeypatch.setattr(cli, "wait_for_daemon_exit", lambda timeout: exited.append(timeout) or True)

    class FakeDaemon:
        def run(self):
            exited.append("ran")
            return 0

    monkeypatch.setattr(cli, "Daemon", FakeDaemon)
    assert cli.cmd_daemon(argparse.Namespace(replace=True)) == 0
    assert exited == [10.0, "ran"]

    monkeypatch.setattr(cli, "restart_daemon", lambda: 0)
    assert cli.cmd_restart(None) == 0


def test_record_for_records_and_stops(monkeypatch, tmp_path):
    wav = tmp_path / "a.wav"

    class FakeRecorder:
        def __init__(self, cfg):
            self.stopped = False

        def start(self):
            return 1

        def stop(self):
            self.stopped = True
            return wav, 1.0

    monkeypatch.setattr(cli, "Recorder", FakeRecorder)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.record_for(1.0, {}) == wav
