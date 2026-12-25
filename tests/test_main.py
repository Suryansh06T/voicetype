import pytest

import voicetype.__main__ as main_mod


def test_entrypoint_returns_main_result(monkeypatch):
    monkeypatch.setattr(main_mod, "main", lambda: 7)
    assert main_mod._entrypoint() == 7


def test_entrypoint_maps_keyboard_interrupt(monkeypatch):
    monkeypatch.setattr(main_mod, "main", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(SystemExit) as excinfo:
        main_mod._entrypoint()
    assert excinfo.value.code == 130


def test_entrypoint_maps_broken_pipe(monkeypatch):
    monkeypatch.setattr(main_mod, "main", lambda: (_ for _ in ()).throw(BrokenPipeError()))
    with pytest.raises(SystemExit) as excinfo:
        main_mod._entrypoint()
    assert excinfo.value.code == 0
