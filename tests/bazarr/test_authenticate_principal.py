# coding=utf-8
"""Principal resolution, caching, throttling, and authenticate decorator tests."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import sqlalchemy as sa
from flask import Flask, g


def test_resolve_api_key_enabled_unknown_disabled_and_cache(
    schema_session, bootstrap_admin, monkeypatch
):
    from app.auth import store
    from app.auth.keys import encrypt_key, hash_key
    from app.database import TableRoles, TableUsers

    user_id, admin_key = bootstrap_admin

    query_calls = 0
    real_query = store._query_user_with_role_by_key_hash

    def counting_query(digest):
        nonlocal query_calls
        query_calls += 1
        return real_query(digest)

    monkeypatch.setattr(store, "_query_user_with_role_by_key_hash", counting_query)

    principal = store.resolve_api_key(admin_key)
    assert principal is not None
    assert principal.user_id == user_id
    assert principal.username == "admin"
    assert principal.role_slug == "administrator"
    assert principal.permissions == frozenset(store.PERMISSIONS)
    assert principal.is_bootstrap is True
    assert principal.via == "apikey"
    assert query_calls == 1

    # Second lookup within 30s hits cache without another DB query.
    cached = store.resolve_api_key(admin_key)
    assert cached == principal
    assert query_calls == 1

    # invalidate_cache forces a re-read.
    store.invalidate_cache()
    refreshed = store.resolve_api_key(admin_key)
    assert refreshed == principal
    assert query_calls == 2

    # Unknown key returns None.
    assert store.resolve_api_key("deadbeef" * 4) is None

    # Disabled user returns None.
    searcher_id = schema_session.execute(
        sa.select(TableRoles.id).where(TableRoles.slug == "searcher")
    ).scalar_one()
    disabled_key = "99998888777766665555444433332222"
    now = datetime.now()
    schema_session.execute(
        sa.insert(TableUsers).values(
            username="paused",
            username_key="paused",
            password_hash="",
            api_key_hash=hash_key(disabled_key),
            api_key_enc=encrypt_key(disabled_key),
            api_key_prefix=disabled_key[:8],
            role_id=searcher_id,
            enabled=0,
            is_bootstrap=0,
            auth_epoch=1,
            created_at=now,
            updated_at=now,
        )
    )
    schema_session.flush()
    assert store.resolve_api_key(disabled_key) is None


def test_touch_last_used_throttled_to_once_per_minute(
    schema_session, bootstrap_admin, monkeypatch
):
    from app.auth import store
    from app.database import TableUsers

    user_id, _ = bootstrap_admin
    clock = [1000.0]
    monkeypatch.setattr(store.time, "monotonic", lambda: clock[0])

    store.touch_last_used(user_id)
    first_ts = schema_session.execute(
        sa.select(TableUsers.last_used_at).where(TableUsers.id == user_id)
    ).scalar_one()
    assert first_ts is not None

    # Clear DB timestamp to prove a second call within 60s performs no write.
    schema_session.execute(
        sa.update(TableUsers).where(TableUsers.id == user_id).values(last_used_at=None)
    )
    clock[0] = 1030.0
    store.touch_last_used(user_id)
    assert (
        schema_session.execute(
            sa.select(TableUsers.last_used_at).where(TableUsers.id == user_id)
        ).scalar_one()
        is None
    )

    # After 60 seconds, a new write occurs.
    clock[0] = 1061.0
    store.touch_last_used(user_id)
    second_ts = schema_session.execute(
        sa.select(TableUsers.last_used_at).where(TableUsers.id == user_id)
    ).scalar_one()
    assert second_ts is not None


def test_authenticate_resolves_principal_on_header_query_webhook_and_rejects_invalid(
    schema_session, bootstrap_admin, monkeypatch
):
    from api import utils as api_utils
    from api.utils import authenticate
    from app.auth.keys import encrypt_key, hash_key
    from app.database import TableRoles, TableUsers

    user_id, admin_key = bootstrap_admin
    warnings: list[str] = []
    monkeypatch.setattr(
        api_utils.logging,
        "warning",
        lambda msg, *args, **kwargs: warnings.append(msg % args if args else str(msg)),
    )

    app = Flask(__name__)

    @app.route("/api/system/status")
    @authenticate
    def status_view():
        return {
            "user_id": g.principal.user_id,
            "is_bootstrap": g.principal.is_bootstrap,
            "role": g.principal.role_slug,
        }

    @app.route("/api/webhooks/sonarr", methods=["POST"])
    @authenticate
    def webhook_view():
        return {"user_id": g.principal.user_id}

    client = app.test_client()

    # Header authentication attaches bootstrap principal.
    resp = client.get("/api/system/status", headers={"X-API-KEY": admin_key})
    assert resp.status_code == 200
    assert resp.json == {
        "user_id": user_id,
        "is_bootstrap": True,
        "role": "administrator",
    }

    # Query string still works with deprecation warning on non-webhook routes.
    warnings.clear()
    resp = client.get(f"/api/system/status?apikey={admin_key}")
    assert resp.status_code == 200
    assert any("deprecated" in msg for msg in warnings)

    # Webhook query string succeeds without deprecation warning.
    warnings.clear()
    resp = client.post(f"/api/webhooks/sonarr?apikey={admin_key}")
    assert resp.status_code == 200
    assert not any("deprecated" in msg for msg in warnings)

    # Random key gets 401.
    assert (
        client.get("/api/system/status", headers={"X-API-KEY": "wrong-key"}).status_code
        == 401
    )

    # Disabled user's key gets 401.
    searcher_id = schema_session.execute(
        sa.select(TableRoles.id).where(TableRoles.slug == "searcher")
    ).scalar_one()
    disabled_key = "1234567890abcdef1234567890abcdef"
    now = datetime.now()
    schema_session.execute(
        sa.insert(TableUsers).values(
            username="disabled_u",
            username_key="disabled_u",
            password_hash="",
            api_key_hash=hash_key(disabled_key),
            api_key_enc=encrypt_key(disabled_key),
            api_key_prefix=disabled_key[:8],
            role_id=searcher_id,
            enabled=0,
            is_bootstrap=0,
            auth_epoch=1,
            created_at=now,
            updated_at=now,
        )
    )
    schema_session.flush()
    assert (
        client.get(
            "/api/system/status", headers={"X-API-KEY": disabled_key}
        ).status_code
        == 401
    )


def test_post_import_login_and_validate_auth_fall_back_to_bootstrap_user(
    schema_session, monkeypatch
):
    from app import config as config_mod
    from auth_test_helpers import seed_bootstrap_admin
    from utilities import helper

    pw_hash = helper.hash_password("secret-pass")
    seed_bootstrap_admin(
        schema_session,
        monkeypatch,
        username="owner",
        password_hash=pw_hash,
    )

    stub_settings = SimpleNamespace(
        auth=SimpleNamespace(type="form", username="", password="", apikey="k")
    )
    monkeypatch.setattr(helper, "settings", stub_settings)
    monkeypatch.setattr(config_mod, "settings", stub_settings)

    assert helper.read_stored_login() == ("owner", pw_hash)
    assert helper.check_credentials(
        "owner", "secret-pass", SimpleNamespace(remote_addr="127.0.0.1")
    )
    # Saving unrelated settings still validates while auth.username/password are blank.
    config_mod.validate_auth()
