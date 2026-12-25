import json
import socket
import threading

import pytest

from voicetype import client


def test_spawn_daemon_builds_module_command_and_env(monkeypatch):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(client, "popen", fake_popen)
    client.spawn_daemon()
    assert captured["cmd"][1:] == ["-m", "voicetype", "daemon"]
    assert "PYTHONPATH" in captured["kwargs"]["env"]
    assert captured["kwargs"]["start_new_session"] is True


def test_send_command_real_socket_roundtrip(tmp_path, monkeypatch):
    sock_path = tmp_path / "daemon.sock"
    monkeypatch.setattr(client, "SOCKET_PATH", sock_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)
    seen = []

    def serve():
        conn, _ = server.accept()
        data = conn.recv(4096)
        seen.append(json.loads(data.decode()))
        conn.sendall(b'{"ok": true}\n')
        conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        response = client.send_command("status", autostart=False, timeout=2)
    finally:
        thread.join(timeout=2)
        server.close()
    assert response == {"ok": True}
    assert seen == [{"cmd": "status"}]


def test_send_command_invalid_response_and_missing_daemon(tmp_path, monkeypatch):
    sock_path = tmp_path / "daemon.sock"
    monkeypatch.setattr(client, "SOCKET_PATH", sock_path)
    with pytest.raises(RuntimeError, match="cannot talk to voicetype daemon"):
        client.send_command("status", autostart=False, timeout=0.2)


def test_send_command_invalid_json_from_server(tmp_path, monkeypatch):
    sock_path = tmp_path / "daemon.sock"
    monkeypatch.setattr(client, "SOCKET_PATH", sock_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)

    def serve():
        conn, _ = server.accept()
        conn.recv(4096)
        conn.sendall(b"not json\n")
        conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="cannot talk to voicetype daemon"):
            client.send_command("status", autostart=False, timeout=1)
    finally:
        thread.join(timeout=2)
        server.close()


def test_read_state_delegates_to_read_json(monkeypatch):
    monkeypatch.setattr(client, "read_json", lambda path: {"state": "idle"})
    assert client.read_state() == {"state": "idle"}
