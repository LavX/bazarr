# coding=utf-8
"""Socket.IO per-user room delivery and revocation disconnect tests."""

from __future__ import annotations

from sqlalchemy import select

from app.auth import service as auth_service, socket as auth_socket, store as auth_store
from app.database import TableRoles
from auth_test_helpers import seed_bootstrap_admin


def _build_socket_app(monkeypatch, tmp_path):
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
    return flask_app, socketio


def _role_id(slug: str) -> int:
    return int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == slug)
        ).scalar_one()
    )


def test_socket_connect_rooms_per_permission_delivery_and_revocation(
    monkeypatch, tmp_path
):
    from app.config import settings
    from app.event_handler import event_stream
    from utilities import helper

    auth_socket.clear_tracked_sockets()
    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")

    _admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-socket-room-key-0000000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    flask_app, socketio = _build_socket_app(monkeypatch, tmp_path)

    searcher, searcher_key = auth_service.create_user(
        "searcher_sock", _role_id("searcher"), password="searcher-secret-pw"
    )
    searcher_id = searcher["id"]

    # Unauthenticated connect and query-string API key are refused under form auth.
    unauth = socketio.test_client(flask_app)
    assert not unauth.is_connected()
    qs_client = socketio.test_client(flask_app, query_string=f"apikey={searcher_key}")
    assert not qs_client.is_connected()

    # Admin and Searcher both connect with their own keys.
    admin_client = socketio.test_client(flask_app, auth={"apikey": admin_key})
    searcher_client = socketio.test_client(flask_app, auth={"apiKey": searcher_key})
    assert admin_client.is_connected()
    assert searcher_client.is_connected()

    # Clear any initial events.
    admin_client.get_received()
    searcher_client.get_received()

    # Library event reaches Admin, NOT Searcher.
    event_stream(type="series", action="update", payload=42)
    admin_events = [
        ev["args"][0] for ev in admin_client.get_received() if ev["name"] == "data"
    ]
    searcher_events = [
        ev["args"][0] for ev in searcher_client.get_received() if ev["name"] == "data"
    ]
    assert any(e["type"] == "series" and e["payload"] == 42 for e in admin_events)
    assert searcher_events == []

    # Shared languages event reaches BOTH Admin and Searcher.
    event_stream(type="languages", action="update")
    admin_langs = [
        ev["args"][0] for ev in admin_client.get_received() if ev["name"] == "data"
    ]
    searcher_langs = [
        ev["args"][0] for ev in searcher_client.get_received() if ev["name"] == "data"
    ]
    assert any(e["type"] == "languages" for e in admin_langs)
    assert any(e["type"] == "languages" for e in searcher_langs)

    # Admin-only settings event reaches Admin, NOT Searcher.
    event_stream(type="settings", action="update")
    admin_settings = [
        ev["args"][0] for ev in admin_client.get_received() if ev["name"] == "data"
    ]
    searcher_settings = [
        ev["args"][0] for ev in searcher_client.get_received() if ev["name"] == "data"
    ]
    assert any(e["type"] == "settings" for e in admin_settings)
    assert searcher_settings == []

    # User-targeted event reaches only that user's room.
    event_stream(type="jobs", action="update", payload=99, user_id=searcher_id)
    assert admin_client.get_received() == []
    targeted = [
        ev["args"][0] for ev in searcher_client.get_received() if ev["name"] == "data"
    ]
    assert any(e["type"] == "jobs" and e["payload"] == 99 for e in targeted)

    # Revoking (or logout epoch bump) disconnects their live socket.
    auth_service.revoke(searcher_id)
    assert not searcher_client.is_connected()
    assert admin_client.is_connected()

    # Reconnect and verify logout (bump_user_epoch) disconnects live sockets too.
    searcher_client = socketio.test_client(flask_app, auth={"apiKey": searcher_key})
    assert searcher_client.is_connected()
    auth_store.bump_user_epoch(searcher_id)
    assert not searcher_client.is_connected()

    # Reconnect and verify disabling the user directly disconnects and blocks reconnect.
    searcher_client = socketio.test_client(flask_app, auth={"apiKey": searcher_key})
    assert searcher_client.is_connected()
    auth_service.update_user(searcher_id, enabled=False)
    assert not searcher_client.is_connected()
    reconnect = socketio.test_client(flask_app, auth={"apiKey": searcher_key})
    assert not reconnect.is_connected()

    admin_client.disconnect()


def test_authorize_socket_rechecks_principal_after_recording_sid(monkeypatch):
    """Revocation racing between credential resolution and sid registration refuses the connect."""
    from flask import Flask
    from app.config import settings
    from utilities import helper

    auth_socket.clear_tracked_sockets()
    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")

    seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-toctou-key-000000000000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    user, user_key = auth_service.create_user(
        "raced_user", _role_id("searcher"), password="raced-secret-pw"
    )
    user_id = int(user["id"])

    joined_rooms: list[str] = []
    monkeypatch.setattr(auth_socket, "join_room", joined_rooms.append)

    real_record_sid = auth_socket._record_sid

    def racing_record_sid(uid: int, sid: str) -> None:
        # Simulate disabling the user right before their sid is recorded.
        auth_service.update_user(uid, enabled=False)
        real_record_sid(uid, sid)

    monkeypatch.setattr(auth_socket, "_record_sid", racing_record_sid)

    flask_app = Flask(__name__)
    with flask_app.test_request_context("/api/socket.io/"):
        from flask import request as flask_request

        setattr(flask_request, "sid", "sid-raced-1")
        allowed = auth_socket.authorize_socket_connection(
            {"apiKey": user_key}, settings_obj=settings
        )

    assert allowed is False
    assert joined_rooms == []
    assert auth_socket.disconnect_user_sockets(user_id) == 0
