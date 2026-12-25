"""Persistent HTTP transport and IPv4-preferring connections."""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from ..errors import EngineError
from ..runtime import LOGGER

MAX_HANDSHAKE_BYTES = 65536
MAX_ERROR_BODY = 500
MAX_ERROR_MESSAGE = 300


@dataclass(slots=True)
class HttpResult:
    status: int
    body: bytes
    headers: dict[str, str]


def uses_proxy_for_url(scheme: str, host: str) -> bool:
    try:
        if urllib.request.proxy_bypass(host):
            return False
        proxies = urllib.request.getproxies()
    except (OSError, ValueError):
        LOGGER.debug("proxy detection failed for %s", host, exc_info=True)
        return False
    return bool(proxies.get(scheme) or proxies.get("all"))


class _IPv4HTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects over IPv4 without the IPv6 wait."""

    def connect(self) -> None:
        if self._tunnel_host:
            return super().connect()
        infos = socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        )
        if not infos:
            raise OSError(f"no IPv4 address for {self.host}")
        self.sock = socket.create_connection(
            infos[0][4], self.timeout, self.source_address
        )


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects over IPv4 while keeping the TLS hostname."""

    def connect(self) -> None:
        if self._tunnel_host:
            return super().connect()
        infos = socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        )
        if not infos:
            raise OSError(f"no IPv4 address for {self.host}")
        sock = socket.create_connection(
            infos[0][4], self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class WarmHTTP:
    """One persistent HTTPS connection, reused across utterances.

    HTTP/1.1 keep-alive removes DNS + TCP + TLS from every request.  The
    connection is warmed at daemon start and transparently reconnected once if
    the server has closed an idle socket.  Proxy environments fall back to
    urllib so existing HTTPS_PROXY behaviour is preserved.
    """

    def __init__(self, base_url: str, timeout: float, prefer_ipv4: bool = True):
        parts = urllib.parse.urlsplit(base_url)
        self.scheme = (parts.scheme or "https").lower()
        if self.scheme not in ("http", "https"):
            raise EngineError(f"unsupported URL scheme: {self.scheme}")
        self.host = parts.hostname or ""
        self.port = parts.port or (443 if self.scheme == "https" else 80)
        self.base_path = parts.path.rstrip("/")
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.prefer_ipv4 = bool(prefer_ipv4)
        self._conn: http.client.HTTPConnection | None = None
        self._lock = threading.Lock()
        self._proxy = uses_proxy_for_url(self.scheme, self.host)

    def _new_conn(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            context = ssl.create_default_context()
            cls = (
                _IPv4HTTPSConnection
                if self.prefer_ipv4
                else http.client.HTTPSConnection
            )
            return cls(self.host, self.port, timeout=self.timeout, context=context)
        cls = _IPv4HTTPConnection if self.prefer_ipv4 else http.client.HTTPConnection
        return cls(self.host, self.port, timeout=self.timeout)

    def _ensure_conn(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = self._new_conn()
            self._conn.connect()
        return self._conn

    def _drop_conn(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()

    def warm(self) -> None:
        with self._lock:
            try:
                self._ensure_conn()
            except (OSError, ssl.SSLError, http.client.HTTPException, EngineError):
                self._drop_conn()
                LOGGER.debug("could not warm connection to %s", self.host, exc_info=True)

    def close(self) -> None:
        with self._lock:
            self._drop_conn()

    def request(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> HttpResult:
        if self._proxy:
            return self._request_urllib(method, path, headers, body)
        with self._lock:
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    conn = self._ensure_conn()
                    if conn.sock is not None:
                        conn.sock.settimeout(self.timeout)
                    conn.request(
                        method, self.base_path + path, body=body, headers=headers
                    )
                    resp = conn.getresponse()
                    data = resp.read()
                    result = HttpResult(resp.status, data, dict(resp.getheaders()))
                    if resp.will_close:
                        self._drop_conn()
                    return result
                except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
                    last_exc = exc
                    self._drop_conn()
                    if attempt == 1:
                        break
            raise EngineError(f"network error: {last_exc}") from last_exc

    def _request_urllib(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> HttpResult:
        url = self.base_url + path
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            # Scheme is validated in __init__, so only http/https reach urlopen.
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
                return HttpResult(resp.status, resp.read(), dict(resp.getheaders()))
        except urllib.error.HTTPError as exc:
            return HttpResult(exc.code, exc.read(), dict(exc.headers.items()))
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise EngineError(f"network error: {reason}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise EngineError(
                f"request timed out after {self.timeout:.0f}s"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise EngineError(f"network error: {exc}") from exc


def response_error_message(body: str) -> str:
    text = body[:MAX_ERROR_BODY].strip()
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return re.sub(r"\s+", " ", text)[:MAX_ERROR_MESSAGE]
    message = None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            message = err.get("message") or err.get("code") or err.get("type")
        elif err:
            message = err
        message = message or parsed.get("err_msg") or parsed.get("message")
    if not message:
        message = text
    return re.sub(r"\s+", " ", str(message)).strip()[:MAX_ERROR_MESSAGE]


def engine_http_error(result: HttpResult) -> EngineError:
    body = result.body.decode("utf-8", "replace")
    message = response_error_message(body)
    cooldown = result.status in {401, 402, 403, 429}
    return EngineError(
        f"HTTP {result.status}: {message}",
        status=result.status,
        cooldown=cooldown,
        retryable=not cooldown,
    )
