# coding=utf-8

"""Series TMDB ID sync, database refiner population, Provider Hub forwarding, and lookup index migration."""

import importlib.util
import os
import re
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session, scoped_session, sessionmaker
from subliminal import Episode

from app.database import Base, TableEpisodes, TableShows
from provider_hub.protocol import video_to_payload
from sonarr.sync import parser as sonarr_parser
from sonarr.sync import series as sonarr_series
from subtitles.refiners import database as db_refiner

ROOT = Path(__file__).parents[2]
VERSIONS = ROOT / "migrations" / "versions"
REVISION = "e9a2c4f6b810"
PREVIOUS = "d8f1b3c4e509"

EXPECTED_INDEXES = {
    "table_episodes": {"ix_episodes_tvdb_id": ("tvdbId",)},
    "table_shows": {"ix_shows_imdb_id": ("imdbId",)},
    "table_movies": {
        "ix_movies_imdb_id": ("imdbId",),
        "ix_movies_movie_file_id": ("movie_file_id",),
    },
}


def _migration():
    path = VERSIONS / f"{REVISION}_series_tmdb_id_and_lookup_indexes.py"
    spec = importlib.util.spec_from_file_location(
        "series_tmdb_id_and_lookup_indexes_migration", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_step(connection, step):
    context = MigrationContext.configure(connection, opts={"render_as_batch": True})
    with Operations.context(context):
        step()


def _series_payload(**overrides):
    payload = {
        "title": "Example Show",
        "path": "/tv/example-show",
        "tvdbId": 1001,
        "id": 42,
        "overview": "",
        "images": [],
        "alternateTitles": [],
        "tags": [],
        "sortTitle": "example show",
        "year": 2021,
        "seriesType": "standard",
        "monitored": True,
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    ("raw_tmdb_id", "expected"),
    [
        (603, 603),
        ("603", 603),
        (0, None),
        ("0", None),
        (-12, None),
        (None, None),
        ("", None),
        ("not-a-number", None),
        (False, None),
        (True, None),
    ],
)
def test_series_parser_reads_tmdb_id(raw_tmdb_id, expected):
    parsed = sonarr_parser.seriesParser(
        _series_payload(tmdbId=raw_tmdb_id),
        action="update",
        tags_dict=[],
        language_profiles=[],
        serie_default_profile=None,
        audio_profiles=[],
    )
    assert parsed["tmdbId"] == expected


def test_series_parser_without_tmdb_id_key():
    parsed = sonarr_parser.seriesParser(
        _series_payload(),
        action="update",
        tags_dict=[],
        language_profiles=[],
        serie_default_profile=None,
        audio_profiles=[],
    )
    assert parsed["tmdbId"] is None


def test_update_one_series_persists_tmdb_id_on_insert_and_update(monkeypatch):
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db_session = scoped_session(sessionmaker(bind=engine))
    try:
        monkeypatch.setattr(sonarr_series, "database", db_session)
        monkeypatch.setattr(sonarr_series, "event_stream", lambda **kwargs: None)
        monkeypatch.setattr(
            sonarr_series, "forget_media_by_upstream", lambda *a, **kw: None
        )
        monkeypatch.setattr(sonarr_series, "default_instance_id", lambda *a, **kw: 1)

        sonarr_series.update_one_series(
            series_id=42,
            action="updated",
            series_data=_series_payload(id=42, tmdbId=1399),
            audio_profiles=[],
            tags_dict=[],
            language_profiles=[],
            existing_in_db=False,
            skip_episode_sync=True,
            arr_instance_id=1,
            serie_default_profile=None,
        )
        db_session.commit()

        row = db_session.execute(
            sa.select(TableShows).where(
                TableShows.sonarrSeriesId == 42, TableShows.arr_instance_id == 1
            )
        ).scalar_one()
        assert row.tmdbId == 1399

        sonarr_series.update_one_series(
            series_id=42,
            action="updated",
            series_data=_series_payload(id=42, tmdbId=2468),
            audio_profiles=[],
            tags_dict=[],
            language_profiles=[],
            existing_in_db=True,
            skip_episode_sync=True,
            arr_instance_id=1,
            serie_default_profile=None,
        )
        db_session.commit()

        db_session.expire_all()
        updated = db_session.execute(
            sa.select(TableShows).where(
                TableShows.sonarrSeriesId == 42, TableShows.arr_instance_id == 1
            )
        ).scalar_one()
        assert updated.tmdbId == 2468
    finally:
        db_session.remove()
        engine.dispose()


@pytest.fixture
def refiner_session(monkeypatch):
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    monkeypatch.setattr(db_refiner, "database", session)
    monkeypatch.setattr(db_refiner.path_mappings, "path_replace_reverse", lambda p: p)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_episode(session: Session, tmdb_id: int | None) -> None:
    show = TableShows(
        arr_instance_id=1,
        sonarrSeriesId=1,
        tvdbId=777,
        tmdbId=tmdb_id,
        path="/tv/show",
        title="Show",
        alternativeTitles="[]",
    )
    session.add(show)
    session.flush()
    session.add(
        TableEpisodes(
            arr_instance_id=1,
            series_id=show.id,
            sonarrEpisodeId=1,
            sonarrSeriesId=1,
            path="/tv/show/s01e01.mkv",
            season=1,
            episode=1,
            title="Pilot",
            format="WEB-DL",
            resolution="1080p",
        )
    )
    session.commit()


def _guessed_episode() -> Episode:
    return Episode(
        "/tv/show/s01e01.mkv", "Show", 1, 1, source="WEB-DL", resolution="1080p"
    )


def test_refine_from_db_populates_series_tmdb_id_and_forwards_to_provider_hub(
    refiner_session: Session,
):
    _seed_episode(refiner_session, tmdb_id=603)
    video = _guessed_episode()

    db_refiner.refine_from_db("/tv/show/s01e01.mkv", video)

    assert video.series_tmdb_id == 603
    payload = video_to_payload(video)
    assert payload["kind"] == "episode"
    assert payload["series_tmdb_id"] == 603


def test_refine_from_db_keeps_existing_series_tmdb_id(refiner_session: Session):
    _seed_episode(refiner_session, tmdb_id=603)
    video = _guessed_episode()
    video.series_tmdb_id = 999

    db_refiner.refine_from_db("/tv/show/s01e01.mkv", video)

    assert video.series_tmdb_id == 999


def test_refine_from_db_leaves_series_tmdb_id_empty_when_unknown(
    refiner_session: Session,
):
    _seed_episode(refiner_session, tmdb_id=None)
    video = _guessed_episode()

    db_refiner.refine_from_db("/tv/show/s01e01.mkv", video)

    assert video.series_tmdb_id is None
    assert video_to_payload(video)["series_tmdb_id"] is None


def test_migration_is_single_head_chained_onto_previous_head():
    engine = sa.create_engine("sqlite://")
    try:
        with (
            engine.connect() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            scripts = ScriptDirectory("migrations")
            assert scripts.get_heads() == [REVISION]
            rev = scripts.get_revision(REVISION)
            assert rev is not None
            assert rev.down_revision == PREVIOUS
    finally:
        engine.dispose()

    # Also verify script graph without executing migrations.
    parent_of = {}
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        rev_match = re.search(r"^revision\s*=\s*['\"](\w+)", text, re.M)
        down_match = re.search(r"^down_revision\s*=\s*(.+)$", text, re.M)
        if rev_match:
            parent_of[rev_match.group(1)] = (
                tuple(re.findall(r"['\"](\w+)['\"]", down_match.group(1)))
                if down_match
                else ()
            )
    heads = set(parent_of) - {p for parents in parent_of.values() for p in parents}
    assert heads == {REVISION}
    assert parent_of[REVISION] == (PREVIOUS,)


def _seed_pre_migration_rows(connection):
    # Multi-instance shows, episodes, movies, plus standalone source rows.
    connection.execute(
        sa.text(
            'INSERT INTO table_shows (id, arr_instance_id, "sonarrSeriesId", title, path, "imdbId") VALUES '
            "(1, 1, 10, 'Show A', '/tv/a', 'tt0000001'), "
            "(2, 2, 10, 'Show B', '/tv/b', 'tt0000002')"
        )
    )
    connection.execute(
        sa.text(
            'INSERT INTO table_episodes (id, arr_instance_id, series_id, "sonarrSeriesId", "sonarrEpisodeId", '
            'title, path, season, episode, "tvdbId") VALUES '
            "(1, 1, 1, 10, 100, 'Ep A1', '/tv/a/s01e01.mkv', 1, 1, 5001), "
            "(2, 2, 2, 10, 100, 'Ep B1', '/tv/b/s01e01.mkv', 1, 1, 5002)"
        )
    )
    connection.execute(
        sa.text(
            'INSERT INTO table_movies (id, arr_instance_id, "radarrId", title, path, "tmdbId", "imdbId", movie_file_id) VALUES '
            "(1, 1, 20, 'Movie A', '/movies/a.mkv', '603', 'tt0133093', 701), "
            "(2, 2, 20, 'Movie B', '/movies/b.mkv', '604', 'tt0234215', 702)"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO media_sources (id, kind, name, enabled, scan_frequency_hours, created_at, updated_at) "
            "VALUES (1, 'folder', 'Standalone', 1, 12, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO media_source_libraries (id, source_id, content_kind, locator, enabled, created_at, updated_at) "
            "VALUES (1, 1, 'series', '/standalone/tv', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO table_source_groups "
            "(id, source_id, library_id, kind, group_key, title, sort_title, tmdb_id, "
            "identity_source, identity_state, monitored, identify_pending, created_at, updated_at) "
            "VALUES (1, 1, 1, 'show', '/standalone/tv/show', 'Standalone Show', 'standalone show', '9876', "
            "'tmdb', 'identified', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    )


def _strip_migration_artifacts(connection):
    for table_name, indexes in EXPECTED_INDEXES.items():
        existing = {i["name"] for i in sa.inspect(connection).get_indexes(table_name)}
        for idx_name in indexes:
            if idx_name in existing:
                connection.execute(sa.text(f"DROP INDEX {idx_name}"))
    cols = {c["name"] for c in sa.inspect(connection).get_columns("table_shows")}
    if "tmdbId" in cols:
        connection.execute(sa.text('ALTER TABLE table_shows DROP COLUMN "tmdbId"'))


def _assert_migration_lifecycle(engine):
    migration = _migration()
    Base.metadata.create_all(engine)

    with engine.begin() as connection:
        _strip_migration_artifacts(connection)
        _seed_pre_migration_rows(connection)

    with engine.begin() as connection:
        assert "tmdbId" not in {
            c["name"] for c in sa.inspect(connection).get_columns("table_shows")
        }
        _run_step(connection, migration.upgrade)
        # Idempotent second upgrade run (fresh-install / re-run safety).
        _run_step(connection, migration.upgrade)

    inspector = sa.inspect(engine)
    show_cols = {c["name"]: c for c in inspector.get_columns("table_shows")}
    assert "tmdbId" in show_cols
    assert show_cols["tmdbId"]["nullable"] is True
    assert isinstance(show_cols["tmdbId"]["type"], sa.Integer)

    for table_name, expected in EXPECTED_INDEXES.items():
        actual = {
            i["name"]: tuple(i["column_names"])
            for i in inspector.get_indexes(table_name)
        }
        for idx_name, expected_cols in expected.items():
            assert actual.get(idx_name) == expected_cols

    # Verify rows and tmdbId persistence work across multi-instance and standalone tables.
    with engine.begin() as connection:
        connection.execute(
            sa.text('UPDATE table_shows SET "tmdbId" = 1399 WHERE id = 1')
        )
        rows = connection.execute(
            sa.text('SELECT id, "tmdbId" FROM table_shows ORDER BY id')
        ).fetchall()
        assert rows == [(1, 1399), (2, None)]
        standalone_tmdb = connection.execute(
            sa.text("SELECT tmdb_id FROM table_source_groups WHERE id = 1")
        ).scalar()
        assert standalone_tmdb == "9876"

    # Reversible downgrade preserves rows and drops column + indexes.
    with engine.begin() as connection:
        _run_step(connection, migration.downgrade)
        # Downgrade is also idempotent if called again.
        _run_step(connection, migration.downgrade)

    inspector = sa.inspect(engine)
    assert "tmdbId" not in {c["name"] for c in inspector.get_columns("table_shows")}
    for table_name, expected in EXPECTED_INDEXES.items():
        actual_names = {i["name"] for i in inspector.get_indexes(table_name)}
        for idx_name in expected:
            assert idx_name not in actual_names

    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM table_shows")).scalar()
            == 2
        )
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM table_episodes")).scalar()
            == 2
        )
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM table_movies")).scalar()
            == 2
        )
        assert (
            connection.execute(
                sa.text("SELECT COUNT(*) FROM table_source_groups")
            ).scalar()
            == 1
        )

    # Re-upgrade cleanly after downgrade.
    with engine.begin() as connection:
        _run_step(connection, migration.upgrade)

    inspector = sa.inspect(engine)
    assert "tmdbId" in {c["name"] for c in inspector.get_columns("table_shows")}
    for table_name, expected in EXPECTED_INDEXES.items():
        actual = {
            i["name"]: tuple(i["column_names"])
            for i in inspector.get_indexes(table_name)
        }
        for idx_name, expected_cols in expected.items():
            assert actual.get(idx_name) == expected_cols


def test_migration_upgrade_idempotency_and_downgrade_sqlite(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'schema.db'}")
    try:
        _assert_migration_lifecycle(engine)
    finally:
        engine.dispose()


@contextmanager
def _pg_schema(url):
    schema = f"test_tmdb_idx_{uuid4().hex[:12]}"
    admin = sa.create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    engine = sa.create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def test_migration_upgrade_idempotency_and_downgrade_postgresql():
    pg_url = os.environ.get("BAZARR_PG_TEST_URL")
    if not pg_url:
        pytest.skip("BAZARR_PG_TEST_URL is not set")
    with _pg_schema(pg_url) as engine:
        _assert_migration_lifecycle(engine)
