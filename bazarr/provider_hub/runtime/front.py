# coding=utf-8
"""The authenticating front: the only way to a managed daemon.

This file runs inside a small container started from Bazarr+'s own image (see ``front_runtime``, the host
half). It imports nothing from Bazarr+, only the standard library, so ``python -I front.py`` is the whole program.

What it is: a threaded reverse proxy with one job. Bazarr+ gives each lease a random token, and the front
forwards ``POST /l/<token>/v1`` to the daemon's ``/v1`` when, and only when, that token is in the set Bazarr+
last pushed to it. FlareSolverr has no authentication of its own, and the nine catalog providers POST to one
configured URL with fixed headers, so the credential has to travel in the path.

The token set:

* The front starts empty and holds the set in memory. Bazarr+ replaces it as a whole with
  ``PUT /_admin/leases`` and reads its size and a digest of the set with ``GET /_admin/leases``. A revoked token
  is gone with the next push; nothing is written to disk.
* The admin path is its own listener (``ADMIN_PORT``) with its own small connection limit, and the proxy listener
  answers 401 to it. A busy proxy can therefore never starve a push, and a push is how a revoke is delivered.
* The set holds SHA-256 digests, not tokens: the push carries no token, and nothing in this process can
  hand a token back. A request's token is hashed and compared with every digest in constant time.
* The admin path answers only to ``Authorization: Bearer <secret>`` where the secret hashes to the digest in
  ``BAZARR_FRONT_ADMIN_SHA256``. The container's configuration, which anyone who can inspect the container reads,
  therefore holds a digest of the secret and never the secret.

Everything else is refused with 401 and the same body, whether the token is unknown, stale or malformed, and no
route answers without a credential (there is no health route: Docker's health check only opens the port). The
The request path and the credential are never logged. Request bodies are streamed in fixed chunks up to the
body cap to the one configured upstream, and only the ``Content-Type`` header goes with them. Upstream replies
are forwarded up to the response cap (streaming directly when ``Content-Length`` is given, or bounded for
``Transfer-Encoding: chunked``).

When ``BAZARR_FRONT_ALLOW_NET`` is set, a connection is served only if it arrived on an address inside that
network, and is closed before anything is read from it otherwise. The front sits on two networks, and this keeps
the daemon's side from reaching it at all.

Time is bounded in wall-clock terms: a request head must arrive within ``HEAD_DEADLINE``, a body within
``BODY_DEADLINE``, and a proxied exchange, reply included, within the configured upstream timeout. A peer that
trickles bytes therefore cannot hold a connection slot for longer than that.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import re
import select
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.parse

from typing import Any, Mapping

__all__ = [
    "ADMIN_PATH",
    "ADMIN_PORT",
    "ENV_ADMIN_SHA256",
    "ENV_ADMIN_PORT",
    "ENV_ALLOW_EGRESS_NET",
    "ENV_ALLOW_NET",
    "ENV_CONTROL_PORT",
    "ENV_EGRESS_PROXY_URL",
    "ENV_MAX_BODY",
    "ENV_MAX_RESPONSE",
    "ENV_PORT",
    "ENV_ROUTE_PROFILE",
    "ENV_UPSTREAM",
    "ENV_UPSTREAM_TIMEOUT",
    "FRONT_PORT",
    "FrontConfig",
    "FrontServer",
    "LeaseSet",
    "MAX_ADMIN_CONCURRENT",
    "MAX_CONCURRENT",
    "MAX_LEASES",
    "ROUTE_PROFILE_AI_HARNESS",
    "ROUTE_PROFILE_EGRESS_PROXY",
    "ROUTE_PROFILE_FLARESOLVERR",
    "ROUTE_PROFILE_WHISPER_GPU",
    "inject_flaresolverr_proxy",
    "main",
    "token_digest",
]

FRONT_PORT = 8080
ADMIN_PORT = 8081
ADMIN_PATH = "/_admin/leases"
ENV_ADMIN_SHA256 = "BAZARR_FRONT_ADMIN_SHA256"
ENV_UPSTREAM = "BAZARR_FRONT_UPSTREAM"
ENV_PORT = "BAZARR_FRONT_PORT"
ENV_ADMIN_PORT = "BAZARR_FRONT_ADMIN_PORT"
ENV_ALLOW_NET = "BAZARR_FRONT_ALLOW_NET"
ENV_ALLOW_EGRESS_NET = "BAZARR_FRONT_ALLOW_EGRESS_NET"
ENV_CONTROL_PORT = "BAZARR_FRONT_CONTROL_PORT"
ENV_EGRESS_PROXY_URL = "BAZARR_FRONT_EGRESS_PROXY_URL"
ENV_MAX_BODY = "BAZARR_FRONT_MAX_BODY"
ENV_MAX_RESPONSE = "BAZARR_FRONT_MAX_RESPONSE"
ENV_UPSTREAM_TIMEOUT = "BAZARR_FRONT_UPSTREAM_TIMEOUT"
ENV_ROUTE_PROFILE = "BAZARR_FRONT_ROUTE_PROFILE"
ROUTE_PROFILE_FLARESOLVERR = "flaresolverr"
ROUTE_PROFILE_AI_HARNESS = "ai_harness"
ROUTE_PROFILE_WHISPER_GPU = "whisper_gpu"
ROUTE_PROFILE_EGRESS_PROXY = "egress_proxy"
_ROUTE_PROFILES = (
    ROUTE_PROFILE_FLARESOLVERR,
    ROUTE_PROFILE_AI_HARNESS,
    ROUTE_PROFILE_WHISPER_GPU,
    ROUTE_PROFILE_EGRESS_PROXY,
)

MAX_LEASES = 256
DEFAULT_MAX_BODY = 1024 * 1024
MAX_BODY_LIMIT = 512 * 1024 * 1024
DEFAULT_MAX_RESPONSE = 32 * 1024 * 1024
DEFAULT_UPSTREAM_TIMEOUT = 180.0
MAX_UPSTREAM_TIMEOUT = 3600.0
MAX_ADMIN_BODY = 64 * 1024
MAX_CONCURRENT = 16
MAX_ADMIN_CONCURRENT = 4
SOCKET_TIMEOUT = 30.0
HEAD_DEADLINE = 10.0
# The admin client is Bazarr+ itself and sends its whole head at once, so this listener gives a stranger less time.
ADMIN_HEAD_DEADLINE = 2.0
BODY_DEADLINE = 30.0
MAX_BODY_DEADLINE = 600.0
BODY_DEADLINE_RATE_BYTES_PER_SEC = 512 * 1024
CHUNK = 64 * 1024

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_PROXY_RE = re.compile(r"/l/([^/?#]+)/v1\Z")
_AI_HARNESS_PATH_RE = re.compile(r"\A/l/([^/?#]+)(/.*)\Z")
_AI_HARNESS_ROUTES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("GET", re.compile(r"\A/health\Z")),
    ("GET", re.compile(r"\A/v1/models\Z")),
    ("GET", re.compile(r"\A/models/opencode\Z")),
    ("POST", re.compile(r"\A/v1/chat/completions\Z")),
    ("GET", re.compile(r"\A/auth/status\Z")),
    ("POST", re.compile(r"\A/auth/(?:claude|codex|opencode)/(?:start|token|sync)\Z")),
    (
        "GET",
        re.compile(r"\A/auth/(?:claude|codex|opencode)/status/[A-Za-z0-9_-]{8,64}\Z"),
    ),
    ("POST", re.compile(r"\A/auth/claude/code/[A-Za-z0-9_-]{8,64}\Z")),
    ("DELETE", re.compile(r"\A/auth/(?:claude|codex|opencode)\Z")),
)
_WHISPER_GPU_ROUTES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("GET", re.compile(r"\A/health\Z")),
    ("GET", re.compile(r"\A/v1/models\Z")),
    ("GET", re.compile(r"\A/v1/registry\Z")),
    (
        "POST",
        re.compile(
            r"\A/v1/models/(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
            r"(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,127})?\Z"
        ),
    ),
    ("POST", re.compile(r"\A/v1/audio/transcriptions\Z")),
    ("POST", re.compile(r"\A/v1/audio/translations\Z")),
)
_EGRESS_CONTROL_ROUTES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("GET", re.compile(r"\A/v1/vpn/status\Z")),
    ("PUT", re.compile(r"\A/v1/vpn/status\Z")),
    ("GET", re.compile(r"\A/v1/publicip/ip\Z")),
    ("GET", re.compile(r"\A/v1/vpn/settings\Z")),
    ("GET", re.compile(r"\A/v1/portforward\Z")),
    ("GET", re.compile(r"\A/v1/dns/status\Z")),
)
_EGRESS_PROXY_URL_RE = re.compile(r"\Ahttp://[A-Za-z0-9._-]+:[0-9]{1,5}\Z")
_CONNECT_AUTHORITY_RE = re.compile(
    r"\A(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]{1,253}):[0-9]{1,5}\Z"
)


def inject_flaresolverr_proxy(body: bytes, proxy_url: str | None) -> bytes:
    """Inject ``proxy: {url}`` into FlareSolverr ``sessions.create`` and unproxied ``request.*`` payloads."""
    if not proxy_url or not body:
        return body
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return body
    if not isinstance(doc, dict):
        return body
    cmd = str(doc.get("cmd") or "").strip()
    if cmd == "sessions.create" or (
        cmd.startswith("request.") and not doc.get("proxy")
    ):
        updated = dict(doc)
        updated["proxy"] = {"url": proxy_url}
        return json.dumps(updated, separators=(",", ":")).encode("utf-8")
    return body


_UPSTREAM_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9.-]{0,252}):([0-9]{1,5})\Z")
_CONTENT_TYPE_RE = re.compile(r'[A-Za-z0-9!#$&^_.+/;=" -]{1,200}\Z')
_UNAUTHORIZED = b'{"error": "unauthorized"}'
_REFUSAL_LOG_INTERVAL = 60.0


def token_digest(token: str) -> bytes:
    """The SHA-256 digest of a lease token, as the set holds it."""
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest()


class LeaseSet:
    """The digests of the live lease tokens, replaced whole. Reads never block a replace for long."""

    def __init__(self) -> None:
        self._digests: tuple[bytes, ...] = ()

    def __len__(self) -> int:
        return len(self._digests)

    def fingerprint(self) -> str:
        """One digest of the whole set, so Bazarr+ can tell that the front holds exactly the set it pushed."""
        return hashlib.sha256(b"".join(self._digests)).hexdigest()

    def replace(self, digests) -> int:
        fresh = tuple(sorted(set(digests)))
        self._digests = fresh
        return len(fresh)

    def allows(self, token: str) -> bool:
        """Whether ``token`` is in the set. Every digest is compared, whatever the first ones say."""
        if not _TOKEN_RE.fullmatch(token):
            return False
        probe = token_digest(token)
        found = False
        for known in self._digests:
            if hmac.compare_digest(probe, known):
                found = True
        return found


class FrontConfig:
    """What the front is told at start, read from the environment. Raises ``ValueError`` on a bad value."""

    def __init__(
        self,
        *,
        admin_sha256: str,
        upstream_host: str,
        upstream_port: int,
        port: int = FRONT_PORT,
        admin_port: int = ADMIN_PORT,
        allow_net: str | None = None,
        allow_egress_net: str | None = None,
        control_port: int | None = None,
        egress_proxy_url: str | None = None,
        max_body: int = DEFAULT_MAX_BODY,
        max_response: int = DEFAULT_MAX_RESPONSE,
        upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT,
        route_profile: str = ROUTE_PROFILE_FLARESOLVERR,
    ):
        if not _DIGEST_RE.fullmatch(admin_sha256 or ""):
            raise ValueError("the admin digest must be a lowercase sha256 hex string")
        if (
            not 1 <= upstream_port <= 65535
            or not 0 <= port <= 65535
            or not 0 <= admin_port <= 65535
        ):
            raise ValueError("a port is out of range")
        if control_port is not None and not 1 <= control_port <= 65535:
            raise ValueError("control_port is out of range")
        if egress_proxy_url is not None and not _EGRESS_PROXY_URL_RE.fullmatch(
            egress_proxy_url
        ):
            raise ValueError("egress_proxy_url must be http://host:port")
        if port and port == admin_port:
            raise ValueError("the proxy and admin ports must differ")
        if (
            not 1 <= max_body <= MAX_BODY_LIMIT
            or not 1 <= max_response <= 256 * 1024 * 1024
        ):
            raise ValueError("a size cap is out of range")
        if not 1 <= upstream_timeout <= MAX_UPSTREAM_TIMEOUT:
            raise ValueError("the upstream timeout is out of range")
        if route_profile not in _ROUTE_PROFILES:
            raise ValueError("route_profile is invalid")
        self.admin_digest = bytes.fromhex(admin_sha256)
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.control_port = control_port
        self.egress_proxy_url = egress_proxy_url
        self.port = port
        self.admin_port = admin_port
        self.allow_net = (
            ipaddress.ip_network(allow_net, strict=False) if allow_net else None
        )
        self.allow_egress_net = (
            ipaddress.ip_network(allow_egress_net, strict=False)
            if allow_egress_net
            else None
        )
        self.max_body = max_body
        self.max_response = max_response
        self.upstream_timeout = float(upstream_timeout)
        self.route_profile = route_profile

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "FrontConfig":
        env = os.environ if environ is None else environ
        found = _UPSTREAM_RE.fullmatch(env.get(ENV_UPSTREAM, ""))
        if not found:
            raise ValueError("the upstream must be host:port")
        raw_ctrl = env.get(ENV_CONTROL_PORT) or ""
        return cls(
            admin_sha256=env.get(ENV_ADMIN_SHA256, ""),
            upstream_host=found.group(1),
            upstream_port=int(found.group(2)),
            control_port=int(raw_ctrl) if raw_ctrl.strip() else None,
            egress_proxy_url=(env.get(ENV_EGRESS_PROXY_URL) or "").strip() or None,
            port=int(env.get(ENV_PORT) or FRONT_PORT),
            admin_port=int(env.get(ENV_ADMIN_PORT) or ADMIN_PORT),
            allow_net=env.get(ENV_ALLOW_NET) or None,
            allow_egress_net=env.get(ENV_ALLOW_EGRESS_NET) or None,
            max_body=int(env.get(ENV_MAX_BODY) or DEFAULT_MAX_BODY),
            max_response=int(env.get(ENV_MAX_RESPONSE) or DEFAULT_MAX_RESPONSE),
            upstream_timeout=float(
                env.get(ENV_UPSTREAM_TIMEOUT) or DEFAULT_UPSTREAM_TIMEOUT
            ),
            route_profile=(
                env.get(ENV_ROUTE_PROFILE) or ROUTE_PROFILE_FLARESOLVERR
            ).strip(),
        )


class _Deadline:
    """A wall-clock limit: when it passes, the sockets it was given are shut down, which wakes whatever waits on them.

    A socket timeout restarts with every byte, so a peer that trickles data never trips it. This does not restart.
    """

    def __init__(self, seconds: float, *sockets) -> None:
        self._sockets = sockets
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        for getter in self._sockets:
            try:
                sock = getter()
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cancel(self) -> None:
        self._timer.cancel()


class _ClientDisconnectWatcher:
    """Poll a downstream socket while waiting on upstream, closing upstream if the client hangs up."""

    def __init__(self, client_sock: socket.socket, *upstream_getters) -> None:
        self._client_sock = client_sock
        self._upstream_getters = upstream_getters
        self._stop = threading.Event()
        self.disconnected = False
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _shutdown_upstream(self) -> None:
        for getter in self._upstream_getters:
            try:
                sock = getter()
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _watch(self) -> None:
        while not self._stop.is_set():
            try:
                readable, _, errored = select.select(
                    [self._client_sock], [], [self._client_sock], 0.1
                )
            except (OSError, ValueError):
                if not self._stop.is_set():
                    self.disconnected = True
                    self._shutdown_upstream()
                return
            if self._stop.is_set():
                return
            if readable or errored:
                try:
                    peek = self._client_sock.recv(1, socket.MSG_PEEK)
                except OSError:
                    peek = b""
                if peek == b"":
                    self.disconnected = True
                    self._shutdown_upstream()
                    return
                self._stop.wait(0.1)

    def cancel(self) -> None:
        self._stop.set()


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = SOCKET_TIMEOUT
    server_version = "front"
    sys_version = ""

    def handle(self) -> None:
        limit = ADMIN_HEAD_DEADLINE if self.server.role == ROLE_ADMIN else HEAD_DEADLINE  # type: ignore[attr-defined]
        self._head_deadline = _Deadline(limit, lambda: self.request)
        try:
            super().handle()
        finally:
            self._head_deadline.cancel()

    def log_message(self, *args: Any) -> None:
        # Never a request line: the path holds a credential.
        return None

    def log_error(self, *args: Any) -> None:
        return None

    def version_string(self) -> str:
        return "front"

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        self._reply(code, b"{}")

    # ---------------------------------------------------------------- replies

    def _reply(
        self, status: int, body: bytes, content_type: str = "application/json"
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (OSError, ValueError):
            pass
        self.close_connection = True

    def _unauthorized(self) -> None:
        self.server.note_refusal(self.client_address[0])  # type: ignore[attr-defined]
        self._reply(401, _UNAUTHORIZED)

    # ---------------------------------------------------------------- dispatch

    def _handle(self) -> None:
        self._head_deadline.cancel()
        server: FrontServer = self.server  # type: ignore[assignment]
        target = self.path
        if server.role == ROLE_ADMIN:
            if target != ADMIN_PATH:
                return self._unauthorized()
            return self._admin(server)
        if server.config.route_profile == ROUTE_PROFILE_EGRESS_PROXY:
            if self.command == "CONNECT":
                return self._handle_egress_connect(server)
            if target.startswith(("http://", "https://")):
                return self._handle_egress_http_proxy(server)
            if server.config.control_port is None:
                return self._reply(404, b'{"error": "not found"}')
            matched = _AI_HARNESS_PATH_RE.fullmatch(target)
            if matched is None or not server.leases.allows(matched.group(1)):
                return self._unauthorized()
            subpath = matched.group(2)
            path_known = any(
                pat.fullmatch(subpath) is not None for _, pat in _EGRESS_CONTROL_ROUTES
            )
            if not path_known:
                return self._reply(404, b'{"error": "not found"}')
            allowed = any(
                m == self.command and pat.fullmatch(subpath) is not None
                for m, pat in _EGRESS_CONTROL_ROUTES
            )
            if not allowed:
                return self._reply(405, b"{}")
            extra_headers = {}
            api_key = server.upstream_state.get("control_api_key")
            if api_key:
                extra_headers["X-API-Key"] = str(api_key)
            return self._proxy(
                server,
                method=self.command,
                upstream_path=subpath,
                upstream_port=server.config.control_port,
                extra_headers=extra_headers,
            )
        if server.config.route_profile in (
            ROUTE_PROFILE_AI_HARNESS,
            ROUTE_PROFILE_WHISPER_GPU,
        ):
            route_table = (
                _WHISPER_GPU_ROUTES
                if server.config.route_profile == ROUTE_PROFILE_WHISPER_GPU
                else _AI_HARNESS_ROUTES
            )
            matched = _AI_HARNESS_PATH_RE.fullmatch(target)
            if matched is None or not server.leases.allows(matched.group(1)):
                return self._unauthorized()
            subpath = matched.group(2)
            path_known = any(
                pat.fullmatch(subpath) is not None for _, pat in route_table
            )
            if not path_known:
                return self._reply(404, b'{"error": "not found"}')
            allowed = any(
                m == self.command and pat.fullmatch(subpath) is not None
                for m, pat in route_table
            )
            if not allowed:
                return self._reply(405, b"{}")
            return self._proxy(server, method=self.command, upstream_path=subpath)
        found = _PROXY_RE.fullmatch(target)
        if found is None or not server.leases.allows(found.group(1)):
            return self._unauthorized()
        if self.command != "POST":
            return self._reply(405, b"{}")
        self._proxy(server, method="POST", upstream_path="/v1")

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = (
        do_CONNECT
    ) = _handle

    def _bearer_ok(self, server: "FrontServer") -> bool:
        header = self.headers.get("Authorization") or ""
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer" or not value:
            return False
        probe = hashlib.sha256(value.strip().encode("latin-1", "replace")).digest()
        return hmac.compare_digest(probe, server.config.admin_digest)

    # ---------------------------------------------------------------- admin

    def _admin(self, server: "FrontServer") -> None:
        if not self._bearer_ok(server):
            return self._unauthorized()
        if self.command == "GET":
            return self._reply(
                200,
                json.dumps(
                    {
                        "count": len(server.leases),
                        "fingerprint": server.leases.fingerprint(),
                    }
                ).encode(),
            )
        if self.command != "PUT":
            return self._reply(405, b"{}")
        body = self._read_body(MAX_ADMIN_BODY)
        if body is None:
            return
        try:
            document = json.loads(body)
            tokens = document["tokens"]
            if (
                not isinstance(tokens, list)
                or len(tokens) > MAX_LEASES
                or not all(
                    isinstance(item, str) and _DIGEST_RE.fullmatch(item)
                    for item in tokens
                )
            ):
                raise ValueError("bad lease set")
        except (ValueError, KeyError, TypeError):
            return self._reply(400, b'{"error": "bad request"}')

        def _valid_header_val(raw: Any) -> str | None:
            if not isinstance(raw, str):
                return None
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
                return None
            return raw

        pending_updates: dict[str, str | None] = {}
        for key in ("control_api_key", "proxy_auth_header"):
            if key in document and document[key] is not None:
                val = _valid_header_val(document[key])
                if val is None:
                    return self._reply(400, b'{"error": "bad request"}')
                pending_updates[key] = val or None
        if "egress_proxy_url" in document and document["egress_proxy_url"] is not None:
            raw_ep = document["egress_proxy_url"]
            if not isinstance(raw_ep, str):
                return self._reply(400, b'{"error": "bad request"}')
            if raw_ep == "":
                pending_updates["egress_proxy_url"] = None
            elif _EGRESS_PROXY_URL_RE.fullmatch(raw_ep):
                pending_updates["egress_proxy_url"] = raw_ep
            else:
                return self._reply(400, b'{"error": "bad request"}')
        count = server.leases.replace(bytes.fromhex(item) for item in tokens)
        for key, val in pending_updates.items():
            if val is None:
                server.upstream_state.pop(key, None)
            else:
                server.upstream_state[key] = val
        self._reply(200, json.dumps({"count": count}).encode())

    def _egress_proxy_authorized(self, server: "FrontServer") -> bool:
        """Authorize an egress proxy request via lease Basic auth or Internal egress-net peer."""
        egress_net = server.config.allow_egress_net
        if egress_net is not None:
            try:
                peer = ipaddress.ip_address(self.client_address[0])
                if peer in egress_net:
                    return True
            except ValueError:
                pass
        auth = self.headers.get("Proxy-Authorization") or ""
        if auth.lower().startswith("basic "):
            try:
                raw = base64.b64decode(
                    auth[6:].strip().encode("ascii"), validate=True
                ).decode("utf-8")
            except Exception:
                return False
            _, _, pwd = raw.partition(":")
            token = pwd or raw
            if server.leases.allows(token):
                return True
        return False

    def _handle_egress_connect(self, server: "FrontServer") -> None:
        if not self._egress_proxy_authorized(server):
            return self._unauthorized()
        target = self.path.strip()
        if not _CONNECT_AUTHORITY_RE.fullmatch(target):
            return self._reply(400, b'{"error": "bad request"}')
        cfg = server.config
        try:
            up = socket.create_connection(
                (cfg.upstream_host, cfg.upstream_port),
                timeout=min(cfg.upstream_timeout, 15.0),
            )
        except OSError:
            return self._reply(502, b'{"error": "upstream unavailable"}')
        try:
            req_lines = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
            up_auth = server.upstream_state.get("proxy_auth_header")
            if up_auth:
                req_lines.append(f"Proxy-Authorization: {up_auth}")
            up.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1"))
            head = bytearray()
            while len(head) < 16384 and b"\r\n\r\n" not in head:
                chunk = up.recv(4096)
                if not chunk:
                    break
                head.extend(chunk)
            idx = head.find(b"\r\n\r\n")
            if idx < 0:
                return self._reply(502, b'{"error": "upstream reply refused"}')
            status_line = bytes(head[: head.find(b"\r\n")]).decode(
                "latin-1", errors="replace"
            )
            parts = status_line.split(" ")
            code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 502
            if not 200 <= code < 300:
                return self._reply(502, b'{"error": "upstream refused connect"}')
            rem = bytes(head[idx + 4 :])
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rem:
                self.request.sendall(rem)
            socks = [self.request, up]
            while socks:
                readable, _, errored = select.select(
                    socks, [], socks, cfg.upstream_timeout
                )
                if errored or not readable:
                    break
                for src in list(readable):
                    dst = up if src is self.request else self.request
                    data = src.recv(CHUNK)
                    if not data:
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        socks.remove(src)
                        continue
                    dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                up.close()
            except OSError:
                pass
            self.close_connection = True

    @staticmethod
    def _hop_by_hop_headers(header_items: list[tuple[str, str]]) -> frozenset[str]:
        names = {
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "proxy-connection",
            "te",
            "trailers",
            "transfer-encoding",
            "upgrade",
        }
        for k, v in header_items:
            if k.lower() == "connection":
                for tok in v.split(","):
                    cleaned = tok.strip().lower()
                    if cleaned:
                        names.add(cleaned)
        return frozenset(names)

    def _handle_egress_http_proxy(self, server: "FrontServer") -> None:
        if not self._egress_proxy_authorized(server):
            return self._unauthorized()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in self.path):
            return self._reply(400, b'{"error": "bad request"}')
        try:
            parsed_target = urllib.parse.urlsplit(self.path)
            host = (parsed_target.hostname or "").strip()
            port = parsed_target.port
        except ValueError:
            return self._reply(400, b'{"error": "bad request"}')
        if not host or any(ch.isspace() or ord(ch) < 0x20 for ch in host):
            return self._reply(400, b'{"error": "bad request"}')
        rendered = f"[{host}]" if ":" in host and not host.startswith("[") else host
        target_host = f"{rendered}:{port}" if port is not None else rendered

        config = server.config
        req_headers = list(self.headers.items())
        req_hop = self._hop_by_hop_headers(req_headers)
        body: bytes = b""
        if self.headers.get("Content-Length") is not None or self.command in (
            "POST",
            "PUT",
            "PATCH",
        ):
            if self.headers.get("Content-Length") is not None:
                read_body = self._read_body(config.max_body)
                if read_body is None:
                    return
                body = read_body
            elif self.headers.get("Transfer-Encoding"):
                return self._reply(411, b"{}")

        connection = http.client.HTTPConnection(
            config.upstream_host, config.upstream_port, timeout=config.upstream_timeout
        )
        connection.set_debuglevel(0)
        deadline = _Deadline(
            config.upstream_timeout, lambda: self.request, lambda: connection.sock
        )
        try:
            try:
                connection.putrequest(
                    self.command,
                    self.path,
                    skip_host=True,
                    skip_accept_encoding=True,
                )
                connection.putheader("Host", target_host)
                connection.putheader("Connection", "close")
                for h_name, h_val in req_headers:
                    low = h_name.lower()
                    if low in req_hop or low in ("host", "content-length"):
                        continue
                    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in h_name) or any(
                        (ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F
                        for ch in h_val
                    ):
                        continue
                    connection.putheader(h_name, h_val)
                up_auth = server.upstream_state.get("proxy_auth_header")
                if up_auth:
                    connection.putheader("Proxy-Authorization", str(up_auth))
                if body or self.headers.get("Content-Length") is not None:
                    connection.putheader("Content-Length", str(len(body)))
                connection.endheaders()
                if body:
                    connection.send(body)
                response = connection.getresponse()
            except (OSError, http.client.HTTPException):
                return self._reply(502, b'{"error": "upstream unavailable"}')

            resp_headers = list(response.getheaders())
            resp_hop = self._hop_by_hop_headers(resp_headers)
            resp_body = bytearray()
            while True:
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                if len(resp_body) + len(chunk) > config.max_response:
                    return self._reply(502, b'{"error": "upstream response too large"}')
                resp_body.extend(chunk)
            try:
                self.send_response(response.status, response.reason)
                for h_name, h_val in resp_headers:
                    low = h_name.lower()
                    if low in resp_hop or low == "content-length":
                        continue
                    self.send_header(h_name, h_val)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD" and resp_body:
                    self.wfile.write(bytes(resp_body))
            except (OSError, ValueError):
                pass
            self.close_connection = True
        finally:
            deadline.cancel()
            try:
                connection.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- proxy

    def _parse_content_length(self, cap: int) -> int | None:
        """Validate ``Content-Length`` within ``cap``, or return None after sending 411/413."""
        if self.headers.get("Transfer-Encoding"):
            self._reply(411, b"{}")
            return None
        raw = self.headers.get("Content-Length")
        if raw is None or not (raw.isascii() and raw.isdigit()) or len(raw) > 10:
            self._reply(411, b"{}")
            return None
        length = int(raw)
        if length > cap:
            self._reply(413, b"{}")
            return None
        return length

    @staticmethod
    def _body_deadline_for(length: int) -> float:
        return min(
            MAX_BODY_DEADLINE,
            max(BODY_DEADLINE, length / BODY_DEADLINE_RATE_BYTES_PER_SEC),
        )

    def _read_exact(self, length: int) -> bytes | None:
        """Read exactly ``length`` bytes from ``self.rfile``, or None on early EOF or error."""
        if length <= 0:
            return b""
        buf = bytearray()
        while len(buf) < length:
            try:
                chunk = self.rfile.read(length - len(buf))
            except (OSError, ValueError):
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _read_body(self, cap: int) -> bytes | None:
        """The request body, or None after a reply was sent. Needs a ``Content-Length`` within ``cap``."""
        length = self._parse_content_length(cap)
        if length is None:
            return None
        deadline = _Deadline(self._body_deadline_for(length), lambda: self.request)
        try:
            data = self._read_exact(length)
        finally:
            deadline.cancel()
        if data is None:
            self.close_connection = True
            return None
        return data

    def _proxy(
        self,
        server: "FrontServer",
        *,
        method: str = "POST",
        upstream_path: str = "/v1",
        upstream_port: int | None = None,
        extra_headers: Mapping[str, str] | None = None,
        host_header: str | None = None,
    ) -> None:
        config = server.config
        target_port = config.upstream_port if upstream_port is None else upstream_port
        content_length = 0
        first_chunk = b""
        body_limit = BODY_DEADLINE
        upload_started = time.monotonic()
        flaresolverr_proxy = (
            server.upstream_state.get("egress_proxy_url") or config.egress_proxy_url
            if config.route_profile == ROUTE_PROFILE_FLARESOLVERR
            else None
        )
        if method in ("POST", "PUT"):
            parsed_length = self._parse_content_length(config.max_body)
            if parsed_length is None:
                return
            content_length = parsed_length
            body_limit = self._body_deadline_for(content_length)
            upload_started = time.monotonic()
            if flaresolverr_proxy and content_length <= config.max_body:
                body_deadline = _Deadline(body_limit, lambda: self.request)
                try:
                    full_body = self._read_exact(content_length)
                finally:
                    body_deadline.cancel()
                if full_body is None:
                    self.close_connection = True
                    return
                first_chunk = inject_flaresolverr_proxy(full_body, flaresolverr_proxy)
                content_length = len(first_chunk)
            else:
                first_target = min(CHUNK, content_length)
                if first_target > 0:
                    first_deadline = _Deadline(body_limit, lambda: self.request)
                    try:
                        data = self._read_exact(first_target)
                    finally:
                        first_deadline.cancel()
                    if data is None:
                        self.close_connection = True
                        return
                    first_chunk = data
        content_type = self.headers.get("Content-Type") or "application/json"
        if not _CONTENT_TYPE_RE.fullmatch(content_type):
            content_type = "application/json"
        connection = http.client.HTTPConnection(
            config.upstream_host, target_port, timeout=config.upstream_timeout
        )
        connection.set_debuglevel(0)
        upstream_sock = None

        def upstream_socket():
            return connection.sock or upstream_sock

        # The whole exchange, reply included, is bounded: a daemon or a client that dribbles cannot hold the slot.
        deadline = _Deadline(
            config.upstream_timeout, lambda: self.request, upstream_socket
        )
        watcher: _ClientDisconnectWatcher | None = None
        response: http.client.HTTPResponse | None = None
        try:
            try:
                connection.putrequest(
                    method,
                    upstream_path,
                    skip_host=True,
                    skip_accept_encoding=True,
                )
                connection.putheader(
                    "Host",
                    host_header
                    if host_header is not None
                    else "%s:%d" % (config.upstream_host, target_port),
                )
                connection.putheader("Connection", "close")
                if extra_headers:
                    for h_name, h_val in extra_headers.items():
                        connection.putheader(h_name, h_val)
                if method in ("POST", "PUT"):
                    connection.putheader("Content-Type", content_type)
                    connection.putheader("Content-Length", str(content_length))
                connection.endheaders()
                if first_chunk:
                    connection.send(first_chunk)
            except (OSError, http.client.HTTPException):
                return self._reply(502, b'{"error": "upstream unavailable"}')

            remaining_upload = content_length - len(first_chunk)
            first_chunk = b""
            if remaining_upload > 0:
                remaining_limit = max(
                    0.1, body_limit - (time.monotonic() - upload_started)
                )
                upload_deadline = _Deadline(
                    remaining_limit, lambda: self.request, upstream_socket
                )
                try:
                    while remaining_upload > 0:
                        try:
                            chunk = self.rfile.read(min(CHUNK, remaining_upload))
                        except (OSError, ValueError):
                            self.close_connection = True
                            return
                        if not chunk:
                            self.close_connection = True
                            return
                        try:
                            connection.send(chunk)
                        except (OSError, http.client.HTTPException):
                            return self._reply(
                                502, b'{"error": "upstream unavailable"}'
                            )
                        remaining_upload -= len(chunk)
                finally:
                    upload_deadline.cancel()

            try:
                # HTTPConnection.getresponse() clears connection.sock for a
                # Connection: close reply, so retain the socket beforehand for
                # both the overall deadline and the client disconnect watcher.
                upstream_sock = connection.sock
                watcher = _ClientDisconnectWatcher(self.request, upstream_socket)
                response = connection.getresponse()
            except (OSError, http.client.HTTPException):
                if watcher is not None:
                    watcher.cancel()
                if watcher is not None and watcher.disconnected:
                    self.close_connection = True
                    return
                return self._reply(502, b'{"error": "upstream unavailable"}')

            if not 200 <= response.status <= 599:
                watcher.cancel()
                return self._reply(502, b'{"error": "upstream reply refused"}')

            cl_values = response.headers.get_all("Content-Length") or []
            te_values = response.headers.get_all("Transfer-Encoding") or []
            if len(cl_values) > 1 or (cl_values and te_values):
                watcher.cancel()
                return self._reply(502, b'{"error": "upstream reply refused"}')

            raw_upstream_type = response.getheader("Content-Type") or "application/json"
            upstream_type = (
                raw_upstream_type
                if (
                    "\r" not in raw_upstream_type
                    and "\n" not in raw_upstream_type
                    and _CONTENT_TYPE_RE.fullmatch(raw_upstream_type)
                )
                else "application/json"
            )
            upstream_type = upstream_type.replace("\r", "").replace("\n", "")

            if cl_values:
                watcher.cancel()
                length = cl_values[0].strip()
                if (
                    not (length.isascii() and length.isdigit())
                    or len(length) > 12
                    or int(length) > config.max_response
                ):
                    return self._reply(502, b'{"error": "upstream reply refused"}')
                remaining = int(length)
                try:
                    self.send_response(response.status)
                    self.send_header("Content-Type", upstream_type)
                    self.send_header("Content-Length", str(remaining))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while remaining > 0:
                        chunk = response.read(min(CHUNK, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (OSError, ValueError, http.client.HTTPException):
                    pass
                # A short body ends the connection, and the client sees the length it was promised go unmet.
                self.close_connection = True
                return

            is_chunked = (
                len(te_values) == 1
                and te_values[0].strip().lower() == "chunked"
                and bool(response.chunked)
            )
            if not is_chunked:
                watcher.cancel()
                return self._reply(502, b'{"error": "upstream reply refused"}')

            buffered = bytearray()
            try:
                while True:
                    allowance = config.max_response - len(buffered) + 1
                    piece = response.read(min(CHUNK, allowance))
                    if not piece:
                        break
                    buffered.extend(piece)
                    if len(buffered) > config.max_response:
                        watcher.cancel()
                        return self._reply(502, b'{"error": "upstream reply refused"}')
            except (OSError, http.client.HTTPException):
                watcher.cancel()
                if watcher.disconnected:
                    self.close_connection = True
                    return
                return self._reply(502, b'{"error": "upstream unavailable"}')
            watcher.cancel()
            try:
                self.send_response(response.status)
                self.send_header("Content-Type", upstream_type)
                self.send_header("Content-Length", str(len(buffered)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                view = memoryview(buffered)
                for offset in range(0, len(view), CHUNK):
                    self.wfile.write(view[offset : offset + CHUNK])
            except (OSError, ValueError):
                pass
            self.close_connection = True
        finally:
            if watcher is not None:
                watcher.cancel()
            deadline.cancel()
            if response is not None:
                response.close()
            connection.close()


ROLE_PROXY = "proxy"
ROLE_ADMIN = "admin"


class FrontServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """One listener: the ``proxy`` role forwards leased requests, the ``admin`` role takes lease pushes.

    Each has its own connection limit (``MAX_CONCURRENT`` and ``MAX_ADMIN_CONCURRENT``); a connection beyond it
    is answered 503 at once and closed. They share one ``LeaseSet``.
    """

    daemon_threads = True
    request_queue_size = 32

    def __init__(
        self,
        address: tuple[str, int],
        config: FrontConfig,
        leases: LeaseSet | None = None,
        *,
        role: str = ROLE_PROXY,
        clock=time.monotonic,
        upstream_state: dict[str, Any] | None = None,
    ):
        if role not in (ROLE_PROXY, ROLE_ADMIN):
            raise ValueError("role must be proxy or admin")
        self.role = role
        self.config = config
        self.leases = leases if leases is not None else LeaseSet()
        self.upstream_state: dict[str, Any] = (
            upstream_state if upstream_state is not None else {}
        )
        self._slots = threading.BoundedSemaphore(
            MAX_ADMIN_CONCURRENT if role == ROLE_ADMIN else MAX_CONCURRENT
        )
        self._clock = clock
        self._refusal_lock = threading.Lock()
        self._refused = 0
        self._last_logged = clock() - _REFUSAL_LOG_INTERVAL
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        # HTTPServer's own bind resolves the address back to a name, which can stall in a container.
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]

    def on_allowed_network(self, connection: socket.socket) -> bool:
        net = self.config.allow_net
        egress_net = self.config.allow_egress_net
        if net is None and egress_net is None:
            return True
        try:
            local = ipaddress.ip_address(connection.getsockname()[0])
        except (OSError, ValueError, IndexError):
            return False
        if net is not None and local in net:
            return True
        if self.role == ROLE_PROXY and egress_net is not None and local in egress_net:
            return True
        return False

    def verify_request(self, request, client_address) -> bool:
        """Drop a connection from outside the allowed network before a byte of it is read."""
        return self.on_allowed_network(request)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(2.0)
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:
        # A client that hangs up mid-reply is routine. Nothing else is printed either: a traceback could
        # carry a request line.
        return None

    def note_refusal(self, peer: str) -> None:
        """Count a refused request and log a summary at most once a minute: the count and a peer, never a path."""
        with self._refusal_lock:
            self._refused += 1
            now = self._clock()
            if now - self._last_logged < _REFUSAL_LOG_INTERVAL:
                return
            count, self._refused, self._last_logged = self._refused, 0, now
        print(
            "front: %d unauthorized request(s), the latest from %s" % (count, peer),
            file=sys.stderr,
            flush=True,
        )


def main(environ: Mapping[str, str] | None = None) -> int:
    try:
        config = FrontConfig.from_env(environ)
    except ValueError as error:
        print("front: bad configuration: %s" % error, file=sys.stderr, flush=True)
        return 2
    # Smaller header limits than the library's, in this process only: a request head is read before any
    # credential is checked.
    http.client._MAXLINE = 16384
    http.client._MAXHEADERS = 32
    leases = LeaseSet()
    shared_state: dict[str, Any] = {}
    proxy = FrontServer(
        ("0.0.0.0", config.port),
        config,
        leases,
        role=ROLE_PROXY,
        upstream_state=shared_state,
    )
    admin = FrontServer(
        ("0.0.0.0", config.admin_port),
        config,
        leases,
        role=ROLE_ADMIN,
        upstream_state=shared_state,
    )

    def stop(_signum, _frame) -> None:
        for server in (proxy, admin):
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(
        "front: listening on %d and %d" % (config.port, config.admin_port),
        file=sys.stderr,
        flush=True,
    )
    threading.Thread(
        target=admin.serve_forever, name="front-admin", daemon=True
    ).start()
    proxy.serve_forever()
    admin.shutdown()
    proxy.server_close()
    admin.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
