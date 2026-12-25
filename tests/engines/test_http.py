from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from voicetype.engines import http
from voicetype.errors import EngineError


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = b"ok:" + self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.fixture
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_uses_proxy_for_url_bypass_and_configured(monkeypatch):
    monkeypatch.setattr(http.urllib.request, "proxy_bypass", lambda host: True)
    assert http.uses_proxy_for_url("https", "example.com") is False

    monkeypatch.setattr(http.urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(http.urllib.request, "getproxies", lambda: {"https": "http://proxy"})
    assert http.uses_proxy_for_url("https", "example.com") is True
    assert http.uses_proxy_for_url("http", "example.com") is False


def test_response_error_message_variants():
    assert http.response_error_message('{"error": {"message": "bad key"}}') == "bad key"
    assert http.response_error_message('{"message": "oops"}') == "oops"
    assert http.response_error_message("plain   text") == "plain text"
    assert http.response_error_message("not json") == "not json"


def test_engine_http_error_sets_cooldown_for_auth_failures():
    err = http.engine_http_error(http.HttpResult(429, b'{"error":"slow"}', {}))
    assert err.status == 429
    assert err.cooldown is True
    assert err.retryable is False
    server_err = http.engine_http_error(http.HttpResult(500, b"fail", {}))
    assert server_err.cooldown is False
    assert server_err.retryable is True


def test_warm_http_rejects_bad_scheme():
    with pytest.raises(EngineError, match="unsupported URL scheme"):
        http.WarmHTTP("ftp://example.com", 5)


def test_warm_http_requests_keepalive_connection(local_server, monkeypatch):
    monkeypatch.setattr(http.urllib.request, "proxy_bypass", lambda host: True)
    client = http.WarmHTTP(local_server, timeout=2)
    try:
        first = client.request("GET", "/one", {}, b"")
        second = client.request("GET", "/two", {}, b"")
    finally:
        client.close()
    assert first.status == 200
    assert first.body == b"ok:/one"
    assert second.body == b"ok:/two"


def test_warm_http_urllib_fallback_path(local_server, monkeypatch):
    monkeypatch.setattr(http.urllib.request, "proxy_bypass", lambda host: True)
    client = http.WarmHTTP(local_server, timeout=2)
    try:
        result = client._request_urllib("GET", "/proxy", {}, b"")
    finally:
        client.close()
    assert result.status == 200
    assert result.body == b"ok:/proxy"


def test_warm_http_wraps_connection_errors(monkeypatch):
    client = http.WarmHTTP("http://127.0.0.1:1", timeout=0.2)
    monkeypatch.setattr(client, "_drop_conn", lambda: None)
    client._conn = None

    class Broken:
        sock = None

        def request(self, *a, **k):
            raise OSError("refused")

    monkeypatch.setattr(client, "_ensure_conn", lambda: Broken())
    with pytest.raises(EngineError, match="network error"):
        client.request("GET", "/", {}, b"")
