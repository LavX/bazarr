# coding=utf-8
"""Principal resolution, short-TTL lookup cache, and usage timestamp throttling."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from datetime import datetime
from threading import Lock
from typing import Any

from sqlalchemy import select, update as sa_update

from app.authz import PERMISSIONS, close_under_implication
from app.database import TableRoles, TableUsers, database

from .keys import decrypt_key, hash_key, normalize_username
from .principal import Principal

logger = logging.getLogger(__name__)

_ALL_PERMISSIONS: frozenset[str] = frozenset(PERMISSIONS)

_CACHE_TTL = 30.0
_BASIC_CACHE_TTL = 60.0
_MAX_CACHE_ENTRIES = 1024
_LAST_USED_MIN_INTERVAL = 60.0

_cache_lock = Lock()
_cache: dict[str, tuple[float, Principal | None]] = {}
_id_cache: dict[int, tuple[float, Principal | None]] = {}
_basic_cache: dict[str, tuple[float, Principal]] = {}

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
    known = [p for p in parsed if isinstance(p, str) and p in _ALL_PERMISSIONS]
    return close_under_implication(known)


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
    """Drop all cached API-key, user-id, and Basic credential resolutions."""
    with _cache_lock:
        _cache.clear()
        _id_cache.clear()
        _basic_cache.clear()
    try:
        from utilities.helper import clear_verified_credentials_cache

        clear_verified_credentials_cache()
    except Exception:
        pass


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
    uid = int(user_id)
    now = time.monotonic()
    with _cache_lock:
        hit = _id_cache.get(uid)
        if hit is not None and hit[0] > now:
            cached = hit[1]
            return None if cached is None else replace(cached, via=via)

    pair = _query_user_with_role_by_id(uid)
    principal: Principal | None = None
    if pair is not None:
        user_row, role_row = pair
        if int(user_row.enabled) == 1:
            principal = _row_to_principal(user_row, role_row, via=via)

    with _cache_lock:
        if len(_id_cache) >= _MAX_CACHE_ENTRIES:
            expired = [k for k, (exp, _) in _id_cache.items() if exp <= now]
            for k in expired:
                del _id_cache[k]
            if len(_id_cache) >= _MAX_CACHE_ENTRIES:
                _id_cache.clear()
        _id_cache[uid] = (now + _CACHE_TTL, principal)

    return principal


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


def _query_user_with_role_by_username_key(username_key: str) -> Any:
    return database.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.username_key == username_key)
    ).first()


def lookup_user_by_username(username: str | None) -> tuple[Any, Any] | None:
    """Return ``(user_row, role_row)`` matching ``username`` case-insensitively, or None."""
    if not username or not isinstance(username, str):
        return None
    norm = normalize_username(username)
    if not norm:
        return None
    try:
        pair = _query_user_with_role_by_username_key(norm)
    except Exception:
        return None
    if pair is None:
        return None
    return pair[0], pair[1]


def authenticate_password(
    username: str | None,
    password: str | None,
    *,
    use_basic_cache: bool = False,
) -> tuple[Principal | None, bool]:
    """Verify ``(username, password)`` against an enabled user row.

    When ``use_basic_cache`` is True, verified credentials are cached for 60 s
    under a keyed HMAC of ``(username_key, password, auth_epoch)`` so repeated
    Basic-auth requests (such as poster grids) avoid re-running PBKDF2.
    Legacy MD5 password hashes are upgraded inline to PBKDF2 on success.
    Returns ``(principal, upgraded_md5)``.
    """
    if (
        not username
        or not isinstance(username, str)
        or password is None
        or not isinstance(password, str)
    ):
        return None, False

    from utilities.helper import (
        _get_dummy_password_hash,
        _is_legacy_md5,
        _verify_password,
        hash_password,
    )

    pair = lookup_user_by_username(username)
    if pair is None:
        _verify_password(password, _get_dummy_password_hash())
        return None, False
    user_row, role_row = pair
    if int(user_row.enabled) != 1:
        _verify_password(password, _get_dummy_password_hash())
        return None, False
    stored_hash = str(user_row.password_hash or "")
    if not stored_hash:
        _verify_password(password, _get_dummy_password_hash())
        return None, False

    via = "basic" if use_basic_cache else "session"
    norm_user = str(user_row.username_key)
    epoch = int(user_row.auth_epoch)
    cache_digest = ""
    if use_basic_cache:
        cache_digest = hash_key(f"{norm_user}\0{password}\0{epoch}")
        now = time.monotonic()
        with _cache_lock:
            hit = _basic_cache.get(cache_digest)
            if hit is not None and hit[0] > now and hit[1].auth_epoch == epoch:
                return _row_to_principal(user_row, role_row, via="basic"), False

    is_legacy = _is_legacy_md5(stored_hash)
    valid = _verify_password(password, stored_hash)
    if is_legacy:
        # Legacy MD5 verification is fast; run dummy PBKDF2 work so response
        # timing does not distinguish MD5 accounts from PBKDF2 accounts.
        _verify_password(password, _get_dummy_password_hash())
    if not valid:
        return None, False

    upgraded = False
    if _is_legacy_md5(stored_hash):
        try:
            new_hash = hash_password(password)
            database.execute(
                sa_update(TableUsers)
                .where(
                    TableUsers.id == int(user_row.id),
                    TableUsers.password_hash == stored_hash,
                )
                .values(password_hash=new_hash, updated_at=datetime.now())
            )
            upgraded = True
        except Exception:
            logger.exception(
                "Inline password hash upgrade failed for user %s", user_row.id
            )

    principal = _row_to_principal(user_row, role_row, via=via)
    if use_basic_cache and cache_digest:
        now = time.monotonic()
        with _cache_lock:
            if len(_basic_cache) >= _MAX_CACHE_ENTRIES:
                expired = [k for k, (exp, _) in _basic_cache.items() if exp <= now]
                for k in expired:
                    del _basic_cache[k]
                if len(_basic_cache) >= _MAX_CACHE_ENTRIES:
                    _basic_cache.clear()
            _basic_cache[cache_digest] = (now + _BASIC_CACHE_TTL, principal)

    return principal, upgraded


def record_last_login(user_id: int) -> None:
    """Record ``last_login_at`` for ``user_id``."""
    if not user_id or int(user_id) <= 0:
        return
    try:
        database.execute(
            sa_update(TableUsers)
            .where(TableUsers.id == int(user_id))
            .values(last_login_at=datetime.now())
        )
    except Exception:
        logger.debug("record_last_login failed for user %s", user_id, exc_info=True)


def bump_user_epoch(user_id: int) -> int | None:
    """Increment ``auth_epoch`` for ``user_id`` and clear credential caches."""
    if not user_id or int(user_id) <= 0:
        return None
    try:
        database.execute(
            sa_update(TableUsers)
            .where(TableUsers.id == int(user_id))
            .values(
                auth_epoch=TableUsers.auth_epoch + 1,
                updated_at=datetime.now(),
            )
        )
        new_epoch = database.execute(
            select(TableUsers.auth_epoch).where(TableUsers.id == int(user_id))
        ).scalar_one_or_none()
        invalidate_cache()
        try:
            from app.auth.socket import disconnect_user_sockets

            disconnect_user_sockets(int(user_id))
        except Exception:
            pass
        return int(new_epoch) if new_epoch is not None else None
    except Exception:
        logger.debug("bump_user_epoch failed for user %s", user_id, exc_info=True)
        return None


def get_decrypted_user_key(user_id: int) -> str | None:
    """Decrypt and return the API key stored for ``user_id`` (or bootstrap admin if 0)."""
    try:
        if int(user_id) > 0:
            enc = database.execute(
                select(TableUsers.api_key_enc).where(
                    TableUsers.id == int(user_id),
                    TableUsers.enabled == 1,
                )
            ).scalar_one_or_none()
        else:
            enc = database.execute(
                select(TableUsers.api_key_enc).where(
                    TableUsers.is_bootstrap == 1,
                    TableUsers.enabled == 1,
                )
            ).scalar_one_or_none()
    except Exception:
        return None
    if not enc:
        return None
    try:
        return decrypt_key(str(enc))
    except Exception:
        return None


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
