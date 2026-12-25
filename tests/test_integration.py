import json
import socket
import threading

from voicetype import client
from voicetype.daemon_server import handle_connection


def test_client_socket_to_daemon_connection_roundtrip(tmp_path, monkeypatch):
    sock_path = tmp_path / "daemon.sock"
    monkeypatch.setattr(client, "SOCKET_PATH", sock_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)
    seen = []

    class FakeDaemon:
        def handle(self, cmd):
            seen.append(cmd)
            if cmd == "status":
                return {"ok": True, "snapshot": {"state": "idle"}}
            return {"ok": False, "error": "unknown command"}

    def serve():
        for _ in range(2):
            conn, _ = server.accept()
            threading.Thread(
                target=handle_connection,
                args=(FakeDaemon(), conn),
                daemon=True,
            ).start()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        response = client.send_command("status", autostart=False, timeout=2)
        assert response["ok"] is True
        assert response["snapshot"]["state"] == "idle"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bad:
            bad.connect(str(sock_path))
            bad.sendall(b"not-json\n")
            data = bad.recv(4096)
            assert json.loads(data) == {"ok": False, "error": "invalid JSON"}
            assert "not-json" not in seen
    finally:
        thread.join(timeout=2)
        server.close()
    assert seen == ["status"]
