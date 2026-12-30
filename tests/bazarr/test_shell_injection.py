# coding=utf-8
"""Tests for JSON shell injection of per-user API key and session payload."""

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
    assert match is not None, f"Missing bazarr-server-inject script in HTML: {html!r}"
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
        "<!doctype html><html><body>"
        '<script id="bazarr-server-inject" type="application/json">'
        "{{BAZARR_SERVER_INJECT | tojson | safe}}"
        "</script></body></html>",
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


def test_shell_injects_signed_in_users_own_key_and_session_as_safe_json(
    monkeypatch, tmp_path
):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    _admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-shell-inject-000000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    client = app.test_client()

    # Signed-out visitor under form auth gets no apiKey and unauthenticated session marker.
    signed_out = client.get("/")
    assert signed_out.status_code == 200
    signed_out_inject = _extract_inject(signed_out.get_data(as_text=True))
    assert "apiKey" not in signed_out_inject
    assert signed_out_inject["session"] == {
        "authenticated": False,
        "authType": "form",
    }

    # Create a Searcher whose username carries backticks and ${} template characters.
    searcher_role_id = int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == "searcher")
        ).scalar_one()
    )
    tricky_username = "alice`_${alert(1)}_</script>"
    created = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={
            "username": tricky_username,
            "role_id": searcher_role_id,
            "password": "tricky-user-password",
        },
    )
    assert created.status_code == 201
    searcher_key = created.get_json()["api_key"]

    login = client.post(
        "/api/system/account",
        data={
            "action": "login",
            "username": tricky_username,
            "password": "tricky-user-password",
        },
    )
    assert login.status_code == 204

    shell = client.get("/")
    assert shell.status_code == 200
    assert shell.headers.get("Cache-Control") == "no-store"
    html = shell.get_data(as_text=True)
    assert "</script>" in html
    assert admin_key not in html
    injected = _extract_inject(html)
    assert injected["apiKey"] == searcher_key
    assert injected["session"]["authenticated"] is True
    assert injected["session"]["user"]["username"] == tricky_username
    assert injected["session"]["permissions"] == ["discover.search"]
