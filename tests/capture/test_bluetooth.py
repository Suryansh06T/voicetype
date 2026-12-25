import types

import pytest

from voicetype.capture import bluetooth
from voicetype.config import load_config
from voicetype.errors import EngineError


def _completed(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _cfg(tmp_path):
    cfg = load_config(tmp_path / "missing.toml")
    cfg["audio"]["device"] = "bluez_input.AA:BB:CC:DD:EE:FF"
    return cfg


def test_card_from_source_parsing():
    assert bluetooth.bluetooth_card_from_source("bluez_input.AA:BB:CC:DD:EE:FF") == "bluez_card.AA_BB_CC_DD_EE_FF"
    assert bluetooth.bluetooth_card_from_source("bluez_input.AA_BB.1") == "bluez_card.AA_BB"
    assert bluetooth.bluetooth_card_from_source("alsa_input.foo") is None


def test_choose_a2dp_profile():
    assert bluetooth.choose_a2dp_profile(None) is None
    assert bluetooth.choose_a2dp_profile({"a2dp-sink-sbc_xq": {}}) == "a2dp-sink-sbc_xq"
    assert bluetooth.choose_a2dp_profile({"a2dp-sink-custom": {}}) == "a2dp-sink-custom"
    assert bluetooth.choose_a2dp_profile({"off": {}}) is None


def test_pactl_json_parses_and_errors(monkeypatch):
    monkeypatch.setattr(bluetooth, "run", lambda *a, **k: _completed(stdout='[{"name":"card"}]'))
    assert bluetooth.pactl_json(["list", "cards"]) == [{"name": "card"}]

    monkeypatch.setattr(bluetooth, "run", lambda *a, **k: _completed(returncode=1, stderr="nope"))
    with pytest.raises(bluetooth.BluetoothProfileError, match="nope"):
        bluetooth.pactl_json(["list", "cards"])

    monkeypatch.setattr(bluetooth, "run", lambda *a, **k: _completed(stdout="not json"))
    with pytest.raises(bluetooth.BluetoothProfileError, match="invalid pactl JSON"):
        bluetooth.pactl_json(["list", "cards"])

    monkeypatch.setattr(bluetooth, "run", lambda *a, **k: _completed(stdout="123"))
    assert bluetooth.pactl_json(["info"]) == {}


def test_find_card_and_profile_set(tmp_path, monkeypatch):
    monkeypatch.setattr(bluetooth, "pactl_json", lambda args: [{"name": "c", "active_profile": "off"}])
    assert bluetooth.find_card("c")["active_profile"] == "off"
    assert bluetooth.find_card("other") is None

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _completed()

    monkeypatch.setattr(bluetooth, "run", fake_run)
    bluetooth.set_card_profile("c", "a2dp-sink")
    assert calls[0] == ["pactl", "set-card-profile", "c", "a2dp-sink"]

    monkeypatch.setattr(bluetooth, "run", lambda *a, **k: _completed(returncode=1, stderr="bad"))
    with pytest.raises(bluetooth.BluetoothProfileError, match="bad"):
        bluetooth.set_card_profile("c", "a2dp-sink")


def test_source_listing_fallback_and_resolution(monkeypatch):
    errors = iter([bluetooth.BluetoothProfileError("no json")])

    def fake_json(args):
        try:
            raise next(errors)
        except StopIteration:
            return [{"name": "bluez_input.AA_BB"}, {"name": "other"}]

    monkeypatch.setattr(bluetooth, "pactl_json", fake_json)
    monkeypatch.setattr(
        bluetooth,
        "run",
        lambda *a, **k: _completed(stdout="1\tbluez_input.AA_BB\n2\talsa_input.mic\n"),
    )
    assert bluetooth.bluetooth_source_names() == ["bluez_input.AA_BB", "alsa_input.mic"]
    assert bluetooth.resolve_bluetooth_source("bluez_input.AA_BB") == "bluez_input.AA_BB"
    assert bluetooth.resolve_bluetooth_source("bluez_input.AA_BB") == "bluez_input.AA_BB"
    assert bluetooth.resolve_bluetooth_source("bluez_input.11_22_33_44_55_66") is None


def test_resolve_source_by_card_address(monkeypatch):
    monkeypatch.setattr(
        bluetooth,
        "bluetooth_source_names",
        lambda: ["bluez_input.AA:BB:CC:DD:EE:FF.1", "bluez_input.AA_BB_CC_DD_EE_FF.2"],
    )
    assert bluetooth.resolve_bluetooth_source("bluez_input.AA:BB:CC:DD:EE:FF") == "bluez_input.AA:BB:CC:DD:EE:FF.1"
    assert bluetooth.resolve_bluetooth_source("bluez_input.AA_BB_CC_DD_EE_FF") == "bluez_input.AA_BB_CC_DD_EE_FF.2"


def test_wait_helpers_succeed_quickly(monkeypatch):
    monkeypatch.setattr(bluetooth, "find_card", lambda card: {"active_profile": "a2dp-sink"})
    assert bluetooth.wait_card_profile("c", "a2dp-sink", timeout=0.1) is True
    monkeypatch.setattr(bluetooth, "pactl_json", lambda args: [{"name": "bluez_input.X", "active_port": "headset"}])
    assert bluetooth.wait_bluetooth_source_ready("bluez_input.X", timeout=0.1) is True
    monkeypatch.setattr(bluetooth, "pactl_json", lambda args: (_ for _ in ()).throw(bluetooth.BluetoothProfileError("x")))
    assert bluetooth.wait_bluetooth_source_ready("bluez_input.X", timeout=0.1) is False


def test_release_bluetooth_modes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(bluetooth, "read_json", lambda path: {"state": "idle"})
    monkeypatch.setattr(bluetooth, "find_card", lambda card: {"name": card, "active_profile": "a2dp-sink", "profiles": {}})
    monkeypatch.setattr(bluetooth, "_bluez_node_names", lambda card: (["sink"], ["source"]))
    calls = []
    monkeypatch.setattr(bluetooth, "run", lambda cmd, **kwargs: calls.append(cmd) or _completed(stdout="done"))

    result = bluetooth.release_bluetooth(cfg, "suspend")
    assert result["released"] == "suspend"
    assert ["pactl", "suspend-sink", "sink", "1"] in calls
    assert ["pactl", "suspend-source", "source", "1"] in calls

    set_profiles = []
    monkeypatch.setattr(bluetooth, "set_card_profile", lambda card, profile: set_profiles.append((card, profile)))
    assert bluetooth.release_bluetooth(cfg, "off")["released"] == "off"
    assert set_profiles == [(bluetooth.bluetooth_card_from_source(cfg["audio"]["device"]), "off")]

    result = bluetooth.release_bluetooth(cfg, "disconnect")
    assert result["released"] == "disconnect"
    assert ["bluetoothctl", "disconnect", "AA:BB:CC:DD:EE:FF"] in calls

    with pytest.raises(bluetooth.BluetoothProfileError, match="unknown release mode"):
        bluetooth.release_bluetooth(cfg, "bogus")


def test_release_blocked_while_recording_and_missing_headset(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(bluetooth, "read_json", lambda path: {"state": "recording"})
    with pytest.raises(EngineError, match="recording in progress"):
        bluetooth.release_bluetooth(cfg, "off")
    monkeypatch.setattr(bluetooth, "read_json", lambda path: {"state": "idle"})
    monkeypatch.setattr(bluetooth, "find_card", lambda card: None)
    assert bluetooth.release_bluetooth(cfg, "disconnect")["note"] == "headset not connected"


def test_claim_bluetooth_reconnects_and_suspends(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    info = {"name": "card", "active_profile": "a2dp-sink", "profiles": {}}
    monkeypatch.setattr(bluetooth, "ensure_card", lambda card: info)
    monkeypatch.setattr(bluetooth, "find_card", lambda card: info)
    monkeypatch.setattr(bluetooth, "_bluez_node_names", lambda card: (["sink"], ["source"]))
    calls = []
    monkeypatch.setattr(bluetooth, "run", lambda cmd, **kwargs: calls.append(cmd) or _completed())
    result = bluetooth.claim_bluetooth(cfg)
    assert result["profile"] == "a2dp-sink"
    assert ["pactl", "suspend-sink", "sink", "0"] in calls
    assert ["pactl", "suspend-source", "source", "0"] in calls

    monkeypatch.setattr(bluetooth, "ensure_card", lambda card: None)
    with pytest.raises(bluetooth.BluetoothProfileError, match="could not reconnect"):
        bluetooth.claim_bluetooth(cfg)
