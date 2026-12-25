"""Bluetooth HFP/A2DP profile management via PipeWire and BlueZ tools."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from ..command import TimeoutExpired, run
from ..config import STATE_PATH, Config, read_json
from ..errors import BluetoothProfileError, EngineError
from ..runtime import LOGGER

PACTL_TIMEOUT_SECONDS = 6.0
BLUETOOTHCTL_TIMEOUT_SECONDS = 15.0
DEVICE_POLL_SECONDS = 0.1
CARD_POLL_SECONDS = 0.3
PREFERRED_A2DP_PROFILES = ("a2dp-sink-sbc_xq", "a2dp-sink", "a2dp-sink-sbc")


def pactl_json(args: list[str]) -> list[Any] | dict[str, Any]:
    try:
        proc = run(
            ["pactl", "-f", "json", *args],
            capture_output=True,
            text=True,
            timeout=PACTL_TIMEOUT_SECONDS,
        )
    except (OSError, TimeoutExpired) as exc:
        raise BluetoothProfileError(f"pactl failed: {exc}") from exc
    if proc.returncode != 0:
        raise BluetoothProfileError(proc.stderr.strip() or f"pactl exited {proc.returncode}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise BluetoothProfileError("invalid pactl JSON") from exc
    return data if isinstance(data, (list, dict)) else {}


def bluetooth_card_from_source(source: str) -> str | None:
    match = re.match(r"^bluez_input\.([0-9A-Fa-f:_]+?)(?:\.\d+)?$", source)
    if not match:
        return None
    address = match.group(1).replace(":", "_").upper()
    return f"bluez_card.{address}"


def _card_address(card: str) -> str:
    return card.removeprefix("bluez_card.").replace("_", ":")


def find_card(card: str) -> dict[str, Any] | None:
    cards = pactl_json(["list", "cards"])
    if isinstance(cards, list):
        for info in cards:
            if isinstance(info, dict) and info.get("name") == card:
                return info
    return None


def set_card_profile(card: str, profile: str) -> None:
    try:
        proc = run(
            ["pactl", "set-card-profile", card, profile],
            capture_output=True,
            text=True,
            timeout=PACTL_TIMEOUT_SECONDS,
        )
    except (OSError, TimeoutExpired) as exc:
        raise BluetoothProfileError(f"pactl set-card-profile failed: {exc}") from exc
    if proc.returncode != 0:
        raise BluetoothProfileError(
            proc.stderr.strip() or f"could not switch {card} to {profile}"
        )


def wait_card_profile(card: str, profile: str, timeout: float) -> bool:
    deadline = time.time() + max(0.1, timeout)
    while time.time() < deadline:
        info = find_card(card)
        if info and info.get("active_profile") == profile:
            return True
        time.sleep(DEVICE_POLL_SECONDS)
    return False


def wait_bluetooth_source_ready(source: str, timeout: float) -> bool:
    """Wait for the HFP source to expose its headset input port.

    In A2DP the bluez_input node still exists as a placeholder with
    active_port=None.  Opening it too early yields zero frames.
    """
    deadline = time.time() + max(0.1, timeout)
    while time.time() < deadline:
        try:
            sources = pactl_json(["list", "sources"])
        except BluetoothProfileError:
            LOGGER.debug("could not list sources while waiting for %s", source)
            return False
        if isinstance(sources, list):
            for info in sources:
                if not isinstance(info, dict):
                    continue
                name = str(info.get("name", ""))
                if name == source or name.startswith(source + "."):
                    port = info.get("active_port")
                    if port and port not in ("unknown",):
                        return True
        time.sleep(DEVICE_POLL_SECONDS)
    return False


def choose_a2dp_profile(profiles: object) -> str | None:
    if not isinstance(profiles, dict):
        return None
    for candidate in PREFERRED_A2DP_PROFILES:
        if candidate in profiles:
            return candidate
    for name in profiles:
        if str(name).startswith("a2dp-sink"):
            return str(name)
    return None


def bluetooth_source_names() -> list[str]:
    try:
        sources = pactl_json(["list", "sources"])
        if isinstance(sources, list):
            return [
                str(source.get("name", ""))
                for source in sources
                if isinstance(source, dict) and source.get("name")
            ]
    except BluetoothProfileError:
        LOGGER.debug("pactl JSON source listing failed; trying short output")
    try:
        proc = run(
            ["pactl", "list", "short", "sources"],
            capture_output=True,
            text=True,
            timeout=PACTL_TIMEOUT_SECONDS,
        )
        if proc.returncode == 0:
            return [
                line.split("\t")[1]
                for line in proc.stdout.splitlines()
                if len(line.split("\t")) > 1
            ]
    except (OSError, TimeoutExpired):
        LOGGER.debug("pactl short source listing failed", exc_info=True)
    return []


def resolve_bluetooth_source(source: str) -> str | None:
    names = bluetooth_source_names()
    if source in names:
        return source
    for name in names:
        if name.startswith(source + "."):
            return name
    card = bluetooth_card_from_source(source)
    if card:
        address = _card_address(card)
        prefix = f"bluez_input.{address}"
        for name in names:
            if name == prefix or name.startswith(prefix + "."):
                return name
    return None


def _bluez_node_names(card: str) -> tuple[list[str], list[str]]:
    """Return Bluetooth sink and source node names belonging to a bluez card."""
    sinks: list[str] = []
    sources: list[str] = []
    for kind, bucket in (("sinks", sinks), ("sources", sources)):
        try:
            data = pactl_json(["list", kind])
        except BluetoothProfileError:
            LOGGER.debug("could not list %s for %s", kind, card)
            continue
        if not isinstance(data, list):
            continue
        for info in data:
            if not isinstance(info, dict):
                continue
            props = info.get("properties", {}) or {}
            if not isinstance(props, dict) or props.get("device.name") != card:
                continue
            name = str(info.get("name", "") or "")
            if name and not name.endswith(".monitor"):
                bucket.append(name)
    return sinks, sources


def _suspend_nodes(
    sinks: list[str], sources: list[str], *, suspended: bool
) -> None:
    value = "1" if suspended else "0"
    for kind, names in (("suspend-sink", sinks), ("suspend-source", sources)):
        for name in names:
            try:
                proc = run(
                    ["pactl", kind, name, value],
                    capture_output=True,
                    text=True,
                    timeout=PACTL_TIMEOUT_SECONDS,
                )
            except (OSError, TimeoutExpired) as exc:
                raise BluetoothProfileError(f"pactl {kind} failed: {exc}") from exc
            if proc.returncode != 0:
                detail = proc.stderr.strip() or f"exit {proc.returncode}"
                raise BluetoothProfileError(f"pactl {kind} failed: {detail}")


def ensure_card(
    card: str,
    timeout: float = 12.0,
    *,
    reconnect: bool = True,
    connect_timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Return card info, reconnecting the paired Bluetooth device if necessary."""
    info = find_card(card)
    reconnected = False
    if not info:
        if not reconnect:
            return None
        address = _card_address(card)
        try:
            run(
                ["bluetoothctl", "connect", address],
                capture_output=True,
                text=True,
                timeout=max(0.5, connect_timeout),
            )
        except (OSError, TimeoutExpired):
            LOGGER.debug("bluetoothctl connect failed for %s", address, exc_info=True)
        reconnected = True

    deadline = time.time() + max(0.5, timeout)
    last = info
    while time.time() < deadline:
        info = find_card(card)
        if info:
            last = info
            if not reconnected:
                return info
            # A freshly connected card sits at profile "off" for a couple of
            # seconds while A2DP negotiates.  Let it settle before switching
            # to HFP, otherwise the post-recording restore races WirePlumber.
            active = str(info.get("active_profile", "") or "")
            if active and active != "off":
                return info
        time.sleep(CARD_POLL_SECONDS)
    return last


def _set_a2dp_profile(card: str, timeout: float = 4.0) -> str:
    info = find_card(card)
    if not info:
        raise BluetoothProfileError("Bluetooth card not found (headset disconnected?)")
    active = str(info.get("active_profile", "") or "")
    if active.startswith("a2dp-sink"):
        return active
    profiles = info.get("profiles", {}) or {}
    target = choose_a2dp_profile(profiles)
    if not target:
        raise BluetoothProfileError("no A2DP profile available")
    set_card_profile(card, target)
    if not wait_card_profile(card, target, timeout):
        raise BluetoothProfileError(f"could not switch {card} to {target}")
    return target


def _bluetooth_identity(cfg: Config) -> tuple[str, str, str]:
    source = str(cfg["audio"].get("device", "") or "").strip()
    card = bluetooth_card_from_source(source)
    if not card:
        raise BluetoothProfileError(
            "audio.device is not a bluez_input.* source; "
            "switch the mic to the headset first"
        )
    return source, card, _card_address(card)


def release_bluetooth(cfg: Config, mode: str = "off") -> dict[str, Any]:
    """Give the headset back to the phone without restarting the daemon."""
    if mode not in ("suspend", "off", "disconnect"):
        raise BluetoothProfileError(f"unknown release mode: {mode}")

    state = read_json(STATE_PATH) or {}
    if state.get("state") in ("preparing", "recording"):
        raise EngineError("recording in progress; stop it before releasing the headset")

    _source, card, address = _bluetooth_identity(cfg)
    info = find_card(card)
    if not info:
        return {"ok": True, "released": mode, "note": "headset not connected"}

    if mode == "suspend":
        sinks, sources = _bluez_node_names(card)
        _suspend_nodes(sinks, sources, suspended=True)
        return {
            "ok": True,
            "released": "suspend",
            "sinks": sinks,
            "sources": sources,
        }

    if mode == "off":
        set_card_profile(card, "off")
        return {"ok": True, "released": "off", "card": card}

    try:
        proc = run(
            ["bluetoothctl", "disconnect", address],
            capture_output=True,
            text=True,
            timeout=BLUETOOTHCTL_TIMEOUT_SECONDS,
        )
    except (OSError, TimeoutExpired) as exc:
        raise BluetoothProfileError(f"bluetoothctl disconnect failed: {exc}") from exc
    output = (proc.stdout or proc.stderr).strip()[:300]
    return {"ok": True, "released": "disconnect", "address": address, "output": output}


def claim_bluetooth(cfg: Config) -> dict[str, Any]:
    """Reconnect/unsuspend the headset and restore its A2DP profile."""
    _source, card, address = _bluetooth_identity(cfg)
    info = ensure_card(card)
    if not info:
        raise BluetoothProfileError(f"could not reconnect {address}")
    profile = _set_a2dp_profile(card)
    sinks, sources = _bluez_node_names(card)
    _suspend_nodes(sinks, sources, suspended=False)
    return {
        "ok": True,
        "claimed": True,
        "profile": profile,
        "sinks": sinks,
        "sources": sources,
    }
