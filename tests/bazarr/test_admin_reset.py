# coding=utf-8
"""Tests for BAZARR_RESET_ADMIN_PASSWORD boot recovery, master-key rotation path, and audit logging."""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[2]
BAZARR_DIR = REPO_ROOT / "bazarr"
if str(BAZARR_DIR) not in sys.path:
    sys.path.insert(0, str(BAZARR_DIR))

from app.auth import service as auth_service, store as auth_store  # noqa: E402
from app.auth.backfill import (  # noqa: E402
    RESET_ADMIN_PASSWORD_ENV,
    backfill_users,
)
from app.auth.ratelimit import LoginRateLimiter  # noqa: E402
from app.database import System, TableRoles, TableUsers  # noqa: E402
from utilities.helper import _verify_password, hash_password  # noqa: E402


def _make_settings(
    *,
    auth_type: str | None = "form",
    username: str = "admin",
    password: str = "",
    apikey: str = "a" * 32,
    master_key: str = "test-master-key-slice8-0001",
):
    return SimpleNamespace(
        auth=SimpleNamespace(
            type=auth_type,
            username=username,
            password=password,
            apikey=apikey,
            password_min_length=8,
        ),
        general=SimpleNamespace(
            secret_master_key=master_key,
            flask_secret_key="flask-secret-slice8",
        ),
    )


@pytest.fixture()
def auth_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "reset_test.db"
    engine = create_engine(f"sqlite:///{db_file}")
    System.__table__.create(engine)
    TableRoles.__table__.create(engine)
    TableUsers.__table__.create(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    monkeypatch.setattr(auth_store, "database", session)
    auth_store.invalidate_cache()
    monkeypatch.delenv(RESET_ADMIN_PASSWORD_ENV, raising=False)
    try:
        yield session, engine
    finally:
        session.close()
        engine.dispose()
        auth_store.invalidate_cache()


def test_reset_env_unset_does_nothing(auth_db, caplog):
    session, _engine = auth_db
    original_pw = "InitialPass#1"
    cfg = _make_settings(password=hash_password(original_pw))
    backfill_users(session, cfg)
    session.commit()

    admin_before = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    epoch_before = int(admin_before.auth_epoch)

    with caplog.at_level(logging.WARNING, logger="app.auth.backfill"):
        backfill_users(session, cfg)
        session.commit()

    admin_after = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    assert int(admin_after.auth_epoch) == epoch_before
    assert _verify_password(original_pw, str(admin_after.password_hash))
    assert not any(
        RESET_ADMIN_PASSWORD_ENV in rec.getMessage() for rec in caplog.records
    )


def test_reset_env_resets_once_bumps_epoch_and_is_idempotent_on_second_boot(
    auth_db, monkeypatch: pytest.MonkeyPatch, caplog
):
    session, _engine = auth_db
    cfg = _make_settings(password=hash_password("OldPassword#1"))
    backfill_users(session, cfg)
    session.commit()

    admin0 = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    assert int(admin0.auth_epoch) == 1

    recovery_pw = "RecoveredSecret#99"
    monkeypatch.setenv(RESET_ADMIN_PASSWORD_ENV, recovery_pw)
    with caplog.at_level(logging.WARNING, logger="app.auth.backfill"):
        backfill_users(session, cfg)
        session.commit()

    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
        and RESET_ADMIN_PASSWORD_ENV in rec.getMessage()
    ]
    assert len(warnings) == 1
    assert "admin" in warnings[0]
    assert recovery_pw not in warnings[0]

    admin1 = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    sys1 = session.execute(select(System).limit(1)).scalar_one()
    assert str(sys1.admin_reset_hash or "").startswith("pbkdf2:")
    assert sys1.admin_reset_hash != admin1.password_hash
    assert int(admin1.auth_epoch) == 2
    assert _verify_password(recovery_pw, str(admin1.password_hash))
    assert not _verify_password("OldPassword#1", str(admin1.password_hash))

    # Admin changes password after recovery while forgetting to unset env var.
    post_recovery_pw = "UserChosenFinal#42"
    session.execute(
        update(TableUsers)
        .where(TableUsers.id == int(admin1.id))
        .values(password_hash=hash_password(post_recovery_pw), auth_epoch=3)
    )
    session.commit()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.auth.backfill"):
        backfill_users(session, cfg)
        session.commit()

    # Second boot with the SAME env var value must be a no-op.
    admin2 = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    assert int(admin2.auth_epoch) == 3
    assert _verify_password(post_recovery_pw, str(admin2.password_hash))
    assert not any(
        RESET_ADMIN_PASSWORD_ENV in rec.getMessage() for rec in caplog.records
    )

    # Unsetting the env var restores normal boot and clears admin_reset_hash so
    # a future emergency can reuse a recovery password cleanly.
    monkeypatch.delenv(RESET_ADMIN_PASSWORD_ENV, raising=False)
    caplog.clear()
    backfill_users(session, cfg)
    session.commit()
    sys_after_unset = session.execute(select(System).limit(1)).scalar_one()
    assert sys_after_unset.admin_reset_hash is None

    # Setting the SAME env var value again after unsetting applies a fresh reset.
    monkeypatch.setenv(RESET_ADMIN_PASSWORD_ENV, recovery_pw)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.auth.backfill"):
        backfill_users(session, cfg)
        session.commit()

    admin3 = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    assert int(admin3.auth_epoch) == 4
    assert _verify_password(recovery_pw, str(admin3.password_hash))
    assert (
        len([r for r in caplog.records if RESET_ADMIN_PASSWORD_ENV in r.getMessage()])
        == 1
    )


def test_master_key_change_boot_marks_users_and_allows_rotation(
    auth_db, monkeypatch: pytest.MonkeyPatch, caplog
):
    from secret_store import crypto as secret_crypto

    session, _engine = auth_db
    old_admin_key = "a" * 32
    new_admin_key = "b" * 32
    old_master = "master-key-before-rotation-111"
    new_master = "master-key-after-rotation-222"
    active_mk = [old_master]
    monkeypatch.setattr(
        secret_crypto, "get_master_key", lambda _settings=None: active_mk[0]
    )
    cfg_old = _make_settings(
        password=hash_password("AdminPass#1"),
        apikey=old_admin_key,
        master_key=old_master,
    )
    backfill_users(session, cfg_old)
    session.commit()

    admin_before = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    epoch_before = int(admin_before.auth_epoch)

    roles = auth_service.list_roles(session=session)
    viewer_role_id = next(r["id"] for r in roles if r["slug"] == "viewer")
    created, old_key = auth_service.create_user(
        "bob",
        viewer_role_id,
        password="BobPassword#1",
        session=session,
        settings_obj=cfg_old,
    )
    session.commit()
    assert created["needs_key_rotation"] is False

    # Simulate a real master-key change on next boot: config.py cannot decrypt
    # the old settings.auth.apikey either, so startup mints a fresh key with a
    # different prefix before backfill_users() runs.
    active_mk[0] = new_master
    cfg_new = _make_settings(
        password="",
        apikey=new_admin_key,
        master_key=new_master,
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.auth.backfill"):
        backfill_users(session, cfg_new)
        session.commit()

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("bob" in msg and "rotation" in msg.lower() for msg in warnings)

    users = auth_service.list_users(session=session)
    admin = next(u for u in users if u["is_bootstrap"])
    bob = next(u for u in users if u["username"] == "bob")
    assert admin["needs_key_rotation"] is False
    assert admin["api_key_prefix"] == "bbbbbbbb"
    assert bob["needs_key_rotation"] is True

    # Bootstrap admin's newly minted key authenticates and bumped auth_epoch;
    # old admin key and bob's undecryptable key are both refused.
    admin_after = session.execute(
        select(TableUsers).where(TableUsers.is_bootstrap == 1)
    ).scalar_one()
    assert int(admin_after.auth_epoch) == epoch_before + 1
    resolved_admin = auth_store.resolve_api_key(new_admin_key)
    assert resolved_admin is not None and resolved_admin.is_bootstrap is True
    assert auth_store.resolve_api_key(old_admin_key) is None
    assert auth_store.resolve_api_key(old_key) is None

    # Admin rotates bob's key under the new master key.
    rotated_user, new_key = auth_service.rotate_user_key(
        bob["id"], session=session, settings_obj=cfg_new
    )
    session.commit()
    assert rotated_user["needs_key_rotation"] is False
    assert new_key != old_key


def test_reset_env_revokes_legacy_session_generation(
    auth_db, monkeypatch: pytest.MonkeyPatch
):
    from app.auth import generation as auth_generation
    from app.auth.backfill import apply_admin_password_reset

    session, _engine = auth_db
    cfg = _make_settings(password=hash_password("OldPassword#1"))
    backfill_users(session, cfg)
    session.commit()

    revoked = []
    monkeypatch.setattr(
        auth_generation, "revoke_all_sessions", lambda: revoked.append(True) or 2
    )
    assert apply_admin_password_reset(
        session, settings_obj=None, reset_password="FreshRecovery#123"
    )
    assert revoked == [True]


def test_audit_log_lines_for_user_lifecycle_and_signin_slowdown(auth_db, caplog):
    session, _engine = auth_db
    cfg = _make_settings(password=hash_password("AdminPass#1"))
    backfill_users(session, cfg)
    session.commit()

    roles = auth_service.list_roles(session=session)
    searcher_id = next(r["id"] for r in roles if r["slug"] == "searcher")
    viewer_id = next(r["id"] for r in roles if r["slug"] == "viewer")

    with caplog.at_level(logging.INFO):
        user, created_key = auth_service.create_user(
            "carol",
            searcher_id,
            password="CarolPassword#1",
            session=session,
            settings_obj=cfg,
        )
        auth_service.update_user(
            user["id"], role_id=viewer_id, session=session, settings_obj=cfg
        )
        auth_service.update_role(
            viewer_id,
            permissions=["discover.search", "library.read"],
            session=session,
            settings_obj=cfg,
        )
        _rotated, rotated_key = auth_service.rotate_user_key(
            user["id"], session=session, settings_obj=cfg
        )
        auth_service.delete_user(user["id"], session=session, settings_obj=cfg)
        session.commit()

    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "created user 'carol'" in messages
    assert "changed role for user 'carol'" in messages
    assert "rotated API key for user 'carol'" in messages
    assert "deleted user 'carol'" in messages
    # Secrets must never be written into audit logs.
    assert created_key not in messages
    assert rotated_key not in messages
    assert "CarolPassword#1" not in messages

    # Sign-in slow-down logs a WARNING when backoff kicks in (5th failure).
    caplog.clear()
    limiter = LoginRateLimiter()
    with caplog.at_level(logging.WARNING, logger="app.auth.ratelimit"):
        for _ in range(4):
            assert limiter.record_failure("203.0.113.9", "carol", now=100.0) == 0
        delay = limiter.record_failure("203.0.113.9", "carol", now=101.0)
        assert delay > 0

    slowdown_logs = [rec.getMessage() for rec in caplog.records]
    assert any(
        "slow-down" in msg and "carol" in msg and "203.0.113.9" in msg
        for msg in slowdown_logs
    )


def test_alembic_migration_adds_and_drops_admin_reset_hash(tmp_path: Path):
    migration_path = (
        REPO_ROOT
        / "migrations"
        / "versions"
        / "a3e8c1f29b40_system_admin_reset_hash.py"
    )
    spec = importlib.util.spec_from_file_location(
        "system_admin_reset_hash_migration", migration_path
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    db_file = tmp_path / "alembic_reset.db"
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE system (id INTEGER PRIMARY KEY, configured TEXT, updated TEXT)"
            )
        )
        conn.execute(
            sa.text("INSERT INTO system (id, configured, updated) VALUES (1, '0', '0')")
        )

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            migration.upgrade()
            # Re-running upgrade is idempotent.
            migration.upgrade()

    cols_up = {c["name"] for c in sa.inspect(engine).get_columns("system")}
    assert "admin_reset_hash" in cols_up

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            migration.downgrade()

    cols_down = {c["name"] for c in sa.inspect(engine).get_columns("system")}
    assert "admin_reset_hash" not in cols_down
    engine.dispose()
