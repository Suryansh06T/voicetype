"""Command-line interface and command handlers."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .capture.bluetooth import (
    BluetoothProfileError,
    claim_bluetooth,
    release_bluetooth,
)
from .client import (
    read_state,
    restart_daemon,
    send_command,
)
from .config import (
    APP,
    ENGINE_LABELS,
    RAW_PATH,
    WAV_PATH,
    Config,
    load_config,
)
from .daemon import Daemon
from .doctor import cmd_doctor
from .errors import EngineError
from .capture.recorder import Recorder
from .runtime import MS_PER_SECOND, daemon_alive, wait_for_daemon_exit
from .settings.settings_cli import cmd_engine, cmd_key, cmd_mic
from .status import status_text, waybar_payload
from .engines.transcriber import Transcriber


def cmd_daemon(args: argparse.Namespace) -> int:
    if args.replace:
        with contextlib.suppress(RuntimeError, OSError):
            send_command("shutdown", autostart=False)
        if not wait_for_daemon_exit(10.0):
            print("could not stop the running daemon", file=sys.stderr)
            return 1
    return Daemon().run()


def cmd_control(cmd: str) -> int:
    deadline = time.time() + 0.6 if cmd == "stop" else 0.0
    while True:
        try:
            response = send_command(cmd)
        except (RuntimeError, OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if response.get("ok"):
            print(json.dumps(response, ensure_ascii=False))
            return 0
        error = str(response.get("error", "command failed"))
        # A quick tap can make "stop" arrive before the daemon has processed
        # the matching "start". Retry briefly instead of leaving it recording.
        if (
            cmd == "stop"
            and response.get("code") == "not_recording"
            and time.time() < deadline
        ):
            time.sleep(0.05)
            continue
        print(error, file=sys.stderr)
        return 1


def cmd_release(args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        result = release_bluetooth(cfg, args.mode)
    except (BluetoothProfileError, EngineError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_claim(_args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        result = claim_bluetooth(cfg)
    except (BluetoothProfileError, EngineError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


def record_for(seconds: float, cfg: Config) -> Path:
    recorder = Recorder(cfg)
    recorder.start()
    print(f"Recording {seconds:.1f}s…", file=sys.stderr)
    try:
        time.sleep(max(0.1, seconds))
    finally:
        wav_path, duration = recorder.stop()
    print(f"Captured {duration:.1f}s", file=sys.stderr)
    return wav_path


def cmd_test(args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        wav_path = record_for(float(args.seconds), cfg)
    except (EngineError, OSError, ValueError) as exc:
        print(f"recording failed: {exc}", file=sys.stderr)
        return 1
    transcriber = Transcriber(cfg)
    started = time.monotonic()
    try:
        text, engine, errors = transcriber.transcribe_with_fallback(wav_path, force=args.engine)
    except (EngineError, OSError, ValueError) as exc:
        print(f"transcription failed: {exc}", file=sys.stderr)
        return 1
    finally:
        elapsed_ms = (time.monotonic() - started) * MS_PER_SECOND
        transcriber.close()
        for path in (RAW_PATH, WAV_PATH):
            with contextlib.suppress(OSError):
                path.unlink()
    if engine:
        print(f"engine: {ENGINE_LABELS.get(engine, engine)} ({elapsed_ms:.0f} ms)")
    if errors:
        print("fallback errors: " + "; ".join(errors), file=sys.stderr)
    print(text if text else "(no speech detected)")
    return 0


def cmd_transcribe(args: argparse.Namespace) -> int:
    cfg = load_config()
    path = Path(args.file).expanduser()
    if not path.exists():
        print(f"file not found: {path}", file=sys.stderr)
        return 1
    transcriber = Transcriber(cfg)
    started = time.monotonic()
    try:
        text, engine, errors = transcriber.transcribe_with_fallback(path, force=args.engine)
    except (EngineError, OSError, ValueError) as exc:
        print(f"transcription failed: {exc}", file=sys.stderr)
        return 1
    finally:
        elapsed_ms = (time.monotonic() - started) * MS_PER_SECOND
        transcriber.close()
    if engine:
        print(f"engine: {ENGINE_LABELS.get(engine, engine)} ({elapsed_ms:.0f} ms)")
    if errors:
        print("fallback errors: " + "; ".join(errors), file=sys.stderr)
    print(text if text else "(no speech detected)")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    if not daemon_alive():
        if args.json:
            print(json.dumps({"state": "offline", "daemon": False}, ensure_ascii=False))
        else:
            print("state: offline")
            print("daemon: not running")
        return 0
    state = read_state()
    if not state:
        print("daemon is running but state is unavailable", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
    else:
        print(status_text(state))
    return 0


def cmd_waybar(_args: argparse.Namespace) -> int:
    print(json.dumps(waybar_payload(), ensure_ascii=False))
    return 0


def cmd_restart(_args: Any) -> int:
    return restart_daemon()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP,
        description="Deepgram/OpenRouter voice typing for Hyprland/Waybar with local whisper.cpp fallback.",
    )
    parser.add_argument("--version", action="version", version=f"{APP} {__version__}")
    sub = parser.add_subparsers(dest="command")

    for name, help_text in (
        ("start", "start recording (used by hold-to-talk)"),
        ("stop", "stop recording and transcribe (used by hold-to-talk release)"),
        ("toggle", "toggle recording"),
        ("cancel", "cancel recording/transcription"),
    ):
        sub.add_parser(name, help=help_text)

    p_status = sub.add_parser("status", help="show daemon state")
    p_status.add_argument("--json", action="store_true")

    sub.add_parser("waybar", help="emit Waybar JSON for the custom module")
    p_daemon = sub.add_parser("daemon", help="run the daemon in the foreground")
    p_daemon.add_argument("--replace", action="store_true", help="replace a running daemon")

    p_test = sub.add_parser("test", help="record and transcribe in the foreground")
    p_test.add_argument("seconds", nargs="?", type=float, default=4.0)
    p_test.add_argument("--engine", choices=sorted(ENGINE_LABELS), default=None)

    p_tr = sub.add_parser("transcribe", help="transcribe an existing WAV file")
    p_tr.add_argument("file")
    p_tr.add_argument("--engine", choices=sorted(ENGINE_LABELS), default=None)

    p_doc = sub.add_parser("doctor", help="check dependencies, mic, engines and integrations")
    p_doc.add_argument(
        "--online", action="store_true", help="make a tiny request to the active cloud engine"
    )

    p_key = sub.add_parser("key", help="manage cloud API keys")
    p_key.add_argument("action", choices=("set", "status", "clear"))
    p_key.add_argument(
        "engine", nargs="?", choices=("deepgram", "openrouter"), default=None,
        help="engine to manage (default: active cloud primary, else deepgram; status shows both)",
    )

    p_engine = sub.add_parser(
        "engine", help="show or switch the primary transcription engine"
    )
    p_engine.add_argument("engine", nargs="?", choices=sorted(ENGINE_LABELS))

    p_mic = sub.add_parser(
        "mic", help="show or switch the capture microphone profile"
    )
    p_mic.add_argument("target", nargs="?", choices=("internal", "headset"))

    p_release = sub.add_parser(
        "release", help="release the Bluetooth headset for the phone"
    )
    p_release.add_argument(
        "mode", nargs="?", choices=("suspend", "off", "disconnect"),
        default="off",
    )
    sub.add_parser("claim", help="reconnect/restore the headset for laptop audio")

    sub.add_parser("restart", help="restart the daemon")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    handlers: dict[str, Any] = {
        "start": lambda _a: cmd_control("start"),
        "stop": lambda _a: cmd_control("stop"),
        "toggle": lambda _a: cmd_control("toggle"),
        "cancel": lambda _a: cmd_control("cancel"),
        "status": cmd_status,
        "waybar": cmd_waybar,
        "daemon": cmd_daemon,
        "test": cmd_test,
        "transcribe": cmd_transcribe,
        "doctor": cmd_doctor,
        "key": cmd_key,
        "engine": cmd_engine,
        "mic": cmd_mic,
        "release": cmd_release,
        "claim": cmd_claim,
        "restart": cmd_restart,
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        return 0
    return handler(args)
