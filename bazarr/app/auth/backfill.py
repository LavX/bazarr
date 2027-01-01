# coding=utf-8
"""Boot-time seeding of default roles and import of the bootstrap admin user."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime

from sqlalchemy import inspect as sa_inspect, insert, select, update as sa_update

from app.database import System, TableRoles, TableUsers
from secret_store import crypto as _secret_crypto

from .keys import (
    decrypt_key,
    encrypt_key,
    generate_key,
    hash_key,
    key_prefix,
    normalize_username,
)
from .store import PERMISSIONS, invalidate_cache

logger = logging.getLogger(__name__)

RESET_ADMIN_PASSWORD_ENV = "BAZARR_RESET_ADMIN_PASSWORD"

STARTER_ROLES: tuple[tuple[str, str, tuple[str, ...], int], ...] = (
    ("administrator", "Administrator", PERMISSIONS, 1),
    ("searcher", "Searcher", ("discover.search",), 0),
    ("viewer", "Viewer", ("discover.search", "library.read"), 0),
    (
        "librarian",
        "Librarian",
        ("discover.search", "library.read", "subtitles.write"),
        0,
    ),
)


def _is_live_settings(settings_obj) -> bool:
    try:
        from app import config as app_config

        return settings_obj is app_config.settings
    except Exception:
        return False


def _ensure_roles(session, *, seed_starters: bool) -> int:
    """Ensure the built-in Administrator role exists and covers all permissions.

    When ``seed_starters`` is True (first boot before any users exist), also
    create the editable starter roles (Searcher, Viewer, Librarian) if absent.
    Returns the Administrator role id.
    """
    existing = {
        row.slug: row for row in session.execute(select(TableRoles)).scalars().all()
    }
    now = datetime.now()
    roles_to_ensure = STARTER_ROLES if seed_starters else STARTER_ROLES[:1]

    for slug, name, perms, builtin in roles_to_ensure:
        encoded_perms = json.dumps(list(perms))
        row = existing.get(slug)
        if row is None:
            session.execute(
                insert(TableRoles).values(
                    slug=slug,
                    name=name,
                    permissions=encoded_perms,
                    builtin=builtin,
                    created_at=now,
                    updated_at=now,
                )
            )
        elif slug == "administrator":
            # Refresh Administrator's stored permission list if new permissions
            # were added in a later release; leave untouched when already current.
            try:
                current_perms = json.loads(row.permissions or "[]")
            except (ValueError, TypeError):
                current_perms = []
            if set(current_perms) != set(perms) or int(row.builtin) != 1:
                session.execute(
                    sa_update(TableRoles)
                    .where(TableRoles.id == int(row.id))
                    .values(
                        permissions=encoded_perms,
                        builtin=1,
                        updated_at=now,
                    )
                )

    admin_id = session.execute(
        select(TableRoles.id).where(TableRoles.slug == "administrator")
    ).scalar_one()
    return int(admin_id)


def _check_undecryptable_keys(session, master_key: str, settings_obj=None) -> None:
    """Invalidate and log any user whose encrypted API key cannot be decrypted.

    For the bootstrap administrator, re-wraps the configured ``settings.auth.apikey``
    under the active master key whenever the stored key cannot be decrypted (or
    its hash is empty), even when startup minted a fresh key with a different
    prefix, so the admin can still sign in and rotate affected users. Other rows
    are marked with ``api_key_hash = ''`` so the broken key cannot match any
    request and the user is flagged for rotation. Never aborts boot.
    """
    configured_key = (
        str(getattr(getattr(settings_obj, "auth", None), "apikey", "") or "").strip()
        if settings_obj is not None
        else ""
    )
    rows = session.execute(
        select(
            TableUsers.id,
            TableUsers.username,
            TableUsers.is_bootstrap,
            TableUsers.api_key_enc,
            TableUsers.api_key_hash,
            TableUsers.api_key_prefix,
            TableUsers.auth_epoch,
        ).where(
            (TableUsers.api_key_enc != "") | (TableUsers.is_bootstrap == 1),
        )
    ).all()
    marked = 0
    for (
        user_id,
        username,
        is_bootstrap,
        api_key_enc,
        api_key_hash,
        api_key_prefix,
        auth_epoch,
    ) in rows:
        if not bool(is_bootstrap) and (not api_key_enc or not api_key_hash):
            continue
        needs_rewrap = not api_key_hash or not api_key_enc
        if not needs_rewrap:
            try:
                decrypt_key(api_key_enc, master_key=master_key)
            except ValueError:
                needs_rewrap = True
        if not needs_rewrap:
            continue

        if bool(is_bootstrap) and configured_key:
            new_prefix = key_prefix(configured_key)
            updates: dict[str, object] = {
                "api_key_hash": hash_key(configured_key, master_key=master_key),
                "api_key_enc": encrypt_key(configured_key, master_key=master_key),
                "api_key_prefix": new_prefix,
                "updated_at": datetime.now(),
            }
            if api_key_prefix != new_prefix:
                updates["auth_epoch"] = int(auth_epoch) + 1
            session.execute(
                sa_update(TableUsers)
                .where(TableUsers.id == int(user_id))
                .values(**updates)
            )
            logger.warning(
                "Bootstrap administrator %r (id=%s) API key could not be "
                "decrypted under the current master key; re-wrapped from "
                "configured apikey",
                username,
                user_id,
            )
            marked += 1
            continue

        if api_key_hash:
            session.execute(
                sa_update(TableUsers)
                .where(TableUsers.id == int(user_id))
                .values(api_key_hash="", updated_at=datetime.now())
            )
            logger.warning(
                "User %r (id=%s) has an API key that cannot be decrypted under "
                "the current master key; marked for rotation",
                username,
                user_id,
            )
            marked += 1
    if marked:
        invalidate_cache()


def _system_has_reset_hash_column(session) -> bool:
    try:
        conn = session.connection()
    except Exception:
        return False
    if conn is None:
        return False
    inspector = sa_inspect(conn)
    if not inspector.has_table("system"):
        return False
    return any(
        col["name"] == "admin_reset_hash" for col in inspector.get_columns("system")
    )


def apply_admin_password_reset(
    session,
    settings_obj=None,
    *,
    reset_password: str | None = None,
) -> bool:
    """Apply ``BAZARR_RESET_ADMIN_PASSWORD`` once per distinct non-empty value.

    Stores a salted PBKDF2 verifier of the last applied value in
    ``system.admin_reset_hash`` so leaving the environment variable set across
    restarts does not clobber a later password change or re-revoke sessions,
    without weakening offline cracking resistance. Never logs the password value.
    """
    raw = (
        os.environ.get(RESET_ADMIN_PASSWORD_ENV, "")
        if reset_password is None
        else reset_password
    )
    has_system_col = _system_has_reset_hash_column(session)
    if not isinstance(raw, str) or not raw.strip():
        if has_system_col:
            sys_row = session.execute(select(System).limit(1)).scalar_one_or_none()
            if sys_row is not None and sys_row.admin_reset_hash is not None:
                session.execute(
                    sa_update(System)
                    .where(System.id == int(sys_row.id))
                    .values(admin_reset_hash=None)
                )
        return False

    from utilities.helper import _verify_password, hash_password

    if has_system_col:
        sys_row = session.execute(select(System).limit(1)).scalar_one_or_none()
        stored_reset = (
            str(sys_row.admin_reset_hash or "") if sys_row is not None else ""
        )
        if (
            stored_reset
            and stored_reset.startswith("pbkdf2:")
            and _verify_password(raw, stored_reset)
        ):
            return False

    admin = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1).limit(1)
    ).scalar_one_or_none()
    if admin is None:
        return False

    now = datetime.now()
    pw_hash = hash_password(raw)
    reset_verifier = hash_password(raw)
    session.execute(
        sa_update(TableUsers)
        .where(TableUsers.id == int(admin.id))
        .values(
            password_hash=pw_hash,
            enabled=1,
            auth_epoch=int(admin.auth_epoch) + 1,
            updated_at=now,
        )
    )
    if has_system_col:
        sys_row = session.execute(select(System).limit(1)).scalar_one_or_none()
        if sys_row is None:
            session.execute(
                insert(System).values(
                    configured="0", updated="0", admin_reset_hash=reset_verifier
                )
            )
        else:
            session.execute(
                sa_update(System)
                .where(System.id == int(sys_row.id))
                .values(admin_reset_hash=reset_verifier)
            )
    invalidate_cache()
    from app.config import settings as live_settings

    if settings_obj is None or settings_obj is live_settings:
        try:
            from app.auth.generation import revoke_all_sessions

            revoke_all_sessions()
        except Exception:
            logger.debug(
                "Could not advance session generation during admin password reset",
                exc_info=True,
            )
    logger.warning(
        "Reset password for bootstrap administrator %r via %s and revoked "
        "existing sessions. Unset %s after signing in.",
        admin.username,
        RESET_ADMIN_PASSWORD_ENV,
        RESET_ADMIN_PASSWORD_ENV,
    )
    return True


def backfill_users(session, settings_obj) -> None:
    """Idempotent boot seeding of roles and import of the configured admin user.

    - Ensures the built-in Administrator role exists and carries every
      permission; on a fresh users table also seeds Searcher, Viewer and
      Librarian.
    - When the ``users`` table is empty, imports the configured admin from
      ``settings_obj.auth`` (defaulting username to ``"admin"``), storing the
      password hash verbatim (including legacy MD5 or empty string) and the
      configured API key (generating one and logging its prefix if empty).
      Blanks ``auth.username`` and ``auth.password`` after import while keeping
      ``auth.apikey`` as a permanent mirror of the bootstrap admin's key.
    - Checks existing rows for undecryptable ``api_key_enc`` values and marks
      them for rotation without failing boot.
    """
    live = _is_live_settings(settings_obj)
    if live:
        _secret_crypto.persist_master_key(settings_obj)
    master_key = _secret_crypto.get_master_key(settings_obj)

    users_empty = session.execute(select(TableUsers.id).limit(1)).first() is None
    admin_role_id = _ensure_roles(session, seed_starters=users_empty)

    if users_empty:
        raw_username_field = str(getattr(settings_obj.auth, "username", "") or "")
        username = raw_username_field.strip() or "admin"
        username_key = normalize_username(username)
        password_hash = str(getattr(settings_obj.auth, "password", "") or "")
        raw_apikey = str(getattr(settings_obj.auth, "apikey", "") or "").strip()

        generated_key = False
        if not raw_apikey:
            raw_apikey = generate_key()
            generated_key = True
            logger.warning(
                "Configured API key was empty during user import; generated "
                "bootstrap admin API key with prefix %s",
                key_prefix(raw_apikey),
            )

        now = datetime.now()
        session.execute(
            insert(TableUsers).values(
                username=username,
                username_key=username_key,
                password_hash=password_hash,
                api_key_hash=hash_key(raw_apikey, master_key=master_key),
                api_key_enc=encrypt_key(raw_apikey, master_key=master_key),
                api_key_prefix=key_prefix(raw_apikey),
                role_id=admin_role_id,
                enabled=1,
                is_bootstrap=1,
                auth_epoch=1,
                created_at=now,
                updated_at=now,
            )
        )
        invalidate_cache()

        had_credentials = bool(raw_username_field or password_hash)
        if had_credentials:
            settings_obj.auth.username = ""
            settings_obj.auth.password = ""

        if generated_key:
            from app.config import mirror_admin_apikey

            mirror_admin_apikey(raw_apikey, settings_obj=settings_obj, persist=live)
        elif live and had_credentials:
            from app.config import write_config

            write_config()
    else:
        _check_undecryptable_keys(session, master_key, settings_obj)

    apply_admin_password_reset(session, settings_obj)
