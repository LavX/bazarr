from types import SimpleNamespace

from flask import Flask, Response


def _make_secured_app(
    *,
    cookie_secure="auto",
    cors_enabled=False,
    cors_allowed_origins="",
    base_url="",
):
    from app.security_headers import SecurityHeadersMiddleware

    cfg = SimpleNamespace(
        auth=SimpleNamespace(cookie_secure=cookie_secure),
        cors=SimpleNamespace(
            enabled=cors_enabled,
            allowed_origins=cors_allowed_origins,
        ),
    )
    app = Flask(__name__)

    @app.route("/")
    def spa():
        return Response("<html><body>spa</body></html>", mimetype="text/html")

    @app.route("/api/system/status", methods=["GET", "POST"])
    def api_status():
        return {"ok": True}

    @app.route("/api/swaggerui/index.html")
    def swagger_ui():
        return Response("<html><body>swagger</body></html>", mimetype="text/html")

    @app.route("/api/plugins/demo/ui/index.html")
    def plugin_frame():
        resp = Response("<html><body>plugin</body></html>", mimetype="text/html")
        resp.headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; default-src 'none'; frame-ancestors 'self'"
        )
        return resp

    @app.route("/host-421")
    def host_421():
        return Response(
            "<html><body>421</body></html>", status=421, mimetype="text/html"
        )

    app.wsgi_app = SecurityHeadersMiddleware(
        app.wsgi_app, config=cfg, base_url_fn=lambda: base_url
    )
    return app


def test_spa_and_api_emit_baseline_security_and_privacy_headers():
    client = _make_secured_app().test_client()

    spa = client.get("/")
    assert spa.status_code == 200
    assert spa.headers["X-Content-Type-Options"] == "nosniff"
    assert spa.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert (
        spa.headers["Permissions-Policy"] == "camera=(), geolocation=(), microphone=()"
    )
    assert spa.headers["X-Frame-Options"] == "DENY"
    assert spa.headers["Cross-Origin-Opener-Policy"] == "same-origin-allow-popups"
    assert spa.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "Strict-Transport-Security" not in spa.headers

    csp = spa.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "connect-src 'self' https://openrouter.ai" in csp
    assert "img-src 'self' https://image.tmdb.org data: blob:" in csp
    assert "Connection-Allowlist-Report-Only" in spa.headers
    assert "Sec-Fetch-Site" in spa.headers["Vary"]

    api = client.get("/api/system/status")
    assert api.headers["X-Content-Type-Options"] == "nosniff"
    assert api.headers["X-Frame-Options"] == "DENY"
    assert "Content-Security-Policy" not in api.headers


def test_421_host_page_swagger_and_plugin_frames_get_appropriate_csp_and_framing():
    client = _make_secured_app().test_client()

    refused = client.get("/host-421")
    assert refused.status_code == 421
    assert refused.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'none'" in refused.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in refused.headers["Content-Security-Policy"]

    swagger = client.get("/api/swaggerui/index.html")
    assert (
        "script-src 'self' 'unsafe-inline'"
        in swagger.headers["Content-Security-Policy"]
    )

    plugin = client.get("/api/plugins/demo/ui/index.html")
    assert (
        plugin.headers["Content-Security-Policy"]
        == "sandbox allow-scripts; default-src 'none'; frame-ancestors 'self'"
    )
    assert plugin.headers["X-Frame-Options"] == "SAMEORIGIN"


def test_hsts_emitted_only_when_cookie_secure_always_and_https():
    http_client = _make_secured_app(cookie_secure="always").test_client()
    assert (
        "Strict-Transport-Security"
        not in http_client.get("/", base_url="http://bazarr.local").headers
    )
    https_resp = http_client.get("/", base_url="https://bazarr.example")
    assert https_resp.headers["Strict-Transport-Security"] == "max-age=300"

    auto_client = _make_secured_app(cookie_secure="auto").test_client()
    assert (
        "Strict-Transport-Security"
        not in auto_client.get("/", base_url="https://bazarr.example").headers
    )


def test_fetch_metadata_isolation_blocks_cross_site_csrf_while_preserving_api_key_and_navigations():
    client = _make_secured_app().test_client()

    blocked_post = client.post(
        "/api/system/status",
        headers={
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        },
    )
    assert blocked_post.status_code == 403

    api_key_allowed = client.post(
        "/api/system/status",
        headers={
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "X-API-KEY": "automation-token",
        },
    )
    assert api_key_allowed.status_code == 200

    top_level_nav = client.get(
        "/",
        headers={
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        },
    )
    assert top_level_nav.status_code == 200

    same_origin = client.post(
        "/api/system/status",
        headers={
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        },
    )
    assert same_origin.status_code == 200

    cors_client = _make_secured_app(
        cors_enabled=True, cors_allowed_origins="https://dash.example"
    ).test_client()
    cors_allowed = cors_client.post(
        "/api/system/status",
        headers={
            "Origin": "https://dash.example",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        },
    )
    assert cors_allowed.status_code == 200
    assert "Cross-Origin-Resource-Policy" not in cors_allowed.headers


def test_session_cookie_prefixes_for_always_secure_root_and_subpath():
    from app.app import configure_session_cookie

    def _cookie_name(policy, app_root="/"):
        cfg = SimpleNamespace(
            auth=SimpleNamespace(cookie_secure=policy, session_lifetime_days=30)
        )
        app = Flask(__name__)
        app.config["SECRET_KEY"] = "test-secret"
        app.config["APPLICATION_ROOT"] = app_root
        configure_session_cookie(app, cfg)
        return app.session_interface.get_cookie_name(app)

    assert _cookie_name("auto", "/") == "session"
    assert _cookie_name("never", "/") == "session"
    assert _cookie_name("always", "/") == "__Host-session"
    assert _cookie_name("always", "/bazarr") == "__Secure-session"


def test_logout_emits_clear_site_data_header(monkeypatch):
    from api.system.account import SystemAccount
    from app.config import settings

    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"

    monkeypatch.setattr(settings.auth, "type", "form")
    monkeypatch.setattr("api.system.account.revoke_signed_in_sessions", lambda: None)

    resource = SystemAccount()
    with app.test_request_context(
        "/api/system/account", method="POST", data={"action": "logout"}
    ):
        result = resource.post()

    assert result[1] == 204
    assert result[2]["Clear-Site-Data"] == '"cookies", "storage", "cache"'
