"""Daemon socket server, locking, and process lifecycle."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, TextIO, TYPE_CHECKING

from .config import (
    LOCK_PATH,
    PID_PATH,
    SOCKET_PATH,
    STATE_PATH,
    atomic_write_text,
    ensure_dirs,
)
from .runtime import LOGGER, setup_logging

if TYPE_CHECKING:
    from .daemon import Daemon
    from .engines.deepgram import DeepgramStream

MAX_REQUEST_BYTES = 8192
SERVER_BACKLOG = 8
ACCEPT_POLL_SECONDS = 0.5


@dataclass
class RuntimeState:
    timer: threading.Timer | None = None
    worker: threading.Thread | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    cancel: threading.Event = field(default_factory=threading.Event)
    prepare_cancel: threading.Event = field(default_factory=threading.Event)
    prepare_token: int = 0
    shutdown: threading.Event = field(default_factory=threading.Event)
    server: socket.socket | None = None
    session: int = 0
    stream: DeepgramStream | None = None
    lock_fh: TextIO | None = None


def acquire_lock(rt: RuntimeState) -> bool:
    ensure_dirs()
    fh = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        with contextlib.suppress(OSError):
            fh.close()
        return False
    rt.lock_fh = fh
    fh.write(str(os.getpid()))
    fh.flush()
    return True


def handle_connection(daemon: "Daemon", conn: socket.socket) -> None:
    try:
        conn.settimeout(3)
        data = b""
        while b"\n" not in data and len(data) < MAX_REQUEST_BYTES:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        try:
            request = json.loads(data.decode("utf-8").strip() or "{}")
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            cmd = str(request.get("cmd", ""))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            response: dict[str, Any] = {"ok": False, "error": "invalid JSON"}
        else:
            try:
                response = daemon.handle(cmd)
            except Exception as exc:  # noqa: BLE001 - command boundary
                LOGGER.exception("command failed: %s", cmd)
                response = {"ok": False, "error": str(exc)}
        conn.sendall((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception:  # noqa: BLE001 - keep the daemon alive if a client breaks
        LOGGER.debug("connection error", exc_info=True)
    finally:
        with contextlib.suppress(OSError):
            conn.close()


def prewarm(daemon: "Daemon") -> None:
    try:
        ok, backend, elapsed = daemon.transcriber.whisper.probe()
        LOGGER.info(
            "local engine prewarm: backend=%s ok=%s elapsed=%.2fs",
            backend, ok, elapsed,
        )
    except Exception:  # noqa: BLE001 - prewarm is best effort
        LOGGER.warning("local engine prewarm failed", exc_info=True)


def prewarm_cloud(daemon: "Daemon") -> None:
    try:
        daemon.transcriber.warm()
        LOGGER.info("cloud connection warmed")
    except Exception:  # noqa: BLE001 - prewarm is best effort
        LOGGER.warning("cloud connection prewarm failed", exc_info=True)


def _serve_loop(daemon: "Daemon", server: socket.socket) -> None:
    rt = daemon._rt
    while not rt.shutdown.is_set():
        try:
            conn, _ = server.accept()
        except socket.timeout:
            LOGGER.debug("daemon accept timed out; polling again")
            continue
        except OSError:
            break
        threading.Thread(
            target=handle_connection,
            args=(daemon, conn),
            daemon=True,
        ).start()


def run_daemon(daemon: "Daemon") -> int:
    setup_logging(foreground=True)
    rt = daemon._rt
    if not acquire_lock(rt):
        print("voicetype daemon is already running", file=sys.stderr)
        return 1
    ensure_dirs()
    try:
        for path in (SOCKET_PATH, PID_PATH):
            with contextlib.suppress(OSError):
                path.unlink()
        atomic_write_text(PID_PATH, str(os.getpid()), 0o600)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(SOCKET_PATH))
        os.chmod(SOCKET_PATH, 0o600)
        server.listen(SERVER_BACKLOG)
        server.settimeout(ACCEPT_POLL_SECONDS)
        rt.server = server

        def _stop(_signum: int, _frame: Any) -> None:
            rt.shutdown.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        daemon.status.state = "idle"
        daemon.status.since = time.time()
        daemon.status.last_engine = None
        daemon.status.last_error = None
        daemon.write_state()
        LOGGER.info("daemon started pid=%s", os.getpid())
        print(
            f"voicetype daemon running (pid {os.getpid()})",
            file=sys.stderr,
            flush=True,
        )
        if bool(daemon.cfg["engine"]["whisper_cpp"].get("prewarm", True)):
            threading.Thread(target=prewarm, args=(daemon,), daemon=True).start()
        threading.Thread(target=prewarm_cloud, args=(daemon,), daemon=True).start()
        _serve_loop(daemon, server)
    finally:
        shutdown_daemon(daemon)
    return 0


def shutdown_daemon(daemon: "Daemon") -> None:
    rt = daemon._rt
    rt.shutdown.set()
    with rt.lock:
        rt.session += 1
        rt.cancel.set()
        rt.prepare_cancel.set()
        if rt.timer:
            rt.timer.cancel()
            rt.timer = None
        stream = rt.stream
        rt.stream = None
        daemon.recorder.cancel_capture()
        daemon.transcriber.whisper.cancel_current()
    if stream is not None:
        stream.abort()
    if rt.server:
        with contextlib.suppress(OSError):
            rt.server.close()
        rt.server = None
    own_pid = str(os.getpid())
    try:
        pid_text = PID_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        pid_text = ""
    if pid_text == own_pid:
        for path in (SOCKET_PATH, PID_PATH, STATE_PATH):
            with contextlib.suppress(OSError):
                path.unlink()
    else:
        # A replacement daemon may already own these paths.  Never delete
        # its socket/PID/state from the old process.
        LOGGER.warning("not removing runtime files owned by another daemon")
    if rt.lock_fh:
        with contextlib.suppress(OSError):
            fcntl.flock(rt.lock_fh.fileno(), fcntl.LOCK_UN)
            rt.lock_fh.close()
        rt.lock_fh = None
    daemon.transcriber.close()
    LOGGER.info("daemon stopped")
