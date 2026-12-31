# coding=utf-8
"""Principal resolution, short-TTL lookup cache, and usage timestamp throttling."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from threading import Lock
from typing import Any

from sqlalchemy import select, update as sa_update

from app.database import TableRoles, TableUsers, database

from .keys import hash_key
from .principal import Principal

logger = logging.getLogger(__name__)

# Canonical permission names; moved to app.authz when authorization enforcement lands.
PERMISSIONS: tuple[str, ...] = (
    "discover.search",
    "library.read",
    "subtitles.write",
    "subtitles.translate",
    "library.manage",
    "admin",
)

_ALL_PERMISSIONS: frozenset[str] = frozenset(PERMISSIONS)

_CACHE_TTL = 30.0
_MAX_CACHE_ENTRIES = 1024
_LAST_USED_MIN_INTERVAL = 60.0

_cache_lock = Lock()
_cache: dict[str, tuple[float, Principal | None]] = {}

_last_used_lock = Lock()
_last_used_written: dict[int, float] = {}


def expand_permissions(role_slug: str, raw_permissions: str | None) -> frozenset[str]:
    """Expand a role's stored permission JSON into a closed permission set."""
    if role_slug == "administrator":
        return _ALL_PERMISSIONS
    if not raw_permissions:
        return frozenset()
    try:
        parsed = json.loads(raw_permissions)
    except (ValueError, TypeError):
        return frozenset()
    if not isinstance(parsed, list):
        return frozenset()
    granted = frozenset(
        p for p in parsed if isinstance(p, str) and p in _ALL_PERMISSIONS
    )
    if "admin" in granted:
        return _ALL_PERMISSIONS
    return granted


def _row_to_principal(user_row, role_row, *, via: str) -> Principal:
    return Principal(
        user_id=int(user_row.id),
        username=str(user_row.username),
        role_slug=str(role_row.slug),
        permissions=expand_permissions(str(role_row.slug), role_row.permissions),
        auth_epoch=int(user_row.auth_epoch),
        is_bootstrap=int(user_row.is_bootstrap) == 1,
        via=via,
    )


def invalidate_cache() -> None:
    """Drop all cached API-key principal resolutions."""
    with _cache_lock:
        _cache.clear()


def _reset_last_used_throttle() -> None:
    """Reset the in-process last_used_at write throttle (for tests)."""
    with _last_used_lock:
        _last_used_written.clear()


def _query_user_with_role_by_key_hash(key_digest: str) -> Any:
    return database.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.api_key_hash == key_digest)
    ).first()


def _query_user_with_role_by_id(user_id: int) -> Any:
    return database.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.id == int(user_id))
    ).first()


def _query_bootstrap_user_with_role() -> Any:
    return database.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.is_bootstrap == 1)
    ).first()


def resolve_api_key(key: str | None) -> Principal | None:
    """Resolve an API key to an enabled user's Principal, or None."""
    if not key or not isinstance(key, str):
        return None
    digest = hash_key(key)
    if not digest:
        return None

    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(digest)
        if hit is not None and hit[0] > now:
            return hit[1]

    pair = _query_user_with_role_by_key_hash(digest)
    principal: Principal | None = None
    if pair is not None:
        user_row, role_row = pair
        if int(user_row.enabled) == 1:
            principal = _row_to_principal(user_row, role_row, via="apikey")

    with _cache_lock:
        if len(_cache) >= _MAX_CACHE_ENTRIES:
            expired = [k for k, (exp, _) in _cache.items() if exp <= now]
            for k in expired:
                del _cache[k]
            if len(_cache) >= _MAX_CACHE_ENTRIES:
                _cache.clear()
        _cache[digest] = (now + _CACHE_TTL, principal)

    return principal


def resolve_user_id(user_id: int, *, via: str = "session") -> Principal | None:
    """Resolve a user id to an enabled user's Principal, or None."""
    pair = _query_user_with_role_by_id(user_id)
    if pair is None:
        return None
    user_row, role_row = pair
    if int(user_row.enabled) != 1:
        return None
    return _row_to_principal(user_row, role_row, via=via)


def bootstrap_principal(*, via: str = "implicit") -> Principal | None:
    """Return the Principal for the bootstrap admin row, or None if absent."""
    pair = _query_bootstrap_user_with_role()
    if pair is None:
        return None
    user_row, role_row = pair
    return _row_to_principal(user_row, role_row, via=via)


def bootstrap_login() -> tuple[str, str]:
    """Return ``(username, password_hash)`` for the enabled bootstrap admin, or ``('', '')``."""
    try:
        row = database.execute(
            select(TableUsers.username, TableUsers.password_hash).where(
                TableUsers.is_bootstrap == 1,
                TableUsers.enabled == 1,
            )
        ).first()
    except Exception:
        return "", ""
    if row is None:
        return "", ""
    return str(row[0] or ""), str(row[1] or "")


def upgrade_bootstrap_password_hash(
    new_hash: str, expected_hash: str | None = None
) -> bool:
    """Update the bootstrap admin's password_hash in place if ``expected_hash`` still matches."""
    stmt = (
        sa_update(TableUsers)
        .where(TableUsers.is_bootstrap == 1)
        .values(password_hash=new_hash, updated_at=datetime.now())
    )
    if expected_hash is not None:
        stmt = stmt.where(TableUsers.password_hash == expected_hash)
    result = database.execute(stmt)
    if getattr(result, "rowcount", 0) == 0:
        return False
    invalidate_cache()
    return True


def touch_last_used(user_id: int) -> None:
    """Record ``last_used_at`` for ``user_id`` at most once per 60 seconds."""
    uid = int(user_id)
    now = time.monotonic()
    with _last_used_lock:
        last = _last_used_written.get(uid)
        if last is not None and (now - last) < _LAST_USED_MIN_INTERVAL:
            return
        _last_used_written[uid] = now

    try:
        database.execute(
            sa_update(TableUsers)
            .where(TableUsers.id == uid)
            .values(last_used_at=datetime.now())
        )
    except Exception:
        logger.debug("touch_last_used failed for user %s", uid, exc_info=True)
        with _last_used_lock:
            _last_used_written.pop(uid, None)
