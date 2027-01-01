# coding=utf-8
"""Boot seeding and bootstrap-admin import tests on SQLite and PostgreSQL."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import scoped_session, sessionmaker

from media_source_helpers import make_engine


@pytest.fixture
def backfill_db(backend, tmp_path):
    """Fresh SQLite or PostgreSQL database built from the live ORM metadata."""
    from app.database import Base

    engine, cleanup = make_engine(backend, tmp_path)
    Base.metadata.create_all(engine)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    try:
        yield session
    finally:
        session.remove()
        cleanup()


def _stub_settings(
    *,
    auth_type="form",
    username="laszlo",
    password="pbkdf2:00112233445566778899aabbccddeeff:abcdef0123456789",
    apikey="0123456789abcdef0123456789abcdef",
    master_key="test-master-key-for-backfill",
):
    return SimpleNamespace(
        auth=SimpleNamespace(
            type=auth_type,
            username=username,
            password=password,
            apikey=apikey,
        ),
        general=SimpleNamespace(secrets_encryption_key=master_key),
    )


def test_backfill_imports_form_admin_and_seeds_starter_roles(backfill_db):
    from app.auth.backfill import backfill_users
    from app.auth.keys import decrypt_key, hash_key
    from app.auth.store import PERMISSIONS
    from app.database import TableRoles, TableUsers

    master = "form-admin-master"
    key = "abcdef0123456789abcdef0123456789"
    pw_hash = "pbkdf2:aabbccddeeff00112233445566778899:1234567890abcdef"
    cfg = _stub_settings(
        auth_type="form",
        username="Laszlo",
        password=pw_hash,
        apikey=key,
        master_key=master,
    )

    backfill_users(backfill_db, cfg)

    roles = {
        r.slug: r for r in backfill_db.execute(sa.select(TableRoles)).scalars().all()
    }
    assert set(roles) == {"administrator", "searcher", "viewer", "librarian"}
    assert roles["administrator"].builtin == 1
    assert set(json.loads(roles["administrator"].permissions)) == set(PERMISSIONS)
    assert roles["searcher"].builtin == 0
    assert json.loads(roles["searcher"].permissions) == ["discover.search"]
    assert roles["viewer"].builtin == 0
    assert json.loads(roles["viewer"].permissions) == [
        "discover.search",
        "library.read",
    ]
    assert roles["librarian"].builtin == 0
    assert json.loads(roles["librarian"].permissions) == [
        "discover.search",
        "library.read",
        "subtitles.write",
    ]

    users = backfill_db.execute(sa.select(TableUsers)).scalars().all()
    assert len(users) == 1
    admin = users[0]
    assert admin.username == "Laszlo"
    assert admin.username_key == "laszlo"
    assert admin.password_hash == pw_hash
    assert admin.api_key_hash == hash_key(key, master_key=master)
    assert decrypt_key(admin.api_key_enc, master_key=master) == key
    assert admin.api_key_prefix == key[:8]
    assert admin.role_id == roles["administrator"].id
    assert admin.enabled == 1
    assert admin.is_bootstrap == 1
    assert admin.auth_epoch == 1

    # Configured username and password are blanked; configured apikey stays mirrored.
    assert cfg.auth.username == ""
    assert cfg.auth.password == ""
    assert cfg.auth.apikey == key


@pytest.mark.parametrize("auth_type", [None, "basic", "form"])
def test_backfill_handles_all_auth_modes_and_empty_username(backfill_db, auth_type):
    from app.auth.backfill import backfill_users
    from app.database import TableUsers

    cfg = _stub_settings(
        auth_type=auth_type,
        username="",
        password="",
        apikey="11112222333344445555666677778888",
    )
    backfill_users(backfill_db, cfg)

    admin = backfill_db.execute(sa.select(TableUsers)).scalar_one()
    assert admin.username == "admin"
    assert admin.username_key == "admin"
    assert admin.password_hash == ""
    assert admin.is_bootstrap == 1


def test_backfill_preserves_legacy_md5_password_hash_verbatim(backfill_db):
    from app.auth.backfill import backfill_users
    from app.database import TableUsers

    legacy_md5 = hashlib.md5(b"hunter2").hexdigest()
    cfg = _stub_settings(auth_type="basic", username="ops", password=legacy_md5)
    backfill_users(backfill_db, cfg)

    admin = backfill_db.execute(sa.select(TableUsers)).scalar_one()
    assert admin.password_hash == legacy_md5
    assert cfg.auth.username == ""
    assert cfg.auth.password == ""


def test_backfill_generates_and_logs_prefix_when_apikey_empty(backfill_db, caplog):
    from app.auth.backfill import backfill_users
    from app.auth.keys import decrypt_key
    from app.database import TableUsers

    master = "empty-key-master"
    cfg = _stub_settings(
        auth_type=None, username="", password="", apikey="", master_key=master
    )

    with caplog.at_level(logging.WARNING):
        backfill_users(backfill_db, cfg)

    admin = backfill_db.execute(sa.select(TableUsers)).scalar_one()
    generated = cfg.auth.apikey
    assert len(generated) == 32
    assert decrypt_key(admin.api_key_enc, master_key=master) == generated
    assert admin.api_key_prefix == generated[:8]

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(generated[:8] in msg for msg in warnings)
    assert all(generated not in msg for msg in warnings)


def test_backfill_is_idempotent_on_second_boot(backfill_db):
    from app.auth.backfill import backfill_users
    from app.database import TableRoles, TableUsers

    cfg = _stub_settings()
    backfill_users(backfill_db, cfg)

    first_user = backfill_db.execute(sa.select(TableUsers)).scalar_one()
    first_updated_at = first_user.updated_at
    first_role_count = backfill_db.execute(
        sa.select(sa.func.count(TableRoles.id))
    ).scalar_one()

    backfill_users(backfill_db, cfg)

    users = backfill_db.execute(sa.select(TableUsers)).scalars().all()
    assert len(users) == 1
    assert users[0].id == first_user.id
    assert users[0].updated_at == first_updated_at
    assert (
        backfill_db.execute(sa.select(sa.func.count(TableRoles.id))).scalar_one()
        == first_role_count
    )


def test_backfill_refreshes_administrator_permissions_without_touching_users(
    backfill_db,
):
    from app.auth.backfill import backfill_users
    from app.auth.store import PERMISSIONS
    from app.database import TableRoles, TableUsers

    cfg = _stub_settings()
    backfill_users(backfill_db, cfg)

    # Simulate an older administrator role row missing newly added permissions.
    backfill_db.execute(
        sa.update(TableRoles)
        .where(TableRoles.slug == "administrator")
        .values(permissions=json.dumps(["admin"]))
    )

    backfill_users(backfill_db, cfg)

    admin_role = backfill_db.execute(
        sa.select(TableRoles).where(TableRoles.slug == "administrator")
    ).scalar_one()
    assert set(json.loads(admin_role.permissions)) == set(PERMISSIONS)
    assert (
        backfill_db.execute(sa.select(sa.func.count(TableUsers.id))).scalar_one() == 1
    )


def test_backfill_marks_undecryptable_keys_without_failing_boot(backfill_db, caplog):
    from app.auth.backfill import backfill_users
    from app.auth.keys import encrypt_key, hash_key
    from app.database import TableRoles, TableUsers

    old_master = "old-master-key"
    new_master = "new-master-key"
    cfg = _stub_settings(master_key=old_master)
    backfill_users(backfill_db, cfg)

    # Add a second user also encrypted under the old master key to verify
    # multiple rows can be marked undecryptable simultaneously without
    # colliding on ux_users_api_key_hash.
    searcher_id = backfill_db.execute(
        sa.select(TableRoles.id).where(TableRoles.slug == "searcher")
    ).scalar_one()
    second_key = "fedcba9876543210fedcba9876543210"
    now = datetime.now()
    backfill_db.execute(
        sa.insert(TableUsers).values(
            username="reader",
            username_key="reader",
            password_hash="",
            api_key_hash=hash_key(second_key, master_key=old_master),
            api_key_enc=encrypt_key(second_key, master_key=old_master),
            api_key_prefix=second_key[:8],
            role_id=searcher_id,
            enabled=1,
            is_bootstrap=0,
            auth_epoch=1,
            created_at=now,
            updated_at=now,
        )
    )

    cfg_rotated = _stub_settings(master_key=new_master)
    with caplog.at_level(logging.WARNING):
        backfill_users(backfill_db, cfg_rotated)

    rows = (
        backfill_db.execute(sa.select(TableUsers).order_by(TableUsers.id))
        .scalars()
        .all()
    )
    assert len(rows) == 2
    bootstrap_row = next(row for row in rows if row.is_bootstrap == 1)
    reader_row = next(row for row in rows if row.is_bootstrap == 0)
    assert bootstrap_row.api_key_hash == hash_key(
        cfg_rotated.auth.apikey, master_key=new_master
    )
    assert reader_row.api_key_hash == ""
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all(second_key not in msg for msg in warnings)


def test_mirror_admin_apikey_updates_config_and_persists(monkeypatch):
    from app import config as config_mod

    writes = []
    stub_settings = SimpleNamespace(auth=SimpleNamespace(apikey="old-key"))
    monkeypatch.setattr(config_mod, "settings", stub_settings)
    monkeypatch.setattr(
        config_mod,
        "write_config",
        lambda: writes.append(stub_settings.auth.apikey) or True,
    )

    config_mod.mirror_admin_apikey("new-key")
    assert stub_settings.auth.apikey == "new-key"
    assert writes == ["new-key"]
