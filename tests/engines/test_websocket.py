import base64
import hashlib
import struct

import pytest

from voicetype.errors import EngineError
from voicetype.engines.websocket import WebSocket, WebSocketClosed


class FakeSocket:
    def __init__(self):
        self.sent = bytearray()
        self.timeout = None
        self.closed = False
        self.shutdown_called = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, data):
        self.sent.extend(data)

    def recv(self, _n):
        return b""

    def shutdown(self, _how):
        self.shutdown_called = True

    def close(self):
        self.closed = True


class HandshakeSocket(FakeSocket):
    def __init__(self, status="101 Switching Protocols", accept_override=None, body=b""):
        super().__init__()
        self.status = status
        self.accept_override = accept_override
        self.body = body
        self._replied = False

    def recv(self, _n):
        if self._replied:
            return b""
        self._replied = True
        sent = bytes(self.sent).decode()
        key = next(line.split(": ", 1)[1] for line in sent.splitlines() if line.startswith("Sec-WebSocket-Key:"))
        accept = base64.b64encode(
            hashlib.sha1((key + WebSocket.GUID).encode(), usedforsecurity=False).digest()
        ).decode()
        accept = self.accept_override or accept
        return (
            f"HTTP/1.1 {self.status}\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode() + self.body


def test_websocket_url_parsing_and_scheme_validation():
    ws = WebSocket("wss://example.com:8443/stream?x=1", timeout=5, prefer_ipv4=False)
    assert ws._target.scheme == "wss"
    assert ws._target.host == "example.com"
    assert ws._target.port == 8443
    assert ws._target.path == "/stream?x=1"
    assert ws._target.prefer_ipv4 is False
    with pytest.raises(EngineError, match="unsupported WebSocket scheme"):
        WebSocket("ftp://example.com", timeout=1)


def test_connect_sends_handshake_and_accepts(monkeypatch):
    sock = HandshakeSocket()
    ws = WebSocket("ws://example.com/stream", timeout=2)
    monkeypatch.setattr(ws, "_open_socket", lambda: sock)
    ws.connect({"Authorization": "Token abc"})
    sent = bytes(sock.sent).decode()
    assert "GET /stream HTTP/1.1" in sent
    assert "Authorization: Token abc" in sent
    assert ws.sock is sock


def test_connect_reports_http_error_with_cooldown(monkeypatch):
    sock = HandshakeSocket(
        status="401 Unauthorized",
        body=b'{"error": {"message": "bad key"}}',
    )
    ws = WebSocket("ws://example.com", timeout=2)
    monkeypatch.setattr(ws, "_open_socket", lambda: sock)
    with pytest.raises(EngineError) as excinfo:
        ws.connect({})
    assert excinfo.value.status == 401
    assert excinfo.value.cooldown is True


def test_connect_rejects_bad_accept_key(monkeypatch):
    sock = HandshakeSocket(accept_override="wrong")
    ws = WebSocket("ws://example.com", timeout=2)
    monkeypatch.setattr(ws, "_open_socket", lambda: sock)
    with pytest.raises(EngineError, match="bad accept key"):
        ws.connect({})


def test_parse_frame_unmasked_and_masked():
    ws = WebSocket("ws://example.com", timeout=1)
    ws._buf.extend(bytes([0x81, 5]) + b"hello")
    assert ws._parse_frame() == (True, 1, b"hello")
    assert ws._parse_frame() is None

    mask = b"\x01\x02\x03\x04"
    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(b"abc"))
    frame = bytes([0x82, 0x80 | len(payload)]) + mask + payload
    ws._buf.extend(frame)
    assert ws._parse_frame() == (True, 2, b"abc")


def test_parse_frame_extended_lengths():
    ws = WebSocket("ws://example.com", timeout=1)
    payload = b"x" * 200
    frame = bytes([0x82, 126]) + struct.pack("!H", len(payload)) + payload
    ws._buf.extend(frame)
    assert ws._parse_frame() == (True, 2, payload)

    long_payload = b"y" * 70000
    frame = bytes([0x82, 127]) + struct.pack("!Q", len(long_payload)) + long_payload
    ws._buf.extend(frame)
    assert ws._parse_frame() == (True, 2, long_payload)


def test_recv_message_handles_ping_fragments_and_close():
    ws = WebSocket("ws://example.com", timeout=1)
    ws.sock = FakeSocket()
    ws._buf.extend(bytes([0x89, 0x02]) + b"hi")
    text = b"ab"
    ws._buf.extend(bytes([0x01, 2]) + text + bytes([0x80, 2]) + b"cd")
    assert ws.recv_message() == (1, b"abcd")
    ws._buf.extend(bytes([0x88, 0x00]))
    with pytest.raises(WebSocketClosed):
        ws.recv_message()
    assert ws.sock is None


def test_send_binary_and_close():
    ws = WebSocket("ws://example.com", timeout=1)
    sock = FakeSocket()
    ws.sock = sock
    ws.send_binary(b"pcm")
    assert sock.sent[0] == 0x82
    ws.send_text("text")
    ws.close()
    assert sock.closed is True
    with pytest.raises(WebSocketClosed):
        ws.send_binary(b"after")
