"""Transcript cleanup helpers."""

from __future__ import annotations

import re


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(
        r"\[\d{2}:\d{2}:\d{2}\.\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}\.\d{3}\]",
        " ",
        text,
    )
    # Whisper sometimes labels non-speech sounds as (explosion), [MUSIC], etc.
    non_speech = (
        "blank_audio", "silence", "music", "noise", "inaudible", "static",
        "wind", "explosion", "applause", "laughter", "crying", "sighs",
        "breathing", "throat clearing", "birds chirping", "beep", "clicking",
    )
    for token in non_speech:
        text = re.sub(
            rf"[\[\(]\s*{re.escape(token)}[^\]\)]*[\]\)]",
            " ",
            text,
            flags=re.IGNORECASE,
        )
    text = text.replace("♪", " ")
    text = re.sub(r"\s+", " ", text).strip()
    # If the only thing left is a bracketed annotation, treat it as silence.
    if re.fullmatch(r"[\[\(][^\]\)]*[\]\)]", text):
        return ""
    return text
