"""Shared engine protocol for transcription backends."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class TranscriptionEngine(Protocol):
    """Contract implemented by every cloud or local transcription engine."""

    label: str

    def transcribe(self, wav_path: Path) -> str:
        """Return cleaned transcript text for a WAV file or raise EngineError."""
