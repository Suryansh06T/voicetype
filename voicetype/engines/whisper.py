"""Local whisper.cpp transcription engine."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

from ..audio import write_silence_wav
from ..command import PIPE, Popen, SubprocessError, TimeoutExpired, popen, run
from ..config import (
    DEFAULT_MODEL,
    DEFAULT_VAD_MODEL,
    PROBE_SECONDS,
    RUNTIME_DIR,
    WHISPER_DIR,
    Config,
    ensure_dirs,
    expand_path,
)
from ..errors import EngineError
from ..runtime import LOGGER
from ..text import clean_text


PROCESS_KILL_GRACE_SECONDS = 3.0
VAD_TIMEOUT_SECONDS = 30.0


class WhisperCppEngine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.wcfg = cfg["engine"]["whisper_cpp"]
        self._proc: Popen | None = None
        self._proc_lock = threading.Lock()
        self._run_lock = threading.RLock()

    def binary(self) -> str | None:
        env_bin = os.environ.get("VOICETYPE_WHISPER_BIN")
        if env_bin and Path(env_bin).exists():
            return env_bin
        local = WHISPER_DIR / "bin" / "whisper-cli"
        if local.exists():
            return str(local)
        for name in ("whisper-cli", "whisper-cpp", "whisper"):
            found = shutil.which(name)
            if found:
                return found
        return None

    def model_path(self) -> Path:
        return expand_path(self.wcfg.get("model", DEFAULT_MODEL))

    def available(self) -> bool:
        return bool(self.binary()) and self.model_path().exists()

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        bin_dir = WHISPER_DIR / "bin"
        lib = WHISPER_DIR / "lib"
        lib64 = WHISPER_DIR / "lib64"
        paths = [str(p) for p in (bin_dir, lib, lib64) if p.exists()]
        if paths:
            old = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = ":".join(paths + ([old] if old else []))
        return env

    def cancel_current(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()

    def _require_binary(self) -> str:
        binary = self.binary()
        if not binary:
            raise EngineError(
                "whisper-cli not found; run install.sh or build-whisper.sh",
                retryable=False,
            )
        return binary

    def _require_model(self) -> Path:
        model = self.model_path()
        if not model.exists():
            raise EngineError(
                f"model missing: {model}; run install.sh to download it",
                retryable=False,
            )
        return model

    def _build_command(
        self,
        binary: str,
        model: Path,
        wav_path: Path,
        out_prefix: Path,
        *,
        verbose: bool,
        no_vad: bool,
        used_cpu: bool,
    ) -> list[str]:
        language = str(self.wcfg.get("language", "en") or "en")
        threads = int(self.wcfg.get("threads", 6) or 6)
        cmd = [
            binary,
            "-m", str(model),
            "-f", str(wav_path),
            "-l", language,
            "-t", str(threads),
            "-nt",
            "-otxt",
            "-of", str(out_prefix),
        ]
        prompt = str(self.wcfg.get("prompt") or "")
        if prompt:
            cmd += ["--prompt", prompt]
        if not verbose:
            cmd.append("-np")
        if bool(self.wcfg.get("suppress_nst", True)):
            cmd.append("-sns")
        nth = self.wcfg.get("no_speech_threshold")
        if nth is not None:
            cmd += ["-nth", str(nth)]
        if not no_vad and bool(self.wcfg.get("vad", True)):
            vad_model = expand_path(self.wcfg.get("vad_model", DEFAULT_VAD_MODEL))
            if vad_model.exists():
                cmd += ["--vad", "-vm", str(vad_model),
                        "-vt", str(self.wcfg.get("vad_threshold", 0.5))]
            else:
                LOGGER.debug("VAD model missing: %s", vad_model)
        if used_cpu:
            cmd.append("-ng")
        return cmd

    def _execute(self, cmd: list[str], timeout: float) -> tuple[int, str, str]:
        proc = popen(cmd, stdout=PIPE, stderr=PIPE, env=self._env(), text=True)
        with self._proc_lock:
            self._proc = proc
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except TimeoutExpired as exc:
            self._kill_process(proc)
            raise EngineError(f"whisper.cpp timed out after {timeout:.0f}s") from exc
        finally:
            with self._proc_lock:
                if self._proc is proc:
                    self._proc = None
        return proc.returncode, stdout or "", stderr or ""

    @staticmethod
    def _kill_process(proc: Popen) -> None:
        proc.terminate()
        try:
            proc.communicate(timeout=PROCESS_KILL_GRACE_SECONDS)
        except TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            proc.communicate()

    def _recover_failure(
        self,
        wav_path: Path,
        *,
        verbose: bool,
        no_vad: bool,
        used_cpu: bool,
        use_gpu: bool,
        returncode: int,
        stdout: str,
        stderr: str,
    ) -> tuple[str, str, bool] | None:
        if returncode == 0:
            return None
        detail_lines = (stderr or stdout).strip().splitlines()
        detail = " | ".join(detail_lines[-4:])[:500]
        if not used_cpu and use_gpu:
            LOGGER.warning("whisper.cpp GPU run failed; retrying on CPU: %s", detail)
            text, cpu_stderr, _ = self._run(
                wav_path, no_gpu=True, verbose=verbose, no_vad=no_vad
            )
            return text, stderr + "\n" + cpu_stderr, True
        raise EngineError(f"whisper.cpp failed (exit {returncode}): {detail}")

    @staticmethod
    def _read_output(out_prefix: Path, stdout: str) -> str:
        try:
            return Path(str(out_prefix) + ".txt").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return stdout

    def _run(
        self,
        wav_path: Path,
        *,
        no_gpu: bool,
        verbose: bool,
        no_vad: bool = False,
    ) -> tuple[str, str, bool]:
        ensure_dirs()
        binary = self._require_binary()
        model = self._require_model()
        tmpdir = Path(tempfile.mkdtemp(prefix="vt-whisper-", dir=str(RUNTIME_DIR)))
        out_prefix = tmpdir / "out"
        timeout = float(self.wcfg.get("timeout_seconds", 120) or 120)
        use_gpu = bool(self.wcfg.get("use_gpu", True))
        used_cpu = no_gpu or not use_gpu

        cmd = self._build_command(
            binary, model, wav_path, out_prefix,
            verbose=verbose, no_vad=no_vad, used_cpu=used_cpu,
        )
        self._run_lock.acquire()
        try:
            rc, stdout, stderr = self._execute(cmd, timeout)
            recovered = self._recover_failure(
                wav_path,
                verbose=verbose,
                no_vad=no_vad,
                used_cpu=used_cpu,
                use_gpu=use_gpu,
                returncode=rc,
                stdout=stdout,
                stderr=stderr,
            )
            if recovered is not None:
                return recovered
            text = self._read_output(out_prefix, stdout)
            return clean_text(text), stderr, used_cpu
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            self._run_lock.release()

    def has_speech(self, wav_path: Path) -> bool:
        """Fast Silero VAD gate so silence never reaches an engine."""
        if not bool(self.cfg["audio"].get("vad_gate", True)):
            return True
        binary = WHISPER_DIR / "bin" / "whisper-vad-speech-segments"
        if not binary.exists():
            found = shutil.which("whisper-vad-speech-segments")
            if not found:
                return True
            binary = Path(found)
        vad_model = expand_path(self.wcfg.get("vad_model", DEFAULT_VAD_MODEL))
        if not vad_model.exists():
            return True
        cmd = [
            str(binary),
            "-vm", str(vad_model),
            "-f", str(wav_path),
            "-vspd", str(int(self.cfg["audio"].get("vad_min_speech_ms", 200))),
            "-np",
        ]
        try:
            proc = run(
                cmd,
                timeout=VAD_TIMEOUT_SECONDS,
                capture_output=True,
                text=True,
                env=self._env(),
            )
        except (OSError, SubprocessError, ValueError):
            LOGGER.debug("VAD gate failed", exc_info=True)
            return True
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        match = re.search(r"Detected\s+(\d+)\s+speech segments", output, re.IGNORECASE)
        if not match:
            return True
        count = int(match.group(1))
        LOGGER.debug("VAD gate: %d speech segment(s)", count)
        return count > 0

    def transcribe(self, wav_path: Path) -> str:
        try:
            text, _stderr, _used_cpu = self._run(wav_path, no_gpu=False, verbose=False)
        except EngineError:
            raise
        except (OSError, ValueError, RuntimeError, SubprocessError) as exc:
            raise EngineError(f"whisper.cpp failed: {exc}") from exc
        return text

    def probe(self) -> tuple[bool, str, float]:
        """Run a tiny local inference and report (ok, backend, seconds)."""
        ensure_dirs()
        silence = RUNTIME_DIR / "probe.wav"
        write_silence_wav(silence, PROBE_SECONDS)
        started = time.time()
        try:
            _text, stderr, used_cpu = self._run(
                silence, no_gpu=False, verbose=True, no_vad=True
            )
            backend = "CPU"
            low = (stderr or "").lower()
            if not used_cpu:
                if "vulkan" in low:
                    backend = "Vulkan"
                elif "cuda" in low:
                    backend = "CUDA"
                elif "metal" in low:
                    backend = "Metal"
                elif "blas" in low:
                    backend = "BLAS"
            return True, backend, time.time() - started
        except (EngineError, OSError, ValueError) as exc:
            return False, str(exc), time.time() - started
        finally:
            with contextlib.suppress(OSError):
                silence.unlink()
