# coding=utf-8
"""Application-level enforcement, 401/403 contract, and route completeness tests."""

from __future__ import annotations

import logging
from datetime import datetime

import pytest
import sqlalchemy as sa


def _seed_user(session, *, role_slug: str, username: str, api_key: str) -> int:
    from app.auth.keys import encrypt_key, hash_key, key_prefix, normalize_username
    from app.database import TableRoles, TableUsers

    role_id = session.execute(
        sa.select(TableRoles.id).where(TableRoles.slug == role_slug)
    ).scalar_one()
    now = datetime.now()
    session.execute(
        sa.insert(TableUsers).values(
            username=username,
            username_key=normalize_username(username),
            password_hash="",
            api_key_hash=hash_key(api_key),
            api_key_enc=encrypt_key(api_key),
            api_key_prefix=key_prefix(api_key),
            role_id=int(role_id),
            enabled=1,
            is_bootstrap=0,
            auth_epoch=1,
            created_at=now,
            updated_at=now,
        )
    )
    session.flush()
    return int(
        session.execute(
            sa.select(TableUsers.id).where(
                TableUsers.username_key == normalize_username(username)
            )
        ).scalar_one()
    )


@pytest.fixture
def full_app(schema_session, bootstrap_admin, monkeypatch, tmp_path):
    """Build the Flask application the same way bazarr/app/server.py does."""
    from api import api_bp
    from app import app as app_module, config as config_module, ui as ui_module
    from app.database import database as global_db
    from compat import register as register_compat

    monkeypatch.setattr(config_module.settings.auth, "type", "form")
    monkeypatch.setattr(ui_module.ui_bp, "template_folder", str(tmp_path))
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")

    flask_app = app_module.create_app()
    flask_app.template_folder = str(tmp_path)
    register_compat(flask_app, base_url="")
    flask_app.register_blueprint(api_bp, url_prefix="/api")
    flask_app.register_blueprint(ui_module.ui_bp, url_prefix="/")

    _, admin_key = bootstrap_admin
    searcher_key = "11111111222222223333333344444444"
    librarian_key = "55555555666666667777777788888888"
    _seed_user(
        schema_session, role_slug="searcher", username="searcher1", api_key=searcher_key
    )
    _seed_user(
        schema_session,
        role_slug="librarian",
        username="librarian1",
        api_key=librarian_key,
    )

    try:
        yield flask_app, admin_key, searcher_key, librarian_key
    finally:
        global_db.remove()


def test_every_registered_route_is_classified(full_app):
    from app.auth.enforce import (
        EXCLUDED_ENDPOINTS,
        EXCLUDED_ENDPOINT_PREFIXES,
        is_excluded_endpoint,
    )
    from app.authz import classify

    flask_app, _, _, _ = full_app
    excluded_seen: list[tuple[str, str]] = []
    unclassified: list[tuple[str, str, str]] = []

    for rule in flask_app.url_map.iter_rules():
        endpoint = rule.endpoint
        if is_excluded_endpoint(endpoint):
            excluded_seen.append((endpoint, rule.rule))
            continue
        for method in sorted(rule.methods or ()):
            if method in ("HEAD", "OPTIONS"):
                continue
            if classify(method, endpoint, rule.rule) is None:
                unclassified.append((method, endpoint, rule.rule))

    # Print explicit exclusions so a green run never hides ungoverned surfaces.
    assert EXCLUDED_ENDPOINTS == frozenset({"front_refusal_notice"})
    assert EXCLUDED_ENDPOINT_PREFIXES == ("compat.", "compat_stub.")
    assert excluded_seen, "Expected compat and supervisor exclusions to be present"
    assert unclassified == [], f"Unclassified routes found: {unclassified}"


def test_enforcement_401_403_and_settings_contracts(full_app, monkeypatch, caplog):
    flask_app, admin_key, searcher_key, librarian_key = full_app
    client = flask_app.test_client()
    host = {"Host": "localhost:6767"}

    # Public route works without credentials.
    assert client.get("/api/system/ping", headers=host).status_code == 200

    # Unauthenticated request to protected route returns 401 with documented shape.
    resp = client.get("/api/series", headers=host)
    assert resp.status_code == 401
    assert resp.json == {
        "message": "Authentication required",
        "reason": "unauthenticated",
        "permission": None,
    }

    # Wrong key still returns 401.
    resp = client.get("/api/series", headers={**host, "X-API-KEY": "bogus-key"})
    assert resp.status_code == 401
    assert resp.json["reason"] == "unauthenticated"
    assert resp.json["permission"] is None

    # Searcher: 403 naming library.read on /api/series, 200 on Discover metadata status,
    # 403 naming admin on settings, 200 on authenticated languages endpoint.
    searcher_headers = {**host, "X-API-KEY": searcher_key}
    resp = client.get("/api/series", headers=searcher_headers)
    assert resp.status_code == 403
    assert resp.json["reason"] == "forbidden"
    assert resp.json["permission"] == "library.read"

    resp = client.get("/api/discover/metadata/status", headers=searcher_headers)
    assert resp.status_code == 200

    resp = client.get("/api/system/settings", headers=searcher_headers)
    assert resp.status_code == 403
    assert resp.json["reason"] == "forbidden"
    assert resp.json["permission"] == "admin"

    resp = client.get("/api/system/languages/profiles", headers=searcher_headers)
    assert resp.status_code == 200

    # Librarian: 403 naming admin on settings and /test proxy.
    librarian_headers = {**host, "X-API-KEY": librarian_key}
    resp = client.get("/api/system/settings", headers=librarian_headers)
    assert resp.status_code == 403
    assert resp.json["permission"] == "admin"

    resp = client.get("/test/sonarr", headers=librarian_headers)
    assert resp.status_code == 403
    assert resp.json["permission"] == "admin"

    # Admin: 200 on settings, body contains no auth section.
    admin_headers = {**host, "X-API-KEY": admin_key}
    resp = client.get("/api/system/settings", headers=admin_headers)
    assert resp.status_code == 200
    assert "auth" not in resp.json

    # Settings POST rejects auth.username, auth.password, auth.apikey with 400.
    for key in (
        "settings-auth-username",
        "settings-auth-password",
        "settings-auth-apikey",
    ):
        resp = client.post(
            "/api/system/settings",
            data={key: "anything"},
            headers=admin_headers,
        )
        assert resp.status_code == 400
        assert "Settings > Users" in resp.get_data(as_text=True)


def test_unclassified_route_is_refused_with_403_and_error_log(full_app, caplog):
    flask_app, admin_key, _, _ = full_app

    @flask_app.route("/api/unclassified-secret-endpoint")
    def _unclassified():
        return {"leak": True}

    client = flask_app.test_client()
    admin_headers = {"Host": "localhost:6767", "X-API-KEY": admin_key}

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="app.auth.enforce"):
        resp = client.get("/api/unclassified-secret-endpoint", headers=admin_headers)
    assert resp.status_code == 403
    assert resp.json["reason"] == "forbidden"
    assert resp.json["permission"] is None
    assert any("Unclassified route refused" in r.getMessage() for r in caplog.records)


def test_mutating_settings_base_url_before_restart_keeps_mounted_routes_authorized(
    monkeypatch,
):
    """Editing settings.general.base_url before a restart must not lock admins
    out of routes that Flask mounted under the boot-time app.config.base_url."""
    from flask import Flask

    from app import config as app_config
    from app.auth.enforce import enforce_request_authz
    from auth_test_helpers import seed_bootstrap_admin

    monkeypatch.setattr(app_config, "base_url", "/bazarr")
    monkeypatch.setattr(app_config.settings.general, "base_url", "")
    monkeypatch.setattr(app_config.settings.auth, "type", None)

    admin_key = "a" * 32
    seed_bootstrap_admin(None, monkeypatch, api_key=admin_key)

    flask_app = Flask(__name__)
    flask_app.before_request(enforce_request_authz)

    @flask_app.route("/bazarr/api/system", methods=["POST"])
    def system_restart():
        return {"ok": True}, 200

    client = flask_app.test_client()
    resp = client.post("/bazarr/api/system", headers={"X-API-KEY": admin_key})
    assert resp.status_code == 200


def test_browser_auth_endpoint_rejects_explicit_wrong_api_key_under_no_login(
    monkeypatch,
):
    """An explicit invalid X-API-KEY must return 401 even on browser-auth
    endpoints when settings.auth.type is None, rather than falling back to
    the implicit bootstrap admin."""
    from flask import Flask

    from app import config as app_config
    from app.auth.enforce import enforce_request_authz
    from auth_test_helpers import seed_bootstrap_admin

    monkeypatch.setattr(app_config.settings.auth, "type", None)
    admin_key = "b" * 32
    seed_bootstrap_admin(None, monkeypatch, api_key=admin_key)

    flask_app = Flask(__name__)
    flask_app.before_request(enforce_request_authz)

    @flask_app.route("/api/swagger.json", endpoint="api.specs")
    def specs():
        return {"swagger": "2.0"}, 200

    client = flask_app.test_client()
    bad_header = client.get("/api/swagger.json", headers={"X-API-KEY": "wrong-key"})
    assert bad_header.status_code == 401
    assert bad_header.json["reason"] == "unauthenticated"

    bad_query = client.get("/api/swagger.json?apikey=wrong-key")
    assert bad_query.status_code == 401
    assert bad_query.json["reason"] == "unauthenticated"

    # Normal browser navigation without an explicit API key keeps implicit auth.
    browser = client.get("/api/swagger.json")
    assert browser.status_code == 200
