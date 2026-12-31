# coding=utf-8
"""Dual-database migration tests for source original_title and alternative_titles columns (LavX/bazarr#1057)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

REVISION = "b8e3f1a4c920"
PREVIOUS_REVISION = "a7c4e9b2d108"
TABLES = ("table_source_groups", "table_source_items")
COLUMNS = ("original_title", "alternative_titles")


def _load_migration():
    path = (
        Path(__file__).parents[2]
        / "migrations"
        / "versions"
        / "b8e3f1a4c920_source_original_and_alternative_titles.py"
    )
    spec = importlib.util.spec_from_file_location("source_original_titles_mig", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_base_tables(connection):
    connection.execute(
        sa.text(
            "CREATE TABLE table_source_groups ("
            "id INTEGER PRIMARY KEY, "
            "title TEXT NOT NULL, "
            "parsed_title TEXT)"
        )
    )
    connection.execute(
        sa.text(
            "CREATE TABLE table_source_items ("
            "id INTEGER PRIMARY KEY, "
            "title TEXT NOT NULL, "
            "parsed_title TEXT)"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO table_source_groups (id, title, parsed_title) "
            "VALUES (1, '绝命毒师', 'Breaking Bad')"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO table_source_items (id, title, parsed_title) "
            "VALUES (1, '无间道', 'Infernal Affairs')"
        )
    )


def _drop_tables(connection):
    for table in reversed(TABLES):
        connection.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))


def _exercise_migration(connection):
    mig = _load_migration()
    assert mig.revision == REVISION
    assert mig.down_revision == PREVIOUS_REVISION

    _drop_tables(connection)
    ctx = MigrationContext.configure(connection)

    # Missing tables: upgrade and downgrade are safe no-ops.
    with Operations.context(ctx):
        mig.upgrade()
        mig.downgrade()

    _create_base_tables(connection)
    with Operations.context(ctx):
        mig.upgrade()
        mig.upgrade()  # idempotent

    inspector = sa.inspect(connection)
    for table in TABLES:
        cols = {c["name"]: c for c in inspector.get_columns(table)}
        for col in COLUMNS:
            assert col in cols, (table, col)
            assert cols[col]["nullable"] is True
            assert (
                connection.execute(
                    sa.text(f"SELECT {col} FROM {table} WHERE id = 1")
                ).scalar()
                is None
            )

    payload = json.dumps(["Infernal Affairs", "Mou gaan dou"], ensure_ascii=False)
    connection.execute(
        sa.text(
            "UPDATE table_source_items SET original_title = :orig, alternative_titles = :alts WHERE id = 1"
        ),
        {"orig": "無間道", "alts": payload},
    )
    row = connection.execute(
        sa.text(
            "SELECT original_title, alternative_titles FROM table_source_items WHERE id = 1"
        )
    ).one()
    assert row[0] == "無間道"
    assert json.loads(row[1]) == ["Infernal Affairs", "Mou gaan dou"]

    with Operations.context(ctx):
        mig.downgrade()
        mig.downgrade()  # idempotent

    inspector = sa.inspect(connection)
    for table in TABLES:
        col_names = {c["name"] for c in inspector.get_columns(table)}
        for col in COLUMNS:
            assert col not in col_names, (table, col)
    assert (
        connection.execute(
            sa.text("SELECT title FROM table_source_items WHERE id = 1")
        ).scalar()
        == "无间道"
    )
    assert (
        connection.execute(
            sa.text("SELECT title FROM table_source_groups WHERE id = 1")
        ).scalar()
        == "绝命毒师"
    )

    with Operations.context(ctx):
        mig.upgrade()
    inspector = sa.inspect(connection)
    for table in TABLES:
        col_names = {c["name"] for c in inspector.get_columns(table)}
        for col in COLUMNS:
            assert col in col_names, (table, col)


def test_single_alembic_head_chains_from_previous_head():
    versions_dir = Path(__file__).parents[2] / "migrations" / "versions"
    revs: set[str] = set()
    parents: set[str] = set()
    down_of: dict[str, str | None] = {}
    for path in versions_dir.glob("*.py"):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rev = None
        down = None
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name = node.targets[0].id
                if name == "revision":
                    rev = ast.literal_eval(node.value)
                    revs.add(rev)
                elif name == "down_revision":
                    val = ast.literal_eval(node.value)
                    if isinstance(val, str):
                        parents.add(val)
                        down = val
                    elif isinstance(val, (tuple, list)):
                        parents.update(v for v in val if isinstance(v, str))
        if rev is not None:
            down_of[rev] = down
    heads = sorted(revs - parents)
    assert len(heads) == 1
    assert down_of[REVISION] == PREVIOUS_REVISION
    # Walk from the single linear head back to confirm REVISION is on the chain.
    cursor: str | None = heads[0]
    seen: set[str] = set()
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        cursor = down_of.get(cursor)
    assert REVISION in seen


def test_sqlite_source_original_titles_migration(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'source_titles.db'}")
    try:
        with engine.begin() as conn:
            _exercise_migration(conn)
    finally:
        engine.dispose()


def test_fresh_orm_columns_match_migration(tmp_path):
    from app.database import TableSourceGroups, TableSourceItems

    fresh = sa.create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    migrated = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    try:
        TableSourceGroups.__table__.create(fresh)
        TableSourceItems.__table__.create(fresh)
        with migrated.begin() as conn:
            _create_base_tables(conn)
            with Operations.context(MigrationContext.configure(conn)):
                _load_migration().upgrade()
        for table in TABLES:
            fresh_cols = {c["name"]: c for c in sa.inspect(fresh).get_columns(table)}
            mig_cols = {c["name"]: c for c in sa.inspect(migrated).get_columns(table)}
            for col in COLUMNS:
                assert str(fresh_cols[col]["type"]) == str(mig_cols[col]["type"])
                assert bool(fresh_cols[col]["nullable"]) == bool(
                    mig_cols[col]["nullable"]
                )
    finally:
        fresh.dispose()
        migrated.dispose()


def test_postgres_source_original_titles_migration():
    url = os.environ.get("BAZARR_PG_TEST_URL")
    if not url:
        pytest.skip("BAZARR_PG_TEST_URL is required for the PostgreSQL lane")
    engine = sa.create_engine(url)
    schema = "source_titles_" + uuid4().hex
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
            conn.execute(sa.text(f"SET search_path TO {schema}"))
            _exercise_migration(conn)
            conn.execute(sa.text("SET search_path TO public"))
            conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()
