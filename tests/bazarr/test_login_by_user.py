# coding=utf-8
"""Tests for per-user form and Basic login, growing rate limits, and MD5 inline upgrade."""

from __future__ import annotations

import hashlib

from sqlalchemy import select, update

from app.auth import store as auth_store
from app.auth.ratelimit import login_rate_limiter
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


def _setup(monkeypatch, tmp_path, *, auth_type="form"):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", auth_type)
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-login-by-user-00000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    return app, app.test_client(), admin_id, admin_key


def _role_id(slug: str) -> int:
    return int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == slug)
        ).scalar_one()
    )


def test_form_login_by_user_row_stamps_uid_and_epoch_and_clears_on_wrong_password(
    monkeypatch, tmp_path
):
    app, client, _admin_id, admin_key = _setup(monkeypatch, tmp_path, auth_type="form")
    created = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "searcher1",
            "role_id": _role_id("searcher"),
            "password": "searcher-password-1",
        },
    )
    assert created.status_code == 201
    uid = created.get_json()["data"]["id"]

    # Wrong password returns 403 and never leaves logged_in=False in session.
    bad = client.post(
        "/api/system/account",
        data={"action": "login", "username": "searcher1", "password": "wrong"},
    )
    assert bad.status_code == 403
    with client.session_transaction() as sess:
        assert "logged_in" not in sess
        assert "uid" not in sess

    # Correct password signs in, stamps uid + auth_epoch, and records last_login_at.
    ok = client.post(
        "/api/system/account",
        data={
            "action": "login",
            "username": "searcher1",
            "password": "searcher-password-1",
        },
    )
    assert ok.status_code == 204
    with client.session_transaction() as sess:
        assert sess["logged_in"] is True
        assert sess["uid"] == uid
        assert sess["auth_epoch"] == 1

    last_login = auth_store.database.execute(
        select(TableUsers.last_login_at).where(TableUsers.id == uid)
    ).scalar_one()
    assert last_login is not None


def test_growing_delay_rate_limit_per_ip_and_username_never_hard_locks(
    monkeypatch, tmp_path
):
    _app, client, _admin_id, admin_key = _setup(monkeypatch, tmp_path, auth_type="form")
    client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "target",
            "role_id": _role_id("searcher"),
            "password": "target-password-1",
        },
    )

    clock = [1000.0]
    monkeypatch.setattr(login_rate_limiter, "_clock", lambda: clock[0])

    retry_values: list[int] = []
    # First 4 failures incur no backoff; from failure 5 onward each failure adds a
    # strictly growing Retry-After backoff window.
    for _ in range(4):
        resp = client.post(
            "/api/system/account",
            data={"action": "login", "username": "target", "password": "wrong"},
            environ_base={"REMOTE_ADDR": "203.0.113.10"},
        )
        assert resp.status_code == 403

    for _ in range(4):
        resp = client.post(
            "/api/system/account",
            data={"action": "login", "username": "target", "password": "wrong"},
            environ_base={"REMOTE_ADDR": "203.0.113.10"},
        )
        assert resp.status_code == 403
        throttled = client.post(
            "/api/system/account",
            data={"action": "login", "username": "target", "password": "wrong"},
            environ_base={"REMOTE_ADDR": "203.0.113.10"},
        )
        assert throttled.status_code == 429
        retry_after = int(throttled.headers["Retry-After"])
        retry_values.append(retry_after)
        clock[0] += retry_after + 0.5

    assert retry_values == [2, 5, 10, 30]

    # A different IP is NEVER locked out for the same username.
    other_ip = client.post(
        "/api/system/account",
        data={
            "action": "login",
            "username": "target",
            "password": "target-password-1",
        },
        environ_base={"REMOTE_ADDR": "198.51.100.22"},
    )
    assert other_ip.status_code == 204


def test_legacy_md5_password_upgrades_inline_on_login(monkeypatch, tmp_path):
    _app, client, _admin_id, admin_key = _setup(monkeypatch, tmp_path, auth_type="form")
    created = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "legacyuser",
            "role_id": _role_id("searcher"),
            "password": "initial-password-1",
        },
    )
    uid = created.get_json()["data"]["id"]
    md5_hash = hashlib.md5(b"legacy-secret-pw").hexdigest()  # NOSONAR
    auth_store.database.execute(
        update(TableUsers).where(TableUsers.id == uid).values(password_hash=md5_hash)
    )
    auth_store.invalidate_cache()

    resp = client.post(
        "/api/system/account",
        data={
            "action": "login",
            "username": "legacyuser",
            "password": "legacy-secret-pw",
        },
    )
    assert resp.status_code == 204
    upgraded_hash = auth_store.database.execute(
        select(TableUsers.password_hash).where(TableUsers.id == uid)
    ).scalar_one()
    assert upgraded_hash.startswith("pbkdf2:")


def test_basic_auth_caches_verification_for_60s_and_clears_on_disable(
    monkeypatch, tmp_path
):
    from utilities import helper

    _app, client, _admin_id, admin_key = _setup(
        monkeypatch, tmp_path, auth_type="basic"
    )
    created = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "viewer1",
            "role_id": _role_id("viewer"),
            "password": "viewer-password-1",
        },
    )
    assert created.status_code == 201
    viewer_id = created.get_json()["data"]["id"]

    # Logout under basic still returns 406.
    assert (
        client.post("/api/system/account", data={"action": "logout"}).status_code == 406
    )

    verify_calls = 0
    real_verify = helper._verify_password

    def counting_verify(pw, stored_hash):
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(pw, stored_hash)

    monkeypatch.setattr(helper, "_verify_password", counting_verify)

    # First Basic request verifies PBKDF2 once; second within 60 s hits the Basic cache.
    r1 = client.get("/", auth=("viewer1", "viewer-password-1"))
    r2 = client.get("/", auth=("viewer1", "viewer-password-1"))
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert verify_calls == 1

    # Disabling viewer1 clears the Basic cache and immediately returns 401.
    disabled = client.patch(
        f"/api/system/users/{viewer_id}",
        headers={"X-API-KEY": admin_key},
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    r3 = client.get("/", auth=("viewer1", "viewer-password-1"))
    assert r3.status_code == 401


def test_password_confirm_blocks_cross_user_bypass_and_works_for_second_admin_basic(
    monkeypatch, tmp_path
):
    """A lower-privilege user's confirmed session cannot satisfy confirmation for
    an admin API key, and a second admin can confirm and reset passwords under
    HTTP Basic auth."""
    from app.config import settings

    app, client, _admin_id, admin_key = _setup(monkeypatch, tmp_path, auth_type="form")
    alice_res = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "alice_searcher",
            "role_id": _role_id("searcher"),
            "password": "alice-password-1",
        },
    )
    assert alice_res.status_code == 201
    alice_id = alice_res.get_json()["data"]["id"]
    alice_key = alice_res.get_json()["api_key"]

    admin2_res = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "admin_two",
            "role_id": _role_id("administrator"),
            "password": "admin-two-password-1",
        },
    )
    assert admin2_res.status_code == 201
    admin2_key = admin2_res.get_json()["api_key"]

    # Alice signs in and confirms her own password under form auth.
    alice_browser = app.test_client()
    assert (
        alice_browser.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "alice_searcher",
                "password": "alice-password-1",
            },
        ).status_code
        == 204
    )
    # Cross-user confirm attempt using Alice's browser cookie + admin API key is refused.
    assert (
        alice_browser.post(
            "/api/system/account/confirm",
            headers={"X-API-KEY": admin_key},
            data={"username": "alice_searcher", "password": "alice-password-1"},
        ).status_code
        == 403
    )
    # Alice confirms her own session with her own key...
    assert (
        alice_browser.post(
            "/api/system/account/confirm",
            headers={"X-API-KEY": alice_key},
            data={"password": "alice-password-1"},
        ).status_code
        == 204
    )
    # ...but replaying Alice's confirmed cookie alongside the admin API key on a
    # gated password-reset route is refused with 403 confirm_password.
    cross_reset = alice_browser.patch(
        f"/api/system/users/{alice_id}",
        headers={"X-API-KEY": admin_key},
        json={"password": "hijacked-password-1"},
    )
    assert cross_reset.status_code == 403
    assert cross_reset.get_json()["code"] == "confirm_password"

    # Under HTTP Basic auth, a second admin (non-bootstrap) can confirm and reset.
    monkeypatch.setitem(settings.auth, "type", "basic")
    basic_browser = app.test_client()
    assert (
        basic_browser.post(
            "/api/system/account/confirm",
            auth=("admin_two", "admin-two-password-1"),
            headers={"X-API-KEY": admin2_key},
            data={"password": "admin-two-password-1"},
        ).status_code
        == 204
    )
    reset_ok = basic_browser.patch(
        f"/api/system/users/{alice_id}",
        auth=("admin_two", "admin-two-password-1"),
        headers={"X-API-KEY": admin2_key},
        json={"password": "alice-password-2"},
    )
    assert reset_ok.status_code == 200


def test_dummy_pbkdf2_runs_for_unknown_disabled_key_only_and_legacy_md5_users(
    monkeypatch, tmp_path
):
    """All password failure fast paths run dummy PBKDF2 work to avoid leaking
    username existence, disabled state, key-only accounts, or MD5 hashes."""
    from utilities import helper

    _app, client, _admin_id, admin_key = _setup(monkeypatch, tmp_path, auth_type="form")

    # Create a disabled user, a key-only user (no password), and a legacy MD5 user.
    disabled_res = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "disabled_u",
            "role_id": _role_id("searcher"),
            "password": "disabled-password-1",
            "enabled": False,
        },
    )
    assert disabled_res.status_code == 201

    keyonly_res = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "keyonly_u",
            "role_id": _role_id("searcher"),
        },
    )
    assert keyonly_res.status_code == 201

    md5_res = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": "md5_u",
            "role_id": _role_id("searcher"),
            "password": "placeholder-password-1",
        },
    )
    assert md5_res.status_code == 201
    md5_id = md5_res.get_json()["data"]["id"]
    md5_hash = hashlib.md5(b"md5-secret-pw").hexdigest()  # NOSONAR
    auth_store.database.execute(
        update(TableUsers).where(TableUsers.id == md5_id).values(password_hash=md5_hash)
    )
    auth_store.invalidate_cache()

    dummy_hash = helper._get_dummy_password_hash()
    seen_hashes: list[str] = []
    real_verify = helper._verify_password

    def spy_verify(pw, stored_hash):
        seen_hashes.append(stored_hash)
        return real_verify(pw, stored_hash)

    monkeypatch.setattr(helper, "_verify_password", spy_verify)

    # 1. Unknown username
    seen_hashes.clear()
    assert auth_store.authenticate_password("no_such_user", "guess") == (None, False)
    assert seen_hashes == [dummy_hash]

    # 2. Disabled user (direct store call and form login endpoint)
    seen_hashes.clear()
    assert auth_store.authenticate_password("disabled_u", "disabled-password-1") == (
        None,
        False,
    )
    assert seen_hashes == [dummy_hash]

    seen_hashes.clear()
    resp = client.post(
        "/api/system/account",
        data={
            "action": "login",
            "username": "disabled_u",
            "password": "disabled-password-1",
        },
    )
    assert resp.status_code == 403
    assert seen_hashes == [dummy_hash]

    # 3. Key-only account (empty password_hash)
    seen_hashes.clear()
    assert auth_store.authenticate_password("keyonly_u", "guess") == (None, False)
    assert seen_hashes == [dummy_hash]

    # 4. Legacy MD5 account with wrong password still executes dummy PBKDF2 work.
    seen_hashes.clear()
    assert auth_store.authenticate_password("md5_u", "wrong-guess") == (None, False)
    assert seen_hashes == [md5_hash, dummy_hash]


def test_enable_signin_establishes_form_session_immediately(monkeypatch, tmp_path):
    """Turning on sign-in during onboarding keeps the browser signed in."""
    from app import config as app_config

    _app, client, _admin_id, admin_key = _setup(monkeypatch, tmp_path, auth_type=None)

    def _apply_save(items):
        for key, vals in items:
            if key == "settings-auth-type":
                app_config.settings.auth.type = vals[0]

    monkeypatch.setattr(app_config, "save_settings", _apply_save)

    resp = client.post(
        "/api/system/account?action=enable_signin",
        data={"username": "laszlo", "password": "OnboardingAdmin#1"},
    )
    assert resp.status_code == 204
    assert app_config.settings.auth.type == "form"

    # UI shell stays authenticated via the newly stamped session cookie
    # without redirecting to /login.
    shell = client.get("/")
    assert shell.status_code == 200
    assert '"username": "laszlo"' in shell.get_data(as_text=True)

    # Subsequent session check succeeds with the user's API key.
    sess = client.get("/api/system/session", headers={"X-API-KEY": admin_key})
    assert sess.status_code == 200
    body = sess.get_json()
    assert body["authenticated"] is True
    assert body["user"]["username"] == "laszlo"
    assert "admin" in body["permissions"]
