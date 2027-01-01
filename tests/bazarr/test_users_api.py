# coding=utf-8
"""Tests for Users API, user service rules, and guided enable_signin flow."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.auth import service, store as auth_store
from app.database import TableRoles, TableUsers
from auth_test_helpers import seed_bootstrap_admin


def _build_full_app(monkeypatch, tmp_path):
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
    monkeypatch.setattr(config_module, "validate_log_regex", lambda *a, **k: None)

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


def _role_id(slug: str) -> int:
    return int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == slug)
        ).scalar_one()
    )


def _auth_epoch(user_id: int) -> int:
    return int(
        auth_store.database.execute(
            select(TableUsers.auth_epoch).where(TableUsers.id == user_id)
        ).scalar_one()
    )


def _setup_env(monkeypatch, tmp_path, *, auth_type="form"):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", auth_type)
    monkeypatch.setitem(settings.auth, "password_min_length", 8)
    monkeypatch.setitem(
        settings.auth, "session_generation", settings.auth.get("session_generation", 0)
    )
    admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-users-api-test-00000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_full_app(monkeypatch, tmp_path)
    return app, app.test_client(), admin_id, admin_key


def test_user_crud_rotation_and_immediate_permission_enforcement(monkeypatch, tmp_path):
    _app, client, admin_id, admin_key = _setup_env(monkeypatch, tmp_path)
    headers = {"X-API-KEY": admin_key}

    # Create a Searcher user; receive plaintext key once.
    searcher_role_id = _role_id("searcher")
    created = client.post(
        "/api/system/users",
        headers=headers,
        json={
            "username": "searcher1",
            "role_id": searcher_role_id,
            "password": "long-enough-password",
        },
    )
    assert created.status_code == 201
    assert created.headers.get("Cache-Control") == "no-store"
    body = created.get_json()
    searcher_id = body["data"]["id"]
    searcher_key = body["api_key"]
    assert searcher_key
    assert body["data"]["api_key_prefix"] == searcher_key[:8]
    assert body["data"]["has_password"] is True
    assert body["data"]["role_slug"] == "searcher"

    # GET /api/system/users never returns plaintext keys or hashes.
    listing = client.get("/api/system/users", headers=headers)
    assert listing.status_code == 200
    assert searcher_key not in listing.get_data(as_text=True)
    assert admin_key not in listing.get_data(as_text=True)
    assert "password_hash" not in listing.get_data(as_text=True)

    # Searcher key gets 403 naming library.read on /api/series and 200 on Discover status.
    series_resp = client.get("/api/series", headers={"X-API-KEY": searcher_key})
    assert series_resp.status_code == 403
    assert series_resp.get_json()["permission"] == "library.read"

    discover_resp = client.get(
        "/api/discover/metadata/status", headers={"X-API-KEY": searcher_key}
    )
    assert discover_resp.status_code == 200

    # Searcher is blocked from users and roles admin APIs.
    assert (
        client.get("/api/system/users", headers={"X-API-KEY": searcher_key}).status_code
        == 403
    )
    assert (
        client.get("/api/system/roles", headers={"X-API-KEY": searcher_key}).status_code
        == 403
    )

    # Promote searcher1 to Viewer; role change takes effect immediately and bumps auth_epoch.
    epoch_before = _auth_epoch(searcher_id)
    viewer_role_id = _role_id("viewer")
    patched = client.patch(
        f"/api/system/users/{searcher_id}",
        headers=headers,
        json={"role_id": viewer_role_id},
    )
    assert patched.status_code == 200
    assert patched.get_json()["data"]["role_slug"] == "viewer"
    assert _auth_epoch(searcher_id) == epoch_before + 1

    # Rotate key: old key stops working immediately, new key works, auth_epoch bumps.
    epoch_before_rotate = _auth_epoch(searcher_id)
    rotated = client.post(
        f"/api/system/users/{searcher_id}/api-key/rotate", headers=headers
    )
    assert rotated.status_code == 200
    assert rotated.headers.get("Cache-Control") == "no-store"
    new_key = rotated.get_json()["api_key"]
    assert new_key != searcher_key
    assert _auth_epoch(searcher_id) == epoch_before_rotate + 1
    assert (
        client.get(
            "/api/discover/metadata/status", headers={"X-API-KEY": searcher_key}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/discover/metadata/status", headers={"X-API-KEY": new_key}
        ).status_code
        == 200
    )

    # Disable user: key stops working immediately and auth_epoch bumps.
    disabled = client.patch(
        f"/api/system/users/{searcher_id}",
        headers=headers,
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.get_json()["data"]["enabled"] is False
    assert (
        client.get(
            "/api/discover/metadata/status", headers={"X-API-KEY": new_key}
        ).status_code
        == 401
    )

    # Delete user succeeds for non-bootstrap non-self user.
    deleted = client.delete(f"/api/system/users/{searcher_id}", headers=headers)
    assert deleted.status_code == 204
    assert (
        client.get(f"/api/system/users/{searcher_id}", headers=headers).status_code
        == 404
    )

    # Bootstrap admin rotation mirrors to settings.auth.apikey.
    from app.config import settings

    mirrored: list[str] = []
    monkeypatch.setattr(
        "app.config.mirror_admin_apikey", lambda key: mirrored.append(key) or True
    )
    admin_rotated = client.post(
        f"/api/system/users/{admin_id}/api-key/rotate", headers=headers
    )
    assert admin_rotated.status_code == 200
    new_admin_key = admin_rotated.get_json()["api_key"]
    assert mirrored == [new_admin_key]
    assert settings.auth.apikey != new_admin_key or mirrored == [new_admin_key]


def test_key_only_account_and_password_policy(monkeypatch, tmp_path):
    _app, client, _admin_id, admin_key = _setup_env(monkeypatch, tmp_path)
    headers = {"X-API-KEY": admin_key}
    searcher_role_id = _role_id("searcher")

    # Empty password creates a key-only service account.
    key_only = client.post(
        "/api/system/users",
        headers=headers,
        json={"username": "bot_sync", "role_id": searcher_role_id, "password": ""},
    )
    assert key_only.status_code == 201
    assert key_only.get_json()["data"]["has_password"] is False

    # Short password rejected with 400.
    short = client.post(
        "/api/system/users",
        headers=headers,
        json={"username": "shorty", "role_id": searcher_role_id, "password": "123"},
    )
    assert short.status_code == 400

    # Password equal to username rejected with 400.
    same = client.post(
        "/api/system/users",
        headers=headers,
        json={
            "username": "duplicateuser",
            "role_id": searcher_role_id,
            "password": "DuplicateUser",
        },
    )
    assert same.status_code == 400


def test_bootstrap_self_and_last_admin_protections(monkeypatch, tmp_path):
    _app, client, admin_id, admin_key = _setup_env(monkeypatch, tmp_path)
    headers = {"X-API-KEY": admin_key}
    searcher_role_id = _role_id("searcher")
    admin_role_id = _role_id("administrator")

    # Self-disable and self-delete return 400.
    assert (
        client.patch(
            f"/api/system/users/{admin_id}", headers=headers, json={"enabled": False}
        ).status_code
        == 400
    )
    assert (
        client.delete(f"/api/system/users/{admin_id}", headers=headers).status_code
        == 400
    )

    # Demoting bootstrap admin returns 409.
    assert (
        client.patch(
            f"/api/system/users/{admin_id}",
            headers=headers,
            json={"role_id": searcher_role_id},
        ).status_code
        == 409
    )

    # Create a second admin; second admin cannot delete or disable bootstrap admin (409).
    second = client.post(
        "/api/system/users",
        headers=headers,
        json={
            "username": "admin2",
            "role_id": admin_role_id,
            "password": "second-admin-pw",
        },
    )
    assert second.status_code == 201
    admin2_id = second.get_json()["data"]["id"]
    admin2_key = second.get_json()["api_key"]

    assert (
        client.delete(
            f"/api/system/users/{admin_id}", headers={"X-API-KEY": admin2_key}
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/system/users/{admin_id}",
            headers={"X-API-KEY": admin2_key},
            json={"enabled": False},
        ).status_code
        == 409
    )

    # Service-level last-admin guard when only one enabled admin remains.
    assert (
        client.delete(f"/api/system/users/{admin2_id}", headers=headers).status_code
        == 204
    )
    with pytest.raises(service.ConflictServiceError):
        service.delete_user(admin_id, caller_user_id=9999)


def test_mutations_return_409_when_auth_none_and_enable_signin_activates_form(
    monkeypatch, tmp_path
):
    from app.config import settings

    _app, client, admin_id, admin_key = _setup_env(
        monkeypatch, tmp_path, auth_type=None
    )
    headers = {"X-API-KEY": admin_key}
    searcher_role_id = _role_id("searcher")

    # Every mutation returns 409 while auth.type is None.
    assert (
        client.post(
            "/api/system/users",
            headers=headers,
            json={"username": "u1", "role_id": searcher_role_id},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/system/users/{admin_id}/api-key/rotate", headers=headers
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/system/roles",
            headers=headers,
            json={"name": "Custom", "permissions": ["discover.search"]},
        ).status_code
        == 409
    )

    # Guided enable_signin sets the admin password and switches auth.type to form,
    # even when stale settings.auth.username was left behind from earlier config.
    monkeypatch.setitem(settings.auth, "username", "stale-config-user")
    monkeypatch.setitem(settings.auth, "password", "")
    try:
        enabled = client.post(
            "/api/system/account",
            headers=headers,
            data={
                "action": "enable_signin",
                "username": "owner",
                "password": "brand-new-admin-pw",
            },
        )
        assert enabled.status_code == 204
        assert enabled.headers.get("Cache-Control") == "no-store"
        assert settings.auth.type == "form"
        assert settings.auth.username == ""
        assert settings.auth.password == ""

        # Next request without credentials already requires sign-in (401).
        assert client.get("/api/series").status_code == 401

        # Signing in immediately via action=login works with the new credentials
        # (and rejects wrong credentials with 403), and the session cookie works on
        # GET /api/system/session without X-API-KEY.
        bad_login = client.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "owner",
                "password": "wrong-password-123",
            },
        )
        assert bad_login.status_code == 403

        good_login = client.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "owner",
                "password": "brand-new-admin-pw",
            },
        )
        assert good_login.status_code == 204
        sess_after_login = client.get("/api/system/session")
        assert sess_after_login.status_code == 200
        assert sess_after_login.get_json()["user"]["username"] == "owner"

        # Repeating enable_signin now returns 409.
        assert (
            client.post(
                "/api/system/account",
                headers=headers,
                data={"action": "enable_signin", "password": "another-password"},
            ).status_code
            == 409
        )
        # Mutations now succeed with the admin key.
        created = client.post(
            "/api/system/users",
            headers={"X-API-KEY": admin_key},
            json={"username": "u1", "role_id": searcher_role_id},
        )
        assert created.status_code == 201
    finally:
        settings.set("auth.type", None)


def test_patch_user_password_requires_confirmation_and_revokes_bootstrap_sessions(
    monkeypatch, tmp_path
):
    """PATCH /api/system/users/<id> with password requires a live password
    confirmation under form/basic auth (rejecting API-key-only calls with 403
    code=confirm_password) and revokes existing bootstrap admin sessions."""
    import time

    from app.auth.generation import current_generation
    from app.auth.session import PASSWORD_CONFIRM_KEY
    from app.config import settings

    app, client, admin_id, admin_key = _setup_env(
        monkeypatch, tmp_path, auth_type="form"
    )
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    other_browser = app.test_client()

    gen_before = current_generation()
    with other_browser.session_transaction() as sess:
        sess["logged_in"] = True
        sess["gen"] = gen_before
    assert other_browser.get("/api/system/session").status_code == 200

    # API-key-only password reset is refused with 403 confirm_password.
    refused = client.patch(
        f"/api/system/users/{admin_id}",
        headers={"X-API-KEY": admin_key},
        json={"password": "attacker-reset-pw"},
    )
    assert refused.status_code == 403
    assert refused.get_json()["code"] == "confirm_password"
    assert other_browser.get("/api/system/session").status_code == 200

    # Signed-in browser with fresh password confirmation succeeds and revokes
    # outstanding bootstrap admin browser cookies.
    with client.session_transaction() as sess:
        sess["logged_in"] = True
        sess["gen"] = gen_before
        sess[PASSWORD_CONFIRM_KEY] = time.time() + 300

    ok = client.patch(
        f"/api/system/users/{admin_id}",
        headers={"X-API-KEY": admin_key},
        json={"password": "confirmed-reset-pw"},
    )
    assert ok.status_code == 200
    assert current_generation() > gen_before
    assert other_browser.get("/api/system/session").status_code == 401


def test_rotate_bootstrap_key_rolls_back_db_when_config_mirror_fails(
    monkeypatch, tmp_path
):
    """When mirroring the bootstrap admin's rotated key to config.yaml raises,
    the users table row is restored so the prior key stays valid."""
    _app, _client, admin_id, admin_key = _setup_env(
        monkeypatch, tmp_path, auth_type="form"
    )
    epoch_before = _auth_epoch(admin_id)
    assert auth_store.resolve_api_key(admin_key) is not None

    def _boom(_new_key: str) -> None:
        raise RuntimeError("disk full")

    with pytest.raises(RuntimeError, match="disk full"):
        service.rotate_user_key(admin_id, mirror_fn=_boom)

    assert _auth_epoch(admin_id) == epoch_before
    restored = auth_store.resolve_api_key(admin_key)
    assert restored is not None
    assert restored.user_id == admin_id
