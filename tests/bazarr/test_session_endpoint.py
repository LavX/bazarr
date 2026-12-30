# coding=utf-8
"""Tests for GET /api/system/session and self-service password/API key endpoints."""

from __future__ import annotations

from sqlalchemy import select

from app.auth import store as auth_store
from app.authz import PERMISSIONS
from app.database import TableRoles, TableUsers
from auth_test_helpers import seed_bootstrap_admin


def _build_app(monkeypatch, tmp_path):
    from api import api_bp
    from app import app as app_module
    from app import config as config_module
    from app import host_allowlist, ui as ui_module
    from app.database import database as shared_database
    from compat import register as register_compat

    build_dir = tmp_path / "frontend_build"
    build_dir.mkdir(exist_ok=True)
    (build_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(ui_module, "frontend_build_path", str(build_dir))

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
    register_compat(flask_app, base_url="")
    flask_app.register_blueprint(
        api_bp, url_prefix=config_module.base_url.rstrip("/") + "/api"
    )
    flask_app.register_blueprint(
        ui_module.ui_bp, url_prefix=config_module.base_url.rstrip("/")
    )
    shared_database.close()
    return flask_app


def test_session_endpoint_under_auth_none_returns_implicit_admin(monkeypatch, tmp_path):
    from app.config import settings

    monkeypatch.setitem(settings.auth, "type", None)
    monkeypatch.setitem(settings.general, "setup_complete", False)
    _admin_id, admin_key = seed_bootstrap_admin(
        None, monkeypatch, api_key="admin-key-session-none-000000001"
    )
    app = _build_app(monkeypatch, tmp_path)
    client = app.test_client()

    resp = client.get("/api/system/session", headers={"X-API-KEY": admin_key})
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    body = resp.get_json()
    assert body["user"]["username"] is None
    assert body["role"]["slug"] == "administrator"
    assert set(body["permissions"]) == set(PERMISSIONS)
    assert body["auth"]["type"] is None
    assert body["ui"]["general"]["setup_complete"] is False
    assert admin_key not in resp.get_data(as_text=True)


def test_session_endpoint_for_searcher_and_self_service_actions(monkeypatch, tmp_path):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.general, "setup_complete", False)
    _admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-session-form-000000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    client = app.test_client()

    # Unauthenticated request gets 401.
    assert client.get("/api/system/session").status_code == 401

    searcher_role_id = int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == "searcher")
        ).scalar_one()
    )
    created = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "alice",
            "role_id": searcher_role_id,
            "password": "alice-initial-pw",
        },
    )
    assert created.status_code == 201
    alice_id = created.get_json()["data"]["id"]
    alice_key = created.get_json()["api_key"]

    # Session for Searcher shows only discover.search and setup_complete=True.
    sess_resp = client.get("/api/system/session", headers={"X-API-KEY": alice_key})
    assert sess_resp.status_code == 200
    body = sess_resp.get_json()
    assert body["user"]["username"] == "alice"
    assert body["role"]["slug"] == "searcher"
    assert body["permissions"] == ["discover.search"]
    assert body["auth"]["type"] == "form"
    assert body["ui"]["general"]["setup_complete"] is True
    assert alice_key not in sess_resp.get_data(as_text=True)

    # Self-service GET own API key returns Alice's decrypted key.
    own_key = client.get(
        "/api/system/session/api-key", headers={"X-API-KEY": alice_key}
    )
    assert own_key.status_code == 200
    assert own_key.headers.get("Cache-Control") == "no-store"
    assert own_key.get_json()["api_key"] == alice_key

    # Self-service password change rejects wrong current password (403) and succeeds with right one (204).
    wrong_pw = client.post(
        "/api/system/session/password",
        headers={"X-API-KEY": alice_key},
        json={
            "current_password": "wrong-password",
            "new_password": "alice-updated-pw",
        },
    )
    assert wrong_pw.status_code == 403

    epoch_before = int(
        auth_store.database.execute(
            select(TableUsers.auth_epoch).where(TableUsers.id == alice_id)
        ).scalar_one()
    )
    ok_pw = client.post(
        "/api/system/session/password",
        headers={"X-API-KEY": alice_key},
        json={
            "current_password": "alice-initial-pw",
            "new_password": "alice-updated-pw",
        },
    )
    assert ok_pw.status_code == 204
    epoch_after = int(
        auth_store.database.execute(
            select(TableUsers.auth_epoch).where(TableUsers.id == alice_id)
        ).scalar_one()
    )
    assert epoch_after == epoch_before + 1

    # Self-service API key rotate returns new key and invalidates old key.
    rotated = client.post(
        "/api/system/session/api-key/rotate", headers={"X-API-KEY": alice_key}
    )
    assert rotated.status_code == 200
    new_alice_key = rotated.get_json()["api_key"]
    assert new_alice_key != alice_key
    assert (
        client.get("/api/system/session", headers={"X-API-KEY": alice_key}).status_code
        == 401
    )
    assert (
        client.get(
            "/api/system/session", headers={"X-API-KEY": new_alice_key}
        ).status_code
        == 200
    )
