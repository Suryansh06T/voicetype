"""Executable entry point for ``python -m voicetype``."""

from __future__ import annotations

from .cli import main


def _entrypoint() -> int:
    try:
        return main()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except BrokenPipeError:
        raise SystemExit(0) from None


if __name__ == "__main__":
    raise SystemExit(_entrypoint())
