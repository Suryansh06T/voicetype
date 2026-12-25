import wave

import pytest

from voicetype import audio
from voicetype.errors import EngineError


def test_write_silence_then_peak_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ensure_dirs", lambda: None)
    path = tmp_path / "silence.wav"
    audio.write_silence_wav(path, seconds=0.1, rate=8000)
    assert audio.wav_peak(path) == 0
    with wave.open(str(path), "rb") as wf:
        assert wf.getnframes() == 800


def test_wav_peak_reads_loud_samples(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ensure_dirs", lambda: None)
    path = tmp_path / "tone.wav"
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\xff\x7f\x00\x80" + b"\x01\x00")
    assert audio.wav_peak(path) == 32768


def test_wav_peak_invalid_file_returns_sentinel(tmp_path):
    path = tmp_path / "missing.wav"
    assert audio.wav_peak(path) == audio.SILENT_PEAK_SENTINEL


def test_raw_to_wav_trims_odd_byte_and_returns_duration(tmp_path):
    raw = tmp_path / "rec.raw"
    raw.write_bytes(b"\x00\x00" * 8000 + b"\x01")
    wav = tmp_path / "rec.wav"
    duration = audio.raw_to_wav(raw, wav, 8000, 1)
    assert duration == 1.0
    assert wav.exists()


def test_raw_to_wav_rejects_empty_recording(tmp_path):
    raw = tmp_path / "empty.raw"
    raw.write_bytes(b"")
    with pytest.raises(EngineError, match="no audio captured"):
        audio.raw_to_wav(raw, tmp_path / "out.wav", 16000, 1)
