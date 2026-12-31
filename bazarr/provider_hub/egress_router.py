# coding=utf-8
"""Generic host-level loopback HTTP and HTTPS CONNECT egress proxy router.

Routes core Bazarr+ and sandboxed plugin worker outbound requests through an
optional active ``egress_proxy`` plugin without restarting Bazarr+ or exposing
upstream proxy credentials to plugin workers.

Security invariants:
- Binds strictly to ``127.0.0.1:<ephemeral_port>`` and requires role-scoped
  ``Proxy-Authorization`` tokens (``core`` vs per-worker ``worker`` tokens).
- Never calls ``socket.getaddrinfo()`` locally for non-bypassed hostnames:
  forwards raw ``CONNECT host:port`` and HTTP absolute URIs to the upstream
  proxy so DNS resolves inside the upstream tunnel.
- Enforces fail-closed ``503`` responses when state is ``connecting`` or
  ``fail_closed`` (Kill-Switch ON).
- Enforces strict anti-SSRF on ``worker`` tokens (blocks loopback, RFC1918,
  link-local, CGNAT, multicast, reserved, unspecified, IPv4-mapped private IPs,
  ``.local``/``.internal``/``.lan``, and single-label hostnames unless matching
  a host-issued service lease).
- Never logs target URLs, hostnames, or credentials.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import logging
import os
import select
import secrets
import socket
import socketserver
import ssl
import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

logger = logging.getLogger(__name__)

STATE_DISABLED = "disabled"
STATE_CONNECTING = "connecting"
STATE_ACTIVE = "active"
STATE_FAIL_CLOSED = "fail_closed"
STATE_BYPASS_ON_FAILURE = "bypass_on_failure"

VALID_STATES = frozenset(
    {
        STATE_DISABLED,
        STATE_CONNECTING,
        STATE_ACTIVE,
        STATE_FAIL_CLOSED,
        STATE_BYPASS_ON_FAILURE,
    }
)

MODE_MANAGED_SERVICE = "managed_service"
MODE_EXTERNAL_PROXY = "external_proxy"
MODE_MONITOR_ONLY = "monitor_only"
MODE_DISABLED = "disabled"

ROUTING_MODES = frozenset({MODE_MANAGED_SERVICE, MODE_EXTERNAL_PROXY})
VALID_MODES = frozenset(
    {MODE_MANAGED_SERVICE, MODE_EXTERNAL_PROXY, MODE_MONITOR_ONLY, MODE_DISABLED}
)

PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

_CGNAT_NET = ipaddress.IPv4Network((0x64400000, 10))  # 100.64.0.0/10 RFC 6598 CGNAT
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan")
_MAX_HEADER_BYTES = 65536
_CONNECT_TIMEOUT = 15.0
_RELAY_CHUNK_BYTES = 65536
_RELAY_IDLE_TIMEOUT = 300.0

# Hop-by-hop headers stripped when forwarding requests or responses.
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "proxy-authorization",
        "proxy-authenticate",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailers",
        "upgrade",
    }
)


@dataclass(frozen=True)
class _UpstreamSpec:
    scheme: str
    host: str
    port: int
    auth_header: str | None = None


@dataclass(frozen=True)
class _BypassRule:
    raw: str
    network: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None
    hostname: str | None = None
    suffix: str | None = None
    port: int | None = None


@dataclass(frozen=True)
class EgressRoute:
    """Normalized routing policy applied atomically to :class:`EgressProxyRouter`."""

    plugin_id: str | None = None
    plugin_name: str | None = None
    mode: str = MODE_DISABLED
    upstream_proxy_url: str | None = None
    upstream_username: str | None = None
    upstream_password: str | None = None
    kill_switch: bool = True
    bypass_rules: tuple[str, ...] = ()
    bypass_local_targets: bool = True
    route_remote_arr: bool = False
    front_net_cidrs: tuple[str, ...] = ()
    connect_timeout_seconds: float = _CONNECT_TIMEOUT


@dataclass(frozen=True)
class _WorkerToken:
    worker_id: str
    username: str
    password: str
    leased_targets: frozenset[tuple[str, int]]


def _normalize_ip(
    raw_host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = raw_host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    # Strip IPv6 zone IDs (e.g., fe80::1%eth0) before parsing.
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_private_or_local_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ``ip`` is non-public (loopback, RFC1918, link-local, CGNAT, etc.)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return not ip.is_global


def _is_loopback_host(host: str) -> bool:
    lower = host.strip().lower().rstrip(".")
    if lower == "localhost" or lower.endswith(".localhost"):
        return True
    ip = _normalize_ip(lower)
    return ip is not None and ip.is_loopback


def _is_local_hostname(host: str) -> bool:
    lower = host.strip().lower().rstrip(".")
    if not lower:
        return True
    if lower == "localhost" or any(lower.endswith(sfx) for sfx in _LOCAL_SUFFIXES):
        return True
    ip = _normalize_ip(lower)
    if ip is not None:
        return is_private_or_local_ip(ip)
    # Single-label hostnames (Docker service names like 'sonarr', 'radarr').
    return "." not in lower


def _parse_host_port(authority: str, default_port: int) -> tuple[str, int] | None:
    text = authority.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None
        host = text[1:end]
        rest = text[end + 1 :]
        if not rest:
            port = default_port
        elif rest.startswith(":"):
            try:
                port = int(rest[1:])
            except ValueError:
                return None
        else:
            return None
    elif text.count(":") == 1:
        host, port_s = text.rsplit(":", 1)
        try:
            port = int(port_s)
        except ValueError:
            return None
    elif ":" in text:
        # Bare IPv6 address without port
        host = text
        port = default_port
    else:
        host = text
        port = default_port
    if not host or not (1 <= port <= 65535):
        return None
    return host, port


def _parse_bypass_rule(raw: str) -> _BypassRule | None:
    entry = raw.strip()
    if not entry or entry == "*":
        return None
    # Try bare IP / CIDR first (supports IPv6 CIDR without port confusion).
    if "/" in entry:
        try:
            net = ipaddress.ip_network(entry, strict=False)
            return _BypassRule(raw=entry, network=net)
        except ValueError:
            return None
    ip = _normalize_ip(entry)
    if ip is not None:
        return _BypassRule(raw=entry, network=ipaddress.ip_network(ip, strict=False))

    port: int | None = None
    host_part = entry
    if entry.startswith("["):
        parsed = _parse_host_port(entry, 0)
        if parsed is None:
            return None
        host_part, parsed_port = parsed
        port = parsed_port or None
        ip = _normalize_ip(host_part)
        if ip is not None:
            return _BypassRule(
                raw=entry, network=ipaddress.ip_network(ip, strict=False), port=port
            )
    elif ":" in entry and entry.count(":") == 1:
        maybe_host, maybe_port = entry.rsplit(":", 1)
        if maybe_port.isdigit():
            port_num = int(maybe_port)
            if 1 <= port_num <= 65535:
                host_part = maybe_host
                port = port_num

    host_part = host_part.strip().lower().rstrip(".")
    if not host_part:
        return None
    ip = _normalize_ip(host_part)
    if ip is not None:
        return _BypassRule(
            raw=entry, network=ipaddress.ip_network(ip, strict=False), port=port
        )
    if host_part.startswith("*."):
        host_part = host_part[1:]
    if host_part.startswith("."):
        suffix = host_part.lstrip(".")
        if not suffix:
            return None
        return _BypassRule(raw=entry, suffix=suffix, port=port)
    return _BypassRule(raw=entry, hostname=host_part, port=port)


def _rule_matches(rule: _BypassRule, host: str, port: int | None) -> bool:
    if rule.port is not None and port is not None and rule.port != port:
        return False
    if rule.network is not None:
        ip = _normalize_ip(host)
        if ip is None:
            return False
        if ip.version != rule.network.version:
            return False
        return ip in rule.network
    lower = host.strip().lower().rstrip(".")
    if rule.hostname is not None:
        return lower == rule.hostname
    if rule.suffix is not None:
        return lower == rule.suffix or lower.endswith("." + rule.suffix)
    return False


def _has_ctl(text: str, *, allow_htab: bool = False) -> bool:
    """Return True if ``text`` contains ASCII control characters (including CR/LF/DEL)."""
    for ch in text:
        code = ord(ch)
        if code == 0x09 and allow_htab:
            continue
        if code < 0x20 or code == 0x7F:
            return True
    return False


_HTTP_TOKEN_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


def _is_http_token(text: str) -> bool:
    return bool(text) and all(ch in _HTTP_TOKEN_CHARS for ch in text)


def _validate_request_and_headers(
    method: str,
    target: str,
    version: str,
    headers: list[tuple[str, str]],
) -> bool:
    if not _is_http_token(method):
        return False
    if not target or _has_ctl(target) or any(ch.isspace() for ch in target):
        return False
    if version not in ("HTTP/1.0", "HTTP/1.1"):
        return False
    for name, value in headers:
        if not _is_http_token(name) or _has_ctl(value, allow_htab=True):
            return False
    return True


def _hop_by_hop_names(headers: list[tuple[str, str]]) -> frozenset[str]:
    """Return static + ``Connection``-nominated RFC 9110 hop-by-hop header names."""
    names = set(_HOP_BY_HOP_HEADERS)
    names.add("connection")
    for name, value in headers:
        if name.lower() == "connection":
            for token in value.split(","):
                tok = token.strip().lower()
                if tok:
                    names.add(tok)
    return frozenset(names)


def _connect_upstream(upstream: _UpstreamSpec, timeout: float) -> socket.socket:
    """Open TCP (and TLS when ``upstream.scheme == 'https'``) to the upstream proxy."""
    raw = socket.create_connection((upstream.host, upstream.port), timeout=timeout)
    if upstream.scheme != "https":
        return raw
    try:
        ctx = ssl.create_default_context()
        return ctx.wrap_socket(raw, server_hostname=upstream.host)
    except Exception:
        try:
            raw.close()
        except OSError:
            pass
        raise


def _parse_upstream(
    url: str | None,
    username: str | None = None,
    password: str | None = None,
) -> _UpstreamSpec | None:
    if not url or not isinstance(url, str) or not url.strip():
        return None
    if _has_ctl(url):
        raise ValueError("Upstream egress proxy URL contains control characters")
    parsed = urlsplit(url.strip())
    scheme = (parsed.scheme or "http").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported upstream egress proxy scheme: {scheme!r}")
    if not parsed.hostname:
        raise ValueError("Upstream egress proxy URL must include a hostname")
    port = parsed.port or (443 if scheme == "https" else 80)
    if not (1 <= port <= 65535):
        raise ValueError("Upstream egress proxy port out of range")
    user = (
        username
        if username is not None
        else (unquote(parsed.username) if parsed.username is not None else None)
    )
    pwd = (
        password
        if password is not None
        else (unquote(parsed.password) if parsed.password is not None else None)
    )
    if (user and _has_ctl(user)) or (pwd and _has_ctl(pwd)):
        raise ValueError("Upstream egress proxy credentials contain control characters")
    auth_header: str | None = None
    if user or pwd:
        token = base64.b64encode(f"{user or ''}:{pwd or ''}".encode("utf-8")).decode(
            "ascii"
        )
        auth_header = f"Basic {token}"
    return _UpstreamSpec(
        scheme=scheme,
        host=parsed.hostname,
        port=port,
        auth_header=auth_header,
    )


def _format_host_header(host: str, port: int, default_port: int | None = None) -> str:
    bare = host.strip("[]")
    rendered = f"[{bare}]" if ":" in bare else bare
    if default_port is not None and port == default_port:
        return rendered
    return f"{rendered}:{port}"


def _read_http_head(sock: socket.socket) -> tuple[bytes, bytes]:
    """Read HTTP request or response head up to CRLFCRLF; return (head, remainder)."""
    buf = bytearray()
    while len(buf) < _MAX_HEADER_BYTES:
        idx = buf.find(b"\r\n\r\n")
        if idx >= 0:
            end = idx + 4
            return bytes(buf[:end]), bytes(buf[end:])
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf), b""


def _parse_headers(lines: list[bytes]) -> list[tuple[str, str]]:
    headers: list[tuple[str, str]] = []
    for raw in lines:
        if b":" not in raw:
            continue
        name, value = raw.split(b":", 1)
        headers.append(
            (
                name.decode("latin-1").strip(),
                value.decode("latin-1").strip(),
            )
        )
    return headers


def _send_simple_response(
    sock: socket.socket,
    status: int,
    reason: str,
    body: str = "",
    *,
    extra_headers: Mapping[str, str] | None = None,
) -> None:
    payload = body.encode("utf-8")
    lines = [
        f"HTTP/1.1 {status} {reason}",
        "Content-Type: text/plain; charset=utf-8",
        f"Content-Length: {len(payload)}",
        "Connection: close",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            lines.append(f"{k}: {v}")
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + payload
    try:
        sock.sendall(raw)
    except OSError:
        pass


def _relay_bidirectional(
    client_sock: socket.socket,
    upstream_sock: socket.socket,
    initial_to_client: bytes = b"",
    initial_to_upstream: bytes = b"",
) -> None:
    """Relay bytes between two sockets until EOF or error."""
    try:
        if initial_to_client:
            client_sock.sendall(initial_to_client)
        if initial_to_upstream:
            upstream_sock.sendall(initial_to_upstream)
    except OSError:
        return

    sockets = [client_sock, upstream_sock]
    while sockets:
        try:
            readable, _, exceptional = select.select(
                sockets, [], sockets, _RELAY_IDLE_TIMEOUT
            )
        except (OSError, ValueError):
            break
        if exceptional or not readable:
            break
        for src in list(readable):
            dst = upstream_sock if src is client_sock else client_sock
            try:
                data = src.recv(_RELAY_CHUNK_BYTES)
            except OSError:
                return
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                sockets.remove(src)
                continue
            try:
                dst.sendall(data)
            except OSError:
                return


def _read_chunk_line(src: socket.socket, buf: bytearray) -> bytes | None:
    """Read a CRLF-terminated line from ``buf`` + ``src`` (bounded to ``_MAX_HEADER_BYTES``)."""
    while True:
        idx = buf.find(b"\r\n")
        if idx >= 0:
            end = idx + 2
            line = bytes(buf[:end])
            del buf[:end]
            return line
        if len(buf) >= _MAX_HEADER_BYTES:
            return None
        chunk = src.recv(_RELAY_CHUNK_BYTES)
        if not chunk:
            return None
        buf.extend(chunk)


def _forward_exact(
    src: socket.socket, dst: socket.socket, buf: bytearray, count: int
) -> bool:
    """Forward exactly ``count`` bytes from ``buf`` + ``src`` to ``dst``."""
    remaining = count
    if buf:
        take = min(len(buf), remaining)
        dst.sendall(bytes(buf[:take]))
        del buf[:take]
        remaining -= take
    while remaining > 0:
        chunk = src.recv(min(_RELAY_CHUNK_BYTES, remaining))
        if not chunk:
            return False
        dst.sendall(chunk)
        remaining -= len(chunk)
    return True


def _drain_chunked(src: socket.socket, dst: socket.socket, remainder: bytes) -> None:
    """Stream an RFC 9112 chunked HTTP body by parsing exact hex chunk sizes and trailers."""
    buf = bytearray(remainder)
    while True:
        size_line = _read_chunk_line(src, buf)
        if size_line is None:
            return
        dst.sendall(size_line)
        size_token = size_line[:-2].split(b";", 1)[0].strip()
        try:
            chunk_size = int(size_token, 16)
        except ValueError:
            return
        if chunk_size < 0:
            return
        if chunk_size == 0:
            # Forward optional trailer headers until terminating empty CRLF line.
            while True:
                trailer = _read_chunk_line(src, buf)
                if trailer is None:
                    return
                dst.sendall(trailer)
                if trailer == b"\r\n":
                    return
        # Forward exact chunk payload + trailing CRLF without scanning body bytes.
        if not _forward_exact(src, dst, buf, chunk_size + 2):
            return


def _drain_remaining(
    src: socket.socket,
    dst: socket.socket,
    remainder: bytes,
    headers: list[tuple[str, str]],
) -> None:
    """Forward an HTTP request body according to Content-Length or Transfer-Encoding."""
    content_length: int | None = None
    is_chunked = False
    for name, value in headers:
        low = name.lower()
        if low == "content-length":
            try:
                content_length = max(0, int(value))
            except ValueError:
                content_length = 0
        elif low == "transfer-encoding" and "chunked" in value.lower():
            is_chunked = True

    if is_chunked:
        _drain_chunked(src, dst, remainder)
        return

    if content_length is not None and content_length > 0:
        sent = 0
        if remainder:
            to_send = remainder[:content_length]
            dst.sendall(to_send)
            sent += len(to_send)
        while sent < content_length:
            chunk = src.recv(min(_RELAY_CHUNK_BYTES, content_length - sent))
            if not chunk:
                break
            dst.sendall(chunk)
            sent += len(chunk)


def _worker_target_resolves_private(host: str, port: int) -> bool:
    """Check whether an unleased worker target resolves to a private/local IP."""
    bare = host.strip().strip("[]").rstrip(".")
    ip = _normalize_ip(bare)
    if ip is not None:
        return is_private_or_local_ip(ip)
    try:
        infos = socket.getaddrinfo(bare, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for _fam, _type, _proto, _canon, sockaddr in infos:
        resolved = _normalize_ip(str(sockaddr[0]))
        if resolved is not None and is_private_or_local_ip(resolved):
            return True
    return False


def _forward_response(upstream_sock: socket.socket, client_sock: socket.socket) -> None:
    """Stream an HTTP response from upstream to client until upstream closes."""
    while True:
        try:
            data = upstream_sock.recv(_RELAY_CHUNK_BYTES)
        except OSError:
            break
        if not data:
            break
        try:
            client_sock.sendall(data)
        except OSError:
            break


def _safe_direct_connect(
    host: str,
    port: int,
    *,
    timeout: float,
    forbid_private: bool,
) -> socket.socket:
    """Open a direct TCP socket, validating resolved IPs when ``forbid_private`` is True."""
    if not forbid_private:
        return socket.create_connection((host, port), timeout=timeout)

    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError("Address resolution returned no records")
    last_err: OSError | None = None
    for family, socktype, proto, _, sockaddr in infos:
        resolved_ip = _normalize_ip(str(sockaddr[0]))
        if resolved_ip is None or is_private_or_local_ip(resolved_ip):
            raise PermissionError("Refusing private or local target for worker")
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_err = exc
    raise last_err or OSError("Unable to connect to target")


class _LoopbackProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, router: "EgressProxyRouter"):
        self.router = router
        super().__init__(("127.0.0.1", 0), _ProxyRequestHandler)


class _ProxyRequestHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        router: EgressProxyRouter = self.server.router  # type: ignore[attr-defined]
        sock: socket.socket = self.request
        sock.settimeout(30.0)
        try:
            head, remainder = _read_http_head(sock)
        except OSError:
            return
        if not head or b"\r\n" not in head:
            return
        raw_lines = head.split(b"\r\n")
        request_line = raw_lines[0].decode("latin-1", errors="replace")
        parts = request_line.split(" ")
        if len(parts) != 3:
            _send_simple_response(sock, 400, "Bad Request")
            return
        method, target, version = parts[0].upper(), parts[1], parts[2]
        headers = _parse_headers(raw_lines[1:])
        if not _validate_request_and_headers(method, target, version, headers):
            _send_simple_response(sock, 400, "Bad Request")
            return

        auth_header = None
        for name, value in headers:
            if name.lower() == "proxy-authorization":
                auth_header = value
                break
        auth = router._authenticate(auth_header)
        if auth is None:
            _send_simple_response(
                sock,
                407,
                "Proxy Authentication Required",
                extra_headers={"Proxy-Authenticate": 'Basic realm="bazarr-egress"'},
            )
            return
        role, leased_targets = auth

        if method == "CONNECT":
            self._handle_connect(router, sock, target, role, leased_targets)
            return
        self._handle_http(
            router,
            sock,
            method,
            target,
            version,
            headers,
            remainder,
            role,
            leased_targets,
        )

    def _handle_connect(
        self,
        router: "EgressProxyRouter",
        sock: socket.socket,
        target: str,
        role: str,
        leased_targets: frozenset[tuple[str, int]],
    ) -> None:
        parsed = _parse_host_port(target, 443)
        if parsed is None:
            _send_simple_response(sock, 400, "Bad Request")
            return
        host, port = parsed

        decision = router._decide(host, port, role=role, leased_targets=leased_targets)
        if decision == "block_ssrf":
            router._inc("blocked")
            _send_simple_response(
                sock,
                403,
                "Forbidden",
                "Target blocked by egress policy",
                extra_headers={"X-Bazarr-Egress": "blocked_ssrf"},
            )
            return
        if decision == "fail_closed":
            router._inc("blocked")
            _send_simple_response(
                sock,
                503,
                "Service Unavailable",
                "Egress tunnel unavailable (kill-switch active)",
                extra_headers={"X-Bazarr-Egress": "fail_closed"},
            )
            return

        if decision == "bypass":
            self._connect_direct(
                router,
                sock,
                host,
                port,
                forbid_private=(
                    role == "worker"
                    and (host.lower().strip("[]"), port) not in leased_targets
                ),
                count_as="bypassed",
            )
            return

        # Unleased worker anti-SSRF: reject hostnames resolving to private/local IPs
        # before forwarding to the upstream proxy (core stays strictly DNS-at-proxy).
        if role == "worker" and _worker_target_resolves_private(host, port):
            router._inc("blocked")
            _send_simple_response(
                sock,
                403,
                "Forbidden",
                "Target blocked by egress policy",
                extra_headers={"X-Bazarr-Egress": "blocked_ssrf"},
            )
            return

        # Upstream proxy tunnel (core keeps strict DNS-at-proxy).
        upstream, kill_switch, timeout = router._upstream_snapshot()
        if upstream is None:
            if kill_switch:
                router._inc("blocked")
                _send_simple_response(
                    sock,
                    503,
                    "Service Unavailable",
                    "Egress upstream not configured",
                    extra_headers={"X-Bazarr-Egress": "fail_closed"},
                )
                return
            self._connect_direct(
                router,
                sock,
                host,
                port,
                forbid_private=(role == "worker"),
                count_as="bypassed",
            )
            return

        try:
            up_sock = _connect_upstream(upstream, timeout)
        except OSError:
            if kill_switch:
                router._on_upstream_failure()
                router._inc("blocked")
                _send_simple_response(
                    sock,
                    503,
                    "Service Unavailable",
                    "Egress upstream unreachable",
                    extra_headers={"X-Bazarr-Egress": "fail_closed"},
                )
                return
            router._on_upstream_failure()
            self._connect_direct(
                router,
                sock,
                host,
                port,
                forbid_private=(role == "worker"),
                count_as="bypassed",
            )
            return

        try:
            authority = _format_host_header(host, port)
            req_lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
            if upstream.auth_header:
                req_lines.append(f"Proxy-Authorization: {upstream.auth_header}")
            up_sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1"))
            up_head, up_rem = _read_http_head(up_sock)
            status_line = up_head.split(b"\r\n", 1)[0].decode(
                "latin-1", errors="replace"
            )
            status_parts = status_line.split(" ")
            code = (
                int(status_parts[1])
                if len(status_parts) >= 2 and status_parts[1].isdigit()
                else 502
            )
            if not (200 <= code < 300):
                up_sock.close()
                if kill_switch:
                    router._inc("blocked")
                    _send_simple_response(
                        sock,
                        503,
                        "Service Unavailable",
                        "Egress upstream refused CONNECT",
                        extra_headers={"X-Bazarr-Egress": "upstream_error"},
                    )
                else:
                    self._connect_direct(
                        router,
                        sock,
                        host,
                        port,
                        forbid_private=(role == "worker"),
                        count_as="bypassed",
                    )
                return
            router._inc("proxied")
            sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            _relay_bidirectional(sock, up_sock, initial_to_client=up_rem)
        except OSError:
            pass
        finally:
            try:
                up_sock.close()
            except OSError:
                pass

    def _connect_direct(
        self,
        router: "EgressProxyRouter",
        sock: socket.socket,
        host: str,
        port: int,
        *,
        forbid_private: bool,
        count_as: str,
    ) -> None:
        _, _, timeout = router._upstream_snapshot()
        try:
            dst = _safe_direct_connect(
                host, port, timeout=timeout, forbid_private=forbid_private
            )
        except PermissionError:
            router._inc("blocked")
            _send_simple_response(
                sock,
                403,
                "Forbidden",
                "Target blocked by egress policy",
                extra_headers={"X-Bazarr-Egress": "blocked_ssrf"},
            )
            return
        except OSError:
            _send_simple_response(sock, 502, "Bad Gateway")
            return
        try:
            router._inc(count_as)
            sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            _relay_bidirectional(sock, dst)
        except OSError:
            pass
        finally:
            try:
                dst.close()
            except OSError:
                pass

    def _handle_http(
        self,
        router: "EgressProxyRouter",
        sock: socket.socket,
        method: str,
        target: str,
        version: str,
        headers: list[tuple[str, str]],
        remainder: bytes,
        role: str,
        leased_targets: frozenset[tuple[str, int]],
    ) -> None:
        parsed = urlsplit(target)
        scheme = (parsed.scheme or "http").lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            _send_simple_response(sock, 400, "Bad Request")
            return
        host = parsed.hostname
        default_port = 443 if scheme == "https" else 80
        port = parsed.port or default_port

        decision = router._decide(host, port, role=role, leased_targets=leased_targets)
        if decision == "block_ssrf":
            router._inc("blocked")
            _send_simple_response(
                sock,
                403,
                "Forbidden",
                "Target blocked by egress policy",
                extra_headers={"X-Bazarr-Egress": "blocked_ssrf"},
            )
            return
        if decision == "fail_closed":
            router._inc("blocked")
            _send_simple_response(
                sock,
                503,
                "Service Unavailable",
                "Egress tunnel unavailable (kill-switch active)",
                extra_headers={"X-Bazarr-Egress": "fail_closed"},
            )
            return

        if decision == "bypass":
            self._http_direct(
                router,
                sock,
                method,
                parsed,
                host,
                port,
                default_port,
                version,
                headers,
                remainder,
                forbid_private=(
                    role == "worker"
                    and (host.lower().strip("[]"), port) not in leased_targets
                ),
            )
            return

        # Unleased worker anti-SSRF: reject hostnames resolving to private/local IPs
        # before forwarding to the upstream proxy (core stays strictly DNS-at-proxy).
        if role == "worker" and _worker_target_resolves_private(host, port):
            router._inc("blocked")
            _send_simple_response(
                sock,
                403,
                "Forbidden",
                "Target blocked by egress policy",
                extra_headers={"X-Bazarr-Egress": "blocked_ssrf"},
            )
            return

        upstream, kill_switch, timeout = router._upstream_snapshot()
        if upstream is None:
            if kill_switch:
                router._inc("blocked")
                _send_simple_response(
                    sock,
                    503,
                    "Service Unavailable",
                    "Egress upstream not configured",
                    extra_headers={"X-Bazarr-Egress": "fail_closed"},
                )
                return
            self._http_direct(
                router,
                sock,
                method,
                parsed,
                host,
                port,
                default_port,
                version,
                headers,
                remainder,
                forbid_private=(role == "worker"),
            )
            return

        try:
            up_sock = _connect_upstream(upstream, timeout)
        except OSError:
            router._on_upstream_failure()
            if kill_switch:
                router._inc("blocked")
                _send_simple_response(
                    sock,
                    503,
                    "Service Unavailable",
                    "Egress upstream unreachable",
                    extra_headers={"X-Bazarr-Egress": "fail_closed"},
                )
                return
            self._http_direct(
                router,
                sock,
                method,
                parsed,
                host,
                port,
                default_port,
                version,
                headers,
                remainder,
                forbid_private=(role == "worker"),
            )
            return

        try:
            out_lines = [f"{method} {target} {version}"]
            hop_by_hop = _hop_by_hop_names(headers)
            has_host = False
            for name, value in headers:
                low = name.lower()
                if low in hop_by_hop:
                    continue
                if low == "host":
                    has_host = True
                out_lines.append(f"{name}: {value}")
            if not has_host:
                out_lines.append(
                    f"Host: {_format_host_header(host, port, default_port)}"
                )
            if upstream.auth_header:
                out_lines.append(f"Proxy-Authorization: {upstream.auth_header}")
            out_lines.append("Connection: close")
            up_sock.sendall(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
            _drain_remaining(sock, up_sock, remainder, headers)
            router._inc("proxied")
            _forward_response(up_sock, sock)
        except OSError:
            pass
        finally:
            try:
                up_sock.close()
            except OSError:
                pass

    def _http_direct(
        self,
        router: "EgressProxyRouter",
        sock: socket.socket,
        method: str,
        parsed: Any,
        host: str,
        port: int,
        default_port: int,
        version: str,
        headers: list[tuple[str, str]],
        remainder: bytes,
        *,
        forbid_private: bool,
    ) -> None:
        _, _, timeout = router._upstream_snapshot()
        try:
            dst = _safe_direct_connect(
                host, port, timeout=timeout, forbid_private=forbid_private
            )
        except PermissionError:
            router._inc("blocked")
            _send_simple_response(
                sock,
                403,
                "Forbidden",
                "Target blocked by egress policy",
                extra_headers={"X-Bazarr-Egress": "blocked_ssrf"},
            )
            return
        except OSError:
            _send_simple_response(sock, 502, "Bad Gateway")
            return
        try:
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            out_lines = [f"{method} {path} {version}"]
            hop_by_hop = _hop_by_hop_names(headers)
            has_host = False
            for name, value in headers:
                low = name.lower()
                if low in hop_by_hop:
                    continue
                if low == "host":
                    has_host = True
                out_lines.append(f"{name}: {value}")
            if not has_host:
                out_lines.append(
                    f"Host: {_format_host_header(host, port, default_port)}"
                )
            out_lines.append("Connection: close")
            dst.sendall(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1"))
            _drain_remaining(sock, dst, remainder, headers)
            router._inc("bypassed")
            _forward_response(dst, sock)
        except OSError:
            pass
        finally:
            try:
                dst.close()
            except OSError:
                pass


class EgressProxyRouter:
    """Host-level loopback HTTP/HTTPS CONNECT proxy with fail-closed kill-switch."""

    def __init__(
        self,
        *,
        local_targets_provider: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._server: _LoopbackProxyServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None

        self._core_username = "core"
        self._core_password = secrets.token_urlsafe(24)
        self._worker_tokens: dict[str, _WorkerToken] = {}

        self._state: str = STATE_DISABLED
        self._route: EgressRoute = EgressRoute()
        self._upstream: _UpstreamSpec | None = None
        self._bypass_rules: tuple[_BypassRule, ...] = ()
        self._front_net_rules: tuple[_BypassRule, ...] = ()

        self._proxied_count = 0
        self._bypassed_count = 0
        self._blocked_count = 0

        self._local_targets_provider = (
            local_targets_provider or list_configured_local_targets
        )
        self._session_evictors: list[Callable[[], None]] = []
        self._tracked_sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._state_listeners: list[Callable[[str, str], None]] = []

    # Lifecycle & binding

    def ensure_started(self) -> int:
        """Bind strictly on ``127.0.0.1:<ephemeral_port>`` if not already running."""
        with self._lock:
            if self._server is not None and self._port is not None:
                return self._port
            server = _LoopbackProxyServer(self)
            port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.25},
                name="bazarr-egress-router",
                daemon=True,
            )
            thread.start()
            self._server = server
            self._thread = thread
            self._port = port
            return port

    def shutdown(self) -> None:
        """Stop the loopback listener cleanly."""
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._port = None
            self._state = STATE_DISABLED
            self._route = EgressRoute()
            self._upstream = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=2.0)

    @property
    def port(self) -> int | None:
        with self._lock:
            return self._port

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def route(self) -> EgressRoute:
        with self._lock:
            return self._route

    @property
    def kill_switch(self) -> bool:
        with self._lock:
            return bool(self._route.kill_switch)

    def is_routing_active(self) -> bool:
        """True when global egress is actively managed by the loopback router."""
        with self._lock:
            return (
                self._state != STATE_DISABLED
                and self._route.mode in ROUTING_MODES
                and self._port is not None
            )

    def core_proxy_url(self) -> str | None:
        """Return the ``core`` loopback proxy URL when bound, or ``None``."""
        with self._lock:
            if self._port is None:
                return None
            user = quote(self._core_username, safe="")
            pwd = quote(self._core_password, safe="")
            return f"http://{user}:{pwd}@127.0.0.1:{self._port}"

    def issue_worker_token(
        self,
        worker_id: str,
        *,
        leased_targets: Iterable[tuple[str, int]] = (),
    ) -> str:
        """Issue (or refresh) a worker-scoped loopback proxy URL for ``worker_id``."""
        port = self.ensure_started()
        normalized_leases = frozenset(
            (str(h).strip().lower().strip("[]"), int(p))
            for h, p in leased_targets
            if isinstance(h, str) and h.strip() and isinstance(p, int)
        )
        token = _WorkerToken(
            worker_id=worker_id,
            username=f"w_{worker_id}",
            password=secrets.token_urlsafe(24),
            leased_targets=normalized_leases,
        )
        with self._lock:
            self._worker_tokens[token.username] = token
        user = quote(token.username, safe="")
        pwd = quote(token.password, safe="")
        return f"http://{user}:{pwd}@127.0.0.1:{port}"

    def revoke_worker_token(self, worker_id: str) -> None:
        """Revoke the proxy token issued to ``worker_id``."""
        with self._lock:
            self._worker_tokens.pop(f"w_{worker_id}", None)

    def register_session_evictor(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback not in self._session_evictors:
                self._session_evictors.append(callback)

    def track_session(self, session: Any) -> None:
        with self._lock:
            self._tracked_sessions.add(session)

    def register_state_listener(self, callback: Callable[[str, str], None]) -> None:
        with self._lock:
            if callback not in self._state_listeners:
                self._state_listeners.append(callback)

    # Route & state transitions

    def activate_boot_hold(
        self,
        plugin_id: str,
        plugin_name: str | None = None,
        *,
        kill_switch: bool = True,
        bypass_rules: Iterable[str] = (),
        bypass_local_targets: bool = True,
        route_remote_arr: bool = False,
        front_net_cidrs: Iterable[str] = (),
    ) -> int:
        """Engage boot-time ``connecting`` fail-closed hold before network jobs start."""
        port = self.ensure_started()
        route = EgressRoute(
            plugin_id=plugin_id,
            plugin_name=plugin_name,
            mode=MODE_MANAGED_SERVICE,
            upstream_proxy_url=None,
            kill_switch=bool(kill_switch),
            bypass_rules=tuple(bypass_rules),
            bypass_local_targets=bool(bypass_local_targets),
            route_remote_arr=bool(route_remote_arr),
            front_net_cidrs=tuple(front_net_cidrs),
        )
        self._apply_internal(route, state=STATE_CONNECTING)
        return port

    def apply_route(self, route: EgressRoute) -> dict[str, Any]:
        """Atomically apply ``route`` and evict idle HTTP connection pools."""
        if route.mode not in VALID_MODES:
            raise ValueError(f"Unsupported egress route mode: {route.mode!r}")

        if route.mode == MODE_DISABLED:
            self.disable()
            return self.snapshot()

        if route.mode == MODE_MONITOR_ONLY:
            self._apply_internal(route, state=STATE_ACTIVE)
            return self.snapshot()

        self.ensure_started()
        upstream = _parse_upstream(
            route.upstream_proxy_url,
            username=route.upstream_username,
            password=route.upstream_password,
        )
        if upstream is not None:
            next_state = STATE_ACTIVE
        else:
            next_state = (
                STATE_FAIL_CLOSED if route.kill_switch else STATE_BYPASS_ON_FAILURE
            )
        self._apply_internal(route, state=next_state, upstream=upstream)
        return self.snapshot()

    def set_state(self, state: str) -> None:
        if state not in VALID_STATES:
            raise ValueError(f"Unknown egress state: {state!r}")
        with self._lock:
            prev = self._state
            self._state = state
            listeners = list(self._state_listeners)
        if prev != state:
            self.evict_session_pools()
            self._notify_listeners(listeners, prev, state)

    def disable(self) -> None:
        """Disable egress routing cleanly and restore direct or legacy proxy routing."""
        self._apply_internal(
            EgressRoute(mode=MODE_DISABLED), state=STATE_DISABLED, upstream=None
        )

    def _apply_internal(
        self,
        route: EgressRoute,
        *,
        state: str,
        upstream: _UpstreamSpec | None = None,
    ) -> None:
        parsed_bypass_list: list[_BypassRule] = []
        for raw in route.bypass_rules:
            rule = _parse_bypass_rule(raw)
            if rule is not None:
                parsed_bypass_list.append(rule)
        parsed_bypass = tuple(parsed_bypass_list)

        parsed_front_list: list[_BypassRule] = []
        for raw in route.front_net_cidrs:
            rule = _parse_bypass_rule(raw)
            if rule is not None:
                parsed_front_list.append(rule)
        parsed_front = tuple(parsed_front_list)
        with self._lock:
            prev = self._state
            self._route = route
            self._upstream = upstream
            self._bypass_rules = parsed_bypass
            self._front_net_rules = parsed_front
            self._state = state
            listeners = list(self._state_listeners)

        self.evict_session_pools()
        self._sync_process_proxy_env()
        if prev != state:
            self._notify_listeners(listeners, prev, state)

    def _notify_listeners(
        self,
        listeners: list[Callable[[str, str], None]],
        prev: str,
        curr: str,
    ) -> None:
        for listener in listeners:
            try:
                listener(prev, curr)
            except Exception:
                logger.debug("Egress state listener failed", exc_info=True)

    def _sync_process_proxy_env(self) -> None:
        if self is not _router:
            return
        config_mod = _get_loaded_module("app.config")
        if config_mod is None:
            return
        configure_fn = getattr(config_mod, "configure_proxy_func", None)
        if callable(configure_fn):
            try:
                configure_fn()
            except Exception:
                logger.debug("Failed to synchronize process proxy env", exc_info=True)

    def _on_upstream_failure(self) -> None:
        with self._lock:
            if self._state != STATE_ACTIVE:
                return
            prev = self._state
            next_state = (
                STATE_FAIL_CLOSED
                if self._route.kill_switch
                else STATE_BYPASS_ON_FAILURE
            )
            self._state = next_state
            listeners = list(self._state_listeners)
        self.evict_session_pools()
        self._notify_listeners(listeners, prev, next_state)

    def evict_session_pools(self) -> None:
        """Close idle connections in core pooled ``requests.Session`` singletons."""
        with self._lock:
            evictors = list(self._session_evictors)
            tracked = list(self._tracked_sessions)

        for session in tracked:
            _clear_requests_session(session)

        for cb in evictors:
            try:
                cb()
            except Exception:
                logger.debug("Session pool evictor failed", exc_info=True)

        # Also evict known core singleton sessions without forcing lazy creation.
        for mod_name, attr_name in (
            ("sonarr.http_session", "_session"),
            ("radarr.http_session", "_session"),
            ("sportarr.http_session", "_session"),
            ("app.announcements", "_session"),
        ):
            mod = _get_loaded_module(mod_name)
            if mod is not None:
                sess = getattr(mod, attr_name, None)
                if sess is not None:
                    _clear_requests_session(sess)

    # Authentication & routing decisions

    def _authenticate(
        self, header: str | None
    ) -> tuple[str, frozenset[tuple[str, int]]] | None:
        if not header or not header.lower().startswith("basic "):
            return None
        encoded = header[6:].strip()
        try:
            decoded = base64.b64decode(encoded.encode("ascii"), validate=True).decode(
                "utf-8"
            )
        except Exception:
            return None
        if ":" not in decoded:
            return None
        user, pwd = decoded.split(":", 1)
        with self._lock:
            if hmac.compare_digest(user, self._core_username) and hmac.compare_digest(
                pwd, self._core_password
            ):
                return ("core", frozenset())
            worker = self._worker_tokens.get(user)
            if worker is not None and hmac.compare_digest(pwd, worker.password):
                return ("worker", worker.leased_targets)
        return None

    def _upstream_snapshot(self) -> tuple[_UpstreamSpec | None, bool, float]:
        with self._lock:
            return (
                self._upstream,
                bool(self._route.kill_switch),
                float(self._route.connect_timeout_seconds or _CONNECT_TIMEOUT),
            )

    def _inc(self, counter: str) -> None:
        with self._lock:
            if counter == "proxied":
                self._proxied_count += 1
            elif counter == "bypassed":
                self._bypassed_count += 1
            elif counter == "blocked":
                self._blocked_count += 1

    def _configured_target_hosts(
        self,
    ) -> tuple[frozenset[str], frozenset[tuple[str, int]]]:
        hosts: set[str] = set()
        host_ports: set[tuple[str, int]] = set()
        try:
            targets = self._local_targets_provider() or []
        except Exception:
            return frozenset(), frozenset()
        for item in targets:
            h = str(item.get("host") or "").strip().lower().strip("[]").rstrip(".")
            if not h:
                continue
            p = item.get("port")
            if isinstance(p, int) and 1 <= p <= 65535:
                host_ports.add((h, p))
            hosts.add(h)
        return frozenset(hosts), frozenset(host_ports)

    def should_bypass(
        self,
        host: str,
        *,
        port: int | None = None,
        role: str = "core",
        leased_targets: frozenset[tuple[str, int]] = frozenset(),
    ) -> bool:
        """Pure lexical/CIDR bypass evaluation. Never invokes local DNS."""
        bare = host.strip().lower().strip("[]").rstrip(".")
        if not bare:
            return False

        if role == "worker":
            if port is not None and (bare, port) in leased_targets:
                return True
            return False

        # Core role: loopback and front-net always bypass.
        if _is_loopback_host(bare):
            return True
        with self._lock:
            front_rules = self._front_net_rules
            bypass_rules = self._bypass_rules
            bypass_local = bool(self._route.bypass_local_targets)
            route_remote_arr = bool(self._route.route_remote_arr)

        if any(_rule_matches(r, bare, port) for r in front_rules):
            return True

        if bypass_local:
            if _is_local_hostname(bare):
                return True
            if not route_remote_arr:
                target_hosts, target_host_ports = self._configured_target_hosts()
                if port is not None and (bare, port) in target_host_ports:
                    return True
                if bare in target_hosts:
                    return True

        if any(_rule_matches(r, bare, port) for r in bypass_rules):
            return True

        return False

    def _decide(
        self,
        host: str,
        port: int,
        *,
        role: str,
        leased_targets: frozenset[tuple[str, int]],
    ) -> str:
        bare = host.strip().lower().strip("[]").rstrip(".")
        if role == "worker":
            if (bare, port) in leased_targets:
                return "bypass"
            if _is_local_hostname(bare):
                return "block_ssrf"

        if role == "core" and self.should_bypass(bare, port=port, role="core"):
            return "bypass"

        with self._lock:
            state = self._state
            kill_switch = bool(self._route.kill_switch)
            mode = self._route.mode

        if state == STATE_DISABLED or mode == MODE_MONITOR_ONLY:
            return "bypass"
        if state in (STATE_CONNECTING, STATE_FAIL_CLOSED):
            return "fail_closed" if kill_switch else "bypass"
        if state == STATE_BYPASS_ON_FAILURE:
            return "fail_closed" if kill_switch else "bypass"
        return "upstream"

    def evaluate_route(self, url_or_host: str) -> dict[str, Any]:
        """Dry-run route evaluation for the split-tunnel route tester (no network call)."""
        text = url_or_host.strip()
        if "://" in text:
            parsed = urlsplit(text)
            host = parsed.hostname or ""
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        else:
            parsed_hp = _parse_host_port(text, 443)
            host, port = parsed_hp if parsed_hp else (text, 443)
        decision = self._decide(host, port, role="core", leased_targets=frozenset())
        return {
            "host": host,
            "port": port,
            "decision": decision,
            "bypassed": decision == "bypass",
            "state": self.state,
            "kill_switch": self.kill_switch,
        }

    # Client helpers

    def session_proxies_for(self, url: str) -> dict[str, str]:
        """Return a ``requests`` ``proxies`` dict for ``url`` (empty dict for direct)."""
        if not url or not isinstance(url, str):
            return {}
        parsed = urlsplit(url)
        host = parsed.hostname
        if not host:
            return {}
        port = parsed.port or (
            443 if (parsed.scheme or "").lower() in ("https", "wss") else 80
        )

        if self.is_routing_active():
            if self.should_bypass(host, port=port, role="core"):
                return {}
            proxy_url = self.core_proxy_url()
            if proxy_url:
                return {"http": proxy_url, "https": proxy_url}
            return {}

        return _legacy_settings_proxies_for(host, port)

    def snapshot(self) -> dict[str, Any]:
        """Full safe status snapshot for ``host.egress.v1.get_state``."""
        with self._lock:
            return {
                "active": self._state != STATE_DISABLED
                and self._route.mode != MODE_DISABLED,
                "plugin_id": self._route.plugin_id,
                "plugin_name": self._route.plugin_name,
                "mode": self._route.mode,
                "state": self._state,
                "kill_switch": bool(self._route.kill_switch),
                "router_bound": self._port is not None,
                "proxied_count": self._proxied_count,
                "bypassed_count": self._bypassed_count,
                "blocked_count": self._blocked_count,
                "bypass_rules": list(self._route.bypass_rules),
                "bypass_local_targets": bool(self._route.bypass_local_targets),
                "route_remote_arr": bool(self._route.route_remote_arr),
            }

    def public_status(self) -> dict[str, Any]:
        """Minimal safe summary exposed on ``/api/system/status``."""
        with self._lock:
            active = self._state != STATE_DISABLED and self._route.mode in ROUTING_MODES
            return {
                "active": active,
                "plugin_id": self._route.plugin_id if active else None,
                "plugin_name": self._route.plugin_name if active else None,
                "mode": self._route.mode,
                "state": self._state,
                "kill_switch": bool(self._route.kill_switch),
            }


def _clear_requests_session(session: Any) -> None:
    adapters = getattr(session, "adapters", None)
    if not isinstance(adapters, Mapping):
        return
    for adapter in adapters.values():
        poolmanager = getattr(adapter, "poolmanager", None)
        if poolmanager is not None and hasattr(poolmanager, "clear"):
            try:
                poolmanager.clear()
            except Exception:
                pass
        proxy_manager = getattr(adapter, "proxy_manager", None)
        if isinstance(proxy_manager, Mapping):
            for mgr in list(proxy_manager.values()):
                if hasattr(mgr, "clear"):
                    try:
                        mgr.clear()
                    except Exception:
                        pass


def _get_loaded_module(name: str) -> Any:
    import sys

    return sys.modules.get(name)


def _legacy_settings_proxies_for(host: str, port: int) -> dict[str, str]:
    """Honor legacy ``settings.proxy.*`` for ``trust_env=False`` clients when router is off."""
    config_mod = _get_loaded_module("app.config")
    if config_mod is None:
        return {}
    settings = getattr(config_mod, "settings", None)
    if settings is None:
        return {}
    proxy_type = getattr(getattr(settings, "proxy", None), "type", None)
    if not proxy_type or str(proxy_type).lower() == "none":
        return {}
    if _is_loopback_host(host):
        return {}
    excludes = getattr(settings.proxy, "exclude", None) or []
    for raw in excludes:
        rule = _parse_bypass_rule(str(raw))
        if rule is not None and _rule_matches(rule, host, port):
            return {}
    proxy_url = build_legacy_proxy_url(settings)
    if not proxy_url:
        return {}
    return {"http": proxy_url, "https": proxy_url}


def build_legacy_proxy_url(settings_obj: Any) -> str | None:
    """Build the legacy ``settings.proxy.*`` URL if configured, else ``None``."""
    from urllib.parse import quote_plus

    proxy_cfg = getattr(settings_obj, "proxy", None)
    if proxy_cfg is None:
        return None
    proxy_type = getattr(proxy_cfg, "type", None)
    if not proxy_type or str(proxy_type).lower() == "none":
        return None
    url = getattr(proxy_cfg, "url", "")
    port = getattr(proxy_cfg, "port", "")
    if not url:
        return None
    username = getattr(proxy_cfg, "username", "")
    password = getattr(proxy_cfg, "password", "")
    if username != "" and password != "":
        return (
            f"{proxy_type}://{quote_plus(str(username))}:"
            f"{quote_plus(str(password))}@{url}:{port}"
        )
    return f"{proxy_type}://{url}:{port}"


def apply_proxy_environment(
    settings_obj: Any,
    router: EgressProxyRouter | None = None,
    environ: dict[str, str] | None = None,
) -> None:
    """Unify process proxy environment variables between ``EgressProxyRouter`` and legacy settings."""
    env = os.environ if environ is None else environ
    active_router = get_egress_router() if router is None else router

    if active_router.is_routing_active():
        core_url = active_router.core_proxy_url()
        if core_url:
            env["HTTP_PROXY"] = core_url
            env["HTTPS_PROXY"] = core_url
            env["http_proxy"] = core_url
            env["https_proxy"] = core_url
            env.pop("ALL_PROXY", None)
            env.pop("all_proxy", None)
            # Only loopback bypasses the loopback router; RFC1918/CIDR/Arr bypass
            # happens accurately inside EgressProxyRouter using ipaddress.
            env["NO_PROXY"] = "127.0.0.1,localhost,::1"
            env["no_proxy"] = "127.0.0.1,localhost,::1"
            active_router.evict_session_pools()
            return

    legacy_url = build_legacy_proxy_url(settings_obj)
    if legacy_url:
        env["HTTP_PROXY"] = legacy_url
        env["HTTPS_PROXY"] = legacy_url
        env["http_proxy"] = legacy_url
        env["https_proxy"] = legacy_url
        env.pop("ALL_PROXY", None)
        env.pop("all_proxy", None)
        excludes = getattr(getattr(settings_obj, "proxy", None), "exclude", None) or []
        exclude_str = ",".join(str(x) for x in excludes)
        env["NO_PROXY"] = exclude_str
        env["no_proxy"] = exclude_str
        active_router.evict_session_pools()
        return

    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    active_router.evict_session_pools()


def list_configured_local_targets() -> list[dict[str, Any]]:
    """Return sanitized hostnames and ports of configured Arr and Media Server targets.

    Never returns API keys, passwords, or URL credentials.
    """
    targets: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int | None]] = set()

    def _add(
        kind: str, name: str, host: str, port: int | None, scheme: str = "http"
    ) -> None:
        h = (host or "").strip().strip("[]")
        if not h:
            return
        key = (kind, h.lower(), port)
        if key in seen:
            return
        seen.add(key)
        targets.append(
            {
                "kind": kind,
                "name": name,
                "host": h,
                "port": port,
                "scheme": scheme,
                "is_private": _is_local_hostname(h),
            }
        )

    def _add_from_url(kind: str, name: str, raw_url: str) -> None:
        if not raw_url or not isinstance(raw_url, str):
            return
        candidate = raw_url.strip()
        if "://" not in candidate:
            candidate = f"http://{candidate}"
        parsed = urlsplit(candidate)
        if parsed.hostname:
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            _add(kind, name, parsed.hostname, port, parsed.scheme.lower())

    config_mod = _get_loaded_module("app.config")
    settings = getattr(config_mod, "settings", None) if config_mod is not None else None

    def _parse_port(val: Any) -> int | None:
        text = str(val or "").strip()
        return int(text) if text.isdigit() else None

    if settings is not None:
        try:
            for kind, use_key, label in (
                ("sonarr", "use_sonarr", "Sonarr"),
                ("radarr", "use_radarr", "Radarr"),
                ("sportarr", "use_sportarr", "Sportarr"),
            ):
                if getattr(settings.general, use_key, False):
                    section = getattr(settings, kind, None)
                    if section is not None:
                        ip_val = str(getattr(section, "ip", "") or "").strip()
                        port_int = _parse_port(getattr(section, "port", None))
                        ssl_val = bool(getattr(section, "ssl", False))
                        _add(
                            kind,
                            label,
                            ip_val,
                            port_int,
                            "https" if ssl_val else "http",
                        )

            if getattr(settings.general, "use_plex", False):
                plex = getattr(settings, "plex", None)
                if plex is not None:
                    _add_from_url(
                        "plex", "Plex", str(getattr(plex, "server_url", "") or "")
                    )
                    ip_val = str(getattr(plex, "ip", "") or "").strip()
                    port_int = _parse_port(getattr(plex, "port", None))
                    if ip_val:
                        _add("plex", "Plex", ip_val, port_int)

            for kind, use_key, label in (
                ("jellyfin", "use_jellyfin", "Jellyfin"),
                ("emby", "use_emby", "Emby"),
            ):
                if getattr(settings.general, use_key, False):
                    section = getattr(settings, kind, None)
                    if section is not None:
                        _add_from_url(
                            kind, label, str(getattr(section, "url", "") or "")
                        )
        except Exception:
            pass

    # Multi-instance Arr & Media Server registries (best-effort; DB may not be ready at boot).
    db_mod = _get_loaded_module("app.database")
    database = getattr(db_mod, "database", None) if db_mod is not None else None
    if database is not None:
        try:
            from arr_instances.repository import ArrInstanceRepository

            repo = ArrInstanceRepository(database)
            for kind in ("sonarr", "radarr", "sportarr"):
                for inst in repo.list(kind, enabled_only=True):
                    ip_val = str(getattr(inst, "ip", "") or "").strip()
                    port_int = _parse_port(getattr(inst, "port", None))
                    scheme = "https" if getattr(inst, "ssl", False) else "http"
                    _add(
                        kind,
                        str(getattr(inst, "name", "") or kind.title()),
                        ip_val,
                        port_int,
                        scheme,
                    )
        except Exception:
            pass

        try:
            from media_servers.repository import MediaServerInstanceRepository

            ms_repo = MediaServerInstanceRepository(database)
            for row in ms_repo.list():
                if not getattr(row, "enabled", True):
                    continue
                _add_from_url(
                    str(getattr(row, "kind", "media_server")),
                    str(getattr(row, "name", "") or "Media Server"),
                    str(getattr(row, "url", "") or ""),
                )
        except Exception:
            pass

    return targets


_router: EgressProxyRouter | None = None
_router_lock = threading.Lock()


def get_egress_router() -> EgressProxyRouter:
    """Return the process-wide :class:`EgressProxyRouter` singleton."""
    global _router
    if _router is None:
        with _router_lock:
            if _router is None:
                _router = EgressProxyRouter()
    return _router


def session_proxies_for(url: str) -> dict[str, str]:
    """Return ``requests`` ``proxies`` mapping for ``url`` using the active egress router."""
    return get_egress_router().session_proxies_for(url)


def evict_session_pools() -> None:
    """Evict idle connections across pooled core sessions."""
    get_egress_router().evict_session_pools()


def public_status() -> dict[str, Any]:
    """Return the minimal safe egress summary for ``/api/system/status``."""
    return get_egress_router().public_status()


__all__ = [
    "EgressProxyRouter",
    "EgressRoute",
    "MODE_DISABLED",
    "MODE_EXTERNAL_PROXY",
    "MODE_MANAGED_SERVICE",
    "MODE_MONITOR_ONLY",
    "PROXY_ENV_KEYS",
    "ROUTING_MODES",
    "STATE_ACTIVE",
    "STATE_BYPASS_ON_FAILURE",
    "STATE_CONNECTING",
    "STATE_DISABLED",
    "STATE_FAIL_CLOSED",
    "VALID_MODES",
    "VALID_STATES",
    "apply_proxy_environment",
    "build_legacy_proxy_url",
    "evict_session_pools",
    "get_egress_router",
    "is_private_or_local_ip",
    "list_configured_local_targets",
    "public_status",
    "session_proxies_for",
]
