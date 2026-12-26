# coding=utf-8
"""Dual-database migration tests for table_languages_profiles.plugin_options."""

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

TABLE = "table_languages_profiles"
BASE_REVISION = "e9a2c4f6b810"
PLUGIN_OPTIONS_REVISION = "f9b1c2d3e405"
MIGRATE_REVISION = "a7c4e9b2d108"


def _load_migration(filename: str, module_name: str):
    path = Path(__file__).parents[2] / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migration_add():
    return _load_migration(
        "f9b1c2d3e405_profile_plugin_options.py", "profile_plugin_options_mig"
    )


def _migration_backfill():
    return _load_migration(
        "a7c4e9b2d108_migrate_profile_workflow_id.py", "migrate_profile_workflow_id_mig"
    )


def _create_base_table(connection, *, with_workflow_id: bool = False):
    extra = ", workflow_id TEXT" if with_workflow_id else ""
    connection.execute(
        sa.text(
            f"CREATE TABLE {TABLE} ("
            '"profileId" INTEGER PRIMARY KEY, '
            "name TEXT NOT NULL, "
            f"combine TEXT{extra})"
        )
    )
    connection.execute(
        sa.text(f"INSERT INTO {TABLE} (\"profileId\", name) VALUES (1, 'Default')")
    )


def _drop_table(connection):
    connection.execute(sa.text(f"DROP TABLE IF EXISTS {TABLE}"))


def _exercise_fresh(connection):
    mig_add = _migration_add()
    mig_backfill = _migration_backfill()
    assert mig_add.revision == PLUGIN_OPTIONS_REVISION
    assert mig_add.down_revision == BASE_REVISION
    assert mig_backfill.revision == MIGRATE_REVISION
    assert mig_backfill.down_revision == PLUGIN_OPTIONS_REVISION

    _drop_table(connection)
    _create_base_table(connection)
    ctx = MigrationContext.configure(connection)

    with Operations.context(ctx):
        mig_add.upgrade()
        mig_add.upgrade()  # idempotent
        mig_backfill.upgrade()
        mig_backfill.upgrade()  # idempotent no-op
    cols = {c["name"]: c for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" in cols
    assert "workflow_id" not in cols
    assert cols["plugin_options"]["nullable"] is True
    assert (
        connection.execute(
            sa.text(f'SELECT plugin_options FROM {TABLE} WHERE "profileId" = 1')
        ).scalar()
        is None
    )
    connection.execute(
        sa.text(
            f'UPDATE {TABLE} SET plugin_options = \'{{"fallback_slot":"opt_a"}}\' '
            'WHERE "profileId" = 1'
        )
    )

    # Backfill downgrade is a safe no-op leaving plugin_options intact.
    with Operations.context(ctx):
        mig_backfill.downgrade()
    assert "plugin_options" in {
        c["name"] for c in sa.inspect(connection).get_columns(TABLE)
    }

    with Operations.context(ctx):
        mig_add.downgrade()
        mig_add.downgrade()  # idempotent
    cols_after_down = {c["name"] for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" not in cols_after_down
    assert (
        connection.execute(
            sa.text(f'SELECT name FROM {TABLE} WHERE "profileId" = 1')
        ).scalar()
        == "Default"
    )

    with Operations.context(ctx):
        mig_add.upgrade()
        mig_backfill.upgrade()
    assert "plugin_options" in {
        c["name"] for c in sa.inspect(connection).get_columns(TABLE)
    }


def _exercise_legacy_workflow_id_backfill(connection):
    mig_backfill = _migration_backfill()
    _drop_table(connection)
    _create_base_table(connection, with_workflow_id=True)
    connection.execute(
        sa.text(
            f"UPDATE {TABLE} SET workflow_id = 'wf_primary' WHERE \"profileId\" = 1"
        )
    )
    connection.execute(
        sa.text(
            f'INSERT INTO {TABLE} ("profileId", name, workflow_id) '
            "VALUES (2, 'Blank', '   ')"
        )
    )
    connection.execute(
        sa.text(
            f'INSERT INTO {TABLE} ("profileId", name, workflow_id) '
            "VALUES (3, 'Empty', NULL)"
        )
    )
    ctx = MigrationContext.configure(connection)

    with Operations.context(ctx):
        mig_backfill.upgrade()
        mig_backfill.upgrade()  # idempotent

    cols = {c["name"] for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" in cols
    assert "workflow_id" not in cols
    rows = {
        pid: opts
        for pid, opts in connection.execute(
            sa.text(f'SELECT "profileId", plugin_options FROM {TABLE}')
        ).all()
    }
    assert json.loads(rows[1]) == {"fallback_workflow": "wf_primary"}
    assert rows[2] is None
    assert rows[3] is None


def _exercise_legacy_merge_preserves_existing_keys(connection):
    mig_backfill = _migration_backfill()
    _drop_table(connection)
    _create_base_table(connection, with_workflow_id=True)
    connection.execute(sa.text(f"ALTER TABLE {TABLE} ADD COLUMN plugin_options TEXT"))
    connection.execute(
        sa.text(
            f"UPDATE {TABLE} SET workflow_id = 'wf_old', "
            'plugin_options = \'{"other_slot":"keep"}\' WHERE "profileId" = 1'
        )
    )
    connection.execute(
        sa.text(
            f'INSERT INTO {TABLE} ("profileId", name, workflow_id, plugin_options) '
            "VALUES (2, 'AlreadySet', 'wf_old', "
            '\'{"fallback_workflow":"wf_new","other_slot":"keep2"}\')'
        )
    )
    ctx = MigrationContext.configure(connection)
    with Operations.context(ctx):
        mig_backfill.upgrade()

    cols = {c["name"] for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" in cols
    assert "workflow_id" not in cols
    rows = {
        pid: json.loads(opts)
        for pid, opts in connection.execute(
            sa.text(f'SELECT "profileId", plugin_options FROM {TABLE}')
        ).all()
    }
    assert rows[1] == {"fallback_workflow": "wf_old", "other_slot": "keep"}
    assert rows[2] == {"fallback_workflow": "wf_new", "other_slot": "keep2"}


def _exercise_already_migrated(connection):
    mig_add = _migration_add()
    mig_backfill = _migration_backfill()
    _drop_table(connection)
    _create_base_table(connection)
    ctx = MigrationContext.configure(connection)
    with Operations.context(ctx):
        mig_add.upgrade()
    connection.execute(
        sa.text(
            f'UPDATE {TABLE} SET plugin_options = \'{{"slot_x":"val_x"}}\' '
            'WHERE "profileId" = 1'
        )
    )
    with Operations.context(ctx):
        mig_backfill.upgrade()
        mig_backfill.upgrade()
    cols = {c["name"] for c in sa.inspect(connection).get_columns(TABLE)}
    assert "plugin_options" in cols
    assert "workflow_id" not in cols
    stored = connection.execute(
        sa.text(f'SELECT plugin_options FROM {TABLE} WHERE "profileId" = 1')
    ).scalar()
    assert json.loads(stored) == {"slot_x": "val_x"}


def _exercise_all(connection):
    _exercise_fresh(connection)
    _exercise_legacy_workflow_id_backfill(connection)
    _exercise_legacy_merge_preserves_existing_keys(connection)
    _exercise_already_migrated(connection)


def test_single_alembic_head():
    versions_dir = Path(__file__).parents[2] / "migrations" / "versions"
    parent_of: dict[str, tuple[str, ...]] = {}
    for path in versions_dir.glob("*.py"):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rev: str | None = None
        down: tuple[str, ...] = ()
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name = node.targets[0].id
                if name == "revision":
                    rev = ast.literal_eval(node.value)
                elif name == "down_revision":
                    val = ast.literal_eval(node.value)
                    if isinstance(val, str):
                        down = (val,)
                    elif isinstance(val, (tuple, list)):
                        down = tuple(v for v in val if isinstance(v, str))
        if rev is not None:
            parent_of[rev] = down
    parents = {p for ps in parent_of.values() for p in ps}
    heads = sorted(set(parent_of) - parents)
    assert len(heads) == 1, f"expected a single head, found {heads}"
    # Verify MIGRATE_REVISION stays on the single lineage to the current head.
    pending = [heads[0]]
    seen: set[str] = set()
    while pending:
        cur = pending.pop()
        if cur in seen:
            continue
        seen.add(cur)
        pending.extend(parent_of.get(cur, ()))
    assert MIGRATE_REVISION in seen


def test_sqlite_profile_plugin_options_migration(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'opts.db'}")
    try:
        with engine.begin() as conn:
            _exercise_all(conn)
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
                _migration_add().upgrade()
                _migration_backfill().upgrade()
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
            _exercise_all(conn)
            conn.execute(sa.text("SET search_path TO public"))
            conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()
