import sys

import pytest

from voicetype import command


def test_run_captures_stdout_and_return_code():
    result = command.run(
        [sys.executable, "-c", "print('hi')"],
        timeout=5,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "hi"

    failed = command.run([sys.executable, "-c", "raise SystemExit(3)"], timeout=5)
    assert failed.returncode == 3


def test_run_enforces_timeout():
    with pytest.raises(command.TimeoutExpired):
        command.run(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            timeout=0.05,
        )


def test_popen_and_terminate_process_stops_child():
    proc = command.popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=command.DEVNULL,
        stderr=command.DEVNULL,
    )
    command.terminate_process(proc, grace=1.0)
    assert proc.poll() is not None


def test_terminate_process_is_noop_for_exited_process():
    proc = command.popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5)
    command.terminate_process(proc)
    assert proc.returncode == 0


def test_terminate_process_escalates_to_kill():
    proc = command.popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(30)",
        ],
        stdout=command.PIPE,
        stderr=command.DEVNULL,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    command.terminate_process(proc, grace=0.1)
    assert proc.poll() is not None
