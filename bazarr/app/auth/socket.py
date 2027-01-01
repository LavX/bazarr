# coding=utf-8
"""Socket.IO connection authentication, room membership, and live revocation."""

from __future__ import annotations

import logging
import threading
from typing import Any

from flask import request
from flask_socketio import disconnect as socketio_disconnect, join_room

from app.auth.principal import Principal
from app.auth.session import (
    is_session_authenticated,
    session_auth_epoch,
    session_user_id,
)
from app.auth.store import (
    authenticate_password,
    bootstrap_principal,
    resolve_api_key,
    resolve_user_id,
)
from app.authz import PERMISSIONS, close_under_implication
from app.config import settings as live_settings
from utilities.security_guards import api_key_matches

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_user_sids: dict[int, set[str]] = {}
_sid_user: dict[str, int] = {}


def _fallback_admin(via: str) -> Principal:
    return Principal(
        user_id=0,
        username="admin",
        role_slug="administrator",
        permissions=frozenset(PERMISSIONS),
        auth_epoch=1,
        is_bootstrap=True,
        via=via,
    )


def _rooms_for_principal(principal: Principal) -> list[str]:
    rooms = ["perm:any"]
    if principal.user_id > 0:
        rooms.append(f"user:{principal.user_id}")
    closed = close_under_implication(principal.permissions)
    rooms.extend(f"perm:{perm}" for perm in PERMISSIONS if perm in closed)
    return rooms


def _record_sid(user_id: int, sid: str) -> None:
    with _lock:
        _user_sids.setdefault(user_id, set()).add(sid)
        _sid_user[sid] = user_id


def _drop_sid(sid: str) -> None:
    with _lock:
        uid = _sid_user.pop(sid, None)
        if uid is not None:
            sids = _user_sids.get(uid)
            if sids is not None:
                sids.discard(sid)
                if not sids:
                    _user_sids.pop(uid, None)


def clear_tracked_sockets() -> None:
    """Reset in-memory sid tracking (for isolated tests)."""
    with _lock:
        _user_sids.clear()
        _sid_user.clear()


def resolve_socket_principal(
    auth: Any = None,
    *,
    settings_obj: Any | None = None,
    is_session_fn: Any | None = None,
) -> Principal | None:
    """Resolve the connecting Socket.IO principal from session, Basic, or API key."""
    cfg = live_settings if settings_obj is None else settings_obj
    check_session = is_session_authenticated if is_session_fn is None else is_session_fn
    auth_type = getattr(getattr(cfg, "auth", None), "type", None)

    if auth_type == "form" and check_session():
        uid = session_user_id()
        epoch = session_auth_epoch()
        if uid is not None:
            principal = resolve_user_id(uid, via="socket_session")
            if principal is None or epoch is None or principal.auth_epoch != epoch:
                return None
            return principal
        return bootstrap_principal(via="socket_session") or _fallback_admin(
            "socket_session"
        )

    if auth_type == "basic":
        basic = request.authorization
        if basic and basic.username is not None and basic.password is not None:
            principal, _upgraded = authenticate_password(
                basic.username, basic.password, use_basic_cache=True
            )
            if principal is not None:
                return principal
            from utilities import helper

            helper_auth = getattr(helper.settings, "auth", None)
            if (
                getattr(cfg.auth, "username", "")
                or getattr(cfg.auth, "password", "")
                or getattr(helper_auth, "username", "")
                or getattr(helper_auth, "password", "")
            ):
                if helper.check_credentials(
                    basic.username, basic.password, request, log_success=False
                ):
                    return bootstrap_principal(via="socket_basic") or _fallback_admin(
                        "socket_basic"
                    )

    supplied = None
    if isinstance(auth, dict):
        supplied = auth.get("apiKey") or auth.get("apikey")

    if isinstance(supplied, str) and supplied:
        principal = resolve_api_key(supplied)
        if principal is not None:
            return principal
        configured_key = getattr(getattr(cfg, "auth", None), "apikey", None)
        if api_key_matches(supplied, configured_key):
            return bootstrap_principal(via="socket_apikey") or _fallback_admin(
                "socket_apikey"
            )

    return None


def authorize_socket_connection(
    auth: Any = None,
    *,
    settings_obj: Any | None = None,
    is_session_fn: Any | None = None,
) -> bool:
    """Authenticate a Socket.IO connect attempt and join its permission/user rooms."""
    try:
        principal = resolve_socket_principal(
            auth, settings_obj=settings_obj, is_session_fn=is_session_fn
        )
        if principal is None:
            return False

        sid = getattr(request, "sid", None)
        if sid:
            sid_str = str(sid)
            if principal.user_id > 0:
                _record_sid(principal.user_id, sid_str)
                live = resolve_user_id(principal.user_id, via=principal.via)
                if (
                    live is None
                    or live.auth_epoch != principal.auth_epoch
                    or live.permissions != principal.permissions
                ):
                    _drop_sid(sid_str)
                    return False
            for room in _rooms_for_principal(principal):
                join_room(room)
        return True
    except Exception:
        logger.exception("Socket authorization failed, refusing the connection")
        return False


def handle_socket_disconnect() -> None:
    """Clean up sid tracking when a Socket.IO client disconnects."""
    sid = getattr(request, "sid", None)
    if sid:
        _drop_sid(str(sid))


def disconnect_user_sockets(user_id: int) -> int:
    """Disconnect all active Socket.IO connections belonging to ``user_id``."""
    with _lock:
        sids = list(_user_sids.pop(int(user_id), ()))
        for sid in sids:
            _sid_user.pop(sid, None)

    if not sids:
        return 0

    from app.app import socketio

    disconnected = 0
    for sid in sids:
        try:
            server = getattr(socketio, "server", None)
            if server is not None:
                server.disconnect(sid, namespace="/")
            else:
                socketio_disconnect(sid=sid, namespace="/")
            disconnected += 1
        except Exception:
            logger.debug("Could not disconnect socket sid %s", sid, exc_info=True)
    return disconnected
