"""Verify additive machine_translated history migration on SQLite and PostgreSQL."""

import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

BOOL_TABLES = ("table_history", "table_history_movie", "table_history_sports")
SOURCE_TABLE = "table_source_history"
REVISION = "c9d4e8a2f153"


def _migration():
    path = Path(__file__).parents[2] / (
        "migrations/versions/c9d4e8a2f153_machine_translated_history.py"
    )
    spec = importlib.util.spec_from_file_location(
        "machine_translated_history_migration", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exercise(connection):
    for table in BOOL_TABLES:
        connection.execute(sa.text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text(f"INSERT INTO {table} (id) VALUES (1)"))
    connection.execute(
        sa.text(
            f"CREATE TABLE {SOURCE_TABLE} ("
            "id INTEGER PRIMARY KEY, "
            "ai_translated INTEGER, "
            "CONSTRAINT ck_table_source_history_ai_translated CHECK (ai_translated IN (0, 1))"
            ")"
        )
    )
    connection.execute(sa.text(f"INSERT INTO {SOURCE_TABLE} (id) VALUES (1)"))

    context = MigrationContext.configure(connection, opts={"render_as_batch": True})
    migration = _migration()
    assert migration.revision == REVISION
    assert migration.down_revision == "d4f9a2c7e813"

    with Operations.context(context):
        migration.upgrade()

    for table in BOOL_TABLES:
        column = next(
            c
            for c in sa.inspect(connection).get_columns(table)
            if c["name"] == "machine_translated"
        )
        assert column["nullable"] is True
        assert column["default"] is None
        assert (
            connection.execute(
                sa.text(f"SELECT machine_translated FROM {table} WHERE id=1")
            ).scalar()
            is None
        )
        connection.execute(
            sa.text(
                f"INSERT INTO {table} (id, machine_translated) VALUES (2, true), (3, false)"
            )
        )
        assert connection.execute(
            sa.text(f"SELECT machine_translated FROM {table} WHERE id=2")
        ).scalar() in (True, 1)

    source_col = next(
        c
        for c in sa.inspect(connection).get_columns(SOURCE_TABLE)
        if c["name"] == "machine_translated"
    )
    assert source_col["nullable"] is True
    assert (
        connection.execute(
            sa.text(f"SELECT machine_translated FROM {SOURCE_TABLE} WHERE id=1")
        ).scalar()
        is None
    )
    connection.execute(
        sa.text(
            f"INSERT INTO {SOURCE_TABLE} (id, machine_translated) VALUES (2, 1), (3, 0)"
        )
    )
    assert (
        connection.execute(
            sa.text(f"SELECT machine_translated FROM {SOURCE_TABLE} WHERE id=2")
        ).scalar()
        == 1
    )
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            connection.execute(
                sa.text(
                    f"INSERT INTO {SOURCE_TABLE} (id, machine_translated) VALUES (4, 2)"
                )
            )

    with Operations.context(context):
        migration.downgrade()
    for table in (*BOOL_TABLES, SOURCE_TABLE):
        assert "machine_translated" not in {
            c["name"] for c in sa.inspect(connection).get_columns(table)
        }

    with Operations.context(context):
        migration.upgrade()
    # Idempotent re-run against an already-upgraded or fresh ORM schema.
    with Operations.context(context):
        migration.upgrade()
    for table in (*BOOL_TABLES, SOURCE_TABLE):
        assert [c["name"] for c in sa.inspect(connection).get_columns(table)].count(
            "machine_translated"
        ) == 1


def test_sqlite_machine_translated_history_migration(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mt_history.db'}")
    try:
        with engine.begin() as connection:
            _exercise(connection)
    finally:
        engine.dispose()


def test_postgres_machine_translated_history_migration():
    url = os.environ.get("BAZARR_PG_TEST_URL")
    if not url:
        pytest.skip("BAZARR_PG_TEST_URL is required for the PostgreSQL lane")
    engine = sa.create_engine(url)
    schema = "mt_history_" + uuid4().hex
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(f"CREATE SCHEMA {schema}"))
            connection.execute(sa.text(f"SET search_path TO {schema}"))
            _exercise(connection)
            connection.execute(sa.text("SET search_path TO public"))
            connection.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()


def test_fresh_history_schema_has_nullable_mt_columns():
    from app.database import (
        TableHistory,
        TableHistoryMovie,
        TableHistorySports,
        TableSourceHistory,
    )

    for model in (TableHistory, TableHistoryMovie, TableHistorySports):
        column = model.__table__.c.machine_translated
        assert isinstance(column.type, sa.Boolean)
        assert column.nullable is True
        assert column.server_default is None

    source_col = TableSourceHistory.__table__.c.machine_translated
    assert isinstance(source_col.type, sa.Integer)
    assert source_col.nullable is True
    assert source_col.server_default is None
