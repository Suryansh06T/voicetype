"""Thin wrappers around subprocess for consistent timeouts and safety."""

from __future__ import annotations

import contextlib
import subprocess  # nosec B404 - fixed argv subprocess calls are central to this tool
from typing import Any

Popen = subprocess.Popen
SubprocessError = subprocess.SubprocessError
TimeoutExpired = subprocess.TimeoutExpired
DEVNULL = subprocess.DEVNULL
PIPE = subprocess.PIPE
STDOUT = subprocess.STDOUT


def run(cmd: list[str], *, timeout: float, **kwargs: Any) -> subprocess.CompletedProcess:
    """Run a fixed argv command with a mandatory timeout."""
    kwargs.setdefault("check", False)
    return subprocess.run(cmd, timeout=timeout, **kwargs)  # nosec B603 B607


def popen(cmd: list[str], **kwargs: Any) -> Popen:
    """Start a long-running fixed argv child process (no shell expansion).

    Long-running children (the recorder, the daemon) manage their own
    lifecycle; callers enforce timeouts through wait/communicate where needed.
    """
    return Popen(cmd, **kwargs)


def terminate_process(proc: Popen, grace: float = 1.0) -> None:
    """Best-effort terminate, escalating to kill if the child ignores SIGTERM."""
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=grace)
        return
    except TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(TimeoutExpired):
            proc.wait(timeout=grace)
