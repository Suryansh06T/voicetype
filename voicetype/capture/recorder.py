"""PipeWire capture process and streaming audio lifecycle."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..audio import raw_to_wav
from .bluetooth import bluetooth_source_names
from .bluetooth_session import BluetoothProfileSession
from ..command import PIPE, Popen, SubprocessError, TimeoutExpired, popen, run, terminate_process
from ..config import RAW_PATH, RUNTIME_DIR, WAV_PATH, Config, ensure_dirs
from ..errors import BluetoothCancelled, EngineError
from ..runtime import LOGGER, MS_PER_SECOND

PACTL_INFO_TIMEOUT_SECONDS = 6.0
START_SETTLE_SECONDS = 0.03
STOP_GRACE_SECONDS = 2.0
STOP_KILL_GRACE_SECONDS = 1.0


@dataclass
class _CaptureState:
    proc: Popen | None = None
    raw_fh: BinaryIO | None = None
    err_fh: BinaryIO | None = None
    pump_thread: threading.Thread | None = None
    started_at: float = 0.0
    run_gen: int = 0
    starting: bool = False


def _pump_stdout(
    proc: Popen,
    raw_fh: BinaryIO,
    sink: Callable[[bytes], object] | None,
) -> None:
    """Tee raw PCM from pw-record to the raw file and an optional sink."""
    fd = proc.stdout.fileno() if proc.stdout is not None else -1
    active_sink = sink
    try:
        while fd >= 0:
            try:
                chunk = os.read(fd, 2048)
            except OSError:
                break
            if not chunk:
                break
            try:
                raw_fh.write(chunk)
            except (OSError, ValueError):
                LOGGER.debug("raw recorder write failed", exc_info=True)
                break
            if active_sink is not None:
                try:
                    active_sink(chunk)
                except (OSError, ValueError, RuntimeError, EngineError):
                    LOGGER.debug("audio stream sink failed", exc_info=True)
                    active_sink = None
    finally:
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()


def _teardown_recording(rec: Recorder) -> None:
    """Stop the capture process without touching the Bluetooth profile."""
    with rec._lock:
        proc = rec._state.proc
        rec._state.proc = None
        pump = rec._state.pump_thread
        rec._state.pump_thread = None
    if proc and proc.poll() is None:
        terminate_process(proc, grace=1.0)
    if pump and pump.is_alive():
        pump.join(timeout=1.5)
        if pump.is_alive() and proc and proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
            pump.join(timeout=0.5)
    with rec._lock:
        rec._close_files()


def _wait_capture_cleanup(rec: Recorder) -> None:
    deadline = time.time() + 10.0
    while rec._state.starting and time.time() < deadline:
        time.sleep(0.02)


def _claim_generation(rec: Recorder) -> int:
    with rec._lock:
        if rec._state.starting:
            raise EngineError("recorder is still starting")
        rec._state.run_gen += 1
        gen = rec._state.run_gen
        rec._state.starting = True
        rec._bt.reset()
        return gen


def _capture_command(rec: Recorder) -> list[str]:
    cmd = [
        "pw-record",
        "--raw",
        "--rate", str(int(rec.acfg.get("sample_rate", 16000))),
        "--channels", str(int(rec.acfg.get("channels", 1))),
        "--format", "s16",
    ]
    if rec.target_device:
        cmd += ["--target", rec.target_device]
    cmd.append("-")
    # pw-record block-buffers stdout when it is a pipe (~128 ms at 16 kHz
    # mono). Disable buffering so the live transcript gets audio promptly.
    stdbuf = shutil.which("stdbuf")
    if stdbuf:
        cmd = [stdbuf, "-o0"] + cmd
    return cmd


def _spawn_capture(
    rec: Recorder,
    gen: int,
    sink: Callable[[bytes], object] | None,
) -> bool:
    """Start pw-record for gen unless cancelled. Returns True if cancelled."""
    with rec._lock:
        if gen != rec._state.run_gen:
            return True
        rec._state.raw_fh = open(RAW_PATH, "wb", buffering=0)
        rec._state.err_fh = open(RUNTIME_DIR / "recorder.err", "wb")
        try:
            rec._state.proc = popen(
                _capture_command(rec),
                stdout=PIPE,
                stderr=rec._state.err_fh,
                start_new_session=True,
                bufsize=0,
            )
        except (OSError, ValueError, SubprocessError):
            rec._close_files()
            raise
        pump = threading.Thread(
            target=_pump_stdout,
            args=(rec._state.proc, rec._state.raw_fh, sink),
            name="recorder-pump",
            daemon=True,
        )
        rec._state.pump_thread = pump
        pump.start()
        rec._state.started_at = time.time()
        return False


def _check_capture_started(rec: Recorder, gen: int) -> bool:
    """Return True when the started capture should still be kept."""
    time.sleep(START_SETTLE_SECONDS)
    with rec._lock:
        proc = rec._state.proc
        canceled = gen != rec._state.run_gen
    if proc is None:
        return False
    if canceled:
        _teardown_recording(rec)
        rec._bt.restore_profile()
        return False
    if proc.poll() is not None:
        detail = rec._error_text()
        _teardown_recording(rec)
        raise EngineError(f"pw-record failed to start: {detail}")
    return True


def _start_recording(
    rec: Recorder, sink: Callable[[bytes], object] | None
) -> int:
    with rec._lock:
        if rec._state.proc and rec._state.proc.poll() is None:
            return rec._state.run_gen
        if rec._state.starting:
            # Another attempt is still unwinding. Abandon it and wait for its
            # cleanup instead of letting two recorders race.
            rec._state.run_gen += 1
    _wait_capture_cleanup(rec)
    # A previous A2DP restore runs in the background after stop().  Let it
    # finish before switching this recording's card to HFP.
    rec._bt.join_restore()
    gen = _claim_generation(rec)
    try:
        ensure_dirs()
        for path in (RAW_PATH, WAV_PATH):
            with contextlib.suppress(OSError):
                path.unlink()
        rec._prepare_device(gen)
        if _spawn_capture(rec, gen, sink):
            rec._bt.restore_profile()
            return gen
        _check_capture_started(rec, gen)
    except (EngineError, BluetoothCancelled, OSError, ValueError, RuntimeError, SubprocessError):
        _teardown_recording(rec)
        rec._bt.restore_profile()
        raise
    finally:
        with rec._lock:
            rec._state.starting = False
    return gen


def _wait_for_process_exit(proc: Popen) -> None:
    try:
        proc.wait(timeout=STOP_GRACE_SECONDS)
    except TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=STOP_KILL_GRACE_SECONDS)
        except TimeoutExpired:
            proc.kill()
            proc.wait(timeout=STOP_KILL_GRACE_SECONDS)


def _finish_capture(rec: Recorder, proc: Popen, pump: threading.Thread | None) -> None:
    tail_ms = float(rec.acfg.get("stop_tail_ms", 0) or 0)
    if tail_ms > 0 and proc.poll() is None:
        time.sleep(tail_ms / MS_PER_SECOND)
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
    _wait_for_process_exit(proc)
    if pump and pump.is_alive():
        pump.join(timeout=2.0)
        if pump.is_alive() and proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
            pump.join(timeout=0.5)
    rec._close_files()


class Recorder:
    def __init__(self, cfg: Config):
        self.acfg = cfg["audio"]
        self.target_device = ""
        self.fallback_used = False
        self.fallback_reason = ""
        self._lock = threading.RLock()
        self._state = _CaptureState()
        self._bt = BluetoothProfileSession(cfg, self._aborted)

    def available(self) -> bool:
        return shutil.which("pw-record") is not None

    @staticmethod
    def _is_bluetooth_source(device: str) -> bool:
        return device.startswith("bluez_input.")

    def default_internal_source(self) -> str:
        try:
            proc = run(
                ["pactl", "info"],
                capture_output=True,
                text=True,
                timeout=PACTL_INFO_TIMEOUT_SECONDS,
            )
            for line in proc.stdout.splitlines():
                if line.startswith("Default Source:"):
                    name = line.split(":", 1)[1].strip()
                    if name and not name.startswith("bluez_input.") \
                            and not name.endswith(".monitor"):
                        return name
        except (OSError, TimeoutExpired):
            LOGGER.debug("could not query pactl default source", exc_info=True)
        return ""

    def resolve_internal_device(self) -> str:
        """Pick the best non-Bluetooth capture source that actually exists."""
        names = [n for n in bluetooth_source_names()
                 if n and not n.startswith("bluez_input.") and not n.endswith(".monitor")]
        candidates: list[str] = []
        explicit = str(self.acfg.get("internal_device", "") or "").strip()
        if explicit:
            candidates.append(explicit)
        default = self.default_internal_source()
        if default:
            candidates.append(default)
        candidates.extend(n for n in names if n.startswith("alsa_input."))
        seen: set[str] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate in names:
                return candidate
        return ""

    def _aborted(self, gen: int | None) -> bool:
        if gen is None:
            return False
        with self._lock:
            return gen != self._state.run_gen

    def _prepare_device(self, gen: int | None) -> None:
        device = str(self.acfg.get("device", "") or "").strip()
        resolved, used, reason = self._bt.prepare(
            device, gen, self.resolve_internal_device
        )
        self.target_device = resolved
        self.fallback_used = used
        self.fallback_reason = reason

    def _error_text(self) -> str:
        try:
            if self._state.err_fh:
                self._state.err_fh.flush()
        except (OSError, ValueError):
            LOGGER.debug("could not flush recorder stderr", exc_info=True)
        try:
            text = (RUNTIME_DIR / "recorder.err").read_text(errors="replace").strip()
        except OSError:
            text = ""
        lines = [line for line in text.splitlines() if line.strip()]
        return " | ".join(lines[-3:])[:400] or "no error output"

    def _close_files(self) -> None:
        for fh in (self._state.raw_fh, self._state.err_fh):
            if fh:
                with contextlib.suppress(OSError):
                    fh.close()
        self._state.raw_fh = None
        self._state.err_fh = None

    def start(self, sink: Callable[[bytes], object] | None = None) -> int:
        return _start_recording(self, sink)

    def stop(self) -> tuple[Path, float]:
        with self._lock:
            proc = self._state.proc
            pump = self._state.pump_thread
            if not proc:
                raise EngineError("not recording")
            try:
                _finish_capture(self, proc, pump)
            finally:
                self._state.proc = None
                self._state.pump_thread = None
            rate = int(self.acfg.get("sample_rate", 16000))
            channels = int(self.acfg.get("channels", 1))
            try:
                duration = raw_to_wav(RAW_PATH, WAV_PATH, rate, channels)
            finally:
                # Restoring A2DP can take ~0.5-1 s.  Do it in parallel with
                # transcription instead of blocking release-to-text.
                self._bt.start_restore()
            return WAV_PATH, duration

    def cancel_capture(self, gen: int | None = None) -> None:
        # Invalidate the capture generation first so an in-flight start() does
        # not open a recorder after we return.  Only this generation's capture
        # is affected; a newer recording is left alone.
        with self._lock:
            if gen is not None and gen != self._state.run_gen:
                return
            self._state.run_gen += 1
            starting = self._state.starting
        _teardown_recording(self)
        if not starting:
            self._bt.join_restore()
            self._bt.restore_profile()
        for path in (RAW_PATH, WAV_PATH):
            with contextlib.suppress(OSError):
                path.unlink()
