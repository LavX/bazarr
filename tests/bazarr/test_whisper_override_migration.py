"""The whisper_fallback override column: additive, idempotent, reversible on SQLite and PostgreSQL."""

import ast
import importlib.util
import os
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

REVISION = "c7e4a9b1d208"
PREVIOUS = "9b2e4d1f6a80"
COLUMN = "whisper_fallback"
TABLES = ("table_shows", "table_episodes", "table_movies", "table_sports_events")
ROOT = Path(__file__).parents[2]


def _migration():
    path = ROOT / "migrations/versions/c7e4a9b1d208_whisper_fallback_override.py"
    spec = importlib.util.spec_from_file_location(
        "whisper_fallback_override_migration", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(connection, table):
    return {c["name"]: c for c in sa.inspect(connection).get_columns(table)}


def _shape(connection):
    inspector = sa.inspect(connection)
    state = {}
    for table in TABLES:
        columns = sorted(
            (c["name"], str(c["type"]), c["nullable"], c["default"])
            for c in inspector.get_columns(table)
        )
        indexes = sorted(
            (
                i["name"],
                tuple(i["column_names"]),
                bool(i["unique"]),
                str(
                    (i.get("dialect_options") or {}).get("postgresql_where")
                    or (i.get("dialect_options") or {}).get("sqlite_where")
                ),
            )
            for i in inspector.get_indexes(table)
        )
        foreign_keys = sorted(
            (
                tuple(f["constrained_columns"]),
                f["referred_table"],
                (f.get("options") or {}).get("ondelete"),
            )
            for f in inspector.get_foreign_keys(table)
        )
        state[table] = (columns, indexes, foreign_keys)
    return state


def _build(connection):
    from app.database import Base

    Base.metadata.create_all(connection)


def _drop_columns(connection):
    for table in TABLES:
        connection.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN {COLUMN}"))


def _seed_rows(connection):
    connection.execute(
        sa.text(
            "INSERT INTO arr_instances "
            "(id, kind, stable_key, name, enabled, is_default, ip, port, base_url, ssl, verify_ssl, http_timeout, api_key, created_at, updated_at) "
            "VALUES (1, 'sportarr', 'sportarr-1', 'Sportarr', 1, 0, '127.0.0.1', 4000, '/', 0, 0, 60, '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    )
    connection.execute(
        sa.text(
            'INSERT INTO table_shows (id, title, path, "sonarrSeriesId") '
            "VALUES (1, 'Show', '/tv/show', 10)"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO table_episodes "
            '(id, series_id, "sonarrSeriesId", "sonarrEpisodeId", title, path, season, episode) '
            "VALUES (1, 1, 10, 101, 'Ep', '/tv/show/s01e01.mkv', 1, 1)"
        )
    )
    connection.execute(
        sa.text(
            'INSERT INTO table_movies (id, title, path, "radarrId", "tmdbId") '
            "VALUES (1, 'Movie', '/movies/m.mkv', 20, '200')"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO table_sports_leagues "
            '(id, arr_instance_id, "sportarrLeagueId", title) '
            "VALUES (1, 1, 30, 'League')"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO table_sports_events "
            '(id, arr_instance_id, league_id, "sportarrEventId", file_id, path, title) '
            "VALUES (1, 1, 1, 40, 400, '/sports/event.mkv', 'Match')"
        )
    )


def _exercise(connection, reference):
    _build(connection)
    _drop_columns(connection)
    _seed_rows(connection)
    before = _shape(connection)
    for table in TABLES:
        assert COLUMN not in _columns(connection, table)

    migration = _migration()
    assert (migration.revision, migration.down_revision) == (REVISION, PREVIOUS)
    context = MigrationContext.configure(connection, opts={"render_as_batch": True})
    with Operations.context(context):
        migration.upgrade()
        migration.upgrade()

    for table in TABLES:
        column = _columns(connection, table)[COLUMN]
        assert column["nullable"] is True
        assert column["default"] is None
        assert isinstance(column["type"], sa.Boolean)
        assert (
            connection.execute(
                sa.text(f"SELECT {COLUMN} FROM {table} WHERE id = 1")
            ).scalar()
            is None
        )

    assert _shape(connection) == reference

    for table in TABLES:
        connection.execute(sa.text(f"UPDATE {table} SET {COLUMN} = true WHERE id = 1"))
        assert connection.execute(
            sa.text(f"SELECT {COLUMN} FROM {table} WHERE id = 1")
        ).scalar() in (True, 1)
        connection.execute(sa.text(f"UPDATE {table} SET {COLUMN} = false WHERE id = 1"))
        assert connection.execute(
            sa.text(f"SELECT {COLUMN} FROM {table} WHERE id = 1")
        ).scalar() in (False, 0)

    with Operations.context(context):
        migration.downgrade()
        migration.downgrade()

    for table in TABLES:
        assert COLUMN not in _columns(connection, table)
    assert _shape(connection) == before

    # Foreign key cascade from table_shows to table_episodes remains intact.
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("PRAGMA foreign_keys = ON"))
    connection.execute(sa.text("DELETE FROM table_shows WHERE id = 1"))
    assert (
        connection.execute(sa.text("SELECT COUNT(*) FROM table_episodes")).scalar() == 0
    )


@contextmanager
def _sqlite(tmp_path, name):
    engine = sa.create_engine(f"sqlite:///{tmp_path / name}")
    try:
        with engine.begin() as connection:
            yield connection
    finally:
        engine.dispose()


@contextmanager
def _postgres_schema(engine):
    schema = "whisper_override_" + uuid4().hex
    with engine.begin() as connection:
        connection.execute(sa.text(f"CREATE SCHEMA {schema}"))
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(f"SET search_path TO {schema}"))
            yield connection
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))


def test_sqlite_whisper_override_migration(tmp_path):
    with _sqlite(tmp_path, "reference.db") as fresh:
        _build(fresh)
        reference = _shape(fresh)
    with _sqlite(tmp_path, "upgraded.db") as connection:
        _exercise(connection, reference)


def test_postgres_whisper_override_migration():
    url = os.environ.get("BAZARR_PG_TEST_URL")
    if not url:
        pytest.skip("BAZARR_PG_TEST_URL is required for the PostgreSQL test")
    engine = sa.create_engine(url)
    try:
        with _postgres_schema(engine) as fresh:
            _build(fresh)
            reference = _shape(fresh)
        with _postgres_schema(engine) as connection:
            _exercise(connection, reference)
    finally:
        engine.dispose()


def test_upgrading_a_current_schema_is_noop(tmp_path):
    with _sqlite(tmp_path, "current.db") as connection:
        _build(connection)
        before = _shape(connection)
        migration = _migration()
        with Operations.context(
            MigrationContext.configure(connection, opts={"render_as_batch": True})
        ):
            migration.upgrade()
        assert _shape(connection) == before


def test_migration_is_on_single_alembic_head():
    parents_of = {}
    for path in (ROOT / "migrations/versions").glob("*.py"):
        revision, down = None, ()
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                if node.targets[0].id == "revision":
                    revision = ast.literal_eval(node.value)
                elif node.targets[0].id == "down_revision":
                    value = ast.literal_eval(node.value)
                    down = value if isinstance(value, tuple) else (value,)
        if revision:
            parents_of[revision] = tuple(item for item in down if item)
    heads = set(parents_of) - {
        parent for parents in parents_of.values() for parent in parents
    }
    assert len(heads) == 1, f"expected a single head, found {sorted(heads)}"
    reachable, pending = set(), [heads.pop()]
    while pending:
        current = pending.pop()
        if current not in reachable:
            reachable.add(current)
            pending.extend(parents_of.get(current, ()))
    assert REVISION in reachable


def test_orm_models_declare_nullable_whisper_fallback():
    from app.database import TableEpisodes, TableMovies, TableShows, TableSportsEvents

    for model in (TableShows, TableEpisodes, TableMovies, TableSportsEvents):
        column = model.__table__.c[COLUMN]
        assert isinstance(column.type, sa.Boolean)
        assert column.nullable is True
        assert column.server_default is None
