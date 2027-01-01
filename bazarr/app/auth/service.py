# coding=utf-8
"""User and role management service rules for Users and Roles."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, inspect as sa_inspect, select, update

from app.auth import store as auth_store
from app.auth.keys import (
    decrypt_key,
    encrypt_key,
    generate_key,
    hash_key,
    key_prefix,
    normalize_username,
)
from app.authz import PERMISSIONS, close_under_implication
from app.database import TablePasskeyCredentials, TableRoles, TableUsers

logger = logging.getLogger(__name__)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_USERNAME_MAX_LENGTH = 64
_ROLE_NAME_MAX_LENGTH = 64
_ROLE_SLUG_MAX_LENGTH = 64


class AuthServiceError(Exception):
    """Domain error carrying an HTTP status code and user-facing message."""

    def __init__(
        self, message: str, *, status_code: int = 400, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class ValidationServiceError(AuthServiceError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message, status_code=400, code=code)


class ForbiddenServiceError(AuthServiceError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message, status_code=403, code=code)


class NotFoundServiceError(AuthServiceError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message, status_code=404, code=code)


class ConflictServiceError(AuthServiceError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message, status_code=409, code=code)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc).isoformat()
    return str(value)


def _get_session(session: Any | None) -> Any:
    return auth_store.database if session is None else session


def _get_settings(settings_obj: Any | None) -> Any:
    if settings_obj is not None:
        return settings_obj
    from app.config import settings

    return settings


def _ordered_permissions(permissions: Iterable[str]) -> list[str]:
    closed = close_under_implication(permissions)
    return [perm for perm in PERMISSIONS if perm in closed]


def guard_mutations_allowed(settings_obj: Any | None = None) -> None:
    """Refuse user/role mutations while authentication is turned off."""
    cfg = _get_settings(settings_obj)
    if getattr(getattr(cfg, "auth", None), "type", None) is None:
        raise ConflictServiceError(
            "Enable sign-in first",
            code="signin_disabled",
        )


def _validate_username(username: Any) -> tuple[str, str]:
    if not isinstance(username, str):
        raise ValidationServiceError("Username is required")
    cleaned = username.strip()
    if not cleaned:
        raise ValidationServiceError("Username is required")
    if len(cleaned) > _USERNAME_MAX_LENGTH:
        raise ValidationServiceError(
            f"Username must be at most {_USERNAME_MAX_LENGTH} characters"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValidationServiceError("Username contains invalid control characters")
    return cleaned, normalize_username(cleaned)


def _validate_password(
    password: Any, username: str, settings_obj: Any | None = None
) -> str:
    if not isinstance(password, str) or not password:
        raise ValidationServiceError("Password is required")
    cfg = _get_settings(settings_obj)
    min_length = max(
        int(getattr(getattr(cfg, "auth", None), "password_min_length", 8) or 8),
        1,
    )
    if len(password) < min_length:
        raise ValidationServiceError(
            f"Password must be at least {min_length} characters"
        )
    if password.strip().lower() == username.strip().lower():
        raise ValidationServiceError("Password must not match the username")
    return password


def _sync_bootstrap_login_after_credential_change(
    settings_obj: Any,
    *,
    is_bootstrap: bool,
    revoke_sessions: bool = False,
) -> None:
    """Clear cached credential checks, blank stale legacy config.yaml fields,
    and advance ``auth.session_generation`` when requested.

    ``utilities.helper.read_stored_login()`` and ``app.config.validate_auth()``
    delegate to ``app.auth.store.bootstrap_login()`` (backed by ``users``) once
    ``settings.auth.username`` and ``settings.auth.password`` are blank. Keeping
    those legacy config fields blank prevents stale values from shadowing the
    updated bootstrap admin row and avoids writing password hashes back to disk.
    """
    from app.config import settings as live_settings
    from utilities.helper import clear_verified_credentials_cache

    clear_verified_credentials_cache()
    if is_bootstrap and hasattr(settings_obj, "auth"):
        settings_obj.auth.username = ""
        settings_obj.auth.password = ""
    if revoke_sessions and is_bootstrap and settings_obj is live_settings:
        from app.auth.generation import revoke_all_sessions

        revoke_all_sessions()


def _validate_permissions(permissions: Any) -> list[str]:
    if permissions is None or isinstance(permissions, (str, bytes)):
        raise ValidationServiceError("Permissions must be a list of permission names")
    try:
        items = list(permissions)
    except TypeError as exc:
        raise ValidationServiceError(
            "Permissions must be a list of permission names"
        ) from exc
    valid = frozenset(PERMISSIONS)
    unknown = [str(item) for item in items if str(item) not in valid]
    if unknown:
        raise ValidationServiceError(
            f"Unknown permission(s): {', '.join(sorted(set(unknown)))}"
        )
    return _ordered_permissions(str(item) for item in items)


def _normalize_slug(slug: Any, fallback_name: str) -> str:
    raw = fallback_name if slug is None or not str(slug).strip() else str(slug)
    cleaned = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-_")
    if not cleaned:
        raise ValidationServiceError("Role slug must contain letters or digits")
    if len(cleaned) > _ROLE_SLUG_MAX_LENGTH:
        cleaned = cleaned[:_ROLE_SLUG_MAX_LENGTH].rstrip("-_")
    if not cleaned:
        raise ValidationServiceError("Role slug must contain letters or digits")
    return cleaned


def _role_has_admin(role_slug: str, raw_permissions: str | None) -> bool:
    return "admin" in auth_store.expand_permissions(role_slug, raw_permissions)


def _count_enabled_admins(session: Any, *, exclude_user_id: int | None = None) -> int:
    stmt = (
        select(TableUsers.id, TableRoles.slug, TableRoles.permissions)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.enabled == 1)
    )
    if exclude_user_id is not None:
        stmt = stmt.where(TableUsers.id != exclude_user_id)
    rows = session.execute(stmt).all()
    return sum(
        1
        for _uid, slug, perms in rows
        if _role_has_admin(str(slug or ""), str(perms or ""))
    )


def _serialize_role(role: Any, user_count: int = 0) -> dict[str, Any]:
    return {
        "id": int(role.id),
        "slug": str(role.slug),
        "name": str(role.name),
        "permissions": _ordered_permissions(
            auth_store.expand_permissions(str(role.slug), str(role.permissions or "[]"))
        ),
        "builtin": bool(role.builtin),
        "user_count": int(user_count),
    }


def _serialize_user(user: Any, role: Any) -> dict[str, Any]:
    return {
        "id": int(user.id),
        "username": str(user.username),
        "role_id": int(user.role_id),
        "role_slug": str(role.slug),
        "role_name": str(role.name),
        "permissions": _ordered_permissions(
            auth_store.expand_permissions(str(role.slug), str(role.permissions or "[]"))
        ),
        "enabled": bool(user.enabled),
        "is_bootstrap": bool(user.is_bootstrap),
        "has_password": bool(user.password_hash),
        "api_key_prefix": str(user.api_key_prefix or ""),
        "needs_key_rotation": not bool(user.api_key_hash),
        "created_at": _iso_or_none(user.created_at),
        "updated_at": _iso_or_none(user.updated_at),
        "last_used_at": _iso_or_none(user.last_used_at),
        "last_login_at": _iso_or_none(user.last_login_at),
    }


def _master_key_for(settings_obj: Any) -> str:
    from secret_store.crypto import get_master_key

    if hasattr(settings_obj, "general"):
        return get_master_key(settings_obj)
    return get_master_key()


def _hash_password_value(password: str) -> str:
    from utilities.helper import hash_password

    return hash_password(password)


def _verify_password_value(password: str, stored_hash: str) -> bool:
    from utilities.helper import _verify_password

    if not stored_hash:
        return False
    return bool(_verify_password(password, stored_hash))


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------


def list_roles(*, session: Any | None = None) -> list[dict[str, Any]]:
    db = _get_session(session)
    counts = dict(
        db.execute(
            select(TableUsers.role_id, func.count(TableUsers.id)).group_by(
                TableUsers.role_id
            )
        ).all()
    )
    roles = db.execute(select(TableRoles).order_by(TableRoles.id)).scalars().all()
    return [_serialize_role(role, counts.get(role.id, 0)) for role in roles]


def get_role(role_id: int, *, session: Any | None = None) -> dict[str, Any]:
    db = _get_session(session)
    role = db.execute(
        select(TableRoles).where(TableRoles.id == role_id)
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundServiceError("Role not found")
    count = (
        db.execute(
            select(func.count(TableUsers.id)).where(TableUsers.role_id == role_id)
        ).scalar_one()
        or 0
    )
    return _serialize_role(role, int(count))


def create_role(
    name: str,
    permissions: Iterable[str],
    *,
    slug: str | None = None,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    guard_mutations_allowed(settings_obj)
    db = _get_session(session)

    if not isinstance(name, str) or not name.strip():
        raise ValidationServiceError("Role name is required")
    cleaned_name = name.strip()
    if len(cleaned_name) > _ROLE_NAME_MAX_LENGTH:
        raise ValidationServiceError(
            f"Role name must be at most {_ROLE_NAME_MAX_LENGTH} characters"
        )
    cleaned_slug = _normalize_slug(slug, cleaned_name)
    closed_perms = _validate_permissions(permissions)

    existing = db.execute(
        select(TableRoles.id).where(TableRoles.slug == cleaned_slug)
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictServiceError(f"Role slug '{cleaned_slug}' already exists")

    now = _utcnow()
    role = TableRoles(
        slug=cleaned_slug,
        name=cleaned_name,
        permissions=json.dumps(closed_perms),
        builtin=0,
        created_at=now,
        updated_at=now,
    )
    db.add(role)
    db.flush()
    return _serialize_role(role, 0)


def update_role(
    role_id: int,
    *,
    name: str | None = None,
    permissions: Iterable[str] | None = None,
    slug: str | None = None,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    guard_mutations_allowed(settings_obj)
    db = _get_session(session)

    role = db.execute(
        select(TableRoles).where(TableRoles.id == role_id)
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundServiceError("Role not found")

    if int(role.builtin) == 1:
        raise ValidationServiceError("Built-in Administrator role cannot be edited")

    updates: dict[str, Any] = {}
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ValidationServiceError("Role name cannot be empty")
        cleaned_name = name.strip()
        if len(cleaned_name) > _ROLE_NAME_MAX_LENGTH:
            raise ValidationServiceError(
                f"Role name must be at most {_ROLE_NAME_MAX_LENGTH} characters"
            )
        updates["name"] = cleaned_name

    if slug is not None:
        cleaned_slug = _normalize_slug(slug, str(updates.get("name") or role.name))
        if cleaned_slug != role.slug:
            existing = db.execute(
                select(TableRoles.id).where(TableRoles.slug == cleaned_slug)
            ).scalar_one_or_none()
            if existing is not None:
                raise ConflictServiceError(f"Role slug '{cleaned_slug}' already exists")
            updates["slug"] = cleaned_slug

    permissions_changed = False
    closed_perms: list[str] = []
    if permissions is not None:
        closed_perms = _validate_permissions(permissions)
        new_json = json.dumps(closed_perms)
        if new_json != str(role.permissions):
            was_admin = _role_has_admin(str(role.slug), str(role.permissions))
            now_admin = "admin" in closed_perms
            if was_admin and not now_admin:
                bootstrap_on_role = db.execute(
                    select(TableUsers.id).where(
                        TableUsers.role_id == role_id, TableUsers.is_bootstrap == 1
                    )
                ).scalar_one_or_none()
                if bootstrap_on_role is not None:
                    raise ConflictServiceError(
                        "Cannot remove administrator permission from the bootstrap administrator's role"
                    )
                other_admins = db.execute(
                    select(TableUsers.id, TableRoles.slug, TableRoles.permissions)
                    .join(TableRoles, TableUsers.role_id == TableRoles.id)
                    .where(TableUsers.enabled == 1, TableUsers.role_id != role_id)
                ).all()
                if not any(
                    _role_has_admin(str(s or ""), str(p or ""))
                    for _u, s, p in other_admins
                ):
                    raise ConflictServiceError(
                        "Cannot remove administrator permission from the last enabled administrator's role"
                    )
            updates["permissions"] = new_json
            permissions_changed = True

    if updates:
        updates["updated_at"] = _utcnow()
        db.execute(update(TableRoles).where(TableRoles.id == role_id).values(**updates))
        affected_user_ids: list[int] = []
        if permissions_changed:
            affected_user_ids = [
                int(uid)
                for uid in db.execute(
                    select(TableUsers.id).where(TableUsers.role_id == role_id)
                )
                .scalars()
                .all()
            ]
            db.execute(
                update(TableUsers)
                .where(TableUsers.role_id == role_id)
                .values(auth_epoch=TableUsers.auth_epoch + 1, updated_at=_utcnow())
            )
        db.flush()
        auth_store.invalidate_cache()
        for uid in affected_user_ids:
            _disconnect_sockets(uid)
        if permissions_changed:
            logger.info(
                "Auth audit: updated role %r (id=%s) permissions=%s",
                updates.get("slug", role.slug),
                role_id,
                ",".join(closed_perms),
            )

    return get_role(role_id, session=db)


def delete_role(
    role_id: int,
    *,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> None:
    guard_mutations_allowed(settings_obj)
    db = _get_session(session)

    role = db.execute(
        select(TableRoles).where(TableRoles.id == role_id)
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundServiceError("Role not found")

    if int(role.builtin) == 1:
        raise ConflictServiceError("Built-in Administrator role cannot be deleted")

    assigned = (
        db.execute(
            select(func.count(TableUsers.id)).where(TableUsers.role_id == role_id)
        ).scalar_one()
        or 0
    )
    if int(assigned) > 0:
        raise ConflictServiceError("Role is assigned to existing users")

    db.execute(delete(TableRoles).where(TableRoles.id == role_id))
    db.flush()
    auth_store.invalidate_cache()


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


def list_users(*, session: Any | None = None) -> list[dict[str, Any]]:
    db = _get_session(session)
    rows = db.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .order_by(TableUsers.id)
    ).all()
    return [_serialize_user(user, role) for user, role in rows]


def get_user(user_id: int, *, session: Any | None = None) -> dict[str, Any]:
    db = _get_session(session)
    row = db.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.id == user_id)
    ).one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    user, role = row
    return _serialize_user(user, role)


def create_user(
    username: str,
    role_id: int,
    *,
    password: str | None = None,
    enabled: bool = True,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> tuple[dict[str, Any], str]:
    guard_mutations_allowed(settings_obj)
    cfg = _get_settings(settings_obj)
    db = _get_session(session)

    cleaned_username, username_key = _validate_username(username)
    existing = db.execute(
        select(TableUsers.id).where(TableUsers.username_key == username_key)
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictServiceError("Username already exists")

    role = db.execute(
        select(TableRoles).where(TableRoles.id == role_id)
    ).scalar_one_or_none()
    if role is None:
        raise ValidationServiceError("Role not found")

    if password is not None and password != "":
        validated_password = _validate_password(password, cleaned_username, cfg)
        password_hash = _hash_password_value(validated_password)
    else:
        password_hash = ""

    master_key = _master_key_for(cfg)
    plaintext_key = generate_key()
    now = _utcnow()
    user = TableUsers(
        username=cleaned_username,
        username_key=username_key,
        password_hash=password_hash,
        role_id=int(role.id),
        api_key_hash=hash_key(plaintext_key, master_key=master_key),
        api_key_enc=encrypt_key(plaintext_key, master_key=master_key),
        api_key_prefix=key_prefix(plaintext_key),
        enabled=1 if enabled else 0,
        is_bootstrap=0,
        auth_epoch=1,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.flush()
    auth_store.invalidate_cache()
    logger.info(
        "Auth audit: created user %r (id=%s, role=%s, enabled=%s)",
        user.username,
        user.id,
        role.slug,
        bool(user.enabled),
    )
    return _serialize_user(user, role), plaintext_key


def update_user(
    user_id: int,
    *,
    role_id: int | None = None,
    enabled: bool | None = None,
    password: str | None = None,
    caller_user_id: int | None = None,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    guard_mutations_allowed(settings_obj)
    cfg = _get_settings(settings_obj)
    db = _get_session(session)

    row = db.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.id == user_id)
    ).one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    user, current_role = row

    currently_enabled = int(user.enabled) == 1
    currently_admin = _role_has_admin(
        str(current_role.slug), str(current_role.permissions)
    )
    updates: dict[str, Any] = {}
    bump_epoch = False

    target_role = current_role
    if role_id is not None and int(role_id) != int(user.role_id):
        candidate_role = db.execute(
            select(TableRoles).where(TableRoles.id == int(role_id))
        ).scalar_one_or_none()
        if candidate_role is None:
            raise ValidationServiceError("Role not found")
        target_is_admin = _role_has_admin(
            str(candidate_role.slug), str(candidate_role.permissions)
        )
        if int(user.is_bootstrap) == 1 and not target_is_admin:
            raise ConflictServiceError("The bootstrap administrator cannot be demoted")
        if (
            currently_enabled
            and currently_admin
            and not target_is_admin
            and _count_enabled_admins(db, exclude_user_id=int(user.id)) == 0
        ):
            raise ConflictServiceError("Cannot demote the last enabled administrator")
        target_role = candidate_role
        updates["role_id"] = int(candidate_role.id)
        bump_epoch = True

    if enabled is not None:
        desired_enabled = bool(enabled)
        if not desired_enabled:
            if caller_user_id is not None and int(caller_user_id) == int(user.id):
                raise ValidationServiceError("You cannot disable your own account")
            if int(user.is_bootstrap) == 1:
                raise ConflictServiceError(
                    "The bootstrap administrator cannot be disabled"
                )
            if (
                currently_enabled
                and currently_admin
                and _count_enabled_admins(db, exclude_user_id=int(user.id)) == 0
            ):
                raise ConflictServiceError(
                    "Cannot disable the last enabled administrator"
                )
        desired_int = 1 if desired_enabled else 0
        if desired_int != int(user.enabled):
            updates["enabled"] = desired_int
            bump_epoch = True

    if password is not None:
        validated_password = _validate_password(password, str(user.username), cfg)
        updates["password_hash"] = _hash_password_value(validated_password)
        bump_epoch = True

    if updates:
        if bump_epoch:
            updates["auth_epoch"] = int(user.auth_epoch) + 1
        updates["updated_at"] = _utcnow()
        db.execute(
            update(TableUsers).where(TableUsers.id == int(user.id)).values(**updates)
        )
        db.flush()
        if "password_hash" in updates:
            _sync_bootstrap_login_after_credential_change(
                cfg,
                is_bootstrap=int(user.is_bootstrap) == 1,
                revoke_sessions=True,
            )
        auth_store.invalidate_cache()
        if bump_epoch:
            _disconnect_sockets(int(user.id))
        if "role_id" in updates:
            logger.info(
                "Auth audit: changed role for user %r (id=%s) from %s to %s",
                user.username,
                user.id,
                current_role.slug,
                target_role.slug,
            )
        if "enabled" in updates:
            logger.info(
                "Auth audit: %s user %r (id=%s)",
                "enabled" if updates["enabled"] else "disabled",
                user.username,
                user.id,
            )
        if "password_hash" in updates:
            logger.info(
                "Auth audit: reset password for user %r (id=%s)",
                user.username,
                user.id,
            )

    refreshed = db.execute(
        select(TableUsers).where(TableUsers.id == int(user.id))
    ).scalar_one()
    return _serialize_user(refreshed, target_role)


def delete_user(
    user_id: int,
    *,
    caller_user_id: int | None = None,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> None:
    guard_mutations_allowed(settings_obj)
    db = _get_session(session)

    row = db.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.id == user_id)
    ).one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    user, role = row

    if caller_user_id is not None and int(caller_user_id) == int(user.id):
        raise ValidationServiceError("You cannot delete your own account")
    if int(user.is_bootstrap) == 1:
        raise ConflictServiceError("The bootstrap administrator cannot be deleted")
    if (
        int(user.enabled) == 1
        and _role_has_admin(str(role.slug), str(role.permissions))
        and _count_enabled_admins(db, exclude_user_id=int(user.id)) == 0
    ):
        raise ConflictServiceError("Cannot delete the last enabled administrator")

    try:
        conn = db.connection()
        if conn is not None and sa_inspect(conn).has_table("passkey_credentials"):
            db.execute(
                delete(TablePasskeyCredentials).where(
                    TablePasskeyCredentials.user_id == int(user.id)
                )
            )
    except Exception:
        logger.debug(
            "Could not cascade passkey delete for user %s", user.id, exc_info=True
        )
    db.execute(delete(TableUsers).where(TableUsers.id == int(user.id)))
    db.flush()
    auth_store.invalidate_cache()
    _disconnect_sockets(int(user.id))
    logger.info(
        "Auth audit: deleted user %r (id=%s, role=%s)",
        user.username,
        user.id,
        role.slug,
    )


def rotate_user_key(
    user_id: int,
    *,
    session: Any | None = None,
    settings_obj: Any | None = None,
    mirror_fn: Any | None = None,
) -> tuple[dict[str, Any], str]:
    guard_mutations_allowed(settings_obj)
    cfg = _get_settings(settings_obj)
    db = _get_session(session)

    row = db.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.id == user_id)
    ).one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    user, role = row

    master_key = _master_key_for(cfg)
    prior_hash = user.api_key_hash
    prior_enc = user.api_key_enc
    prior_prefix = user.api_key_prefix
    prior_epoch = int(user.auth_epoch)
    prior_updated_at = user.updated_at

    new_key = generate_key()
    db.execute(
        update(TableUsers)
        .where(TableUsers.id == int(user.id))
        .values(
            api_key_hash=hash_key(new_key, master_key=master_key),
            api_key_enc=encrypt_key(new_key, master_key=master_key),
            api_key_prefix=key_prefix(new_key),
            auth_epoch=prior_epoch + 1,
            updated_at=_utcnow(),
        )
    )
    db.flush()

    if int(user.is_bootstrap) == 1:
        try:
            if mirror_fn is not None:
                mirror_fn(new_key)
            else:
                from app.config import mirror_admin_apikey

                mirror_admin_apikey(new_key)
        except Exception:
            db.execute(
                update(TableUsers)
                .where(TableUsers.id == int(user.id))
                .values(
                    api_key_hash=prior_hash,
                    api_key_enc=prior_enc,
                    api_key_prefix=prior_prefix,
                    auth_epoch=prior_epoch,
                    updated_at=prior_updated_at,
                )
            )
            db.flush()
            auth_store.invalidate_cache()
            raise

    auth_store.invalidate_cache()
    _disconnect_sockets(int(user.id))
    logger.info(
        "Auth audit: rotated API key for user %r (id=%s, prefix=%s)",
        user.username,
        user.id,
        key_prefix(new_key),
    )
    refreshed = db.execute(
        select(TableUsers).where(TableUsers.id == int(user.id))
    ).scalar_one()
    return _serialize_user(refreshed, role), new_key


def _disconnect_sockets(user_id: int) -> None:
    try:
        from app.auth.socket import disconnect_user_sockets

        disconnect_user_sockets(user_id)
    except Exception:
        pass


def revoke(user_id: int, *, session: Any | None = None) -> int:
    """Bump ``user_id``'s auth_epoch, invalidate caches, and disconnect sockets."""
    db = _get_session(session)
    row = db.execute(
        select(TableUsers.id, TableUsers.auth_epoch).where(TableUsers.id == user_id)
    ).one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    new_epoch = int(row[1]) + 1
    db.execute(
        update(TableUsers)
        .where(TableUsers.id == int(user_id))
        .values(auth_epoch=new_epoch, updated_at=_utcnow())
    )
    db.flush()
    auth_store.invalidate_cache()
    _disconnect_sockets(int(user_id))
    return new_epoch


def enable_signin(
    password: str,
    *,
    username: str | None = None,
    session: Any | None = None,
    settings_obj: Any | None = None,
    save_settings_fn: Any | None = None,
) -> dict[str, Any]:
    """Set the bootstrap administrator's password and enable form login in one step."""
    cfg = _get_settings(settings_obj)
    if getattr(getattr(cfg, "auth", None), "type", None) is not None:
        raise ConflictServiceError("Sign-in is already enabled")

    db = _get_session(session)
    row = db.execute(
        select(TableUsers, TableRoles)
        .join(TableRoles, TableUsers.role_id == TableRoles.id)
        .where(TableUsers.is_bootstrap == 1)
    ).one_or_none()
    if row is None:
        raise ConflictServiceError("Bootstrap administrator account is missing")
    user, role = row

    updates: dict[str, Any] = {}
    target_username = str(user.username)
    if username is not None and str(username).strip():
        cleaned_username, username_key = _validate_username(username)
        if username_key != str(user.username_key):
            conflict = db.execute(
                select(TableUsers.id).where(
                    TableUsers.username_key == username_key,
                    TableUsers.id != int(user.id),
                )
            ).scalar_one_or_none()
            if conflict is not None:
                raise ConflictServiceError("Username already exists")
        target_username = cleaned_username
        updates["username"] = cleaned_username
        updates["username_key"] = username_key

    validated_password = _validate_password(password, target_username, cfg)
    updates["password_hash"] = _hash_password_value(validated_password)
    updates["auth_epoch"] = int(user.auth_epoch) + 1
    updates["updated_at"] = _utcnow()

    db.execute(
        update(TableUsers).where(TableUsers.id == int(user.id)).values(**updates)
    )
    db.flush()
    _sync_bootstrap_login_after_credential_change(cfg, is_bootstrap=True)

    if save_settings_fn is not None:
        save_settings_fn([("settings-auth-type", ["form"])])
    else:
        from app.config import save_settings

        save_settings([("settings-auth-type", ["form"])])

    auth_store.invalidate_cache()
    refreshed = db.execute(
        select(TableUsers).where(TableUsers.id == int(user.id))
    ).scalar_one()
    return _serialize_user(refreshed, role)


# ---------------------------------------------------------------------------
# Self-service
# ---------------------------------------------------------------------------


def _resolve_self_user(db: Any, user_id: int) -> tuple[Any, Any]:
    if user_id > 0:
        row = db.execute(
            select(TableUsers, TableRoles)
            .join(TableRoles, TableUsers.role_id == TableRoles.id)
            .where(TableUsers.id == user_id)
        ).one_or_none()
    else:
        row = db.execute(
            select(TableUsers, TableRoles)
            .join(TableRoles, TableUsers.role_id == TableRoles.id)
            .where(TableUsers.is_bootstrap == 1)
        ).one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    return row


def change_own_password(
    user_id: int,
    current_password: str,
    new_password: str,
    *,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> int:
    guard_mutations_allowed(settings_obj)
    cfg = _get_settings(settings_obj)
    db = _get_session(session)

    user, _role = _resolve_self_user(db, user_id)
    if not user.password_hash:
        raise ValidationServiceError("This account has no password configured")
    if not _verify_password_value(str(current_password or ""), str(user.password_hash)):
        raise ForbiddenServiceError("Current password is incorrect")

    validated_new = _validate_password(new_password, str(user.username), cfg)
    new_epoch = int(user.auth_epoch) + 1
    db.execute(
        update(TableUsers)
        .where(TableUsers.id == int(user.id))
        .values(
            password_hash=_hash_password_value(validated_new),
            auth_epoch=new_epoch,
            updated_at=_utcnow(),
        )
    )
    db.flush()
    _sync_bootstrap_login_after_credential_change(
        cfg,
        is_bootstrap=int(user.is_bootstrap) == 1,
        revoke_sessions=True,
    )
    auth_store.invalidate_cache()
    _disconnect_sockets(int(user.id))
    return new_epoch


def get_own_api_key(
    user_id: int,
    *,
    session: Any | None = None,
    settings_obj: Any | None = None,
) -> tuple[str, str]:
    cfg = _get_settings(settings_obj)
    db = _get_session(session)
    user, _role = _resolve_self_user(db, user_id)
    if not user.api_key_enc:
        raise NotFoundServiceError("API key is unavailable; rotate to mint a new key")
    master_key = _master_key_for(cfg)
    plaintext = decrypt_key(str(user.api_key_enc), master_key=master_key)
    return plaintext, str(user.api_key_prefix or key_prefix(plaintext))


def rotate_own_key(
    user_id: int,
    *,
    session: Any | None = None,
    settings_obj: Any | None = None,
    mirror_fn: Any | None = None,
) -> tuple[dict[str, Any], str]:
    guard_mutations_allowed(settings_obj)
    db = _get_session(session)
    user, _role = _resolve_self_user(db, user_id)
    return rotate_user_key(
        int(user.id),
        session=db,
        settings_obj=settings_obj,
        mirror_fn=mirror_fn,
    )
