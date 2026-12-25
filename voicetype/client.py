"""Startup and IPC client helpers for the daemon."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

from .command import DEVNULL, popen
from .config import PID_PATH, SOCKET_PATH, STATE_PATH, Config, read_json
from .runtime import LOGGER, daemon_alive, wait_for_daemon_exit

COMMAND_CONNECT_TIMEOUT = 2.0
STATUS_TIMEOUT = 4.0
RECORDING_TIMEOUT = 30.0
DAEMON_START_TIMEOUT = 4.0
PROBE_TIMEOUT = 0.5
MAX_RESPONSE_BYTES = 8192


class _AttemptError(Exception):
    def __init__(self, error: Exception, *, sent: bool):
        super().__init__(str(error))
        self.error = error
        self.sent = sent


def spawn_daemon() -> None:
    package_root = str(Path(__file__).resolve().parent.parent)
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = package_root + (os.pathsep + existing if existing else "")
    popen(
        [sys.executable, "-m", "voicetype", "daemon"],
        stdin=DEVNULL,
        stdout=DEVNULL,
        stderr=DEVNULL,
        start_new_session=True,
        env=env,
    )


def _decode_response(data: bytes) -> dict[str, Any]:
    if not data:
        raise ConnectionError("empty response from daemon")
    response = json.loads(data.decode("utf-8"))
    if not isinstance(response, dict):
        raise ConnectionError("invalid response from daemon")
    return response


def _command_attempt(cmd: str, timeout: float) -> dict[str, Any]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sent = False
    try:
        sock.settimeout(COMMAND_CONNECT_TIMEOUT)
        sock.connect(str(SOCKET_PATH))
        sock.settimeout(timeout)
        sock.sendall((json.dumps({"cmd": cmd}) + "\n").encode("utf-8"))
        sent = True
        data = b""
        while b"\n" not in data and len(data) < MAX_RESPONSE_BYTES:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        return _decode_response(data)
    except (OSError, ConnectionError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _AttemptError(exc, sent=sent) from exc
    finally:
        with contextlib.suppress(OSError):
            sock.close()


def _wait_for_socket() -> None:
    deadline = time.time() + DAEMON_START_TIMEOUT
    while time.time() < deadline:
        if SOCKET_PATH.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(PROBE_TIMEOUT)
                    probe.connect(str(SOCKET_PATH))
                return
            except OSError:
                LOGGER.debug("daemon socket not ready yet", exc_info=True)
        time.sleep(0.1)


def send_command(
    cmd: str,
    *,
    autostart: bool = True,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Send one command to the daemon.

    ``timeout`` is the read timeout.  Recording commands may legitimately
    block while a Bluetooth profile switch completes, so they get longer than
    the quick status commands.  A command is never replayed: retrying after
    the request was sent would turn a slow ``toggle`` into two toggles and
    cancel the recording that just started.
    """
    if timeout is None:
        timeout = (
            RECORDING_TIMEOUT
            if cmd in ("start", "stop", "toggle")
            else STATUS_TIMEOUT
        )
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            return _command_attempt(cmd, timeout)
        except _AttemptError as failure:
            last_error = failure.error
            timed_out = isinstance(
                failure.error, (TimeoutError, socket.timeout)
            )
            can_autostart = (
                attempt == 0
                and autostart
                and not failure.sent
                and not timed_out
            )
            if not can_autostart:
                break
            spawn_daemon()
            _wait_for_socket()
    raise RuntimeError(f"cannot talk to voicetype daemon: {last_error}") from last_error


def read_state() -> Config | None:
    return read_json(STATE_PATH)


def _pid_is_voicetype(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"voicetype" in cmdline


def restart_daemon() -> int:
    with contextlib.suppress(RuntimeError, OSError):
        send_command("shutdown", autostart=False)
    if not wait_for_daemon_exit(10.0):
        # The old daemon is wedged; make sure it cannot own the runtime files
        # after the replacement starts.
        try:
            pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            if _pid_is_voicetype(pid):
                os.kill(pid, signal.SIGTERM)
            else:
                LOGGER.warning("refusing to signal unverified PID from %s", PID_PATH)
        except (OSError, ValueError) as exc:
            LOGGER.debug("could not signal wedged daemon: %s", exc)
        wait_for_daemon_exit(3.0)
    spawn_daemon()
    deadline = time.time() + 5
    while time.time() < deadline:
        if daemon_alive():
            print("voicetype daemon restarted")
            return 0
        time.sleep(0.1)
    print("voicetype daemon did not start; check ~/.local/state/voicetype/daemon.log", file=sys.stderr)
    return 1
