from voicetype.text import clean_text


def test_clean_text_empty():
    assert clean_text("") == ""


def test_clean_text_strips_timestamps_and_noise_tags():
    raw = "[00:00:01.000 --> 00:00:02.000] (birds chirping) hello   world [MUSIC]"
    assert clean_text(raw) == "hello world"


def test_clean_text_only_bracketed_annotation_is_silence():
    assert clean_text("[BLANK_AUDIO]") == ""


def test_clean_text_preserves_normal_punctuation_and_note_symbol():
    assert clean_text("Hello, world!   ") == "Hello, world!"
    assert clean_text("♪ la la") == "la la"
