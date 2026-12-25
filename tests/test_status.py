from voicetype import status


def _state(**overrides):
    base = {
        "state": "idle",
        "pid": 123,
        "primary": "deepgram",
        "primary_configured": True,
        "fallback": ["whisper_cpp"],
        "whisper_ready": True,
        "last_engine": None,
        "last_chars": 0,
        "last_latency_ms": None,
        "last_error": None,
        "last_fallback_reason": None,
        "audio_device": "",
        "audio_fallback": False,
        "audio_fallback_reason": "",
    }
    base.update(overrides)
    return base


def test_waybar_payload_offline_and_unavailable(monkeypatch):
    monkeypatch.setattr(status, "daemon_alive", lambda: False)
    payload = status.waybar_payload()
    assert payload["class"] == "offline"
    assert "not running" in payload["tooltip"]

    monkeypatch.setattr(status, "daemon_alive", lambda: True)
    monkeypatch.setattr(status, "read_state", lambda: None)
    assert status.waybar_payload()["tooltip"] == "voicetype state unavailable"


def test_waybar_payload_idle_and_recording_states(monkeypatch):
    monkeypatch.setattr(status, "daemon_alive", lambda: True)
    monkeypatch.setattr(status, "read_state", lambda: _state())
    payload = status.waybar_payload()
    assert payload["class"] == "idle"
    assert "Voice typing — idle" in payload["tooltip"]
    assert "Primary: Deepgram (key set)" in payload["tooltip"]

    monkeypatch.setattr(status, "read_state", lambda: _state(state="recording"))
    assert status.waybar_payload()["class"] == "recording"

    monkeypatch.setattr(status, "read_state", lambda: _state(state="transcribing"))
    assert status.waybar_payload()["class"] == "transcribing"

    monkeypatch.setattr(status, "read_state", lambda: _state(state="error"))
    assert status.waybar_payload()["class"] == "error"

    monkeypatch.setattr(status, "read_state", lambda: _state(state="preparing", audio_fallback=True))
    payload = status.waybar_payload()
    assert payload["class"] == "preparing"
    assert "Headset not connected" in payload["tooltip"]


def test_waybar_payload_fallback_and_details(monkeypatch):
    monkeypatch.setattr(status, "daemon_alive", lambda: True)
    state = _state(
        last_engine="whisper_cpp",
        last_chars=10,
        last_latency_ms=250.4,
        last_error="bad thing",
        last_fallback_reason="deepgram failed",
        audio_device="alsa_input.mic",
        audio_fallback=True,
        audio_fallback_reason="headset off",
        deepgram_cooldown=30,
        primary_configured=False,
        whisper_ready=False,
    )
    monkeypatch.setattr(status, "read_state", lambda: state)
    payload = status.waybar_payload()
    assert payload["class"] == "fallback"
    tooltip = payload["tooltip"]
    assert "Primary: Deepgram (no key)" in tooltip
    assert "Fallback: local whisper.cpp (not ready)" in tooltip
    assert "Mic: alsa_input.mic" in tooltip
    assert "Last error: bad thing" in tooltip
    assert "Last: local whisper.cpp · 10 chars · 250 ms" in tooltip
    assert "cooldown: 30s" in tooltip


def test_status_text_contains_expected_fields(monkeypatch):
    state = _state(
        last_engine="deepgram",
        last_chars=7,
        last_latency_ms=120,
        last_error="err",
        last_fallback_reason="fallback",
        audio_device="bluez_input.X",
        audio_fallback=True,
        audio_fallback_reason="reason",
        deepgram_cooldown=5,
    )
    text = status.status_text(state)
    assert "state: idle" in text
    assert "daemon: running (pid 123)" in text
    assert "primary: Deepgram (key set)" in text
    assert "fallback: local whisper.cpp" in text
    assert "mic: bluez_input.X" in text
    assert "Deepgram cooldown: 5s" in text
    assert "last engine: Deepgram (7 chars) · 120 ms" in text
    assert "last error: err" in text


def test_state_helpers_handle_missing_primary_field(monkeypatch):
    state = _state()
    del state["primary_configured"]
    assert status._state_engine_ready(state, "deepgram") is False
    assert status._primary_info(state)[2] is False
    assert status._state_engine_cooldown(state, "openrouter") == 0
    assert status._fallback_names({"fallback": "whisper_cpp"}) == ["whisper_cpp"]
    assert status._fallback_names({"fallback": 123}) == ["whisper_cpp"]
    assert status._latency_suffix({"last_latency_ms": 1}) == " · 1 ms"
