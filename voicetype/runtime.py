"""Logging, desktop notifications, and daemon lifecycle helpers."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import logging.handlers
import os
import sys
import time

from .command import DEVNULL, SubprocessError, run
from .config import APP, Config, LOCK_PATH, LOG_PATH, PID_PATH, ensure_dirs

LOGGER = logging.getLogger(APP)
MS_PER_SECOND = 1000.0


def setup_logging(foreground: bool = False) -> None:
    ensure_dirs()
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    LOGGER.addHandler(fh)
    if foreground:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        LOGGER.addHandler(sh)


def notify(cfg: Config, title: str, body: str, urgency: str = "normal") -> None:
    mode = cfg.get("ui", {}).get("notifications", "errors")
    if mode == "none" or (mode == "errors" and urgency != "critical"):
        return
    cmd = ["notify-send", "-a", APP, "-u", urgency, "-i", "audio-input-microphone", title, body]
    try:
        run(cmd, timeout=5, check=False, stdout=DEVNULL, stderr=DEVNULL)
    except (OSError, SubprocessError, ValueError):
        LOGGER.debug("notify-send failed", exc_info=True)


def signal_waybar(cfg: Config) -> None:
    sig = int(cfg.get("ui", {}).get("waybar_signal", 8) or 0)
    if sig <= 0:
        return
    try:
        run(
            ["pkill", f"-RTMIN+{sig}", "-x", "waybar"],
            timeout=3,
            check=False,
            stdout=DEVNULL,
            stderr=DEVNULL,
        )
    except (OSError, SubprocessError, ValueError):
        LOGGER.debug("could not signal waybar", exc_info=True)


def daemon_alive() -> bool:
    try:
        pid = int(PID_PATH.read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def daemon_lock_free() -> bool:
    """True when no daemon holds the runtime lock."""
    if not LOCK_PATH.parent.exists():
        return True
    try:
        fh = open(LOCK_PATH, "a+", encoding="utf-8")
    except OSError:
        # No usable lock file means there is no daemon to wait for.
        return True
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            fh.close()


def wait_for_daemon_exit(timeout: float = 10.0) -> bool:
    """Wait until the previous daemon has released its PID and lock."""
    deadline = time.time() + max(0.1, timeout)
    while time.time() < deadline:
        if not daemon_alive() and daemon_lock_free():
            return True
        time.sleep(0.1)
    return False

