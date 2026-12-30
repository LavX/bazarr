# coding=utf-8
"""Schema, constraint, and migration parity tests for users and roles tables.

Runs on SQLite and on PostgreSQL when ``BAZARR_PG_TEST_URL`` is set.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import scoped_session, sessionmaker

from media_source_helpers import make_engine

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = (
    REPO_ROOT / "migrations" / "versions" / "d4f9a2c7e813_users_and_roles.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "users_and_roles_migration", MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def identity_db(backend, tmp_path):
    """Fresh SQLite or PostgreSQL database built from the live ORM metadata."""
    from app.database import Base

    engine, cleanup = make_engine(backend, tmp_path)
    Base.metadata.create_all(engine)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    try:
        yield session, engine
    finally:
        session.remove()
        cleanup()


def _insert_role(session, *, slug="searcher", name="Searcher", builtin=0):
    from app.database import TableRoles

    now = datetime.now()
    session.execute(
        sa.insert(TableRoles).values(
            slug=slug,
            name=name,
            permissions='["discover.search"]',
            builtin=builtin,
            created_at=now,
            updated_at=now,
        )
    )
    return session.execute(
        sa.select(TableRoles.id).where(TableRoles.slug == slug)
    ).scalar_one()


def _insert_user(
    session,
    role_id,
    *,
    username="Alice",
    username_key="alice",
    api_key_hash="a" * 64,
    api_key_enc="enc:v1:stub",
    api_key_prefix="01234567",
    enabled=1,
    is_bootstrap=0,
    auth_epoch=1,
):
    from app.database import TableUsers

    now = datetime.now()
    session.execute(
        sa.insert(TableUsers).values(
            username=username,
            username_key=username_key,
            password_hash="",
            api_key_hash=api_key_hash,
            api_key_enc=api_key_enc,
            api_key_prefix=api_key_prefix,
            role_id=role_id,
            enabled=enabled,
            is_bootstrap=is_bootstrap,
            auth_epoch=auth_epoch,
            created_at=now,
            updated_at=now,
        )
    )


def test_users_and_roles_constraints_enforced(identity_db):
    from app.auth.keys import normalize_username
    from app.database import TableRoles, TableUsers

    session, _engine = identity_db
    role_id = _insert_role(session, slug="searcher", name="Searcher", builtin=0)

    # Case-insensitive username_key uniqueness: Alice then alice must fail.
    _insert_user(
        session,
        role_id,
        username="Alice",
        username_key=normalize_username("Alice"),
        api_key_hash="1" * 64,
    )
    with pytest.raises(IntegrityError):
        _insert_user(
            session,
            role_id,
            username="alice",
            username_key=normalize_username("alice"),
            api_key_hash="2" * 64,
        )
    session.rollback()

    # Non-lowercased username_key is refused by the check constraint.
    with pytest.raises(IntegrityError):
        _insert_user(
            session,
            role_id,
            username="Bob",
            username_key="Bob",
            api_key_hash="3" * 64,
        )
    session.rollback()

    # api_key_hash uniqueness is enforced for non-empty digests.
    with pytest.raises(IntegrityError):
        _insert_user(
            session,
            role_id,
            username="Bob",
            username_key="bob",
            api_key_hash="1" * 64,
        )
    session.rollback()

    # Multiple rows marked undecryptable with api_key_hash='' are allowed.
    _insert_user(
        session,
        role_id,
        username="Undecrypt1",
        username_key="undecrypt1",
        api_key_hash="",
    )
    _insert_user(
        session,
        role_id,
        username="Undecrypt2",
        username_key="undecrypt2",
        api_key_hash="",
    )

    # Deleting a role referenced by users is blocked by FK RESTRICT.
    with pytest.raises(IntegrityError):
        session.execute(sa.delete(TableRoles).where(TableRoles.id == role_id))
    session.rollback()

    # enabled outside {0, 1} is rejected.
    with pytest.raises(IntegrityError):
        _insert_user(
            session,
            role_id,
            username="BadEnabled",
            username_key="badenabled",
            api_key_hash="4" * 64,
            enabled=2,
        )
    session.rollback()

    # builtin outside {0, 1} is rejected.
    with pytest.raises(IntegrityError):
        _insert_role(session, slug="badbuiltin", name="Bad", builtin=2)
    session.rollback()

    # Only one bootstrap admin row is allowed.
    _insert_user(
        session,
        role_id,
        username="Admin1",
        username_key="admin1",
        api_key_hash="5" * 64,
        is_bootstrap=1,
    )
    with pytest.raises(IntegrityError):
        _insert_user(
            session,
            role_id,
            username="Admin2",
            username_key="admin2",
            api_key_hash="6" * 64,
            is_bootstrap=1,
        )
    session.rollback()

    # Verify expected rows still present.
    assert session.execute(sa.select(sa.func.count(TableUsers.id))).scalar_one() == 4


def test_migration_and_orm_schema_agree(backend, tmp_path):
    from app.database import TableRoles, TableUsers

    migration = _load_migration()
    engine, cleanup = make_engine(backend, tmp_path)
    try:
        migration.create_users_and_roles_tables(engine)
        # Idempotent second call succeeds cleanly.
        migration.create_users_and_roles_tables(engine)

        inspector = sa.inspect(engine)
        for table_model in (TableRoles, TableUsers):
            table_name = table_model.__tablename__
            actual_cols = {c["name"] for c in inspector.get_columns(table_name)}
            expected_cols = {c.name for c in table_model.__table__.columns}
            assert actual_cols == expected_cols

            actual_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
            expected_indexes = {idx.name for idx in table_model.__table__.indexes}
            assert expected_indexes <= actual_indexes
    finally:
        cleanup()


def test_flask_migrate_upgrade_creates_users_and_roles(backend, tmp_path):
    import flask_migrate
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy

    from app.database import TableRoles, TableUsers, migrations_directory

    engine, cleanup = make_engine(backend, tmp_path)
    try:
        app = Flask(__name__)
        app.config["SQLALCHEMY_DATABASE_URI"] = engine.url.render_as_string(
            hide_password=False
        )
        if backend == "postgresql":
            # Propagate the private search_path schema to Flask-SQLAlchemy's engine.
            search_path = engine.dialect.default_schema_name
            with engine.connect() as conn:
                search_path = conn.exec_driver_sql("SHOW search_path").scalar_one()
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
                "connect_args": {"options": f"-csearch_path={search_path}"}
            }
        db = SQLAlchemy(app)

        with app.app_context():
            flask_migrate.Migrate(app, db, render_as_batch=True)
            flask_migrate.stamp(directory=migrations_directory, revision="b8e3f1a4c920")
            flask_migrate.upgrade(directory=migrations_directory)
            inspector = sa.inspect(db.engine)
            for table_model in (TableRoles, TableUsers):
                table_name = table_model.__tablename__
                assert table_name in inspector.get_table_names()
                actual_cols = {c["name"] for c in inspector.get_columns(table_name)}
                expected_cols = {c.name for c in table_model.__table__.columns}
                assert actual_cols == expected_cols
            db.engine.dispose()
    finally:
        cleanup()
