# coding=utf-8
"""Tests for Roles API and role service rules."""

from __future__ import annotations

from sqlalchemy import select

from app.auth import store as auth_store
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


def _setup(monkeypatch, tmp_path):
    from app.config import settings

    monkeypatch.setitem(settings.auth, "type", "form")
    _admin_id, admin_key = seed_bootstrap_admin(
        None, monkeypatch, api_key="admin-key-roles-api-test-0000001"
    )
    app = _build_app(monkeypatch, tmp_path)
    return app.test_client(), {"X-API-KEY": admin_key}


def test_role_crud_implication_closure_and_in_use_guard(monkeypatch, tmp_path):
    client, headers = _setup(monkeypatch, tmp_path)

    listed = client.get("/api/system/roles", headers=headers)
    assert listed.status_code == 200
    payload = listed.get_json()
    slugs = {role["slug"] for role in payload["data"]}
    assert {"administrator", "searcher", "viewer", "librarian"}.issubset(slugs)
    assert len(payload["permissions"]) == 6

    # Create role with subtitles.translate -> automatically closes under implication.
    created = client.post(
        "/api/system/roles",
        headers=headers,
        json={
            "name": "Translator",
            "description": "Translates subtitles",
            "permissions": ["subtitles.translate"],
        },
    )
    assert created.status_code == 201
    role = created.get_json()["data"]
    assert role["slug"] == "translator"
    assert set(role["permissions"]) == {
        "library.read",
        "subtitles.write",
        "subtitles.translate",
    }

    # Unknown permission rejected with 400.
    bad = client.post(
        "/api/system/roles",
        headers=headers,
        json={"name": "Bad", "permissions": ["nonexistent.perm"]},
    )
    assert bad.status_code == 400

    # Assign a user to the custom role; deleting the role returns 409.
    user_resp = client.post(
        "/api/system/users",
        headers=headers,
        json={"username": "translator1", "role_id": role["id"]},
    )
    assert user_resp.status_code == 201
    user_id = user_resp.get_json()["data"]["id"]
    epoch_before = int(
        auth_store.database.execute(
            select(TableUsers.auth_epoch).where(TableUsers.id == user_id)
        ).scalar_one()
    )

    assert (
        client.delete(f"/api/system/roles/{role['id']}", headers=headers).status_code
        == 409
    )

    # Updating permissions on the custom role bumps assigned users' auth_epoch.
    updated = client.patch(
        f"/api/system/roles/{role['id']}",
        headers=headers,
        json={"permissions": ["discover.search"]},
    )
    assert updated.status_code == 200
    assert updated.get_json()["data"]["permissions"] == ["discover.search"]
    epoch_after = int(
        auth_store.database.execute(
            select(TableUsers.auth_epoch).where(TableUsers.id == user_id)
        ).scalar_one()
    )
    assert epoch_after == epoch_before + 1

    # Remove the user, then delete the role succeeds.
    assert (
        client.delete(f"/api/system/users/{user_id}", headers=headers).status_code
        == 204
    )
    assert (
        client.delete(f"/api/system/roles/{role['id']}", headers=headers).status_code
        == 204
    )


def test_builtin_administrator_role_cannot_be_edited_or_deleted(monkeypatch, tmp_path):
    client, headers = _setup(monkeypatch, tmp_path)
    admin_role_id = int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == "administrator")
        ).scalar_one()
    )

    assert (
        client.patch(
            f"/api/system/roles/{admin_role_id}",
            headers=headers,
            json={"permissions": ["discover.search"]},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/api/system/roles/{admin_role_id}",
            headers=headers,
            json={"slug": "renamed-admin"},
        ).status_code
        == 400
    )
    assert (
        client.delete(f"/api/system/roles/{admin_role_id}", headers=headers).status_code
        == 409
    )
