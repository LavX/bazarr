# coding=utf-8
"""Boot-time seeding of default roles and import of the bootstrap admin user."""

from __future__ import annotations

import json
import logging
from datetime import datetime

from sqlalchemy import insert, select, update as sa_update

from app.database import TableRoles, TableUsers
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


def _check_undecryptable_keys(session, master_key: str) -> None:
    """Invalidate and log any user whose encrypted API key cannot be decrypted.

    Marks the row with ``api_key_hash = ''`` so the broken key cannot match any
    request and the user is flagged for rotation. Never aborts boot.
    """
    rows = session.execute(
        select(TableUsers.id, TableUsers.username, TableUsers.api_key_enc).where(
            TableUsers.api_key_enc != "",
            TableUsers.api_key_hash != "",
        )
    ).all()
    marked = 0
    for user_id, username, api_key_enc in rows:
        try:
            decrypt_key(api_key_enc, master_key=master_key)
        except ValueError:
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
        _check_undecryptable_keys(session, master_key)
