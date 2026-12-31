# coding=utf-8
"""Unit and integration tests for provider_hub.egress_router and proxy unification."""

from __future__ import annotations

import base64
import http.server
import socket
import socketserver
import threading
import types
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
import requests

from provider_hub import egress_router
from provider_hub.egress_router import (
    MODE_DISABLED,
    MODE_EXTERNAL_PROXY,
    MODE_MANAGED_SERVICE,
    MODE_MONITOR_ONLY,
    PROXY_ENV_KEYS,
    STATE_ACTIVE,
    STATE_BYPASS_ON_FAILURE,
    STATE_CONNECTING,
    STATE_DISABLED,
    STATE_FAIL_CLOSED,
    EgressProxyRouter,
    EgressRoute,
    apply_proxy_environment,
)


class _MockUpstreamProxy(socketserver.ThreadingTCPServer):
    """Lightweight test upstream HTTP / CONNECT proxy recording received requests."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self, expected_auth: str | None = None, echo_body: bytes = b"upstream-ok"
    ):
        self.expected_auth = expected_auth
        self.echo_body = echo_body
        self.recorded: list[dict] = []
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _MockUpstreamHandler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def close_server(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)


class _MockUpstreamHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        srv: _MockUpstreamProxy = self.server  # type: ignore[attr-defined]
        sock: socket.socket = self.request
        sock.settimeout(5.0)
        head, _ = egress_router._read_http_head(sock)
        if not head:
            return
        lines = head.split(b"\r\n")
        req_line = lines[0].decode("latin-1")
        method, target, _ = req_line.split(" ", 2)
        headers = {k.lower(): v for k, v in egress_router._parse_headers(lines[1:])}
        with srv.lock:
            srv.recorded.append(
                {"method": method, "target": target, "headers": headers}
            )

        if (
            srv.expected_auth is not None
            and headers.get("proxy-authorization") != srv.expected_auth
        ):
            sock.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            return

        if method == "CONNECT":
            sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            # Simple line-echo server inside the CONNECT tunnel so tests verify end-to-end tunnel relay
            data = sock.recv(4096)
            if data:
                sock.sendall(b"TUNNEL:" + data)
            return

        body = srv.echo_body
        resp = (
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode("latin-1") + body
        sock.sendall(resp)


class _DirectHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, body: bytes = b"direct-ok"):
        self.body = body
        self.hits = 0
        super().__init__(("127.0.0.1", 0), _DirectHandler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def close_server(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)


class _DirectHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.hits += 1  # type: ignore[attr-defined]
        body: bytes = self.server.body  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def _send_raw_proxy_request(port: int, raw: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.settimeout(5.0)
        sock.sendall(raw)
        chunks = []
        while True:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def _basic_auth(user: str, pwd: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")


def test_http_and_connect_proxying_with_zero_local_dns(monkeypatch):
    expected_up_auth = _basic_auth("upuser", "uppass")
    upstream = _MockUpstreamProxy(expected_auth=expected_up_auth, echo_body=b"via-vpn")
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                plugin_name="Sample VPN",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{upstream.port}",
                upstream_username="upuser",
                upstream_password="uppass",
                kill_switch=True,
            )
        )
        assert router.state == STATE_ACTIVE
        core_url = router.core_proxy_url()
        assert core_url is not None

        # Monkeypatch socket.getaddrinfo to FAIL if any external hostname is resolved locally!
        real_getaddrinfo = socket.getaddrinfo

        def guarded_getaddrinfo(host, port, *args, **kwargs):
            if str(host) not in ("127.0.0.1", "::1", "localhost"):
                raise AssertionError(f"DNS leak! Local getaddrinfo called for {host!r}")
            return real_getaddrinfo(host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)

        # 1. Plain HTTP absolute URI forwarded to upstream with upstream auth (and core auth stripped)
        resp = requests.get(
            "http://nonexistent.external.example/check",
            proxies={"http": core_url, "https": core_url},
            timeout=5,
        )
        assert resp.status_code == 200
        assert resp.content == b"via-vpn"
        assert upstream.recorded[-1]["method"] == "GET"
        assert (
            upstream.recorded[-1]["target"]
            == "http://nonexistent.external.example/check"
        )
        assert (
            upstream.recorded[-1]["headers"]["proxy-authorization"] == expected_up_auth
        )

        # 2. HTTPS CONNECT forwarded raw to upstream with zero local DNS
        core_auth = _basic_auth(router._core_username, router._core_password)
        with socket.create_connection(("127.0.0.1", router.port), timeout=5.0) as sock:
            sock.settimeout(5.0)
            req = (
                "CONNECT secret.external.example:443 HTTP/1.1\r\n"
                "Host: secret.external.example:443\r\n"
                f"Proxy-Authorization: {core_auth}\r\n\r\n"
            ).encode("latin-1")
            sock.sendall(req)
            head, _ = egress_router._read_http_head(sock)
            assert head.startswith(b"HTTP/1.1 200 ")
            sock.sendall(b"ping")
            assert sock.recv(64) == b"TUNNEL:ping"

        assert upstream.recorded[-1]["method"] == "CONNECT"
        assert upstream.recorded[-1]["target"] == "secret.external.example:443"
        snap = router.snapshot()
        assert snap["proxied_count"] == 2
        assert snap["blocked_count"] == 0
    finally:
        router.shutdown()
        upstream.close_server()


def test_proxy_authentication_required_on_missing_or_invalid_token():
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        port = router.ensure_started()
        resp = _send_raw_proxy_request(
            port, b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n"
        )
        assert resp.startswith(b"HTTP/1.1 407 ")
        assert b"Proxy-Authenticate: Basic" in resp

        bad = _send_raw_proxy_request(
            port,
            (
                "GET http://example.com/ HTTP/1.1\r\n"
                "Host: example.com\r\n"
                f"Proxy-Authorization: {_basic_auth('core', 'wrong-secret')}\r\n\r\n"
            ).encode("latin-1"),
        )
        assert bad.startswith(b"HTTP/1.1 407 ")
    finally:
        router.shutdown()


def test_boot_time_connecting_and_fail_closed_vs_bypass_on_failure():
    direct = _DirectHTTPServer(body=b"local-direct")
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        # 1. Boot-time hold: CONNECTING + kill_switch=True blocks external with 503, allows loopback
        router.activate_boot_hold("sample_vpn", "Sample VPN", kill_switch=True)
        core_url = router.core_proxy_url()
        assert router.state == STATE_CONNECTING

        blocked = requests.get(
            "http://example.invalid/boot-check",
            proxies={"http": core_url},
            timeout=5,
        )
        assert blocked.status_code == 503
        assert blocked.headers.get("X-Bazarr-Egress") == "fail_closed"

        # Loopback bypasses even during CONNECTING hold
        ok_local = requests.get(
            f"http://127.0.0.1:{direct.port}/ping",
            proxies={"http": core_url},
            timeout=5,
        )
        assert ok_local.status_code == 200
        assert ok_local.content == b"local-direct"

        # 2. Upstream drops while kill_switch=True -> transitions to FAIL_CLOSED and returns 503
        dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        dead_sock.bind(("127.0.0.1", 0))
        dead_port = dead_sock.getsockname()[1]
        dead_sock.close()

        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{dead_port}",
                kill_switch=True,
                connect_timeout_seconds=1.0,
            )
        )
        assert router.state == STATE_ACTIVE
        dropped = requests.get(
            "http://example.invalid/after-drop",
            proxies={"http": core_url},
            timeout=5,
        )
        assert dropped.status_code == 503
        assert router.state == STATE_FAIL_CLOSED
        assert router.snapshot()["blocked_count"] >= 2

        # 3. With kill_switch=False, upstream failure transitions to BYPASS_ON_FAILURE
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{dead_port}",
                kill_switch=False,
                bypass_local_targets=False,
                connect_timeout_seconds=1.0,
            )
        )
        # Send to direct server using a non-loopback check via fake bypass_on_failure state
        router.set_state(STATE_BYPASS_ON_FAILURE)
        assert (
            router.evaluate_route("https://public.example.com")["decision"] == "bypass"
        )
    finally:
        router.shutdown()
        direct.close_server()


def test_cidr_hostname_and_configured_arr_bypass_rules():
    local_targets = [
        {
            "kind": "sonarr",
            "name": "Sonarr Local",
            "host": "192.168.1.50",
            "port": 8989,
        },
        {
            "kind": "radarr",
            "name": "Radarr Remote",
            "host": "radarr.mydomain.com",
            "port": 443,
        },
    ]
    router = EgressProxyRouter(local_targets_provider=lambda: local_targets)
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url="http://127.0.0.1:18888",
                kill_switch=True,
                bypass_rules=(
                    "203.0.113.0/24",
                    ".trusted.example",
                    "exact.host.org",
                    "2001:db8::/32",
                ),
                bypass_local_targets=True,
                route_remote_arr=False,
                front_net_cidrs=("172.28.0.0/16",),
            )
        )

        # Always bypassed: loopback, front-net, RFC1918, link-local, CGNAT, local suffixes, single-label
        for host in (
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "localhost",
            "sub.localhost",
            "172.28.0.5",
            "10.0.0.1",
            "172.16.5.4",
            "192.168.1.50",
            "169.254.169.254",
            "100.64.0.1",
            "printer.local",
            "db.internal",
            "nas.lan",
            "sonarr",
            "vpnproxy",
            "203.0.113.42",
            "2001:db8::1",
            "api.trusted.example",
            "trusted.example",
            "exact.host.org",
            "radarr.mydomain.com",  # configured Arr bypasses by default
        ):
            assert router.should_bypass(host, role="core") is True, (
                f"expected bypass for {host}"
            )

        # Public external hosts route through upstream
        for host in (
            "1.1.1.1",
            "8.8.8.8",
            "nottrusted.example",
            "api.opensubtitles.com",
            "sub.exact.host.org",
        ):
            assert router.should_bypass(host, role="core") is False, (
                f"expected proxy for {host}"
            )

        # Opt-in route_remote_arr=True routes public-domain Arr through VPN while keeping private Arr bypassed
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url="http://127.0.0.1:18888",
                kill_switch=True,
                bypass_local_targets=True,
                route_remote_arr=True,
            )
        )
        assert router.should_bypass("192.168.1.50", role="core") is True
        assert router.should_bypass("radarr.mydomain.com", role="core") is False
    finally:
        router.shutdown()


def test_worker_token_anti_ssrf_and_leased_targets():
    upstream = _MockUpstreamProxy(echo_body=b"worker-via-vpn")
    leased_svc = _DirectHTTPServer(body=b"leased-service-ok")
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{upstream.port}",
                kill_switch=True,
            )
        )
        worker_url = router.issue_worker_token(
            "worker_sub_1",
            leased_targets=[("127.0.0.1", leased_svc.port)],
        )

        # Worker is BLOCKED (403) from loopback (non-leased), RFC1918, metadata IP, IPv4-mapped loopback, single-label
        for ssrf_url in (
            "http://127.0.0.1:6767/api/system/status",
            "http://[::1]:6767/",
            "http://[::ffff:127.0.0.1]:6767/",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.10:8989/",
            "http://10.0.0.5/",
            "http://localhost:6767/",
            "http://sonarr:8989/",
            "http://secret.internal/",
        ):
            r = requests.get(ssrf_url, proxies={"http": worker_url}, timeout=5)
            assert r.status_code == 403, (
                f"SSRF not blocked for {ssrf_url}: got {r.status_code}"
            )
            assert r.headers.get("X-Bazarr-Egress") == "blocked_ssrf"

        # Worker IS allowed to reach its explicitly leased service port
        r_leased = requests.get(
            f"http://127.0.0.1:{leased_svc.port}/v1",
            proxies={"http": worker_url},
            timeout=5,
        )
        assert r_leased.status_code == 200
        assert r_leased.content == b"leased-service-ok"

        # Worker public external traffic routes through upstream proxy
        r_pub = requests.get(
            "http://public.provider.example/search",
            proxies={"http": worker_url},
            timeout=5,
        )
        assert r_pub.status_code == 200
        assert r_pub.content == b"worker-via-vpn"

        # Revoking worker token immediately returns 407
        router.revoke_worker_token("worker_sub_1")
        r_revoked = requests.get(
            "http://public.provider.example/after-revoke",
            proxies={"http": worker_url},
            timeout=5,
        )
        assert r_revoked.status_code == 407
    finally:
        router.shutdown()
        upstream.close_server()
        leased_svc.close_server()


def test_atomic_upstream_swap_and_session_pool_eviction():
    up1 = _MockUpstreamProxy(echo_body=b"from-up1")
    up2 = _MockUpstreamProxy(echo_body=b"from-up2")
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    evictions = []
    router.register_session_evictor(lambda: evictions.append("evicted"))
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{up1.port}",
                kill_switch=True,
            )
        )
        core_url = router.core_proxy_url()
        r1 = requests.get(
            "http://external.example/1", proxies={"http": core_url}, timeout=5
        )
        assert r1.content == b"from-up1"

        # Swap upstream atomically with zero router port change
        port_before = router.port
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{up2.port}",
                kill_switch=True,
            )
        )
        assert router.port == port_before
        assert len(evictions) >= 2

        r2 = requests.get(
            "http://external.example/2", proxies={"http": core_url}, timeout=5
        )
        assert r2.content == b"from-up2"
    finally:
        router.shutdown()
        up1.close_server()
        up2.close_server()


def test_apply_proxy_environment_unification_and_cleanup():
    fake_settings = types.SimpleNamespace(
        proxy=types.SimpleNamespace(
            type="http",
            url="proxy.corp.local",
            port=3128,
            username="u",
            password="p@s",
            exclude=["localhost", "192.168.1.1"],
        )
    )
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    env: dict[str, str] = {
        "ALL_PROXY": "socks5://stale:1080",
        "all_proxy": "socks5://stale:1080",
    }
    try:
        # 1. Router disabled -> legacy settings.proxy.* exported and ALL_PROXY cleared
        apply_proxy_environment(fake_settings, router=router, environ=env)
        assert env["HTTP_PROXY"] == "http://u:p%40s@proxy.corp.local:3128"
        assert env["HTTPS_PROXY"] == env["HTTP_PROXY"]
        assert env["http_proxy"] == env["HTTP_PROXY"]
        assert env["NO_PROXY"] == "localhost,192.168.1.1"
        assert "ALL_PROXY" not in env and "all_proxy" not in env

        # 2. Router active -> overrides legacy proxy with loopback router URL and loopback-only NO_PROXY
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                plugin_name="Sample VPN",
                mode=MODE_MANAGED_SERVICE,
                upstream_proxy_url="http://127.0.0.1:18888",
                kill_switch=True,
            )
        )
        apply_proxy_environment(fake_settings, router=router, environ=env)
        assert env["HTTP_PROXY"] == router.core_proxy_url()
        assert env["HTTPS_PROXY"] == router.core_proxy_url()
        assert env["NO_PROXY"] == "127.0.0.1,localhost,::1"
        assert env["no_proxy"] == "127.0.0.1,localhost,::1"

        # 3. Disable router AND disable legacy settings.proxy -> ALL proxy env vars cleanly removed
        router.disable()
        fake_settings.proxy.type = None
        apply_proxy_environment(fake_settings, router=router, environ=env)
        for key in PROXY_ENV_KEYS:
            assert key not in env, f"stale proxy env var {key} left behind"

        # 4. Monitor-only mode does not hijack HTTP_PROXY
        router.apply_route(EgressRoute(plugin_id="sample_vpn", mode=MODE_MONITOR_ONLY))
        apply_proxy_environment(fake_settings, router=router, environ=env)
        for key in PROXY_ENV_KEYS:
            assert key not in env
    finally:
        router.shutdown()


def test_session_proxies_for_trust_env_false_clients():
    router = EgressProxyRouter(
        local_targets_provider=lambda: [
            {
                "kind": "jellyfin",
                "name": "Remote Jellyfin",
                "host": "jf.public.example",
                "port": 443,
            }
        ]
    )
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url="http://127.0.0.1:18888",
                kill_switch=True,
                route_remote_arr=True,
            )
        )
        # Local RFC1918 media server bypasses -> empty dict
        assert router.session_proxies_for("http://192.168.1.25:8096/System/Info") == {}
        # Remote public-domain media server with route_remote_arr=True -> routed via loopback proxy
        proxies = router.session_proxies_for("https://jf.public.example/System/Info")
        assert proxies == {
            "http": router.core_proxy_url(),
            "https": router.core_proxy_url(),
        }

        # Verify MediaServerHTTP._exchange passes session_proxies_for
        from media_servers.http import MediaServerHTTP

        with patch.object(egress_router, "get_egress_router", return_value=router):
            http_client = MediaServerHTTP("https://jf.public.example")
            with patch.object(http_client.session, "request") as mock_req:
                mock_resp = mock_req.return_value.__enter__.return_value
                mock_resp.status_code = 200
                mock_resp.iter_content.return_value = [b"{}"]
                http_client._exchange("GET", "/System/Info")
                assert mock_req.call_args.kwargs["proxies"] == proxies
            http_client.close()

        # Verify Sportarr _SportarrSession.request passes session_proxies_for
        from sportarr.http_session import _SportarrSession

        with patch.object(egress_router, "get_egress_router", return_value=router):
            s_sess = _SportarrSession()
            with patch.object(requests.Session, "request") as mock_super_req:
                s_sess.request("GET", "https://jf.public.example/api")
                assert mock_super_req.call_args.kwargs["proxies"] == proxies
            s_sess.close()

        # Verify build_signalr_connection attaches proxies when active
        from app.signalrcore_compat import build_signalr_connection

        with patch.object(egress_router, "get_egress_router", return_value=router):
            conn = build_signalr_connection(
                "https://jf.public.example/signalr", {"X-Api-Key": "k"}
            )
            assert conn.proxies == proxies
    finally:
        router.shutdown()


def test_public_status_contains_no_tokens_or_secrets():
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        assert router.public_status() == {
            "active": False,
            "plugin_id": None,
            "plugin_name": None,
            "mode": MODE_DISABLED,
            "state": STATE_DISABLED,
            "kill_switch": True,
        }
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                plugin_name="Sample Tunnel",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url="http://secretuser:secretpass@127.0.0.1:18888",
                kill_switch=True,
            )
        )
        pub = router.public_status()
        assert pub == {
            "active": True,
            "plugin_id": "sample_vpn",
            "plugin_name": "Sample Tunnel",
            "mode": MODE_EXTERNAL_PROXY,
            "state": STATE_ACTIVE,
            "kill_switch": True,
        }
        assert "secretpass" not in str(pub)
        assert router._core_password not in str(pub)
    finally:
        router.shutdown()


def test_https_upstream_proxy_wraps_socket_with_tls():
    import ssl
    from unittest.mock import MagicMock

    fake_raw = MagicMock(spec=socket.socket)
    fake_tls = MagicMock(spec=socket.socket)
    fake_ctx = MagicMock()
    fake_ctx.wrap_socket.return_value = fake_tls

    spec = egress_router._parse_upstream(
        "https://proxy.example.net:8443", username="u", password="p"
    )
    assert spec is not None
    assert spec.scheme == "https"
    with (
        patch.object(socket, "create_connection", return_value=fake_raw) as mock_conn,
        patch.object(ssl, "create_default_context", return_value=fake_ctx),
    ):
        wrapped = egress_router._connect_upstream(spec, 5.0)
        assert wrapped is fake_tls
        mock_conn.assert_called_once_with(("proxy.example.net", 8443), timeout=5.0)
        fake_ctx.wrap_socket.assert_called_once_with(
            fake_raw, server_hostname="proxy.example.net"
        )


def test_http_ctl_rejection_and_connection_nominated_hop_by_hop_stripping():
    seen_headers: list[dict[str, str]] = []

    class _RecordingUpstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{upstream.server_port}",
                kill_switch=True,
            )
        )
        assert router.port is not None
        auth = base64.b64encode(f"core:{router._core_password}".encode()).decode(
            "ascii"
        )

        # 1. Control char in header value is rejected with 400 Bad Request
        with socket.create_connection(("127.0.0.1", router.port), timeout=5.0) as s:
            raw_bad = (
                f"GET http://1.1.1.1/test HTTP/1.1\r\n"
                f"Host: 1.1.1.1\r\n"
                f"Proxy-Authorization: Basic {auth}\r\n"
                f"X-Evil: bad\x0bval\r\n\r\n"
            ).encode("latin-1")
            s.sendall(raw_bad)
            resp_bad = s.recv(4096)
        assert resp_bad.startswith(b"HTTP/1.1 400")

        # 2. Custom hop-by-hop header nominated in Connection is stripped
        with socket.create_connection(("127.0.0.1", router.port), timeout=5.0) as s:
            raw_ok = (
                f"GET http://1.1.1.1/test HTTP/1.1\r\n"
                f"Host: 1.1.1.1\r\n"
                f"Proxy-Authorization: Basic {auth}\r\n"
                f"Connection: keep-alive, X-Custom-Hop\r\n"
                f"X-Custom-Hop: secret-hop-val\r\n"
                f"X-Forward-Me: keep-val\r\n\r\n"
            ).encode("latin-1")
            s.sendall(raw_ok)
            resp_ok = s.recv(4096)
        assert b" 200 " in resp_ok.split(b"\r\n", 1)[0]
        assert len(seen_headers) == 1
        assert "x-custom-hop" not in seen_headers[0]
        assert seen_headers[0].get("x-forward-me") == "keep-val"
    finally:
        router.shutdown()
        upstream.shutdown()
        upstream.server_close()


def test_worker_upstream_blocks_hostname_resolving_to_private_ip():
    upstream = _MockUpstreamProxy(echo_body=b"should-not-reach")
    router = EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            EgressRoute(
                plugin_id="sample_vpn",
                mode=MODE_EXTERNAL_PROXY,
                upstream_proxy_url=f"http://127.0.0.1:{upstream.port}",
                kill_switch=True,
            )
        )
        assert router.port is not None
        worker_url = router.issue_worker_token("w-ssrf")
        parsed_w = urlsplit(worker_url)
        w_auth = _basic_auth(parsed_w.username or "", parsed_w.password or "")

        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if str(host) == "rebind.public.example":
                return [
                    (
                        socket.AF_INET,
                        socket.SOCK_STREAM,
                        socket.IPPROTO_TCP,
                        "",
                        ("127.0.0.1", int(port or 80)),
                    )
                ]
            return real_getaddrinfo(host, port, *args, **kwargs)

        with patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            resp_http = _send_raw_proxy_request(
                router.port,
                (
                    f"GET http://rebind.public.example/secret HTTP/1.1\r\n"
                    f"Host: rebind.public.example\r\n"
                    f"Proxy-Authorization: {w_auth}\r\n\r\n"
                ).encode("latin-1"),
            )
            resp_connect = _send_raw_proxy_request(
                router.port,
                (
                    f"CONNECT rebind.public.example:443 HTTP/1.1\r\n"
                    f"Host: rebind.public.example:443\r\n"
                    f"Proxy-Authorization: {w_auth}\r\n\r\n"
                ).encode("latin-1"),
            )
        assert resp_http.startswith(b"HTTP/1.1 403")
        assert b"X-Bazarr-Egress: blocked_ssrf" in resp_http
        assert resp_connect.startswith(b"HTTP/1.1 403")
        assert b"X-Bazarr-Egress: blocked_ssrf" in resp_connect
        assert upstream.recorded == []
    finally:
        router.shutdown()
        upstream.close_server()


def test_parse_upstream_unquotes_url_credentials_only():
    spec = egress_router._parse_upstream("http://user%3A1:p%40ss%2F2@127.0.0.1:8888")
    assert spec is not None
    assert spec.auth_header == _basic_auth("user:1", "p@ss/2")

    # Explicit username/password kwargs stay verbatim (not percent-decoded)
    spec_kw = egress_router._parse_upstream(
        "http://127.0.0.1:8888", username="u%401", password="p%402"
    )
    assert spec_kw is not None
    assert spec_kw.auth_header == _basic_auth("u%401", "p%402")

    # Percent-encoded CRLF inside URL credentials is rejected after decoding
    with pytest.raises(ValueError, match="control characters"):
        egress_router._parse_upstream("http://u:bad%0d%0a@127.0.0.1:8888")


def test_relay_bidirectional_preserves_response_after_half_close():
    c_app, c_proxy = socket.socketpair()
    u_proxy, u_app = socket.socketpair()
    try:
        relay_thread = threading.Thread(
            target=egress_router._relay_bidirectional,
            args=(c_proxy, u_proxy),
            daemon=True,
        )
        relay_thread.start()

        # Client sends payload and immediately half-closes write side
        c_app.sendall(b"request-bytes")
        c_app.shutdown(socket.SHUT_WR)

        # Upstream reads until client EOF, then replies and closes
        received = bytearray()
        while True:
            chunk = u_app.recv(1024)
            if not chunk:
                break
            received.extend(chunk)
        assert bytes(received) == b"request-bytes"

        u_app.sendall(b"full-response-after-half-close")
        u_app.close()

        reply = bytearray()
        while True:
            chunk = c_app.recv(1024)
            if not chunk:
                break
            reply.extend(chunk)
        assert bytes(reply) == b"full-response-after-half-close"
        relay_thread.join(timeout=5.0)
        assert not relay_thread.is_alive()
    finally:
        for s in (c_app, c_proxy, u_proxy, u_app):
            try:
                s.close()
            except OSError:
                pass


def test_drain_remaining_chunked_handles_embedded_terminator_bytes():
    src_w, src_r = socket.socketpair()
    dst_r, dst_w = socket.socketpair()
    try:
        chunk1 = b"before\r\n0\r\n\r\nafter"
        chunk2 = b"tail-data"
        wire = (
            f"{len(chunk1):x}\r\n".encode("ascii")
            + chunk1
            + b"\r\n"
            + f"{len(chunk2):x}\r\n".encode("ascii")
            + chunk2
            + b"\r\n"
            + b"0\r\nX-Trailer: done\r\n\r\n"
        )
        # Split remainder mid-chunk so both remainder and socket recv paths are exercised
        remainder = wire[:12]
        src_w.sendall(wire[12:])
        src_w.close()

        egress_router._drain_remaining(
            src_r, dst_w, remainder, [("Transfer-Encoding", "chunked")]
        )
        dst_w.close()

        forwarded = bytearray()
        while True:
            part = dst_r.recv(4096)
            if not part:
                break
            forwarded.extend(part)
        assert bytes(forwarded) == wire
    finally:
        for s in (src_w, src_r, dst_r, dst_w):
            try:
                s.close()
            except OSError:
                pass
