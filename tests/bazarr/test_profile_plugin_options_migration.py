# coding=utf-8
"""Dual-database migration tests for table_languages_profiles.plugin_options."""

from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

TABLE = "table_languages_profiles"
REVISION = "f9b1c2d3e405"
DOWN_REVISION = "e9a2c4f6b810"


def _migration():
    path = (
        Path(__file__).parents[2]
        / "migrations/versions/f9b1c2d3e405_profile_plugin_options.py"
    )
    spec = importlib.util.spec_from_file_location("profile_plugin_options_mig", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_base_table(connection):
    connection.execute(
        sa.text(
            f"CREATE TABLE {TABLE} ("
            "profileId INTEGER PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "combine TEXT)"
        )
    )
    connection.execute(
        sa.text(f"INSERT INTO {TABLE} (profileId, name) VALUES (1, 'Default')")
    )


def _exercise(connection):
    mig = _migration()
    assert mig.revision == REVISION
    assert mig.down_revision == DOWN_REVISION
    _create_base_table(connection)
    ctx = MigrationContext.configure(connection)

    with Operations.context(ctx):
        mig.upgrade()
        mig.upgrade()  # idempotent
    cols = {c["name"]: c for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" in cols
    assert cols["plugin_options"]["nullable"] is True
    assert (
        connection.execute(
            sa.text(f"SELECT plugin_options FROM {TABLE} WHERE profileId = 1")
        ).scalar()
        is None
    )
    connection.execute(
        sa.text(
            f'UPDATE {TABLE} SET plugin_options = \'{{"fallback_slot":"opt_a"}}\' '
            "WHERE profileId = 1"
        )
    )

    with Operations.context(ctx):
        mig.downgrade()
        mig.downgrade()  # idempotent
    cols_after_down = {c["name"] for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" not in cols_after_down
    assert (
        connection.execute(
            sa.text(f"SELECT name FROM {TABLE} WHERE profileId = 1")
        ).scalar()
        == "Default"
    )

    with Operations.context(ctx):
        mig.upgrade()
    assert "plugin_options" in {
        c["name"] for c in sa.inspect(connection).get_columns(TABLE)
    }


def test_single_alembic_head():
    versions_dir = Path(__file__).parents[2] / "migrations" / "versions"
    revs: set[str] = set()
    parents: set[str] = set()
    for path in versions_dir.glob("*.py"):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name = node.targets[0].id
                if name == "revision":
                    revs.add(ast.literal_eval(node.value))
                elif name == "down_revision":
                    val = ast.literal_eval(node.value)
                    if isinstance(val, str):
                        parents.add(val)
                    elif isinstance(val, (tuple, list)):
                        parents.update(v for v in val if isinstance(v, str))
    assert sorted(revs - parents) == [REVISION]


def test_sqlite_profile_plugin_options_migration(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'opts.db'}")
    try:
        with engine.begin() as conn:
            _exercise(conn)
    finally:
        engine.dispose()


def test_fresh_column_matches_migration(tmp_path):
    from app.database import TableLanguagesProfiles

    fresh = sa.create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    migrated = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    try:
        TableLanguagesProfiles.__table__.create(fresh)
        with migrated.begin() as conn:
            _create_base_table(conn)
            with Operations.context(MigrationContext.configure(conn)):
                _migration().upgrade()
        f_col = next(
            c
            for c in sa.inspect(fresh).get_columns(TABLE)
            if c["name"] == "plugin_options"
        )
        m_col = next(
            c
            for c in sa.inspect(migrated).get_columns(TABLE)
            if c["name"] == "plugin_options"
        )
        assert str(f_col["type"]) == str(m_col["type"])
        assert bool(f_col["nullable"]) == bool(m_col["nullable"])
    finally:
        fresh.dispose()
        migrated.dispose()


def test_postgres_profile_plugin_options_migration():
    url = os.environ.get("BAZARR_PG_TEST_URL")
    if not url:
        pytest.skip("BAZARR_PG_TEST_URL is required for the PostgreSQL lane")
    engine = sa.create_engine(url)
    schema = "profile_opts_" + uuid4().hex
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
            conn.execute(sa.text(f"SET search_path TO {schema}"))
            _exercise(conn)
            conn.execute(sa.text("SET search_path TO public"))
            conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()
