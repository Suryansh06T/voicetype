import pytest

from voicetype.engines.base import TranscriptionEngine
from voicetype.engines.registry import create_cloud_engine, engine_label, engine_ready


def test_create_cloud_engine_known_and_unknown(tmp_path):
    from voicetype.config import load_config

    cfg = load_config(tmp_path / "missing.toml")
    deepgram = create_cloud_engine(cfg, "deepgram")
    openrouter = create_cloud_engine(cfg, "openrouter")
    assert deepgram.label == "Deepgram"
    assert openrouter.label == "OpenRouter"
    assert isinstance(deepgram, TranscriptionEngine)
    with pytest.raises(ValueError, match="unknown cloud engine"):
        create_cloud_engine(cfg, "whisper_cpp")


def test_engine_ready_and_label_mapping():
    class Ready:
        def configured(self):
            return True

        def available(self):
            return False

    class Transcriber:
        deepgram = Ready()
        openrouter = Ready()
        whisper = Ready()

    transcriber = Transcriber()
    assert engine_ready(transcriber, "deepgram") is True
    assert engine_ready(transcriber, "openrouter") is True
    assert engine_ready(transcriber, "whisper_cpp") is False
    assert engine_ready(transcriber, "unknown") is False
    assert engine_label("deepgram") == "Deepgram"
    assert engine_label("custom") == "custom"
