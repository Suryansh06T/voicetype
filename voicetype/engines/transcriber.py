"""Engine selection, ordering, and fallback orchestration."""

from __future__ import annotations

import time
from pathlib import Path

from ..audio import wav_peak
from .cloud import CloudEngine
from ..config import CLOUD_ENGINES, ENGINE_LABELS, Config, fallback_engines, primary_engine
from .base import TranscriptionEngine
from .deepgram import DeepgramEngine
from ..errors import EngineError
from .openrouter import OpenRouterEngine
from ..runtime import LOGGER, MS_PER_SECOND
from .whisper import WhisperCppEngine


class Transcriber:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.deepgram = DeepgramEngine(cfg)
        self.openrouter = OpenRouterEngine(cfg)
        self.whisper = WhisperCppEngine(cfg)
        self.engines: dict[str, TranscriptionEngine] = {
            "deepgram": self.deepgram,
            "openrouter": self.openrouter,
            "whisper_cpp": self.whisper,
        }

    def engine_chain(self, force: str | None = None) -> list[str]:
        if force:
            return [force]
        e = self.cfg["engine"]
        chain = [primary_engine(self.cfg)]
        if bool(e.get("fallback_enabled", True)):
            for name in fallback_engines(self.cfg):
                if name not in chain:
                    chain.append(name)
        return chain

    def has_speech(self, wav_path: Path, chain: list[str]) -> bool:
        """Cheap peak gate first, then the Silero gate when it is worth it.

        Cloud engines already handle normal speech well, and the Silero binary
        costs ~100 ms.  ``vad_gate_cloud = auto`` therefore runs it only for
        quiet/ambiguous clips; true silence is rejected by the peak check.
        """
        acfg = self.cfg["audio"]
        if not bool(acfg.get("vad_gate", True)):
            return True

        peak = wav_peak(wav_path)
        silence_peak = int(acfg.get("silence_peak", 100) or 0)
        if peak < silence_peak:
            LOGGER.info(
                "fast VAD gate: peak=%d below silence threshold %d; no speech",
                peak, silence_peak,
            )
            return False

        first = chain[0] if chain else "whisper_cpp"
        if first in CLOUD_ENGINES:
            mode = str(acfg.get("vad_gate_cloud", "auto") or "auto").lower()
            if mode == "never":
                return True
            if mode == "auto":
                speech_peak = int(acfg.get("speech_peak", 4000) or 0)
                if peak >= speech_peak:
                    LOGGER.debug("fast VAD gate: peak=%d; skipping Silero", peak)
                    return True
        return self.whisper.has_speech(wav_path)

    @staticmethod
    def _cloud_skip_reason(engine: CloudEngine) -> str | None:
        if not engine.configured():
            return "API key not set"
        remaining = engine.cooldown_remaining()
        if remaining > 0:
            return f"cooling down for {remaining}s"
        return None

    def _attempt_engine(
        self,
        name: str,
        engine: TranscriptionEngine,
        wav_path: Path,
        errors: list[str],
    ) -> tuple[str, str | None, bool]:
        """Run one engine and return (text, engine_name, done)."""
        label = getattr(engine, "label", ENGINE_LABELS.get(name, name))
        if isinstance(engine, CloudEngine):
            skip_reason = self._cloud_skip_reason(engine)
            if skip_reason:
                errors.append(f"{label}: {skip_reason}")
                return "", None, False
        started = time.monotonic()
        try:
            text = engine.transcribe(wav_path)
        except EngineError as exc:
            elapsed_ms = (time.monotonic() - started) * MS_PER_SECOND
            errors.append(f"{label}: {exc}")
            if isinstance(engine, CloudEngine) and exc.cooldown:
                engine.mark_failure(exc)
            LOGGER.info("%s failed after %.0f ms: %s", label, elapsed_ms, exc)
            return "", None, False
        elapsed_ms = (time.monotonic() - started) * MS_PER_SECOND
        if text:
            LOGGER.info("%s transcribed in %.0f ms", label, elapsed_ms)
            return text, name, True
        errors.append(f"{label}: empty transcript")
        LOGGER.info("%s returned no text after %.0f ms", label, elapsed_ms)
        if isinstance(engine, CloudEngine) and not self.whisper.has_speech(wav_path):
            LOGGER.info("%s returned no text and VAD found no speech; stopping", label)
            return "", None, True
        return "", None, False

    def transcribe_with_fallback(
        self,
        wav_path: Path,
        force: str | None = None,
        skip: set[str] | tuple[str, ...] = (),
    ) -> tuple[str, str | None, list[str]]:
        """Return (text, engine_name, fallback_errors).

        engine_name is None when the local VAD gate finds no speech.
        """
        chain = [name for name in self.engine_chain(force) if name not in skip]
        if not chain:
            raise EngineError("no transcription engine available")
        if not self.has_speech(wav_path, chain):
            LOGGER.info("VAD gate found no speech; skipping engines")
            return "", None, []
        errors: list[str] = []
        for name in chain:
            engine = self.engines.get(name)
            if engine is None:
                errors.append(f"{name}: unknown engine")
                continue
            text, used_name, done = self._attempt_engine(name, engine, wav_path, errors)
            if done:
                return text, used_name, errors
        if not errors:
            errors.append("no transcription engine available")
        raise EngineError("; ".join(errors))

    def warm(self) -> None:
        engine = self.engines.get(primary_engine(self.cfg))
        if isinstance(engine, CloudEngine):
            engine.warm()

    def close(self) -> None:
        for engine in self.engines.values():
            if isinstance(engine, CloudEngine):
                engine.close()
