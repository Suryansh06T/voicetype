import pytest


@pytest.fixture(autouse=True)
def _clear_api_keys(monkeypatch):
    """Tests must not depend on real cloud credentials in the environment."""
    for name in ("DEEPGRAM_API_KEY", "OPENROUTER_API_KEY", "VOICETYPE_WHISPER_BIN"):
        monkeypatch.delenv(name, raising=False)
