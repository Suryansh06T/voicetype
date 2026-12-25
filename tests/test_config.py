import pytest

from voicetype import config


def test_expand_path_expands_user_and_env(monkeypatch, tmp_path):
    monkeypatch.setenv("VT_TEST_DIR", str(tmp_path))
    assert config.expand_path("$VT_TEST_DIR/sub") == tmp_path / "sub"
    assert config.expand_path("~/x").is_absolute()


def test_deep_merge_preserves_unrelated_defaults():
    base = {"a": {"b": 1, "c": 2}, "d": 3}
    merged = config.deep_merge(base, {"a": {"b": 9}})
    assert merged == {"a": {"b": 9, "c": 2}, "d": 3}
    assert base["a"]["b"] == 1


def test_load_config_merges_file_and_rejects_bad_toml(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[engine]\nprimary = "whisper_cpp"\n[ui]\nwaybar_signal = 4\n')
    cfg = config.load_config(path)
    assert cfg["engine"]["primary"] == "whisper_cpp"
    assert cfg["engine"]["deepgram"]["model"] == "nova-3"
    assert cfg["ui"]["waybar_signal"] == 4
    assert cfg["ui"]["notifications"] == "errors"

    bad = tmp_path / "bad.toml"
    bad.write_text("[broken")
    with pytest.raises(RuntimeError, match="cannot read"):
        config.load_config(bad)


def test_atomic_write_json_and_read_json_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    path = tmp_path / "state.json"
    config.atomic_write_json(path, {"state": "idle", "value": 1}, mode=0o600)
    assert config.read_json(path) == {"state": "idle", "value": 1}
    assert path.stat().st_mode & 0o777 == 0o600


def test_atomic_write_text_and_read_invalid_json(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    path = tmp_path / "note.txt"
    config.atomic_write_text(path, "hello\n", mode=0o644)
    assert path.read_text() == "hello\n"
    assert config.read_json(path) is None
    assert config.read_json(tmp_path / "absent.json") is None
