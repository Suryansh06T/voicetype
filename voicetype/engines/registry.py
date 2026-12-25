"""Central registry for engine classes and readiness mapping."""

from __future__ import annotations

from ..config import Config, ENGINE_LABELS
from .cloud import CloudEngine
from .deepgram import DeepgramEngine
from .openrouter import OpenRouterEngine

CLOUD_ENGINE_TYPES: dict[str, type[CloudEngine]] = {
    "deepgram": DeepgramEngine,
    "openrouter": OpenRouterEngine,
}


def create_cloud_engine(cfg: Config, name: str) -> CloudEngine:
    engine_type = CLOUD_ENGINE_TYPES.get(name)
    if engine_type is None:
        raise ValueError(f"unknown cloud engine: {name}")
    return engine_type(cfg)


def engine_ready(transcriber: object, name: str) -> bool:
    if name == "deepgram":
        return bool(getattr(transcriber, "deepgram").configured())
    if name == "openrouter":
        return bool(getattr(transcriber, "openrouter").configured())
    if name == "whisper_cpp":
        return bool(getattr(transcriber, "whisper").available())
    return False


def engine_label(name: str) -> str:
    return ENGINE_LABELS.get(name, name)
