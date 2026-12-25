import fcntl

from voicetype import runtime


def test_notify_skips_when_disabled(monkeypatch):
    called = []
    monkeypatch.setattr(runtime, "run", lambda *a, **k: called.append((a, k)))
    runtime.notify({"ui": {"notifications": "none"}}, "title", "body")
    assert called == []


def test_notify_runs_notify_send_and_swallows_failures(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return None

    monkeypatch.setattr(runtime, "run", fake_run)
    runtime.notify({"ui": {"notifications": "all"}}, "title", "body", "low")
    assert calls[0][0] == "notify-send"
    assert "title" in calls[0] and "body" in calls[0]
    runtime.notify({"ui": {"notifications": "errors"}}, "title", "body", "low")
    assert len(calls) == 1
    runtime.notify({"ui": {"notifications": "errors"}}, "title", "body", "critical")
    assert len(calls) == 2

    def failing_run(cmd, **kwargs):
        raise OSError("missing binary")

    monkeypatch.setattr(runtime, "run", failing_run)
    runtime.notify({"ui": {"notifications": "all"}}, "title", "body")


def test_signal_waybar_skips_nonpositive_signal(monkeypatch):
    called = []
    monkeypatch.setattr(runtime, "run", lambda *a, **k: called.append(a))
    runtime.signal_waybar({"ui": {"waybar_signal": 0}})
    assert called == []
    runtime.signal_waybar({"ui": {"waybar_signal": 8}})
    assert called[0][0][:2] == ["pkill", "-RTMIN+8"]


def test_daemon_alive_checks_pid_file(tmp_path, monkeypatch):
    pid_file = tmp_path / "daemon.pid"
    monkeypatch.setattr(runtime, "PID_PATH", pid_file)
    assert runtime.daemon_alive() is False
    pid_file.write_text("999999999")
    assert runtime.daemon_alive() is False
    pid_file.write_text(str(__import__("os").getpid()))
    assert runtime.daemon_alive() is True


def test_daemon_lock_free_detects_lock(tmp_path, monkeypatch):
    lock_file = tmp_path / "daemon.lock"
    monkeypatch.setattr(runtime, "LOCK_PATH", lock_file)
    assert runtime.daemon_lock_free() is True
    with open(lock_file, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert runtime.daemon_lock_free() is False
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert runtime.daemon_lock_free() is True


def test_wait_for_daemon_exit_returns_when_clean(monkeypatch):
    monkeypatch.setattr(runtime, "daemon_alive", lambda: False)
    monkeypatch.setattr(runtime, "daemon_lock_free", lambda: True)
    assert runtime.wait_for_daemon_exit(0.5) is True


def test_wait_for_daemon_exit_times_out(monkeypatch):
    monkeypatch.setattr(runtime, "daemon_alive", lambda: True)
    monkeypatch.setattr(runtime, "daemon_lock_free", lambda: False)
    assert runtime.wait_for_daemon_exit(0.02) is False
