import pytest

from voicetype.capture import bluetooth_session
from voicetype.capture.bluetooth_session import BluetoothProfileSession
from voicetype.config import load_config
from voicetype.errors import BluetoothCancelled, EngineError


def _cfg(tmp_path):
    cfg = load_config(tmp_path / "missing.toml")
    cfg["audio"]["device"] = "bluez_input.AA:BB:CC:DD:EE:FF"
    return cfg


def test_prepare_ignores_non_bluetooth_and_disabled_switch(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["audio"]["device"] = "alsa_input.mic"
    session = BluetoothProfileSession(cfg, lambda gen: False)
    assert session.prepare("alsa_input.mic", None, lambda: "alsa") == ("alsa_input.mic", False, "")

    cfg["audio"]["device"] = "bluez_input.AA:BB"
    cfg["audio"]["bluetooth_switch"] = False
    session = BluetoothProfileSession(cfg, lambda gen: False)
    assert session.prepare("bluez_input.AA:BB", None, lambda: "alsa") == ("bluez_input.AA:BB", False, "")
    assert session._card is None
    assert session._switched is False
    assert session._profile is None
    assert session._restore_thread is None


def test_prepare_falls_back_when_headset_disconnected(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(bluetooth_session, "find_card", lambda card: None)
    session = BluetoothProfileSession(cfg, lambda gen: False)
    assert session.prepare(cfg["audio"]["device"], None, lambda: "alsa_input.mic") == (
        "alsa_input.mic",
        True,
        "headset not connected",
    )
    assert session._card is None
    assert session._switched is False
    assert session._profile is None


def test_prepare_fallback_unavailable_raises(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["audio"]["bluetooth_fallback_internal"] = False
    monkeypatch.setattr(bluetooth_session, "find_card", lambda card: None)
    session = BluetoothProfileSession(cfg, lambda gen: False)
    with pytest.raises(EngineError, match="Bluetooth mic unavailable"):
        session.prepare(cfg["audio"]["device"], None, lambda: "alsa_input.mic")
    assert session._card is None
    assert session._switched is False


def test_prepare_switches_to_hfp_and_restores(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    info = {
        "name": "card",
        "active_profile": "a2dp-sink",
        "profiles": {"headset-head-unit": {}, "a2dp-sink": {}},
    }
    monkeypatch.setattr(bluetooth_session, "find_card", lambda card: info)
    monkeypatch.setattr(bluetooth_session, "ensure_card", lambda *a, **k: info)
    monkeypatch.setattr(bluetooth_session, "set_card_profile", lambda card, profile: None)
    monkeypatch.setattr(bluetooth_session, "wait_card_profile", lambda card, profile, timeout: True)
    monkeypatch.setattr(bluetooth_session, "wait_bluetooth_source_ready", lambda source, timeout: True)
    monkeypatch.setattr(bluetooth_session, "resolve_bluetooth_source", lambda source: "bluez_input.resolved")
    monkeypatch.setattr(bluetooth_session.time, "sleep", lambda seconds: None)
    session = BluetoothProfileSession(cfg, lambda gen: False)
    assert session.prepare(cfg["audio"]["device"], None, lambda: "alsa") == (
        "bluez_input.resolved",
        False,
        "",
    )
    assert session._profile == "headset-head-unit"
    assert session._switched is True
    assert session._card == "bluez_card.AA_BB_CC_DD_EE_FF"
    assert session._saved_profile == "a2dp-sink"

    monkeypatch.setattr(
        bluetooth_session,
        "find_card",
        lambda card: {"name": card, "active_profile": "a2dp-sink", "profiles": {}},
    )
    session.restore_profile()
    assert session._card is None
    assert session._switched is False


def test_prepare_restores_and_falls_back_when_hfp_switch_fails(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    info = {
        "name": "card",
        "active_profile": "a2dp-sink",
        "profiles": {"headset-head-unit": {}},
    }
    monkeypatch.setattr(bluetooth_session, "find_card", lambda card: info)
    monkeypatch.setattr(bluetooth_session, "ensure_card", lambda *a, **k: info)
    monkeypatch.setattr(
        bluetooth_session,
        "set_card_profile",
        lambda card, profile: (_ for _ in ()).throw(bluetooth_session.BluetoothProfileError("switch failed")),
    )
    monkeypatch.setattr(bluetooth_session, "wait_card_profile", lambda *a: True)
    monkeypatch.setattr(bluetooth_session, "wait_bluetooth_source_ready", lambda *a: True)
    monkeypatch.setattr(bluetooth_session.time, "sleep", lambda seconds: None)
    session = BluetoothProfileSession(cfg, lambda gen: False)
    result = session.prepare(cfg["audio"]["device"], None, lambda: "alsa_input.mic")
    assert result == ("alsa_input.mic", True, "switch failed")
    assert session._card is None
    assert session._switched is False
    assert "switch failed" in result[2]


def test_prepare_cancelled_generation(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    info = {"name": "card", "active_profile": "a2dp-sink", "profiles": {"headset-head-unit": {}}}
    monkeypatch.setattr(bluetooth_session, "find_card", lambda card: info)
    monkeypatch.setattr(bluetooth_session, "ensure_card", lambda *a, **k: info)
    monkeypatch.setattr(bluetooth_session, "set_card_profile", lambda *a: None)
    monkeypatch.setattr(bluetooth_session, "wait_card_profile", lambda *a: True)
    monkeypatch.setattr(bluetooth_session, "wait_bluetooth_source_ready", lambda *a: True)
    monkeypatch.setattr(bluetooth_session.time, "sleep", lambda seconds: None)
    session = BluetoothProfileSession(cfg, lambda gen: True)
    with pytest.raises(BluetoothCancelled, match="cancelled"):
        session.prepare(cfg["audio"]["device"], 1, lambda: "alsa_input.mic")
    assert session._card is None
    assert session._switched is False
    assert session._profile is None


def test_hfp_candidates_deduplicates(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["audio"]["bluetooth_hfp_profile"] = "headset-head-unit-cvsd"
    session = BluetoothProfileSession(cfg, lambda gen: False)
    profiles = {"headset-head-unit": {}, "headset-head-unit-cvsd": {}, "a2dp-sink": {}}
    assert session._hfp_candidates(profiles) == [
        "headset-head-unit-cvsd",
        "headset-head-unit",
    ]
    assert session._hfp_candidates(None) == []
    assert session._hfp_candidates({}) == []
    assert session._hfp_candidates({"other": {}}) == []
    assert len(session._hfp_candidates(profiles)) == 2


def test_start_and_join_restore_thread(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    session = BluetoothProfileSession(cfg, lambda gen: False)
    session.start_restore()
    assert session._restore_thread is None

    class FakeThread:
        def __init__(self, target, daemon):
            self.target = target
            self.daemon = daemon
            self.started = False
            self.joined = False

        def start(self):
            self.started = True

        def is_alive(self):
            return not self.joined

        def join(self, timeout):
            self.joined = True

    monkeypatch.setattr(bluetooth_session.threading, "Thread", FakeThread)
    session._switched = True
    session.start_restore()
    thread = session._restore_thread
    assert thread is not None and thread.started is True
    session.join_restore(timeout=1.0)
    assert thread.joined is True
    assert session._restore_thread is None
    assert thread.target == session.restore_profile
    assert thread.daemon is True


def test_restore_retries_until_confirmed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    session = BluetoothProfileSession(cfg, lambda gen: False)
    session._card = "bluez_card.AA"
    session._switched = True
    session._saved_profile = "a2dp-sink"
    calls = []

    def fake_find(card):
        calls.append(card)
        if len(calls) == 1:
            return {"name": card, "active_profile": "off", "profiles": {"a2dp-sink": {}}}
        return {"name": card, "active_profile": "a2dp-sink", "profiles": {"a2dp-sink": {}}}

    monkeypatch.setattr(bluetooth_session, "find_card", fake_find)
    monkeypatch.setattr(bluetooth_session, "set_card_profile", lambda card, profile: None)
    monkeypatch.setattr(bluetooth_session, "wait_card_profile", lambda *a: True)
    monkeypatch.setattr(bluetooth_session.time, "sleep", lambda seconds: None)
    session.restore_profile()
    assert len(calls) >= 2
    assert session._card is None
    assert session._switched is False
    assert session._saved_profile is None
