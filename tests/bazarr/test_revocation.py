# coding=utf-8
"""Tests for per-user revocation across sessions, API keys, and role edits."""

from __future__ import annotations

import json
import re

from sqlalchemy import select

from app.auth import store as auth_store
from app.auth.ratelimit import login_rate_limiter
from app.database import TableRoles
from auth_test_helpers import seed_bootstrap_admin

_INJECT_RE = re.compile(
    r'<script[^>]+id="bazarr-server-inject"[^>]*>(.*?)</script>', re.DOTALL
)


def _extract_inject(html: str) -> dict:
    match = _INJECT_RE.search(html)
    assert match is not None
    return json.loads(match.group(1))


def _build_app(monkeypatch, tmp_path):
    from api import api_bp
    from app import app as app_module
    from app import config as config_module
    from app import host_allowlist, ui as ui_module
    from app.database import database as shared_database
    from compat import register as register_compat

    build_dir = tmp_path / "frontend_build"
    build_dir.mkdir(exist_ok=True)
    (build_dir / "index.html").write_text(
        '<script id="bazarr-server-inject" type="application/json">'
        "{{BAZARR_SERVER_INJECT | tojson | safe}}"
        "</script>",
        encoding="utf-8",
    )
    monkeypatch.setattr(ui_module, "frontend_build_path", str(build_dir))
    monkeypatch.setattr(ui_module.ui_bp, "template_folder", str(build_dir))

    socketio = app_module.socketio
    for name in ("server", "sockio_mw", "async_mode"):
        monkeypatch.setattr(
            socketio, name, getattr(socketio, name, None), raising=False
        )
    monkeypatch.setattr(socketio, "server_options", dict(socketio.server_options))
    monkeypatch.setattr(
        host_allowlist, "_refusals", host_allowlist.BoundedRefusalRecorder()
    )
    monkeypatch.setattr(
        host_allowlist, "_approval_code", host_allowlist._ApprovalCode()
    )
    monkeypatch.setattr(config_module, "write_config", lambda *a, **k: True)

    flask_app = app_module.create_app()
    flask_app.template_folder = str(build_dir)
    register_compat(flask_app, base_url="")
    flask_app.register_blueprint(
        api_bp, url_prefix=config_module.base_url.rstrip("/") + "/api"
    )
    flask_app.register_blueprint(
        ui_module.ui_bp, url_prefix=config_module.base_url.rstrip("/")
    )
    shared_database.close()
    login_rate_limiter.clear_all()
    return flask_app


def _role_id(slug: str) -> int:
    return int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == slug)
        ).scalar_one()
    )


def test_revocation_on_disable_role_change_and_admin_key_rotation(
    monkeypatch, tmp_path
):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-revocation-test-000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    admin_client = app.test_client()
    user_client = app.test_client()

    # Create Searcher and sign them in on user_client.
    created = admin_client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "bob",
            "role_id": _role_id("searcher"),
            "password": "bob-initial-password",
        },
    )
    assert created.status_code == 201
    bob_id = created.get_json()["data"]["id"]
    bob_key = created.get_json()["api_key"]

    assert (
        user_client.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "bob",
                "password": "bob-initial-password",
            },
        ).status_code
        == 204
    )
    assert "apiKey" in _extract_inject(user_client.get("/").get_data(as_text=True))

    # Change bob's role to viewer: next /api/system/session with bob's key shows library.read,
    # and bob's previous browser session is revoked because auth_epoch bumped.
    patched = admin_client.patch(
        f"/api/system/users/{bob_id}",
        headers={"X-API-KEY": admin_key},
        json={"role_id": _role_id("viewer")},
    )
    assert patched.status_code == 200
    sess_after_role = admin_client.get(
        "/api/system/session", headers={"X-API-KEY": bob_key}
    )
    assert sess_after_role.status_code == 200
    assert set(sess_after_role.get_json()["permissions"]) == {
        "discover.search",
        "library.read",
    }
    assert "apiKey" not in _extract_inject(user_client.get("/").get_data(as_text=True))

    # Sign bob back in, then disable bob: next shell render has no apiKey and API returns 401.
    assert (
        user_client.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "bob",
                "password": "bob-initial-password",
            },
        ).status_code
        == 204
    )
    assert "apiKey" in _extract_inject(user_client.get("/").get_data(as_text=True))

    assert (
        admin_client.patch(
            f"/api/system/users/{bob_id}",
            headers={"X-API-KEY": admin_key},
            json={"enabled": False},
        ).status_code
        == 200
    )
    assert "apiKey" not in _extract_inject(user_client.get("/").get_data(as_text=True))
    assert (
        admin_client.get(
            "/api/system/session", headers={"X-API-KEY": bob_key}
        ).status_code
        == 401
    )

    # Rotate bootstrap admin key: settings.auth.apikey mirrors the new key.
    rotated = admin_client.post(
        f"/api/system/users/{admin_id}/api-key/rotate",
        headers={"X-API-KEY": admin_key},
    )
    assert rotated.status_code == 200
    new_admin_key = rotated.get_json()["api_key"]
    assert settings.auth.apikey == new_admin_key
    assert (
        admin_client.get(
            "/api/system/session", headers={"X-API-KEY": admin_key}
        ).status_code
        == 401
    )
    assert (
        admin_client.get(
            "/api/system/session", headers={"X-API-KEY": new_admin_key}
        ).status_code
        == 200
    )


def test_stale_logout_cookie_does_not_revoke_newer_active_session(
    monkeypatch, tmp_path
):
    """A delayed logout with an already-revoked session cookie carrying uid must
    not bump TableUsers.auth_epoch and sign out a newer active session."""
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    _admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-stale-logout-000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    admin_client = app.test_client()
    tab_a = app.test_client()
    tab_b = app.test_client()

    created = admin_client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "carol",
            "role_id": _role_id("searcher"),
            "password": "carol-password-1",
        },
    )
    assert created.status_code == 201
    carol_id = created.get_json()["data"]["id"]

    # Tab A signs in (epoch 1), then gets revoked by a role edit (epoch 2).
    assert (
        tab_a.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "carol",
                "password": "carol-password-1",
            },
        ).status_code
        == 204
    )
    assert (
        admin_client.patch(
            f"/api/system/users/{carol_id}",
            headers={"X-API-KEY": admin_key},
            json={"role_id": _role_id("viewer")},
        ).status_code
        == 200
    )

    # Tab B signs in freshly (epoch 2) and is authenticated.
    assert (
        tab_b.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "carol",
                "password": "carol-password-1",
            },
        ).status_code
        == 204
    )
    assert "apiKey" in _extract_inject(tab_b.get("/").get_data(as_text=True))

    # Stale Tab A calls logout: returns 204 to clear its own cookie, but MUST
    # NOT bump carol's auth_epoch or invalidate Tab B's active session.
    assert (
        tab_a.post("/api/system/account", data={"action": "logout"}).status_code == 204
    )
    assert "apiKey" in _extract_inject(tab_b.get("/").get_data(as_text=True))
