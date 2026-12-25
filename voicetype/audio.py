"""WAV encoding and audio inspection helpers."""

from __future__ import annotations

import sys
import wave
from array import array
from pathlib import Path

from .config import ensure_dirs
from .errors import EngineError

SILENT_PEAK_SENTINEL = 1 << 30


def wav_peak(path: Path) -> int:
    """Return the peak 16-bit sample magnitude, or a large value on error."""
    try:
        with wave.open(str(path), "rb") as wf:
            if wf.getsampwidth() != 2:
                return SILENT_PEAK_SENTINEL
            frames = wf.readframes(wf.getnframes())
    except (OSError, wave.Error, EOFError):
        return SILENT_PEAK_SENTINEL
    if not frames:
        return 0
    samples = array("h")
    samples.frombytes(frames)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0
    return max(max(samples), -min(samples))


def write_silence_wav(path: Path, seconds: float = 0.5, rate: int = 16000) -> None:
    ensure_dirs()
    frames = b"\x00\x00" * max(1, int(rate * seconds))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(frames)


def raw_to_wav(raw_path: Path, wav_path: Path, rate: int, channels: int) -> float:
    try:
        data = raw_path.read_bytes()
    except OSError as exc:
        raise EngineError(f"cannot read recording: {exc}") from exc
    if len(data) % 2:
        data = data[:-1]
    if not data:
        raise EngineError("no audio captured")
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(data)
    bytes_per_second = max(1, rate * channels * 2)
    return len(data) / bytes_per_second
