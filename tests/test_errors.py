from voicetype.errors import EngineError


def test_engine_error_defaults_and_overrides():
    plain = EngineError("boom")
    assert str(plain) == "boom"
    assert plain.status is None
    assert plain.cooldown is False
    assert plain.retryable is True

    limited = EngineError("limited", status=429, cooldown=True, retryable=False)
    assert limited.status == 429
    assert limited.cooldown is True
    assert limited.retryable is False
