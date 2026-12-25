import types

import pytest

from voicetype import typing
from voicetype.config import load_config
from voicetype.errors import EngineError


def _cfg(tmp_path):
    return load_config(tmp_path / "missing.toml")


def test_combo_args_translates_shortcut():
    assert typing.combo_args("ctrl+shift+v") == ["-M", "ctrl", "-M", "shift", "-k", "v", "-m", "shift", "-m", "ctrl"]
    assert typing.combo_args("ctrl") == []
    assert typing.combo_args("") == []


def test_active_window_class_parses_hyprctl(tmp_path, monkeypatch):
    monkeypatch.setattr(typing.shutil, "which", lambda name: "/usr/bin/hyprctl")
    monkeypatch.setattr(
        typing,
        "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=b'{"class":" Kitty "}'),
    )
    assert typing.active_window_class() == "kitty"

    monkeypatch.setattr(typing, "run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=b""))
    assert typing.active_window_class() == ""
    monkeypatch.setattr(typing, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=b"bad"))
    assert typing.active_window_class() == ""


def test_paste_key_terminal_vs_normal(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(typing, "active_window_class", lambda: "kitty")
    assert typing.paste_key(cfg) == "ctrl+shift+v"
    cfg["typing"]["terminal_paste_key"] = "ctrl+alt+v"
    assert typing.paste_key(cfg) == "ctrl+alt+v"
    monkeypatch.setattr(typing, "active_window_class", lambda: "firefox")
    assert typing.paste_key(cfg) == "ctrl+v"


def test_clipboard_type_pastes_and_reports_errors(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(typing.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(typing, "active_window_class", lambda: "firefox")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return types.SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(typing, "run", fake_run)
    typing.clipboard_type("hello", cfg, 5.0)
    assert calls[0][0] == ["wl-copy"]
    assert calls[1][0][0] == "wtype"
    assert calls[0][1]["input"] == b"hello"
    assert len(calls) == 2

    def wl_copy_fail(cmd, **kwargs):
        if cmd == ["wl-copy"]:
            return types.SimpleNamespace(returncode=1, stderr=b"")
        return types.SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(typing, "run", wl_copy_fail)
    with pytest.raises(EngineError, match="wl-copy failed"):
        typing.clipboard_type("hello", cfg, 5.0)
    assert cfg["typing"]["method"] == "paste"
    assert typing.PASTE_SETTLE_SECONDS == 0.05
    assert typing.ERROR_TAIL_CHARS == 200


def test_clipboard_type_timeout_and_missing_tools(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(typing.shutil, "which", lambda name: None)
    with pytest.raises(EngineError, match="wl-copy not found"):
        typing.clipboard_type("x", cfg, 1.0)
    monkeypatch.setattr(typing.shutil, "which", lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None)
    with pytest.raises(EngineError, match="wtype not found"):
        typing.clipboard_type("x", cfg, 1.0)

    monkeypatch.setattr(typing.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(typing, "run", lambda *a, **k: (_ for _ in ()).throw(typing.TimeoutExpired("x", 1)))
    with pytest.raises(EngineError, match="timed out"):
        typing.clipboard_type("x", cfg, 1.0)


def test_wtype_text_success_and_failure(monkeypatch):
    monkeypatch.setattr(typing, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stderr=b""))
    typing.wtype_text("hi", 2.0)
    monkeypatch.setattr(typing, "run", lambda *a, **k: types.SimpleNamespace(returncode=1, stderr=b"bad"))
    with pytest.raises(EngineError, match="wtype failed"):
        typing.wtype_text("hi", 2.0)
    monkeypatch.setattr(typing, "run", lambda *a, **k: (_ for _ in ()).throw(typing.TimeoutExpired("x", 1)))
    with pytest.raises(EngineError, match="wtype timed out"):
        typing.wtype_text("hi", 2.0)


def test_type_text_appends_space_and_dispatches(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    pasted = []
    monkeypatch.setattr(typing.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(typing, "clipboard_type", lambda text, c, t: pasted.append(text))
    typing.type_text("hello", cfg)
    assert pasted == ["hello "]

    pasted.clear()
    typing.type_text("hello ", cfg)
    assert pasted == ["hello "]

    pasted.clear()
    typing.type_text("", cfg)
    assert pasted == []


def test_type_text_fallbacks(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["typing"]["method"] = "paste"
    monkeypatch.setattr(typing.shutil, "which", lambda name: f"/usr/bin/{name}")
    typed = []
    monkeypatch.setattr(typing, "wtype_text", lambda text, t: typed.append(text))

    def clipboard_fail(text, c, t):
        raise EngineError("clipboard broken")

    monkeypatch.setattr(typing, "clipboard_type", clipboard_fail)
    typing.type_text("abc", cfg)
    assert typed == ["abc "]

    cfg["typing"]["method"] = "wtype"
    typed.clear()
    typing.type_text("abc", cfg)
    assert typed == ["abc "]

    cfg["typing"]["method"] = "auto"
    cfg["typing"]["paste_min_chars"] = 2
    pasted = []
    monkeypatch.setattr(typing, "clipboard_type", lambda text, c, t: pasted.append(text))
    typing.type_text("abc", cfg)
    assert pasted == ["abc "]

    monkeypatch.setattr(typing, "clipboard_type", clipboard_fail)
    typed.clear()
    typing.type_text("abc", cfg)
    assert typed == ["abc "]

    monkeypatch.setattr(typing, "wtype_text", lambda text, t: (_ for _ in ()).throw(EngineError("no wtype")))
    pasted.clear()
    monkeypatch.setattr(typing, "clipboard_type", lambda text, c, t: pasted.append(text))
    typing.type_text("abc", cfg)
    assert pasted == ["abc "]
