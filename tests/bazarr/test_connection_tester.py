"""Tests for the constrained Sonarr/Radarr connection tester
introduced for LavX/bazarr#92.

Covers:
- _resolve_and_validate_constrained: loopback OK, link-local OK, multicast
  rejected, unspecified rejected, multi-IP DNS picks first usable address,
  empty getaddrinfo handled, missing host handled.
- _validate_test_base_url: scheme allowlist, missing host, query/fragment
  rejection, path traversal rejection.
- proxy_service: service whitelist, missing url/apikey, end-to-end status
  probe with mocked requests.get, both legacy (/api/system/status) and
  v3 (/api/v3/system/status) paths attempted.
- the API-key gate on both /test routes: header only, because the `apikey`
  query parameter on these routes is the target arr's key and is forwarded to
  the host being probed.
"""

import logging
import socket
from unittest.mock import patch, MagicMock

import pytest


def _addr(ip):
    """Build a getaddrinfo tuple for `ip`."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (family, 0, 0, "", (ip, 0))


# === _resolve_and_validate_constrained ===


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",  # IPv4 loopback
        "::1",  # IPv6 loopback
        "169.254.1.1",  # IPv4 link-local
        "fe80::1",  # IPv6 link-local
        "10.0.0.5",  # private LAN
        "192.168.1.10",  # private LAN
        "8.8.8.8",  # public
    ],
)
def test_relaxed_validator_accepts(monkeypatch, ip):
    from app.ui import _resolve_and_validate_constrained

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr(ip)])
    resolved_ips, hostname, parsed = _resolve_and_validate_constrained(
        "http://example.test:8989/"
    )
    assert resolved_ips == [ip]
    assert hostname == "example.test"


@pytest.mark.parametrize(
    "ip",
    [
        "224.0.0.1",  # IPv4 multicast
        "ff02::1",  # IPv6 multicast (link-local all-nodes)
        "0.0.0.0",  # IPv4 unspecified
        "::",  # IPv6 unspecified
    ],
)
def test_relaxed_validator_rejects(monkeypatch, ip):
    from app.ui import _resolve_and_validate_constrained

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr(ip)])
    with pytest.raises(ValueError):
        _resolve_and_validate_constrained("http://example.test/")


def test_relaxed_validator_picks_first_usable_in_dual_stack(monkeypatch):
    """Multicast first, public second: validator skips multicast and keeps public."""
    from app.ui import _resolve_and_validate_constrained

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [_addr("224.0.0.1"), _addr("8.8.8.8")],
    )
    resolved_ips, _, _ = _resolve_and_validate_constrained("http://example.test/")
    assert resolved_ips == ["8.8.8.8"]


def test_relaxed_validator_returns_all_safe_addresses(monkeypatch):
    """Dual-stack hostname: both addresses returned in DNS order so the
    caller can fall back if the first one refuses connection."""
    from app.ui import _resolve_and_validate_constrained

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [_addr("::1"), _addr("127.0.0.1")],
    )
    resolved_ips, _, _ = _resolve_and_validate_constrained("http://localhost/")
    assert resolved_ips == ["::1", "127.0.0.1"]


def test_relaxed_validator_dedupes_repeated_addresses(monkeypatch):
    from app.ui import _resolve_and_validate_constrained

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            _addr("127.0.0.1"),
            _addr("127.0.0.1"),  # SOCK_STREAM + SOCK_DGRAM both return the same IP
            _addr("::1"),
        ],
    )
    resolved_ips, _, _ = _resolve_and_validate_constrained("http://localhost/")
    assert resolved_ips == ["127.0.0.1", "::1"]


def test_relaxed_validator_no_addrs(monkeypatch):
    from app.ui import _resolve_and_validate_constrained

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [])
    with pytest.raises(ValueError):
        _resolve_and_validate_constrained("http://example.test/")


def test_relaxed_validator_missing_host():
    from app.ui import _resolve_and_validate_constrained

    with pytest.raises(ValueError):
        _resolve_and_validate_constrained("http:///somepath")


# === _validate_test_base_url ===


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8989",
        "https://radarr.example.com",
        "https://example.com:7878/radarr",
        "http://[::1]:8989",
        "http://[fe80::1]:8989",
    ],
)
def test_base_url_validator_accepts(url):
    from app.ui import _validate_test_base_url

    parsed = _validate_test_base_url(url)
    assert parsed.scheme in ("http", "https")


@pytest.mark.parametrize(
    "url,reason",
    [
        ("ftp://nope/", "protocol"),
        ("file:///etc/passwd", "protocol"),
        ("http:///nopath", "host"),
        ("http://x.test/?evil=1", "query"),
        ("http://x.test/#frag", "fragment"),
        ("http://x.test/sonarr/../admin", "relative"),
        ("http://x.test:notaport", "invalid port or URL"),
        ("http://[::1", "invalid port or URL"),
    ],
)
def test_base_url_validator_rejects(url, reason):
    from app.ui import _validate_test_base_url

    with pytest.raises(ValueError, match=reason):
        _validate_test_base_url(url)


# === proxy_service end-to-end ===


def _build_app():
    """Stand up a minimal Flask app with the ui blueprint mounted, with
    @check_login bypassed via session injection. Returns the test client."""
    from flask import Flask
    from app.ui import ui_bp

    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(ui_bp)
    return app


TEST_API_KEY = "test-api-key"


@pytest.fixture(autouse=True)
def _configure_api_key(monkeypatch):
    """Give the server a known API key for every test in this module."""
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=TEST_API_KEY)


def _login(client):
    """Authenticate the client the way the frontend does.

    Two independent gates apply. @check_login covers settings.auth.type, and
    the /test proxies additionally require the global API key regardless of
    that setting, because they forward a server-side request to a user-supplied
    host and must never be reachable unauthenticated.

    The query string's `apikey` is the TARGET arr's key and nothing else: the
    gate reads Bazarr's own key from the X-API-KEY header only, so a query
    value can never satisfy it whatever it happens to contain. The harness
    authenticates by header, as the frontend does.
    """
    with client.session_transaction() as sess:
        sess["logged_in"] = True
    client.environ_base["HTTP_X_API_KEY"] = TEST_API_KEY


def test_proxy_service_rejects_unknown_service(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    _login(client)
    r = client.get("/test/whatever?url=http://x.test&apikey=k")
    body = r.get_json()
    assert body["status"] is False
    assert "unsupported service" in body["error"]


def test_proxy_service_rejects_missing_url(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    _login(client)
    r = client.get("/test/sonarr?apikey=k")
    body = r.get_json()
    assert body["status"] is False
    assert "missing url" in body["error"]


def test_proxy_service_rejects_missing_apikey(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    _login(client)
    r = client.get("/test/sonarr?url=http://127.0.0.1:8989")
    body = r.get_json()
    assert body["status"] is False
    assert "missing apikey" in body["error"]


def test_proxy_service_succeeds_against_localhost(monkeypatch):
    """The headline reproduction from issue #92: localhost connection
    test must succeed after the fix."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("127.0.0.1")])
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {"version": "4.0.0.0"}
    with patch("app.ui.requests.get", return_value=fake_response) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://127.0.0.1:8989&apikey=secret")
        body = r.get_json()
        assert body["status"] is True
        assert body["version"] == "4.0.0.0"
        # First call attempts /api/system/status (legacy path)
        called_url = fake_get.call_args_list[0].args[0]
        assert called_url.endswith("/api/system/status")
        # X-Api-Key header passed through
        called_headers = fake_get.call_args_list[0].kwargs["headers"]
        assert called_headers.get("X-Api-Key") == "secret"


def test_proxy_service_falls_back_to_v3(monkeypatch):
    """Legacy path 404 -> v3 path tried -> success."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    legacy_resp = MagicMock(status_code=404)
    v3_resp = MagicMock(status_code=200)
    v3_resp.json.return_value = {"version": "5.1.0"}
    with patch("app.ui.requests.get", side_effect=[legacy_resp, v3_resp]) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/radarr?url=https://radarr.example.com&apikey=k")
        body = r.get_json()
        assert body["status"] is True
        assert body["version"] == "5.1.0"
        # Both attempts made
        assert fake_get.call_count == 2
        urls = [c.args[0] for c in fake_get.call_args_list]
        assert urls[0].endswith("/api/system/status")
        assert urls[1].endswith("/api/v3/system/status")


def test_proxy_service_returns_401_without_falling_back(monkeypatch):
    """401 is a final answer (bad apikey), do NOT try v3."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("127.0.0.1")])
    resp = MagicMock(status_code=401)
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://127.0.0.1:8989&apikey=bad")
        body = r.get_json()
        assert body["status"] is False
        assert "Access Denied" in body["error"]
        assert fake_get.call_count == 1


def test_proxy_service_rejects_url_with_query(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    _login(client)
    r = client.get("/test/sonarr?url=http://x.test/sonarr%3Fevil%3D1&apikey=k")
    body = r.get_json()
    assert body["status"] is False
    assert "Request blocked" in body["error"]


def test_proxy_service_honors_verify_ssl_setting(monkeypatch):
    """verify=False is no longer hardcoded; the per-service verify_ssl
    setting flows through via get_ssl_verify."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("8.8.8.8")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.0.0"}
    with (
        patch("app.ui.requests.get", return_value=resp) as fake_get,
        patch("app.ui.get_ssl_verify", return_value=False) as fake_verify,
    ):
        app = _build_app()
        client = app.test_client()
        _login(client)
        client.get("/test/sonarr?url=https://sonarr.example.com&apikey=k")
        assert fake_get.call_args_list[0].kwargs["verify"] is False
        fake_verify.assert_called_with("sonarr")


def test_proxy_service_falls_back_to_next_resolved_ip_on_connection_refused(
    monkeypatch,
):
    """Dual-stack hostname where the first address refuses connection.
    The second address must be tried automatically. This is the
    'localhost resolves to ::1 first, only 127.0.0.1 listens' case
    seen on every dual-stack Linux box."""
    import requests

    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [_addr("::1"), _addr("127.0.0.1")],
    )
    refused = requests.ConnectionError("ECONNREFUSED on ::1")
    success = MagicMock(status_code=200)
    success.json.return_value = {"version": "4.0.0.7000"}
    # Two ConnectionError on ::1 (legacy + v3 path), then 200 on 127.0.0.1
    # legacy (because the inner break short-circuits to next IP after
    # first ConnectionError, so 127.0.0.1 starts at legacy path).
    with patch("app.ui.requests.get", side_effect=[refused, success]) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://localhost:8989&apikey=k")
        body = r.get_json()
        assert body["status"] is True, body
        assert body["version"] == "4.0.0.7000"
        # First call hit ::1 (refused), second call hit 127.0.0.1
        assert fake_get.call_count == 2
        urls = [c.args[0] for c in fake_get.call_args_list]
        assert "[::1]" in urls[0]
        assert "127.0.0.1" in urls[1]


def test_proxy_service_returns_connection_error_when_no_ip_reachable(monkeypatch):
    import requests

    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [_addr("::1"), _addr("127.0.0.1")],
    )
    refused = requests.ConnectionError("nothing listens here")
    with patch("app.ui.requests.get", side_effect=[refused, refused]):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://localhost:8989&apikey=k")
        body = r.get_json()
        assert body["status"] is False
        assert "Cannot connect" in body["error"]


def test_format_host_header_brackets_ipv6():
    """RFC 7230 §5.4 requires IPv6 literals in the Host header to be
    bracketed. urlparse(...).hostname strips brackets, so the helper
    has to put them back."""
    from app.ui import _format_host_header

    # IPv6 with non-default port
    assert _format_host_header("::1", 8989, "http") == "[::1]:8989"
    # IPv6 with default HTTP port -> port omitted, brackets kept
    assert _format_host_header("::1", 80, "http") == "[::1]"
    # IPv6 link-local
    assert _format_host_header("fe80::1", 8989, "http") == "[fe80::1]:8989"
    # IPv4 unchanged
    assert _format_host_header("127.0.0.1", 8989, "http") == "127.0.0.1:8989"
    # Hostname unchanged
    assert (
        _format_host_header("sonarr.example.com", 443, "https") == "sonarr.example.com"
    )
    # Hostname with non-default https port
    assert (
        _format_host_header("sonarr.example.com", 8443, "https")
        == "sonarr.example.com:8443"
    )
    # original_port=None -> omitted
    assert (
        _format_host_header("sonarr.example.com", None, "http") == "sonarr.example.com"
    )


def test_proxy_service_brackets_ipv6_in_host_header(monkeypatch):
    """Verify the IPv6 Host header makes it through proxy_service intact.
    Without the bracketing fix, Sonarr/Radarr behind certain HTTP parsers
    return 400 because Host: ::1:8989 is ambiguous (which colon is the
    port separator?)."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("::1")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.0.0"}
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        # Note: Flask's test_client URL-encodes %5B/%5D; we use the
        # already-encoded form so the value reaches base_url unchanged.
        client.get("/test/sonarr?url=http%3A//%5B%3A%3A1%5D%3A8989&apikey=k")
        called_url = fake_get.call_args_list[0].args[0]
        called_headers = fake_get.call_args_list[0].kwargs["headers"]
        # Pinned URL still uses ::1 in bracketed form (the netloc
        # construction already brackets IPv6)
        assert "[::1]" in called_url
        # Host header brackets the IPv6 literal correctly
        assert called_headers["Host"] == "[::1]:8989"


def test_proxy_service_pins_to_resolved_ip_for_http(monkeypatch):
    """DNS-rebinding mitigation preserved on HTTP: request goes to the
    resolved IP with Host: header set to the original hostname. TLS
    hostname validation does not run for HTTP, so pinning is the only
    DNS-rebinding mitigation available."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("203.0.113.42")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.0.0"}
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        client.get("/test/sonarr?url=http://sonarr.example.com&apikey=k")
        called_url = fake_get.call_args_list[0].args[0]
        called_headers = fake_get.call_args_list[0].kwargs["headers"]
        assert "203.0.113.42" in called_url
        assert called_headers.get("Host") == "sonarr.example.com"


def test_proxy_service_does_not_pin_for_https_with_verify(monkeypatch):
    """When HTTPS is in use with verify_ssl=True, pinning the
    URL to the resolved IP would set SNI to the IP and fail TLS
    hostname validation against a cert legitimately issued for the
    hostname. The hostname must be preserved in the URL so urllib3
    sets SNI correctly and the cert validates."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("203.0.113.42")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.0.0"}
    with (
        patch("app.ui.requests.get", return_value=resp) as fake_get,
        patch("app.ui.get_ssl_verify", return_value=True),
    ):
        app = _build_app()
        client = app.test_client()
        _login(client)
        client.get("/test/sonarr?url=https://sonarr.example.com&apikey=k")
        called_url = fake_get.call_args_list[0].args[0]
        called_headers = fake_get.call_args_list[0].kwargs["headers"]
        # Hostname preserved -> TLS cert can validate
        assert "sonarr.example.com" in called_url
        assert "203.0.113.42" not in called_url
        # No Host header override needed when URL already has the hostname
        assert "Host" not in called_headers
        # verify=True flowed through
        assert fake_get.call_args_list[0].kwargs["verify"] is True


def test_proxy_service_pins_for_https_when_verify_disabled(monkeypatch):
    """Belt-and-suspenders for the verify=False case: with TLS
    validation explicitly disabled, the only DNS-rebinding mitigation
    left is IP pinning, so we DO pin in that case."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("203.0.113.42")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.0.0"}
    with (
        patch("app.ui.requests.get", return_value=resp) as fake_get,
        patch("app.ui.get_ssl_verify", return_value=False),
    ):
        app = _build_app()
        client = app.test_client()
        _login(client)
        client.get("/test/sonarr?url=https://sonarr.example.com&apikey=k")
        called_url = fake_get.call_args_list[0].args[0]
        called_headers = fake_get.call_args_list[0].kwargs["headers"]
        assert "203.0.113.42" in called_url
        assert called_headers.get("Host") == "sonarr.example.com"
        assert fake_get.call_args_list[0].kwargs["verify"] is False


def test_proxy_service_rejects_an_unauthenticated_request(monkeypatch):
    """The hardening itself, which had no coverage.

    These endpoints forward a server-side request to a user-supplied host, so
    they were an unauthenticated reconnaissance surface before the API key was
    required. Without this test, a regression that dropped the requirement
    would look identical to a passing suite.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    # Deliberately not authenticated: no X-API-KEY header.
    r = client.get("/test/sonarr?url=http://127.0.0.1:8989&apikey=k")
    assert r.status_code == 401


def test_proxy_service_rejects_a_target_key_that_is_not_bazarrs(monkeypatch):
    """A target arr key that differs from Bazarr's own does not authenticate.

    This holds for the weak reason (the value differs) and, since the gate went
    header-only, for the real one as well: the query string is not an
    authentication channel here at all. The test below pins that stronger
    property by putting Bazarr's own key in the query.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["logged_in"] = True
    r = client.get("/test/sonarr?url=http://127.0.0.1:8989&apikey=some-arr-key")
    assert r.status_code == 401


def test_proxy_service_rejects_the_api_key_from_the_query_string(monkeypatch):
    """The query string is not an authentication channel on these routes.

    `apikey` here means the TARGET arr's key, which the endpoint forwards to the
    user-supplied host it probes. While the gate also accepted it as Bazarr's
    own credential, one parameter carried two meanings: a caller authenticating
    the way Bazarr's API is normally used had Bazarr's key sent onward to an
    arbitrary address, and an operator reusing one key for Sonarr and Bazarr
    turned the target's key into a valid credential for Bazarr's own gate.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    # No session, no header: authenticating purely by the query string.
    r = client.get(f"/test/sonarr?url=http://127.0.0.1:8989&apikey={TEST_API_KEY}")
    assert r.status_code == 401


def test_proxy_service_rejects_the_query_string_key_even_with_a_session(monkeypatch):
    """A logged-in session does not soften the gate.

    @check_login and the API-key gate are independent. The proxies forward a
    server-side request to a user-supplied host, so the key is required on top
    of the session, and it still has to arrive in the header.
    """
    monkeypatch.setattr("app.config.settings.auth.type", "form")
    app = _build_app()
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["logged_in"] = True
    r = client.get(f"/test/sonarr?url=http://127.0.0.1:8989&apikey={TEST_API_KEY}")
    assert r.status_code == 401


def test_proxy_service_never_forwards_bazarrs_own_key(monkeypatch):
    """Bazarr's key reaches the probed host through no path of its own.

    Whisper-ASR has no API-key concept, so a correct request carries no
    `apikey` at all. Nothing in the route may substitute the configured global
    key for the missing one: the outbound request goes out with no credential.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("127.0.0.1")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "1.0"}
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/whisperai?url=http://127.0.0.1:9000")
        assert r.get_json()["status"] is True
        called = fake_get.call_args_list[0]
        assert "X-Api-Key" not in called.kwargs["headers"]
        assert TEST_API_KEY not in called.args[0]
        assert TEST_API_KEY not in repr(called.kwargs)


# === the legacy /test/<protocol>/<url> proxy ===
#
# Same gate, same query parameter, and it forwards request.args wholesale to
# the probed host, so the dual use bit harder here.


def test_legacy_proxy_rejects_the_api_key_from_the_query_string(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    r = client.get(f"/test/http/127.0.0.1:8989/api?apikey={TEST_API_KEY}")
    assert r.status_code == 401


def test_legacy_proxy_rejects_an_unauthenticated_request(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    app = _build_app()
    client = app.test_client()
    r = client.get("/test/http/127.0.0.1:8989/api?apikey=some-arr-key")
    assert r.status_code == 401


def test_legacy_proxy_accepts_the_header_and_forwards_only_the_query(monkeypatch):
    """The header authenticates, and what goes upstream is what the caller
    typed: the query parameters, Bazarr's own key not among them.

    This route uses the strict resolver, which refuses loopback, hence the
    private-LAN address.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.0.0"}
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/http/sonarr.lan:8989/api?apikey=some-arr-key")
        assert r.get_json()["status"] is True
        forwarded = fake_get.call_args_list[0].args[1]
        assert forwarded["apikey"] == "some-arr-key"
        assert TEST_API_KEY not in repr(fake_get.call_args_list[0])


# === what the legacy proxy is willing to echo back ===


@pytest.mark.parametrize(
    "payload",
    [
        {"version": "4.0.0.0"},
        {"version": "5.14.0.9383"},
        {"version": "v3.0.10-beta.1+build5"},
        {"version": "  4.0.0.0  "},
    ],
)
def test_handshake_version_accepts_real_versions(payload):
    from app.ui import _handshake_version

    assert _handshake_version(payload) == payload["version"].strip()


@pytest.mark.parametrize(
    "payload",
    [
        {},  # no version field at all
        {"version": None},  # present but null
        {"version": ""},
        {"version": "   "},
        {"version": 4},  # not a string
        {"version": {"nested": "object"}},
        {"version": ["4.0.0.0"]},
        {"version": "<script>alert(1)</script>"},  # markup
        {"version": '4.0.0.0"><img src=x>'},  # quote break-out
        {"version": "4.0.0.0\n\nInjected: yes"},  # control characters
        {"version": "x" * 65},  # longer than a version can be
        "not a mapping at all",
        ["not", "a", "mapping"],
        None,
    ],
)
def test_handshake_version_refuses_everything_else(payload):
    from app.ui import _handshake_version

    assert _handshake_version(payload) is None


def test_service_proxy_does_not_echo_a_hostile_version(monkeypatch):
    """The route the settings page actually calls must not pass the far end
    through either.

    Control flow matters here: a 200 that is not a handshake is not a verdict,
    it is one candidate failing, so the remaining status paths still have to be
    tried before the route gives up. Sonarr and Radarr carry two paths, and the
    legacy one is tried first, so a hostile body on the first must not stop the
    v3 probe.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    hostile = MagicMock(status_code=200)
    hostile.json.return_value = {"version": "<script>alert(1)</script>"}
    with patch("app.ui.requests.get", return_value=hostile) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://sonarr.lan:8989&apikey=k")
        body = r.get_json()
        assert body["status"] is False
        assert body["error"] == "Error Occurred. Check your settings."
        assert body["code"] == 200
        assert "script" not in r.get_data(as_text=True)
        # Both status paths were still attempted; the bad body did not end the
        # probe early.
        assert fake_get.call_count == 2
        urls = [c.args[0] for c in fake_get.call_args_list]
        assert urls[0].endswith("/api/system/status")
        assert urls[1].endswith("/api/v3/system/status")


def test_service_proxy_recovers_when_only_the_second_path_is_the_handshake(monkeypatch):
    """A junk 200 on the legacy path must not cost the user a working test."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    junk = MagicMock(status_code=200)
    junk.json.return_value = {"service": "something else"}
    good = MagicMock(status_code=200)
    good.json.return_value = {"version": "4.0.10.2544"}
    with patch("app.ui.requests.get", side_effect=[junk, good]):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://sonarr.lan:8989&apikey=k")
        assert r.get_json() == {"status": True, "version": "4.0.10.2544", "code": 200}


def test_service_proxy_keeps_the_whisper_404_shape(monkeypatch):
    """whisper-asr-webservice serves no /status, so the probe 404s and the
    settings page renders its own "no version found" hint off code 404.

    The version constraint only ever runs on a 200 body, so it cannot reach this
    path. Pin that, because the hint is the only thing a WhisperAI user sees.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    missing = MagicMock(status_code=404)
    missing.json.return_value = {"detail": "Not Found"}
    with patch("app.ui.requests.get", return_value=missing):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/whisperai?url=http://whisper.lan:9000")
        body = r.get_json()
        assert body["status"] is False
        assert body["code"] == 404


def test_legacy_proxy_does_not_echo_a_hostile_version(monkeypatch):
    """A 200 from the far end is not licence to pass its bytes back.

    The caller chooses the host this route talks to, so the handshake body is
    caller influenced. Anything that is not a version string has to come back as
    the ordinary failure shape the settings page already renders, carrying the
    upstream status code and no content from the far end.
    """
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "<script>alert(1)</script>"}
    with patch("app.ui.requests.get", return_value=resp):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/http/sonarr.lan:8989/api")
        body = r.get_json()
        assert body["status"] is False
        assert body["error"] == "Error Occurred. Check your settings."
        assert body["code"] == 200
        assert "script" not in r.get_data(as_text=True)


def test_legacy_proxy_keeps_the_success_shape(monkeypatch):
    """status, version and code are what the settings page reads. Keep them."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.10.2544"}
    with patch("app.ui.requests.get", return_value=resp):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/http/sonarr.lan:8989/api")
        assert r.mimetype == "application/json"
        assert r.get_json() == {"status": True, "version": "4.0.10.2544", "code": 200}


# === refusals and failures report fixed text, never the exception's ===


def _unresolvable(*a, **kw):
    raise socket.gaierror(socket.EAI_NONAME, "Name or service not known: nowhere.test")


def _no_dns(*a, **kw):
    pytest.fail("the target should be refused before any lookup")


@pytest.mark.parametrize(
    "url,resolver,expected",
    [
        ("ftp://x.test", _no_dns, "Request blocked: unsupported protocol"),
        (
            "http://x.test/sonarr?evil=1",
            _no_dns,
            "Request blocked: query strings and fragments are not allowed in url",
        ),
        (
            "http://nowhere.test:8989",
            _unresolvable,
            "Request blocked: hostname could not be resolved",
        ),
        ("http://x.test:caller-typed", _no_dns, "Request blocked: invalid port or URL"),
        ("http://[::1", _no_dns, "Request blocked: invalid port or URL"),
        (
            "http://x.test:8989",
            lambda *a, **kw: [_addr("224.0.0.1")],
            "Request blocked: No usable address resolved (multicast and unspecified are not valid TCP targets)",
        ),
    ],
)
def test_proxy_service_refuses_with_a_fixed_reason(
    monkeypatch, url, resolver, expected
):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    app = _build_app()
    client = app.test_client()
    _login(client)
    body = client.get(
        "/test/sonarr", query_string={"url": url, "apikey": "k"}
    ).get_json()
    assert body == {"status": False, "error": expected, "code": 0}


@pytest.mark.parametrize(
    "path,resolver,expected",
    [
        (
            "/test/http/sonarr.lan:8989/api",
            lambda *a, **kw: [_addr("127.0.0.1")],
            "Request blocked: All resolved addresses are link-local or loopback",
        ),
        (
            "/test/http/nowhere.test:8989/api",
            _unresolvable,
            "Request blocked: hostname could not be resolved",
        ),
        (
            "/test/http/sonarr.lan:caller-typed/api",
            _no_dns,
            "Request blocked: invalid port or URL",
        ),
    ],
)
def test_legacy_proxy_refuses_with_a_fixed_reason(
    monkeypatch, path, resolver, expected
):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    app = _build_app()
    client = app.test_client()
    _login(client)
    assert client.get(path).get_json() == {
        "status": False,
        "error": expected,
        "code": 0,
    }


def _failures():
    import requests

    return [
        (
            requests.ConnectionError(
                "refused http://10.0.0.5:8989/api/system/status LEAK"
            ),
            "Cannot connect: connection refused or host unreachable",
        ),
        (
            requests.exceptions.SSLError("certificate verify failed LEAK"),
            "Cannot connect: TLS handshake failed",
        ),
        (requests.ConnectTimeout("connect timeout LEAK"), "Cannot connect: timed out"),
        (requests.ReadTimeout("read timeout LEAK"), "Cannot connect: timed out"),
        (
            requests.exceptions.InvalidHeader("bad header LEAK"),
            "Cannot connect: request failed",
        ),
    ]


def _logged_probe_failure(caplog, error):
    """The failed probe's exception is kept for the log, where the reply drops it."""
    return any(
        record.levelno == logging.DEBUG
        and record.exc_info
        and record.exc_info[1] is error
        for record in caplog.records
    )


@pytest.mark.parametrize("error,expected", _failures())
def test_proxy_service_reports_a_failed_probe_without_its_text(
    monkeypatch, caplog, error, expected
):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    with (
        patch("app.ui.requests.get", side_effect=error),
        caplog.at_level(logging.DEBUG),
    ):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/sonarr?url=http://sonarr.lan:8989&apikey=k")
    assert r.get_json()["error"] == expected
    assert "LEAK" not in r.get_data(as_text=True)
    assert _logged_probe_failure(caplog, error)


@pytest.mark.parametrize("error,expected", _failures())
def test_legacy_proxy_reports_a_failed_probe_without_the_probed_url(
    monkeypatch, caplog, error, expected
):
    """The probed URL carries the target's key in its query string, and the
    exception text names that URL."""
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    error.args = (f"{error.args[0]} http://10.0.0.5:8989/api?apikey=target-arr-key",)
    with (
        patch("app.ui.requests.get", side_effect=error),
        caplog.at_level(logging.DEBUG),
    ):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/http/sonarr.lan:8989/api?apikey=target-arr-key")
    assert r.get_json() == {"status": False, "error": expected}
    text = r.get_data(as_text=True)
    assert "LEAK" not in text and "target-arr-key" not in text
    assert _logged_probe_failure(caplog, error)


def test_bare_test_route_is_removed():
    app = _build_app()
    rules = [
        rule.rule for rule in app.url_map.iter_rules() if rule.endpoint == "ui.proxy"
    ]
    assert "/test" not in rules
    endpoint, _ = app.url_map.bind("localhost").match("/test", method="GET")
    assert endpoint != "ui.proxy"


def test_legacy_proxy_enforces_tls_verification_for_https(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.10.2544"}
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/https/sonarr.example.com:8989/api?apikey=k")
        assert r.get_json() == {"status": True, "version": "4.0.10.2544", "code": 200}
        called = fake_get.call_args_list[0]
        assert called.kwargs["verify"] is True
        assert called.args[0] == "https://sonarr.example.com:8989/api"


def test_legacy_proxy_brackets_ipv6_literals(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::5", 8989, 0, 0))
        ],
    )
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"version": "4.0.10.2544"}
    with patch("app.ui.requests.get", return_value=resp) as fake_get:
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/http/sonarr.lan:8989/api")
        assert r.get_json()["status"] is True
        called = fake_get.call_args_list[0]
        assert called.args[0] == "http://[2001:db8::5]:8989/api"
        assert called.kwargs["headers"]["Host"] == "sonarr.lan:8989"


def test_legacy_proxy_returns_structured_error_on_upstream_5xx(monkeypatch):
    monkeypatch.setattr("app.config.settings.auth.type", None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_addr("10.0.0.5")])
    resp = MagicMock(status_code=502)
    resp.raise_for_status.side_effect = AssertionError("must not call raise_for_status")
    with patch("app.ui.requests.get", return_value=resp):
        app = _build_app()
        client = app.test_client()
        _login(client)
        r = client.get("/test/http/sonarr.lan:8989/api")
        assert r.status_code == 200
        assert r.get_json() == {
            "status": False,
            "error": "Upstream returned status 502",
            "code": 502,
        }
