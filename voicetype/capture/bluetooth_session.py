"""Bluetooth HFP switching and A2DP restoration for an active recording."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from .bluetooth import (
    bluetooth_card_from_source,
    choose_a2dp_profile,
    ensure_card,
    find_card,
    resolve_bluetooth_source,
    set_card_profile,
    wait_bluetooth_source_ready,
    wait_card_profile,
)
from ..config import Config
from ..errors import BluetoothCancelled, BluetoothProfileError, EngineError
from ..runtime import LOGGER, notify

HFP_PROFILES = ("headset-head-unit", "headset-head-unit-cvsd")
RESTORE_ATTEMPTS = 3
RESTORE_WAIT_SECONDS = 1.0
RESTORE_SETTLE_SECONDS = 0.4


class BluetoothProfileSession:
    """Owns HFP profile switching and background A2DP restoration."""

    def __init__(
        self,
        cfg: Config,
        is_aborted: Callable[[int | None], bool],
    ):
        self.cfg = cfg
        self.acfg = cfg["audio"]
        self._is_aborted = is_aborted
        self._card: str | None = None
        self._saved_profile: str | None = None
        self._profile: str | None = None
        self._switched = False
        self._restore_thread: threading.Thread | None = None

    def reset(self) -> None:
        self._card = None
        self._saved_profile = None
        self._profile = None
        self._switched = False

    def _switch_to_hfp(
        self, source: str, reconnect: bool, gen: int | None
    ) -> str:
        card = bluetooth_card_from_source(source)
        if not card:
            raise BluetoothProfileError(f"cannot derive Bluetooth card from {source}")
        switch_timeout = float(self.acfg.get("bluetooth_switch_timeout", 4.0))
        info = ensure_card(
            card,
            timeout=switch_timeout,
            reconnect=reconnect,
            connect_timeout=float(self.acfg.get("bluetooth_connect_timeout", 5.0)),
        )
        if not info:
            raise BluetoothProfileError("Bluetooth card not found (headset disconnected?)")
        profiles = info.get("profiles", {}) or {}
        active = str(info.get("active_profile", "") or "")
        self._card = card
        self._saved_profile = active
        self._switched = False
        if active.startswith("headset-head-unit"):
            self._profile = active
            # The card can come up directly in HFP after a reconnect. Mark it
            # for restoration so a recording does not leave the headset there.
            self._switched = True
            return active
        candidates = self._hfp_candidates(profiles)
        if not candidates:
            raise BluetoothProfileError("no HFP/HSP profile available")
        errors: list[str] = []
        for candidate in candidates:
            if self._is_aborted(gen):
                raise BluetoothCancelled("cancelled")
            if self._try_hfp_profile(card, source, candidate, switch_timeout, errors):
                self._profile = candidate
                return candidate
        raise BluetoothProfileError("; ".join(errors) or "HFP switch failed")

    def _hfp_candidates(self, profiles: object) -> list[str]:
        if not isinstance(profiles, dict):
            return []
        preferred = str(self.acfg.get("bluetooth_hfp_profile", "headset-head-unit") or "")
        candidates: list[str] = []
        for candidate in (preferred, *HFP_PROFILES):
            if candidate and candidate in profiles and candidate not in candidates:
                candidates.append(candidate)
        return candidates

    def _try_hfp_profile(
        self,
        card: str,
        source: str,
        candidate: str,
        timeout: float,
        errors: list[str],
    ) -> bool:
        try:
            self._switched = True
            set_card_profile(card, candidate)
            if not wait_card_profile(card, candidate, timeout):
                errors.append(f"{candidate} did not become active")
                return False
            if not wait_bluetooth_source_ready(source, timeout):
                errors.append(f"{candidate} source did not become ready")
                return False
            time.sleep(float(self.acfg.get("bluetooth_settle_seconds", 0.5)))
            return True
        except BluetoothProfileError as exc:
            errors.append(str(exc))
            return False

    def _fallback_result(
        self,
        reason: str,
        resolve_internal: Callable[[], str],
    ) -> tuple[str, bool, str]:
        if not bool(self.acfg.get("bluetooth_fallback_internal", True)):
            raise EngineError(f"Bluetooth mic unavailable: {reason}")
        fallback = resolve_internal()
        if not fallback:
            raise EngineError(
                f"Bluetooth mic unavailable and no internal fallback: {reason}"
            )
        LOGGER.info("using internal mic fallback (%s): %s", reason, fallback)
        return fallback, True, reason

    def prepare(
        self,
        device: str,
        gen: int | None,
        resolve_internal: Callable[[], str],
    ) -> tuple[str, bool, str]:
        """Return (target_device, fallback_used, fallback_reason)."""
        if not device.startswith("bluez_input."):
            return device, False, ""
        if not bool(self.acfg.get("bluetooth_switch", True)):
            return device, False, ""
        reconnect = bool(self.acfg.get("bluetooth_reconnect", False))
        try:
            card = bluetooth_card_from_source(device)
            info = find_card(card) if card else None
            if not info and not reconnect:
                # The headset is off or out of range.  Do not spend seconds on
                # bluetoothctl connect: record from the laptop mic right away.
                return self._fallback_result("headset not connected", resolve_internal)
            if self._is_aborted(gen):
                raise BluetoothCancelled("cancelled")
            active = self._switch_to_hfp(device, reconnect, gen)
            if self._is_aborted(gen):
                raise BluetoothCancelled("cancelled")
            resolved = resolve_bluetooth_source(device)
            if not resolved:
                raise BluetoothProfileError("HFP source not found after profile switch")
            LOGGER.info("Bluetooth HFP active (%s), source=%s", active, resolved)
            return resolved, False, ""
        except (BluetoothProfileError, OSError, ValueError) as exc:
            LOGGER.warning("Bluetooth HFP switch failed: %s", exc)
            self.restore_profile()
            return self._fallback_result(str(exc), resolve_internal)

    def restore_profile(self) -> None:
        card, switched, saved = self._card, self._switched, self._saved_profile
        self.reset()
        if not switched or not card:
            return
        target: str | None = None
        try:
            for _attempt in range(RESTORE_ATTEMPTS):
                info = find_card(card)
                if not info:
                    return
                target = self._restore_target(saved, info)
                if not target:
                    return
                if str(info.get("active_profile", "") or "") == target:
                    LOGGER.info("restored Bluetooth profile: %s", target)
                    return
                if self._restore_attempt(card, target):
                    return
                time.sleep(RESTORE_SETTLE_SECONDS)
            LOGGER.warning("could not confirm Bluetooth profile restore to %s", target)
        except (BluetoothProfileError, OSError, ValueError) as exc:
            LOGGER.warning("could not restore Bluetooth profile: %s", exc)
            notify(
                self.cfg,
                "voicetype",
                "Could not restore A2DP; check the Bluetooth profile",
                "low",
            )

    @staticmethod
    def _restore_target(saved: str | None, info: dict[str, object]) -> str | None:
        profiles = info.get("profiles", {}) or {}
        target = saved
        if not target or target == "off" or target.startswith("headset-head-unit"):
            target = choose_a2dp_profile(profiles) or target
        return target

    def _restore_attempt(self, card: str, target: str) -> bool:
        set_card_profile(card, target)
        if not wait_card_profile(card, target, RESTORE_WAIT_SECONDS):
            return False
        # A freshly connected card can be overridden by WirePlumber while
        # profile negotiation finishes.
        time.sleep(RESTORE_SETTLE_SECONDS)
        info = find_card(card)
        if info and info.get("active_profile") == target:
            LOGGER.info("restored Bluetooth profile: %s", target)
            return True
        return False

    def start_restore(self) -> None:
        """Restore A2DP in the background so it does not delay transcription."""
        if not self._switched and not self._card:
            return
        thread = threading.Thread(target=self.restore_profile, daemon=True)
        self._restore_thread = thread
        thread.start()

    def join_restore(self, timeout: float = 10.0) -> None:
        thread, self._restore_thread = self._restore_thread, None
        if thread and thread.is_alive():
            thread.join(timeout)
            if thread.is_alive():
                LOGGER.warning("Bluetooth profile restore is still running")

