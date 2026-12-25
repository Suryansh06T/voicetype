"""Minimal RFC 6455 WebSocket client used for live transcription."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import socket
import ssl
import struct
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

from ..errors import EngineError, WebSocketClosed
from .http import MAX_HANDSHAKE_BYTES, response_error_message

RECV_CHUNK_BYTES = 65536
HANDSHAKE_POLL_SECONDS = 0.5
DEFAULT_PORTS = {"ws": 80, "wss": 443}


@dataclass(frozen=True, slots=True)
class _Target:
    scheme: str
    host: str
    port: int
    path: str
    prefer_ipv4: bool


def _parse_target(url: str, prefer_ipv4: bool) -> _Target:
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "wss").lower()
    if scheme not in DEFAULT_PORTS:
        raise EngineError(f"unsupported WebSocket scheme: {scheme}")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return _Target(
        scheme=scheme,
        host=parts.hostname or "",
        port=parts.port or DEFAULT_PORTS[scheme],
        path=path,
        prefer_ipv4=bool(prefer_ipv4),
    )


def _parse_response_head(head: bytes) -> tuple[int, dict[str, str]]:
    lines = head.split(b"\r\n")
    try:
        status_text = lines[0].decode("latin-1")
        status = int(status_text.split(" ", 2)[1])
    except (IndexError, ValueError) as exc:
        raise EngineError("invalid WebSocket handshake response") from exc
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if b":" in line:
            name, value = line.split(b":", 1)
            headers[name.decode("latin-1").strip().lower()] = (
                value.decode("latin-1").strip()
            )
    return status, headers


def _accept_digest(key: str) -> str:
    digest = hashlib.sha1(  # nosec B324 - mandated by the WebSocket handshake
        (key + WebSocket.GUID).encode("ascii"), usedforsecurity=False
    ).digest()
    return base64.b64encode(digest).decode("ascii")


class WebSocket:
    """Minimal RFC 6455 client for streaming audio to Deepgram.

    Only stdlib sockets are used.  Binary frames carry raw linear16 PCM;
    text frames carry JSON control/results messages.
    """

    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url: str, timeout: float, prefer_ipv4: bool = True):
        self._target = _parse_target(url, prefer_ipv4)
        self.timeout = float(timeout)
        self.sock: socket.socket | None = None
        self._buf = bytearray()
        self._send_lock = threading.RLock()
        self._closed = False
        self._frag_opcode: int | None = None
        self._frag_data = bytearray()

    def _open_socket(self) -> socket.socket:
        target = self._target
        family = socket.AF_INET if target.prefer_ipv4 else 0
        try:
            infos = socket.getaddrinfo(target.host, target.port, family, socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise EngineError(f"network error: {exc}") from exc
        last_exc: Exception | None = None
        for sock_family, socktype, proto, _canon, sockaddr in infos:
            sock = socket.socket(sock_family, socktype, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                last_exc = exc
                with contextlib.suppress(OSError):
                    sock.close()
        raise EngineError(f"network error: {last_exc}")

    def _wrap_tls(self, sock: socket.socket) -> socket.socket:
        if self._target.scheme != "wss":
            return sock
        context = ssl.create_default_context()
        wrapped = context.wrap_socket(sock, server_hostname=self._target.host)
        wrapped.settimeout(self.timeout)
        return wrapped

    def _handshake_request(self, key: str, headers: dict[str, str]) -> bytes:
        target = self._target
        default_port = DEFAULT_PORTS[target.scheme]
        host_header = (
            target.host if target.port == default_port else f"{target.host}:{target.port}"
        )
        lines = [
            f"GET {target.path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for name, value in headers.items():
            lines.append(f"{name}: {value}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")

    def _read_handshake(self, sock: socket.socket, request: bytes) -> tuple[bytes, bytes]:
        try:
            sock.sendall(request)
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = sock.recv(4096)
                if not chunk:
                    raise EngineError(
                        "network error: connection closed during WebSocket handshake"
                    )
                raw.extend(chunk)
                if len(raw) > MAX_HANDSHAKE_BYTES:
                    raise EngineError("invalid WebSocket handshake response")
        except OSError as exc:
            raise EngineError(f"network error: {exc}") from exc
        head, _, rest = bytes(raw).partition(b"\r\n\r\n")
        return head, rest

    def connect(self, headers: dict[str, str]) -> None:
        sock = self._open_socket()
        try:
            sock = self._wrap_tls(sock)
        except (OSError, ValueError):
            with contextlib.suppress(OSError):
                sock.close()
            raise
        self.sock = sock
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        try:
            head, rest = self._read_handshake(sock, self._handshake_request(key, headers))
            status, response_headers = _parse_response_head(head)
            self._check_handshake(sock, rest, status, response_headers, key)
        except (EngineError, ValueError, UnicodeError):
            self.close()
            raise
        self._buf.extend(rest)

    def _check_handshake(
        self,
        sock: socket.socket,
        rest: bytes,
        status: int,
        response_headers: dict[str, str],
        key: str,
    ) -> None:
        if status != 101:
            body = rest
            if not body:
                try:
                    sock.settimeout(HANDSHAKE_POLL_SECONDS)
                    body = sock.recv(4096)
                except OSError:
                    body = b""
            message = response_error_message(body.decode("utf-8", "replace"))
            cooldown = status in {401, 402, 403, 429}
            raise EngineError(
                f"HTTP {status}: {message}",
                status=status,
                cooldown=cooldown,
                retryable=not cooldown,
            )
        if response_headers.get("sec-websocket-accept") != _accept_digest(key):
            raise EngineError("invalid WebSocket handshake (bad accept key)")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            if self._closed or self.sock is None:
                raise WebSocketClosed("WebSocket is closed")
            length = len(payload)
            header = bytearray([0x80 | opcode])
            if length < 126:
                header.append(0x80 | length)
            elif length <= 0xFFFF:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            mask = os.urandom(4)
            header.extend(mask)
            if length:
                masked = bytearray(payload)
                for index in range(length):
                    masked[index] ^= mask[index & 3]
                frame = bytes(header) + bytes(masked)
            else:
                frame = bytes(header)
            try:
                self.sock.settimeout(self.timeout)
                self.sock.sendall(frame)
            except OSError as exc:
                raise EngineError(f"network error: {exc}") from exc

    def send_binary(self, payload: bytes) -> None:
        self._send_frame(0x2, payload)

    def send_text(self, payload: str) -> None:
        self._send_frame(0x1, payload.encode("utf-8"))

    def _fill(self, check: Callable[[], bool] | None) -> None:
        if self.sock is None or self._closed:
            raise WebSocketClosed()
        if check and check():
            raise WebSocketClosed()
        try:
            self.sock.settimeout(0.25)
            chunk = self.sock.recv(RECV_CHUNK_BYTES)
        except (socket.timeout, TimeoutError, ssl.SSLWantReadError):
            return
        except (OSError, ssl.SSLError) as exc:
            raise WebSocketClosed() from exc
        if not chunk:
            raise WebSocketClosed()
        self._buf.extend(chunk)

    def _parse_frame(self) -> tuple[bool, int, bytes] | None:
        buf = self._buf
        if len(buf) < 2:
            return None
        first, second = buf[0], buf[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < offset + 2:
                return None
            length = struct.unpack("!H", bytes(buf[offset:offset + 2]))[0]
            offset += 2
        elif length == 127:
            if len(buf) < offset + 8:
                return None
            length = struct.unpack("!Q", bytes(buf[offset:offset + 8]))[0]
            offset += 8
        if masked:
            if len(buf) < offset + 4:
                return None
            mask = bytes(buf[offset:offset + 4])
            offset += 4
        else:
            mask = b""
        if len(buf) < offset + length:
            return None
        payload = bytes(buf[offset:offset + length])
        del buf[:offset + length]
        if masked:
            payload = bytes(
                byte ^ mask[index & 3] for index, byte in enumerate(payload)
            )
        return fin, opcode, payload

    def _begin_message(self, fin: bool, opcode: int, payload: bytes) -> tuple[int, bytes] | None:
        self._frag_opcode = opcode
        self._frag_data = bytearray(payload)
        if not fin:
            return None
        return self._take_fragment()

    def _continue_message(self, fin: bool, payload: bytes) -> tuple[int, bytes] | None:
        if self._frag_opcode is None:
            return None
        self._frag_data.extend(payload)
        if not fin:
            return None
        return self._take_fragment()

    def _take_fragment(self) -> tuple[int, bytes]:
        data = bytes(self._frag_data)
        opcode = self._frag_opcode or 0
        self._frag_opcode = None
        self._frag_data = bytearray()
        return opcode, data

    def _handle_frame(self, fin: bool, opcode: int, payload: bytes) -> tuple[int, bytes] | None:
        if opcode == 0x9:  # ping
            with self._send_lock:
                if not self._closed and self.sock is not None:
                    with contextlib.suppress(EngineError, WebSocketClosed):
                        self._send_frame(0xA, payload[:125])
            return None
        if opcode == 0xA:  # pong
            return None
        if opcode == 0x8:  # close
            self.close()
            raise WebSocketClosed()
        if opcode in (0x1, 0x2):
            return self._begin_message(fin, opcode, payload)
        if opcode == 0x0:
            return self._continue_message(fin, payload)
        return None

    def recv_message(
        self, check: Callable[[], bool] | None = None
    ) -> tuple[int, bytes]:
        while True:
            if self._closed and not self._buf:
                raise WebSocketClosed()
            frame = self._parse_frame()
            if frame is not None:
                message = self._handle_frame(*frame)
                if message is not None:
                    return message
                continue
            self._fill(check)

    def close(self) -> None:
        with self._send_lock:
            if self._closed and self.sock is None:
                return
            sock = self.sock
            self.sock = None
            self._closed = True
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    sock.close()
