# coding=utf-8
"""Tests for core HTTP, UI, Autopulse, Plex OAuth, and TLS group hardening."""

import ssl
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import ui
from app.database import Base, System
from utilities import autopulse_webhook


# ---------------------------------------------------------------------------
# PWA path containment, 404 guard, backup_download, swaggerui_static, select()
# ---------------------------------------------------------------------------


def _make_ui_app(monkeypatch, build_dir, backup_dir=None):
    monkeypatch.setattr(ui, "frontend_build_path", str(build_dir))
    monkeypatch.setattr(
        ui,
        "settings",
        SimpleNamespace(
            auth=SimpleNamespace(type=None, apikey="test-api-key"),
            backup=SimpleNamespace(folder=str(backup_dir or build_dir)),
        ),
    )
    app = Flask(__name__, template_folder=str(build_dir))
    app.config["SECRET_KEY"] = "test-secret"
    app.register_blueprint(ui.ui_bp)
    return app


def test_pwa_asset_missing_returns_404_instead_of_500(monkeypatch, tmp_path):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    app = _make_ui_app(monkeypatch, build_dir)
    client = app.test_client()

    assert client.get("/sw.js").status_code == 404
    assert client.get("/workbox-missing123.js").status_code == 404


def test_pwa_asset_existing_returns_200(monkeypatch, tmp_path):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "sw.js").write_text("// sw", encoding="utf-8")
    (build_dir / "workbox-abc.js").write_text("// wb", encoding="utf-8")
    app = _make_ui_app(monkeypatch, build_dir)
    client = app.test_client()

    resp_sw = client.get("/sw.js")
    assert resp_sw.status_code == 200
    assert resp_sw.get_data(as_text=True) == "// sw"

    resp_wb = client.get("/workbox-abc.js")
    assert resp_wb.status_code == 200
    assert resp_wb.get_data(as_text=True) == "// wb"


def test_pwa_path_traversal_and_symlink_escape_return_403(monkeypatch, tmp_path):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    sibling_dir = tmp_path / "build-evil"
    sibling_dir.mkdir()
    secret = sibling_dir / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    (build_dir / "workbox-link.js").symlink_to(secret)

    app = _make_ui_app(monkeypatch, build_dir)
    with app.test_request_context("/"):
        for bad_path in (
            "workbox-../../../secret.txt",
            "workbox-/../../build-evil/secret.txt",
            "workbox-link.js",
        ):
            with pytest.raises(Exception) as exc_info:
                ui.catch_all(bad_path)
            assert getattr(exc_info.value, "code", None) == 403


def test_backup_download_rejects_subdirectory_and_symlink(monkeypatch, tmp_path):
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    subdir = backup_dir / "nested"
    subdir.mkdir()
    (subdir / "bazarr_backup.zip").write_bytes(b"zip")
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"secret")
    (backup_dir / "link.zip").symlink_to(outside)
    real_backup = backup_dir / "bazarr_backup_v1.zip"
    real_backup.write_bytes(b"ok-zip")

    app = _make_ui_app(monkeypatch, tmp_path, backup_dir=backup_dir)
    with app.test_request_context("/"):
        assert ui.backup_download("nested/bazarr_backup.zip") == ("", 404)
        assert ui.backup_download("nested") == ("", 404)
        assert ui.backup_download("link.zip") == ("", 404)
        assert ui.backup_download("missing.zip") == ("", 404)
        resp = ui.backup_download("bazarr_backup_v1.zip")
        assert resp.status_code == 200
        resp.direct_passthrough = False
        assert resp.get_data() == b"ok-zip"


def test_swaggerui_static_rejects_traversal_and_missing(monkeypatch, tmp_path):
    static_dir = tmp_path / "swagger_static"
    static_dir.mkdir()
    (static_dir / "swagger.css").write_text("body{}", encoding="utf-8")
    outside = tmp_path / "secret.css"
    outside.write_text("nope", encoding="utf-8")
    (static_dir / "link.css").symlink_to(outside)

    monkeypatch.setattr(ui, "swaggerui_static_dir", lambda: str(static_dir))
    app = _make_ui_app(monkeypatch, tmp_path)
    with app.test_request_context("/"):
        assert ui.swaggerui_static("../secret.css") == ("", 404)
        assert ui.swaggerui_static("link.css") == ("", 404)
        assert ui.swaggerui_static("missing.css") == ("", 404)
        resp = ui.swaggerui_static("swagger.css")
        assert resp.status_code == 200


@pytest.mark.parametrize(
    ("updated", "configured", "expected_update", "expected_configured"),
    [
        ("1", "1", True, True),
        ("0", "1", False, True),
        ("1", "0", True, False),
        ("0", "0", False, False),
    ],
)
def test_catch_all_injects_system_updated_and_configured_via_select(
    monkeypatch,
    tmp_path,
    updated,
    configured,
    expected_update,
    expected_configured,
):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "index.html").write_text("ok", encoding="utf-8")

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(System(configured=configured, updated=updated))
    session.commit()

    captured = {}

    def fake_render_template(template_name, **ctx):
        captured.update(ctx)
        return "<html></html>"

    monkeypatch.setattr(ui, "database", session)
    monkeypatch.setattr(ui, "render_template", fake_render_template)
    monkeypatch.setattr(ui, "base_url", "/")
    monkeypatch.setattr(ui, "args", SimpleNamespace(no_update=False))
    app = _make_ui_app(monkeypatch, build_dir)

    resp = app.test_client().get("/")
    session.close()
    engine.dispose()

    assert resp.status_code == 200
    assert captured["BAZARR_SERVER_INJECT"]["hasUpdate"] is expected_update
    assert captured["BAZARR_SERVER_INJECT"]["isConfigured"] is expected_configured


# ---------------------------------------------------------------------------
# Autopulse webhook: mount-point, TOML rewrite, media_path=None, UA fallback
# ---------------------------------------------------------------------------


def test_autopulse_detect_mount_point_difference_handles_leading_slash():
    bazarr_extra = autopulse_webhook._detect_mount_point_difference(
        "/mnt/media/movies", "/media/movies", "movie"
    )
    assert bazarr_extra["detected"] is True
    assert 'rewrite.from = "/mnt/"' in bazarr_extra["trigger_section"]
    assert 'rewrite.to = "/"' in bazarr_extra["trigger_section"]
    assert 'rewrite.from = "/"' in bazarr_extra["target_section"]
    assert 'rewrite.to = "/mnt/"' in bazarr_extra["target_section"]

    plex_extra = autopulse_webhook._detect_mount_point_difference(
        "/media/series", "/data/media/series", "series"
    )
    assert plex_extra["detected"] is True
    assert 'rewrite.from = "/"' in plex_extra["trigger_section"]
    assert 'rewrite.to = "/data/"' in plex_extra["trigger_section"]
    assert 'rewrite.from = "/data/"' in plex_extra["target_section"]
    assert 'rewrite.to = "/"' in plex_extra["target_section"]


def test_autopulse_inject_rewrite_config_flushes_before_next_section_header():
    template = (
        "[triggers.bazarr]\n"
        'type = "bazarr"\n'
        "[targets.plex]\n"
        'type = "plex"\n'
        "[database]\n"
        'type = "sqlite"\n'
    )
    rewrite_config = {
        "trigger_section": '\nrewrite.from = "/mnt/"\nrewrite.to = "/"',
        "target_section": '\nrewrite.from = "/"\nrewrite.to = "/mnt/"',
    }

    rendered = autopulse_webhook._inject_rewrite_config(template, rewrite_config)
    lines = rendered.splitlines()

    bazarr_idx = lines.index("[triggers.bazarr]")
    plex_idx = lines.index("[targets.plex]")
    db_idx = lines.index("[database]")

    assert 'rewrite.from = "/mnt/"' in lines[bazarr_idx + 1 : plex_idx]
    assert 'rewrite.to = "/"' in lines[bazarr_idx + 1 : plex_idx]
    assert 'rewrite.from = "/"' in lines[plex_idx + 1 : db_idx]
    assert 'rewrite.to = "/mnt/"' in lines[plex_idx + 1 : db_idx]


def test_autopulse_call_external_webhook_guards_none_media_path_and_uses_bazarr_plus_ua(
    monkeypatch,
):
    monkeypatch.delenv("SZ_USER_AGENT", raising=False)
    monkeypatch.setattr(
        autopulse_webhook,
        "settings",
        SimpleNamespace(
            general=SimpleNamespace(
                use_external_webhook=True,
                external_webhook_url="http://autopulse:2875/triggers/bazarr",
                external_webhook_username="",
                external_webhook_password="",
            )
        ),
    )
    captured = {}

    def fake_request(url, auth, headers):
        captured["url"] = url
        captured["headers"] = headers
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(autopulse_webhook, "_make_webhook_request", fake_request)

    autopulse_webhook.call_external_webhook(None, None, "en", "episode")

    assert captured["url"] == "http://autopulse:2875/triggers/bazarr?path="
    assert captured["headers"]["User-Agent"] == "Bazarr+"


def test_autopulse_template_and_test_connection_use_bazarr_plus_ua_fallback(
    monkeypatch,
):
    monkeypatch.delenv("SZ_USER_AGENT", raising=False)
    monkeypatch.setattr(
        autopulse_webhook,
        "settings",
        SimpleNamespace(
            general=SimpleNamespace(
                use_external_webhook=True,
                external_webhook_url="http://autopulse:2875/triggers/bazarr",
                external_webhook_username="",
                external_webhook_password="",
            )
        ),
    )
    template_headers = {}

    def fake_autopulse_request(url, params=None, auth=None, headers=None):
        template_headers.update(headers or {})
        return SimpleNamespace(status_code=200, json=lambda: {"config": ""})

    monkeypatch.setattr(
        autopulse_webhook, "_make_autopulse_request", fake_autopulse_request
    )
    autopulse_webhook._get_autopulse_template()
    assert template_headers["User-Agent"] == "Bazarr+"

    test_headers = {}

    def fake_get(url, auth=None, headers=None, timeout=None, verify=None):
        test_headers.update(headers or {})
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(autopulse_webhook.requests, "get", fake_get)
    ok, _msg = autopulse_webhook.test_external_webhook_connection()
    assert ok is True
    assert test_headers["User-Agent"] == "Bazarr+"


# ---------------------------------------------------------------------------
# PlexPinCheck PlexAuthError handling
# ---------------------------------------------------------------------------


def test_plex_pin_check_returns_410_for_unknown_pin(monkeypatch):
    from api.plex import oauth

    app = Flask(__name__)
    with (
        app.test_request_context("/api/plex/oauth/pin/missing/check"),
        patch.object(oauth.requests, "get") as plex_get,
    ):
        body, status = oauth.PlexPinCheck.get.__wrapped__(
            oauth.PlexPinCheck(), "missing"
        )

    assert status == 410
    assert body["code"] == "PIN_EXPIRED"
    plex_get.assert_not_called()


def test_plex_pin_check_returns_410_when_plex_returns_404(monkeypatch):
    from api.plex import oauth

    oauth.pin_cache.set(
        "pin-404",
        {"code": "ABCD", "client_id": "cid", "state_token": "state-ok"},
    )
    app = Flask(__name__)
    try:
        with (
            app.test_request_context(
                "/api/plex/oauth/pin/pin-404/check?state=state-ok"
            ),
            patch.object(
                oauth.requests,
                "get",
                return_value=Mock(status_code=404),
            ),
        ):
            body, status = oauth.PlexPinCheck.get.__wrapped__(
                oauth.PlexPinCheck(), "pin-404"
            )
    finally:
        oauth.pin_cache.delete("pin-404")

    assert status == 410
    assert body["code"] == "PIN_EXPIRED"
    assert oauth.pin_cache.get("pin-404") is None


def test_plex_pin_check_returns_401_on_invalid_token_error(monkeypatch):
    from api.plex import oauth
    from api.plex.exceptions import InvalidTokenError

    oauth.pin_cache.set(
        "pin-bad-tok",
        {"code": "ABCD", "client_id": "cid", "state_token": "state-ok"},
    )
    ok_resp = Mock(status_code=200)
    ok_resp.raise_for_status.return_value = None
    ok_resp.json.return_value = {"authToken": "bad-token"}

    app = Flask(__name__)
    try:
        with (
            app.test_request_context(
                "/api/plex/oauth/pin/pin-bad-tok/check?state=state-ok"
            ),
            patch.object(oauth.requests, "get", return_value=ok_resp),
            patch.object(
                oauth,
                "validate_plex_token",
                side_effect=InvalidTokenError("Token rejected"),
            ),
        ):
            body, status = oauth.PlexPinCheck.get.__wrapped__(
                oauth.PlexPinCheck(), "pin-bad-tok"
            )
    finally:
        oauth.pin_cache.delete("pin-bad-tok")

    assert status == 401
    assert body["code"] == "INVALID_TOKEN"
    assert body["error"] == "Token rejected"


# ---------------------------------------------------------------------------
# RetryingCFSession TLS supported groups check
# ---------------------------------------------------------------------------


def _supported_groups(context):
    outgoing = ssl.MemoryBIO()
    client = context.wrap_bio(
        ssl.MemoryBIO(), outgoing, server_hostname="provider.example"
    )
    with pytest.raises(ssl.SSLWantReadError):
        client.do_handshake()

    hello = BytesIO(outgoing.read())
    hello.seek(5 + 4 + 2 + 32)  # Record/handshake headers, legacy version, random.

    def vector(stream, length_bytes):
        size = int.from_bytes(stream.read(length_bytes), "big")
        return stream.read(size)

    vector(hello, 1)  # Session ID
    vector(hello, 2)  # Cipher suites
    vector(hello, 1)  # Compression methods
    extensions = BytesIO(vector(hello, 2))
    while extension_type := extensions.read(2):
        data = vector(extensions, 2)
        if extension_type == b"\x00\x0a":
            return vector(BytesIO(data), 2)
    pytest.fail("ClientHello has no supported_groups extension")


def test_retrying_cf_session_offers_default_tls_supported_groups():
    from subliminal_patch.http import RetryingCFSession

    expected = _supported_groups(ssl.create_default_context())
    with RetryingCFSession() as session:
        adapter = session.get_adapter("https://provider.example")
        assert _supported_groups(adapter.ssl_context) == expected
