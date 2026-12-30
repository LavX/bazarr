# coding=utf-8
"""Shared authentication seeding helpers for backend tests.

Lives in its own uniquely named module (not ``conftest``) so co-collecting
``tests/bazarr/`` alongside ``tests/subliminal_patch/`` never shadows imports
with ``tests/subliminal_patch/conftest.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

DEFAULT_BOOTSTRAP_API_KEY = (
    "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret
)

_EPHEMERAL_AUTH_RESOURCES: list[tuple] = []
_CACHED_AUTH_MODELS: tuple | None = None


def _get_auth_models():
    """Return ``(TableRoles, TableUsers)``, surviving test stubs of ``app.database``."""
    global _CACHED_AUTH_MODELS
    import sys

    db_mod = sys.modules.get("app.database")
    if (
        db_mod is not None
        and hasattr(db_mod, "TableRoles")
        and hasattr(db_mod, "TableUsers")
    ):
        _CACHED_AUTH_MODELS = (db_mod.TableRoles, db_mod.TableUsers)
        return _CACHED_AUTH_MODELS
    if _CACHED_AUTH_MODELS is not None:
        return _CACHED_AUTH_MODELS

    # If the real app.database module was already loaded before a test replaced
    # sys.modules["app.database"] with a stub, reuse it from the parent package
    # rather than executing app/database.py a second time (which would split
    # app.database from sys.modules["app.database"] after monkeypatch teardown).
    app_pkg = sys.modules.get("app")
    pkg_db = getattr(app_pkg, "database", None) if app_pkg is not None else None
    if (
        pkg_db is not None
        and hasattr(pkg_db, "TableRoles")
        and hasattr(pkg_db, "TableUsers")
    ):
        _CACHED_AUTH_MODELS = (pkg_db.TableRoles, pkg_db.TableUsers)
        return _CACHED_AUTH_MODELS

    # A test harness replaced sys.modules["app.database"] with a minimal stub
    # before auth models were ever imported. Load the real module once to cache
    # the ORM classes, then restore both sys.modules and the parent package
    # attribute untouched.
    _missing = object()
    prev_attr = (
        getattr(app_pkg, "database", _missing) if app_pkg is not None else _missing
    )
    stub = sys.modules.pop("app.database", None)
    try:
        from app.database import TableRoles, TableUsers

        _CACHED_AUTH_MODELS = (TableRoles, TableUsers)
    finally:
        if stub is not None:
            sys.modules["app.database"] = stub
        app_pkg_after = sys.modules.get("app")
        if app_pkg_after is not None:
            if prev_attr is _missing:
                if hasattr(app_pkg_after, "database"):
                    delattr(app_pkg_after, "database")
            else:
                setattr(app_pkg_after, "database", prev_attr)
    return _CACHED_AUTH_MODELS


def _make_auth_only_session():
    """Create a lightweight, thread-safe in-memory SQLite session with roles and users tables."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import scoped_session, sessionmaker
    from sqlalchemy.pool import StaticPool

    TableRoles, TableUsers = _get_auth_models()

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        isolation_level="AUTOCOMMIT",
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    TableRoles.__table__.create(engine, checkfirst=True)
    TableUsers.__table__.create(engine, checkfirst=True)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    _EPHEMERAL_AUTH_RESOURCES.append((session, engine))
    return session, engine


def dispose_ephemeral_auth_resources() -> None:
    """Dispose any ephemeral auth-only SQLite engines created during a test."""
    while _EPHEMERAL_AUTH_RESOURCES:
        ephemeral_session, ephemeral_engine = _EPHEMERAL_AUTH_RESOURCES.pop()
        try:
            ephemeral_session.remove()
        finally:
            ephemeral_engine.dispose()


def seed_bootstrap_admin(
    session,
    monkeypatch,
    *,
    api_key: str = DEFAULT_BOOTSTRAP_API_KEY,
    username: str = "admin",
    password_hash: str = "",
    mirror_settings: bool = True,
):
    """Seed the four starter roles and the bootstrap admin user into ``session``.

    When ``session`` is None, creates a lightweight thread-safe in-memory SQLite
    session holding only the ``roles`` and ``users`` tables. Patches
    ``app.auth.store.database`` to the session and resets the store cache so
    ``resolve_api_key`` authenticates against the seeded user.
    Returns ``(user_id, api_key)``.
    """
    import sys
    from sqlalchemy import select, update as sa_update

    TableRoles, TableUsers = _get_auth_models()
    db_mod = sys.modules.get("app.database")
    if db_mod is not None:
        if not hasattr(db_mod, "TableRoles"):
            monkeypatch.setattr(db_mod, "TableRoles", TableRoles, raising=False)
        if not hasattr(db_mod, "TableUsers"):
            monkeypatch.setattr(db_mod, "TableUsers", TableUsers, raising=False)

    from app.auth import store as auth_store
    from app.auth.backfill import backfill_users
    from app.auth.keys import encrypt_key, hash_key, key_prefix, normalize_username
    from app.config import settings as app_settings
    from secret_store.crypto import get_master_key

    if session is None:
        session, _engine = _make_auth_only_session()

    master_key = (
        get_master_key(app_settings)
        if hasattr(app_settings, "general")
        else get_master_key()
    )
    stub_settings = SimpleNamespace(
        auth=SimpleNamespace(
            type=None,
            username=username,
            password=password_hash,
            apikey=api_key,
        ),
        general=SimpleNamespace(secrets_encryption_key=master_key),
    )

    monkeypatch.setattr(auth_store, "database", session)
    auth_store.invalidate_cache()
    auth_store._reset_last_used_throttle()

    existing_id = session.execute(
        select(TableUsers.id).where(TableUsers.is_bootstrap == 1)
    ).scalar_one_or_none()
    if existing_id is None:
        if api_key == "":
            # Seed starter roles and a bootstrap admin whose key is withheld/invalidated.
            stub_settings.auth.apikey = "placeholder-then-cleared-01234567"
            backfill_users(session, stub_settings)
            session.execute(
                sa_update(TableUsers)
                .where(TableUsers.is_bootstrap == 1)
                .values(api_key_hash="", api_key_enc="", api_key_prefix="")
            )
        else:
            backfill_users(session, stub_settings)
    else:
        session.execute(
            sa_update(TableUsers)
            .where(TableUsers.id == int(existing_id))
            .values(
                username=username,
                username_key=normalize_username(username),
                password_hash=password_hash,
                api_key_hash=hash_key(api_key, master_key=master_key)
                if api_key
                else "",
                api_key_enc=encrypt_key(api_key, master_key=master_key)
                if api_key
                else "",
                api_key_prefix=key_prefix(api_key) if api_key else "",
                enabled=1,
            )
        )
    session.flush()
    auth_store.invalidate_cache()

    if mirror_settings and hasattr(app_settings, "auth"):
        monkeypatch.setattr(app_settings.auth, "apikey", api_key)

    user_id = session.execute(
        select(TableUsers.id).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    return int(user_id), api_key


def rotate_bootstrap_admin_key(monkeypatch, new_key: str, *, session=None) -> str:
    """Update the seeded bootstrap admin's API key and mirror it to settings.auth.apikey."""
    from sqlalchemy import update as sa_update

    from app.auth import store as auth_store
    from app.auth.keys import encrypt_key, hash_key, key_prefix
    from app.config import settings as app_settings
    from app.database import TableUsers
    from secret_store.crypto import get_master_key

    target_session = auth_store.database if session is None else session
    master_key = (
        get_master_key(app_settings)
        if hasattr(app_settings, "general")
        else get_master_key()
    )
    target_session.execute(
        sa_update(TableUsers)
        .where(TableUsers.is_bootstrap == 1)
        .values(
            api_key_hash=hash_key(new_key, master_key=master_key),
            api_key_enc=encrypt_key(new_key, master_key=master_key),
            api_key_prefix=key_prefix(new_key),
            auth_epoch=TableUsers.auth_epoch + 1,
        )
    )
    target_session.flush()
    auth_store.invalidate_cache()
    if hasattr(app_settings, "auth"):
        monkeypatch.setattr(app_settings.auth, "apikey", new_key)
    return new_key
