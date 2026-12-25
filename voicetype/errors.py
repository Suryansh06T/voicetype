"""Shared exception types."""

from __future__ import annotations


class EngineError(Exception):
    def __init__(self, message: str, *, status: int | None = None,
                 cooldown: bool = False, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.cooldown = cooldown
        self.retryable = retryable


class BluetoothProfileError(EngineError):
    """Bluetooth card/profile could not be switched or queried."""


class BluetoothCancelled(Exception):
    """A Bluetooth profile switch was cancelled by a newer command."""


class WebSocketClosed(Exception):
    """The WebSocket peer closed the connection."""
