# coding=utf-8
"""Tests for CIDR/list trusted_proxy header handling and Socket.IO scheme-mismatch monitoring."""

import http.client
import json
import threading

import pytest
from flask import Flask
from waitress.server import create_server

from api import api_bp
from api.system import settings as settings_api
from app import app as app_module
from app import config
from app.host_policy import (
    normalize_trusted_proxy,
    parse_proxy_address,
    parse_trusted_proxies,
    peer_is_trusted_proxy,
    trusted_proxy_error,
)
from app.proxy_headers import ForwardedHeadersMiddleware, apply_forwarded_headers
from app.proxy_monitor import (
    ProxySchemeMonitorMiddleware,
    is_scheme_mismatch,
    reset_scheme_mismatch_count,
    scheme_mismatch_count,
)
from utilities import health as health_module

LOOPBACK = "127.0.0.1"
HANDSHAKE = "/api/socket.io/?EIO=4&transport=polling"


def _make_environ(
    peer: str,
    headers: dict[str, str] | None = None,
    *,
    scheme: str = "http",
    host: str = "127.0.0.1:6767",
) -> dict[str, str]:
    environ = {
        "REMOTE_ADDR": peer,
        "wsgi.url_scheme": scheme,
        "HTTP_HOST": host,
        "SERVER_NAME": "127.0.0.1",
        "SERVER_PORT": "6767",
    }
    for name, value in (headers or {}).items():
        environ["HTTP_" + name.upper().replace("-", "_")] = value
    return environ


def _apply(
    peer: str,
    trusted: str | list[str] | None,
    headers: dict[str, str] | None = None,
    *,
    host: str = "127.0.0.1:6767",
) -> dict[str, str]:
    environ = _make_environ(peer, headers, host=host)
    apply_forwarded_headers(environ, trusted)
    return environ


# ---------------------------------------------------------------------------
# Validation and parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "has_error"),
    [
        ("", False),
        ("   ", False),
        ("*", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("172.17.0.0/16", False),
        ("192.168.1.5/24", False),
        ("127.0.0.1, 172.17.0.0/16, ::1", False),
        ("2001:db8::/32, 10.0.0.0/8", False),
        (["127.0.0.1", "172.17.0.0/16"], False),
        ("10.0.0.0/33", True),
        ("bazarr.example.com", True),
        ("172.17.0.0/16, caddy.internal", True),
        ("not-an-ip", True),
    ],
)
def test_trusted_proxy_error(value, has_error):
    assert (trusted_proxy_error(value) is not None) is has_error


def test_parse_proxy_address_normalizes_ipv4_mapped_and_brackets():
    assert str(parse_proxy_address("::ffff:10.0.0.5")) == "10.0.0.5"
    assert str(parse_proxy_address("[::1]")) == "::1"
    assert parse_proxy_address("not-an-ip") is None
    assert parse_proxy_address("") is None


def test_parse_trusted_proxies_handles_invalid_entries_and_mapped_ipv6(caplog):
    with caplog.at_level("ERROR"):
        trust_any, networks = parse_trusted_proxies(
            "127.0.0.1, ::ffff:10.0.0.2, bogus.host, 172.17.0.0/16"
        )
    assert trust_any is False
    assert len(networks) == 3
    assert "Ignoring invalid general.trusted_proxy entry" in caplog.text
    assert "bogus.host" not in caplog.text
    assert peer_is_trusted_proxy("10.0.0.2", "::ffff:10.0.0.2") is True
    assert normalize_trusted_proxy("127.0.0.1, 127.0.0.1, 172.17.0.0/16") == (
        "127.0.0.1,172.17.0.0/16"
    )
    assert normalize_trusted_proxy(" , ") == ""


# ---------------------------------------------------------------------------
# Forwarded header application and untrusted header stripping
# ---------------------------------------------------------------------------


def test_empty_trusted_proxy_trusts_nothing_and_strips_all_headers():
    environ = _apply(
        "127.0.0.1",
        "",
        {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "bazarr.example.com",
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Port": "443",
            "Forwarded": "proto=https;host=bazarr.example.com",
        },
    )
    assert environ["wsgi.url_scheme"] == "http"
    assert environ["HTTP_HOST"] == "127.0.0.1:6767"
    assert environ["REMOTE_ADDR"] == "127.0.0.1"
    for header in (
        "HTTP_X_FORWARDED_PROTO",
        "HTTP_X_FORWARDED_HOST",
        "HTTP_X_FORWARDED_FOR",
        "HTTP_X_FORWARDED_PORT",
        "HTTP_FORWARDED",
    ):
        assert header not in environ


def test_trusted_cidr_applies_proto_host_and_client_and_strips_unused():
    environ = _apply(
        "172.17.0.5",
        "127.0.0.1,172.17.0.0/16,::1",
        {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "bazarr.example.com:8443",
            "X-Forwarded-For": "198.51.100.7",
            "X-Forwarded-Port": "8443",
            "Forwarded": "proto=https",
        },
    )
    assert environ["wsgi.url_scheme"] == "https"
    assert environ["HTTP_X_FORWARDED_PROTO"] == "https"
    assert environ["HTTP_HOST"] == "bazarr.example.com:8443"
    assert environ["HTTP_X_FORWARDED_HOST"] == "bazarr.example.com:8443"
    assert environ["SERVER_NAME"] == "bazarr.example.com"
    assert environ["SERVER_PORT"] == "8443"
    assert environ["REMOTE_ADDR"] == "198.51.100.7"
    assert "HTTP_X_FORWARDED_PORT" not in environ
    assert "HTTP_FORWARDED" not in environ


def test_peer_outside_cidr_has_all_forwarded_headers_stripped():
    environ = _apply(
        "172.32.0.1",
        "127.0.0.1,172.16.0.0/12",
        {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "attacker.example.com",
            "X-Forwarded-For": "198.51.100.7",
        },
    )
    assert environ["wsgi.url_scheme"] == "http"
    assert environ["HTTP_HOST"] == "127.0.0.1:6767"
    assert environ["REMOTE_ADDR"] == "172.32.0.1"
    assert "HTTP_X_FORWARDED_PROTO" not in environ
    assert "HTTP_X_FORWARDED_HOST" not in environ
    assert "HTTP_X_FORWARDED_FOR" not in environ


def test_ipv6_and_ipv4_mapped_peers_match_configured_networks():
    v6 = _apply(
        "::1",
        "127.0.0.1,::1",
        {"X-Forwarded-Proto": "https", "X-Forwarded-For": "2001:db8::9"},
    )
    assert v6["wsgi.url_scheme"] == "https"
    assert v6["REMOTE_ADDR"] == "2001:db8::9"

    mapped = _apply(
        "::ffff:10.0.0.4",
        "10.0.0.0/8",
        {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.7"},
    )
    assert mapped["wsgi.url_scheme"] == "https"
    assert mapped["REMOTE_ADDR"] == "198.51.100.7"


def test_proxy_chain_picks_rightmost_untrusted_hop():
    # Supervisor (127.0.0.1) behind Docker proxy (172.17.0.2): client is 203.0.113.4
    environ = _apply(
        "127.0.0.1",
        "127.0.0.1,172.17.0.0/16",
        {"X-Forwarded-For": "1.2.3.4, 203.0.113.4, 172.17.0.2"},
    )
    assert environ["REMOTE_ADDR"] == "203.0.113.4"


def test_proxy_chain_all_trusted_hops_uses_leftmost():
    environ = _apply(
        "10.0.0.1",
        "10.0.0.0/8",
        {"X-Forwarded-For": "10.0.0.9, 10.0.0.5"},
    )
    assert environ["REMOTE_ADDR"] == "10.0.0.9"


def test_malformed_rightmost_forwarded_for_keeps_peer():
    environ = _apply(
        "10.0.0.1",
        "10.0.0.0/8",
        {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.7, garbage"},
    )
    assert environ["wsgi.url_scheme"] == "https"
    assert environ["REMOTE_ADDR"] == "10.0.0.1"


def test_wildcard_trusts_any_peer():
    environ = _apply(
        "203.0.113.5",
        "*",
        {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "bazarr.example.com",
            "X-Forwarded-For": "198.51.100.7",
        },
    )
    assert environ["wsgi.url_scheme"] == "https"
    assert environ["HTTP_HOST"] == "bazarr.example.com"
    assert environ["REMOTE_ADDR"] == "198.51.100.7"


@pytest.mark.parametrize(
    ("proto", "expected_scheme", "header_kept"),
    [
        ("https", "https", True),
        ("HTTP, HTTPS", "https", True),
        ('"https"', "https", True),
        ("javascript", "http", False),
        ("", "http", False),
    ],
)
def test_forwarded_proto_validation(proto, expected_scheme, header_kept):
    environ = _apply("10.0.0.1", "10.0.0.0/8", {"X-Forwarded-Proto": proto})
    assert environ["wsgi.url_scheme"] == expected_scheme
    assert ("HTTP_X_FORWARDED_PROTO" in environ) is header_kept


def test_forwarded_host_handles_ipv6_literal_and_comma_chain():
    environ = _apply(
        "10.0.0.1",
        "10.0.0.0/8",
        {"X-Forwarded-Host": "inner.local, [2001:db8::1]"},
    )
    assert environ["HTTP_HOST"] == "[2001:db8::1]"
    assert environ["SERVER_NAME"] == "[2001:db8::1]"

    empty_host = _apply("10.0.0.1", "10.0.0.0/8", {"X-Forwarded-Host": " , "})
    assert empty_host["HTTP_HOST"] == "127.0.0.1:6767"
    assert "HTTP_X_FORWARDED_HOST" not in empty_host


# ---------------------------------------------------------------------------
# Live reload without restart
# ---------------------------------------------------------------------------


def test_forwarded_headers_middleware_reloads_trusted_proxies_live():
    current = {"value": "10.0.0.0/8"}

    def echo(environ, start_response):
        start_response("200 OK", [])
        return [
            json.dumps(
                {
                    "scheme": environ["wsgi.url_scheme"],
                    "remote_addr": environ["REMOTE_ADDR"],
                }
            ).encode()
        ]

    mw = ForwardedHeadersMiddleware(echo, lambda: current["value"])

    first = json.loads(
        b"".join(
            mw(
                _make_environ(
                    "172.17.0.5",
                    {"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"},
                ),
                lambda *_: None,
            )
        )
    )
    assert first == {"scheme": "http", "remote_addr": "172.17.0.5"}

    # Update live without recreating the middleware.
    current["value"] = "10.0.0.0/8,172.17.0.0/16"
    second = json.loads(
        b"".join(
            mw(
                _make_environ(
                    "172.17.0.5",
                    {"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"},
                ),
                lambda *_: None,
            )
        )
    )
    assert second == {"scheme": "https", "remote_addr": "203.0.113.9"}


# ---------------------------------------------------------------------------
# ProxySchemeMonitorMiddleware and health check integration
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_scheme_mismatches():
    reset_scheme_mismatch_count()
    yield
    reset_scheme_mismatch_count()


def _socket_environ(
    origin: str | None,
    host: str = "bazarr.example.com",
    scheme: str = "http",
    path: str = "/api/socket.io/",
) -> dict[str, str]:
    environ = {"PATH_INFO": path, "HTTP_HOST": host, "wsgi.url_scheme": scheme}
    if origin is not None:
        environ["HTTP_ORIGIN"] = origin
    return environ


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        (_socket_environ("https://bazarr.example.com"), True),
        (
            _socket_environ("https://BAZARR.example.com", host="bazarr.example.com"),
            True,
        ),
        (_socket_environ("https://bazarr.example.com", scheme="https"), False),
        (_socket_environ("http://bazarr.example.com", scheme="http"), False),
        (_socket_environ(None), False),
        (_socket_environ("https://other.example.com"), False),
        (_socket_environ("null"), False),
        (_socket_environ("https://[::1"), False),
        (_socket_environ("https://[::1]:badport"), False),
        (
            _socket_environ("https://bazarr.example.com", path="/api/system/status"),
            False,
        ),
    ],
)
def test_is_scheme_mismatch(environ, expected):
    assert is_scheme_mismatch(environ) is expected


def test_scheme_monitor_ignores_malformed_origin_without_raising():
    called = []

    def inner(environ, start_response):
        called.append(environ["HTTP_ORIGIN"])
        return [b"ok"]

    middleware = ProxySchemeMonitorMiddleware(inner)
    result = list(middleware(_socket_environ("https://[::1"), lambda *_: None))

    assert result == [b"ok"]
    assert called == ["https://[::1"]
    assert scheme_mismatch_count() == 0


def test_scheme_monitor_counts_mismatches_and_surfaces_in_health():
    middleware = ProxySchemeMonitorMiddleware(lambda environ, start_response: [b"ok"])
    for _ in range(2):
        middleware(_socket_environ("https://bazarr.example.com"), lambda *_: None)
    middleware(
        _socket_environ("https://bazarr.example.com", scheme="https"),
        lambda *_: None,
    )
    middleware(
        _socket_environ("https://bazarr.example.com", path="/api/system/health"),
        lambda *_: None,
    )

    assert scheme_mismatch_count() == 2
    issues = health_module._proxy_scheme_issues()
    assert len(issues) == 1
    assert issues[0]["object"] == "Reverse proxy scheme not applied"
    assert "2 Socket.IO connection(s)" in issues[0]["issue"]
    assert "Trusted Proxy" in issues[0]["issue"]

    reset_scheme_mismatch_count()
    assert health_module._proxy_scheme_issues() == []


# ---------------------------------------------------------------------------
# Settings API validation and live mismatch reset
# ---------------------------------------------------------------------------


def test_settings_endpoint_validates_trusted_proxy_and_resets_mismatches(monkeypatch):
    api_key = "trusted-proxy-settings-test-key"
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=api_key)
    monkeypatch.setitem(config.settings.auth, "type", None)

    saved: list[dict] = []
    monkeypatch.setattr(
        settings_api,
        "save_settings",
        lambda pairs: saved.append({k: list(v) for k, v in pairs}),
    )
    monkeypatch.setattr(settings_api, "event_stream", lambda *_, **__: None)
    monkeypatch.setattr(settings_api, "_write_settings_rows", lambda *_, **__: None)

    flask_app = Flask(__name__)
    flask_app.config["SECRET_KEY"] = "test-secret"
    flask_app.register_blueprint(api_bp)
    client = flask_app.test_client()

    # Invalid entry rejected before save_settings runs.
    bad = client.post(
        "/api/system/settings",
        data={"settings-general-trusted_proxy": "172.17.0.0/16, caddy.internal"},
        headers={"X-API-KEY": api_key},
    )
    assert bad.status_code == 400
    assert "caddy.internal" in bad.get_data(as_text=True)
    assert saved == []

    # Simulate an existing mismatch, then save a valid CIDR list.
    ProxySchemeMonitorMiddleware(lambda env, sr: [b""])(
        _socket_environ("https://bazarr.example.com"), lambda *_: None
    )
    assert scheme_mismatch_count() == 1

    good = client.post(
        "/api/system/settings",
        data={"settings-general-trusted_proxy": "127.0.0.1, 172.17.0.0/16, ::1"},
        headers={"X-API-KEY": api_key},
    )
    assert good.status_code == 204
    assert len(saved) == 1
    assert scheme_mismatch_count() == 0


# ---------------------------------------------------------------------------
# Real Waitress + Bazarr+ WSGI stack + Socket.IO handshake
# ---------------------------------------------------------------------------


def _serve(server) -> None:
    try:
        server.run()
    except OSError:
        pass


@pytest.fixture
def start_waitress():
    running = []

    def start(wsgi_app):
        server = create_server(
            wsgi_app,
            host=LOOPBACK,
            port=0,
            threads=4,
            **app_module.waitress_server_options(),
        )
        thread = threading.Thread(target=_serve, args=(server,), daemon=True)
        thread.start()
        running.append((server, thread))
        return server.effective_port

    yield start

    for server, thread in running:
        server.close()
        thread.join(timeout=5)


def _send_http(port: int, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_waitress_socketio_handshake_live_cidr_and_scheme_monitor(
    monkeypatch, start_waitress
):
    from app.database import database

    socketio = app_module.socketio
    for name in ("server", "sockio_mw", "async_mode"):
        monkeypatch.setattr(
            socketio, name, getattr(socketio, name, None), raising=False
        )
    monkeypatch.setattr(socketio, "server_options", dict(socketio.server_options))

    database.close()
    flask_app = app_module.create_app()
    port = start_waitress(flask_app)

    headers = {
        "Host": "localhost",
        "Origin": "https://localhost",
        "X-Forwarded-Proto": "https",
    }

    # Matching CIDR accepts HTTPS handshake with no scheme mismatch.
    monkeypatch.setattr(config.settings.general, "trusted_proxy", "127.0.0.0/8")
    status, _ = _send_http(port, HANDSHAKE, headers)
    assert status == 200
    assert scheme_mismatch_count() == 0

    # Non-matching CIDR strips X-Forwarded-Proto, refuses handshake, increments health counter (live!).
    monkeypatch.setattr(config.settings.general, "trusted_proxy", "10.255.255.0/24")
    status, _ = _send_http(port, HANDSHAKE, headers)
    assert status == 400
    assert scheme_mismatch_count() == 1

    # Empty trusted_proxy also trusts nothing and refuses handshake (Bazarr+ policy).
    monkeypatch.setattr(config.settings.general, "trusted_proxy", "")
    status, _ = _send_http(port, HANDSHAKE, headers)
    assert status == 400
    assert scheme_mismatch_count() == 2

    # Updating back to wildcard works immediately without restart.
    monkeypatch.setattr(config.settings.general, "trusted_proxy", "*")
    status, _ = _send_http(port, HANDSHAKE, headers)
    assert status == 200
    assert scheme_mismatch_count() == 2


# ---------------------------------------------------------------------------
# Supervisor CIDR host_check_decision + X-Forwarded-For chaining
# ---------------------------------------------------------------------------


def test_supervisor_host_check_decision_supports_cidrs_and_lists():
    import importlib.util
    from pathlib import Path

    sup_path = Path(__file__).resolve().parents[2] / "docker" / "supervisor.py"
    spec = importlib.util.spec_from_file_location("test_supervisor_cidr", sup_path)
    assert spec is not None and spec.loader is not None
    sup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sup)

    # Peer inside CIDR may supply X-Forwarded-Host (both Host and X-Forwarded-Host checked).
    assert sup.host_check_decision(
        request_host="localhost:6767",
        remote="172.17.0.4",
        forwarded_host="attacker.example.com",
        auth_type=None,
        trusted_proxy="127.0.0.1,172.17.0.0/16",
        allowed_hosts=[],
    ) == (False, ["attacker.example.com"])

    # Peer outside CIDR has X-Forwarded-Host ignored.
    assert sup.host_check_decision(
        request_host="localhost:6767",
        remote="192.168.1.9",
        forwarded_host="attacker.example.com",
        auth_type=None,
        trusted_proxy="127.0.0.1,172.17.0.0/16",
        allowed_hosts=[],
    ) == (True, [])


def test_health_endpoint_reports_scheme_mismatch_issue(monkeypatch):
    api_key = "health-scheme-mismatch-key"
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=api_key)
    monkeypatch.setitem(config.settings.auth, "type", None)

    ProxySchemeMonitorMiddleware(lambda env, sr: [b""])(
        _socket_environ("https://bazarr.example.com"), lambda *_: None
    )

    from api.system import health as health_api

    monkeypatch.setattr(
        health_api,
        "get_health_issues",
        health_module._proxy_scheme_issues,
    )

    flask_app = Flask(__name__)
    flask_app.config["SECRET_KEY"] = "test-secret"
    flask_app.register_blueprint(api_bp)
    client = flask_app.test_client()

    response = client.get("/api/system/health", headers={"X-API-KEY": api_key})
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert len(data) == 1
    assert data[0]["object"] == "Reverse proxy scheme not applied"
    assert "1 Socket.IO connection(s)" in data[0]["issue"]
