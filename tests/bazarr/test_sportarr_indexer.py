"""Real media discovery and owned subtitle state on both supported engines."""

import ast
import json
import pickle
import shutil
import subprocess
import sys

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from test_sportarr_kind_migration import migration_engine  # noqa: F401

# Keep this import at module level: it binds the process-wide session before the fixture patches it.
from sportarr import sse_client


@pytest.fixture
def indexed_library(migration_engine, monkeypatch, tmp_path):  # noqa: F811
    from app import database as db
    from app.config import settings
    from languages import get_languages, custom_lang
    from sportarr import identity, workflows
    from sportarr.sync import events, leagues
    from subtitles import mismatch

    db.Base.metadata.create_all(migration_engine)
    session = sessionmaker(bind=migration_engine, expire_on_commit=False)()
    # The imports above reach modules that bind the process-wide session at import:
    # the workflow imports reach the subtitle pool, which binds the blacklist modules.
    # Point every such binding at this fixture's session, then the named modules below.
    process_session = db.database
    for module in list(sys.modules.values()):
        if getattr(module, "__dict__", {}).get("database") is process_session:
            monkeypatch.setattr(module, "database", session)
    for module in (
        db,
        identity,
        events,
        get_languages,
        custom_lang,
        sse_client,
        leagues,
        mismatch,
        workflows,
    ):
        monkeypatch.setattr(module, "database", session)
    manager = sse_client.SportarrClientManager()
    monkeypatch.setattr(sse_client, "_manager", manager)
    # Tests import app.scheduler lazily, after the patch loop above, so its
    # module binds this fixture's session. Left running, the real scheduler fires
    # its start-up jobs (sportarr_clients, recording index refreshes) from
    # another thread on that same session, which SQLAlchemy rejects with "This
    # session is provisioning a new connection". Construct it without starting.
    from apscheduler.schedulers.background import BackgroundScheduler

    monkeypatch.setattr(BackgroundScheduler, "start", lambda self, *a, **k: None)
    db.update_profile_id_list.invalidate()
    monkeypatch.setattr(events, "notify", lambda *a: None)
    # A Sports library in use: the manual file operations refuse to run while
    # Use Sportarr is off, and the setting defaults to off.
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    monkeypatch.setattr(settings.general, "use_embedded_subs", True)
    monkeypatch.setattr(settings.general, "embedded_subtitles_parser", "ffprobe")
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "single_language", False)
    # Populate the same language records used by the live lookup, in this private DB.
    from languages.get_languages import load_language_in_db

    if migration_engine.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert

        monkeypatch.setattr(get_languages, "insert", insert)
        monkeypatch.setattr(custom_lang, "insert", insert)
    monkeypatch.setattr(get_languages, "languages_dict", [], raising=False)
    load_language_in_db()
    session.execute(
        sa.update(db.TableSettingsLanguages)
        .where(
            db.TableSettingsLanguages.code2.in_(["fr", "en", "de", "pb", "zh", "zt"])
        )
        .values(enabled=1)
    )
    subtitle = tmp_path / "embedded.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nBienvenue dans cette compétition sportive.\n"
    )
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), (
        "Real media tests require ffmpeg and ffprobe"
    )
    source = tmp_path / "fixture.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=5",
            "-i",
            str(subtitle),
            "-t",
            "1",
            "-map",
            "0:v",
            "-map",
            "1:s",
            "-c:v",
            "ffv1",
            "-c:s",
            "srt",
            "-metadata:s:s:0",
            "language=fra",
            str(source),
        ],
        check=True,
    )
    for owner in (1, 2):
        folder = tmp_path / str(owner)
        folder.mkdir()
        shutil.copyfile(source, folder / "event.mkv")
        (
            folder / ("event.en.hi.srt" if owner == 1 else "event.de.forced.srt")
        ).write_text("1\n00:00:00,000 --> 00:00:01,000\nA sporting event subtitle.\n")
        session.execute(
            sa.insert(db.TableArrInstances).values(
                id=owner,
                kind="sportarr",
                name=str(owner),
                stable_key=str(owner),
                port=1867,
                path_mappings=json.dumps([["/sports", str(folder)]]),
            )
        )
        session.execute(
            sa.insert(db.TableSportsLeagues).values(
                id=50 + owner, arr_instance_id=owner, sportarrLeagueId=7, title="League"
            )
        )
        session.execute(
            sa.insert(db.TableSportsEvents).values(
                id=60 + owner,
                arr_instance_id=owner,
                league_id=50 + owner,
                sportarrEventId=8,
                file_id=9,
                path="/sports/event.mkv",
                title="Card",
                file_size=source.stat().st_size,
                audio_language="['French']",
                subtitles="[]",
                missing_subtitles="[]",
                failedAttempts="[]",
            )
        )
    yield session, tmp_path
    manager.stop()
    db.update_profile_id_list.invalidate()
    session.close()


def sports(monkeypatch, session):
    import subtitles.indexer as package

    assert hasattr(package, "__path__")
    import importlib.util

    assert importlib.util.find_spec("subtitles.indexer.sports") is not None, (
        "Sports indexer is required"
    )
    from subtitles.indexer import sports as module

    monkeypatch.setattr(module, "database", session)
    monkeypatch.setattr(module, "notify", lambda *a: None)
    return module


def row(session, event_id):
    from app.database import TableSportsEvents

    session.expire_all()
    return session.get(TableSportsEvents, event_id)


def test_repair_owner_lookup_reads_the_fixture_session(indexed_library):
    from app.database import Base, TableArrInstances
    from app.database import engine as process_engine
    from sportarr.sync.leagues import require_sportarr

    # The process-wide database has no rows. Create its tables so the lookup
    # fails on the missing row, not on a missing table. create_all is idempotent.
    Base.metadata.create_all(process_engine)

    session, _ = indexed_library
    connection = session.connection()
    # The fixture engine uses AUTOCOMMIT, so begin a real transaction.
    connection.exec_driver_sql("BEGIN")
    try:
        session.execute(
            sa.insert(TableArrInstances).values(
                id=3,
                kind="sportarr",
                name="Repair",
                stable_key="repair-fixture",
                enabled=1,
                port=1867,
            )
        )
        instance = require_sportarr(sse_client.database, 3)
        assert instance.id == 3
        assert instance.stable_key == "repair-fixture"
    finally:
        connection.exec_driver_sql("ROLLBACK")


def test_real_embedded_external_and_colliding_owner_cache(indexed_library, monkeypatch):
    session, _ = indexed_library
    module = sports(monkeypatch, session)
    first = module.store_subtitles_sports(61, 1)
    assert {item[0] for item in first} == {"fr", "en:hi"}
    assert ast.literal_eval(row(session, 62).subtitles) == []
    second = module.store_subtitles_sports(62, 2)
    assert {item[0] for item in second} == {"fr", "de:forced"}
    assert pickle.loads(row(session, 61).ffprobe_cache) != pickle.loads(
        row(session, 62).ffprobe_cache
    )
    assert ast.literal_eval(row(session, 61).missing_subtitles) == []
    assert next(item[1] for item in first if item[1]) == "/sports/event.en.hi.srt"
    for local, owner in ((61, 2), (8, 1), (9, 1)):
        with pytest.raises(ValueError):
            module.store_subtitles_sports(local, owner)


def test_embedded_tracks_write_one_history_row_per_language(
    indexed_library, monkeypatch
):
    """The series and movies indexers record one action=7 (EmbeddedSource) row
    per detected track language. The sports indexer detected the tracks but
    wrote no history at all, so a fully subtitled event looked unrecorded and
    the page had nothing to filter."""
    from app.database import TableHistorySports

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    module.store_subtitles_sports(61, 1)
    rows = (
        session.execute(
            sa.select(TableHistorySports).where(TableHistorySports.action == 7)
        )
        .scalars()
        .all()
    )
    assert [row.language for row in rows] == ["fr"]
    embedded = rows[0]
    assert embedded.provider == "embedded"
    assert embedded.event_id == 61
    assert embedded.subtitles_path is None
    assert embedded.video_path == "/sports/event.mkv"
    assert embedded.score == embedded.score_out_of
    assert "embedded subtitles detected" in embedded.description
    # Re-indexing the same event already has the row: the dedup must not grow
    # the table, exactly like the series and movies indexers' dedup.
    module.store_subtitles_sports(61, 1)
    rows = (
        session.execute(
            sa.select(TableHistorySports).where(TableHistorySports.action == 7)
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1


def test_profiles_recompute_missing_and_explicit_none(indexed_library, monkeypatch):
    from app import database as db
    from sportarr import library

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    items = [
        dict(
            id=i,
            language=language,
            hi="False",
            forced="False",
            audio_exclude="False",
            audio_only_include="False",
        )
        for i, language in enumerate(("fr", "en", "de"), 1)
    ]
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="Sports", items=json.dumps(items)
        )
    )
    db.update_profile_id_list.invalidate()
    assert library.assign_profile(session, 51, 1, 5)
    module.store_subtitles_sports(61, 1)
    assert ast.literal_eval(row(session, 61).missing_subtitles) == ["de"]
    assert library.assign_profile(session, 51, 1, None)
    library.refresh_league_profiles([51], 1)
    assert ast.literal_eval(row(session, 61).missing_subtitles) == []


def test_failed_index_is_retried_on_unchanged_metadata(indexed_library, monkeypatch):
    from sportarr.sync import events
    from test_sportarr_events import event, file, remote

    session, path = indexed_library
    module = sports(monkeypatch, session)
    remote(
        monkeypatch,
        events,
        [
            event(
                [
                    file(
                        filePath="/sports/event.mkv",
                        size=(path / "1/event.mkv").stat().st_size,
                    )
                ]
            )
        ],
    )
    discover = module.search_external_subtitles
    monkeypatch.setattr(
        module,
        "search_external_subtitles",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("offline")),
    )
    assert events.sync_events(51, 1) == [61]
    assert row(session, 61).ffprobe_cache is None
    monkeypatch.setattr(module, "search_external_subtitles", discover)
    assert events.sync_events(51, 1) == [61]
    assert {x[0] for x in ast.literal_eval(row(session, 61).subtitles)} == {
        "fr",
        "en:hi",
    }


@pytest.mark.parametrize(
    "change", ["mapping", "replacement", "disable", "delete", "file_id"]
)
def test_slow_probe_revalidates_current_owned_file(
    indexed_library, monkeypatch, change
):
    from app.database import TableArrInstances, TableSportsEvents

    session, path = indexed_library
    module = sports(monkeypatch, session)
    probe = module.parse_video_metadata

    def changed_probe(*args, **kwargs):
        data = probe(*args, **kwargs)
        if change == "mapping":
            session.execute(
                sa.update(TableArrInstances)
                .where(TableArrInstances.id == 1)
                .values(path_mappings=json.dumps([["/sports", str(path / "2")]]))
            )
        elif change == "replacement":
            target = path / "1/event.mkv"
            target.write_bytes(target.read_bytes())
        elif change == "disable":
            session.execute(
                sa.update(TableArrInstances)
                .where(TableArrInstances.id == 1)
                .values(enabled=0)
            )
        elif change == "delete":
            session.execute(
                sa.delete(TableArrInstances).where(TableArrInstances.id == 1)
            )
        else:
            session.execute(
                sa.update(TableSportsEvents)
                .where(TableSportsEvents.id == 61)
                .values(file_id=99)
            )
        return data

    monkeypatch.setattr(module, "parse_video_metadata", changed_probe)
    with pytest.raises(ValueError):
        module.store_subtitles_sports(61, 1)
    first = row(session, 61)
    if first:
        assert first.ffprobe_cache is None and first.subtitles == "[]"
    assert row(session, 62).ffprobe_cache is None


def test_mapping_edit_reindexes_unchanged_metadata(indexed_library, monkeypatch):
    from app.database import TableArrInstances
    from sportarr.sync import events
    from test_sportarr_events import event, file, remote

    session, path = indexed_library
    sports(monkeypatch, session)
    remote(
        monkeypatch,
        events,
        [
            event(
                [
                    file(
                        filePath="/sports/event.mkv",
                        size=(path / "1/event.mkv").stat().st_size,
                    )
                ]
            )
        ],
    )
    assert events.sync_events(51, 1) == [61]
    assert "en:hi" in {x[0] for x in ast.literal_eval(row(session, 61).subtitles)}
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(path / "2")]]))
    )
    assert events.sync_events(51, 1) == [61]
    assert {x[0] for x in ast.literal_eval(row(session, 61).subtitles)} == {
        "fr",
        "de:forced",
    }
    assert row(session, 62).ffprobe_cache is None


def test_explicit_sports_probe_routing_and_cache(indexed_library, monkeypatch):
    from utilities import video_analyzer

    session, path = indexed_library
    module = sports(monkeypatch, session)
    expected = module.store_subtitles_sports(61, 1)
    first = row(session, 61).ffprobe_cache
    assert video_analyzer.parse_video_metadata(
        str(path / "1/event.mkv"), 1, sports_event_id=61, arr_instance_id=1
    )["ffprobe"]
    assert row(session, 61).ffprobe_cache == first
    assert ast.literal_eval(row(session, 61).subtitles) == expected
    with pytest.raises(ValueError):
        video_analyzer.parse_video_metadata(
            str(path / "2/event.mkv"), 1, sports_event_id=61, arr_instance_id=1
        )
    with pytest.raises(ValueError):
        video_analyzer.parse_video_metadata(
            str(path / "1/event.mkv"),
            1,
            movie_file_id=9,
            sports_event_id=61,
            arr_instance_id=1,
        )


@pytest.mark.parametrize("legacy_kind", ["movie", "episode"])
def test_sports_and_existing_media_share_output_ownership(
    indexed_library, monkeypatch, legacy_kind
):
    from app.database import TableArrInstances, TableMovies, TableShows, TableEpisodes
    from app.config import settings
    from subtitles.tools.subsync_engines import (
        SyncOutputOwnerIndex,
        sync_output_owner_is_unique,
    )

    session, path = indexed_library
    shared = path / "subtitles"
    shared.mkdir()
    monkeypatch.setattr(settings.general, "subfolder", "absolute")
    monkeypatch.setattr(settings.general, "subfolder_custom", str(shared))
    legacy_folder = path / "legacy"
    legacy_folder.mkdir()
    video = legacy_folder / "event.mkv"
    shutil.copyfile(path / "1/event.mkv", video)
    kind = "radarr" if legacy_kind == "movie" else "sonarr"
    session.execute(
        sa.insert(TableArrInstances).values(
            id=3, kind=kind, name="Legacy", stable_key="legacy", port=1
        )
    )
    if legacy_kind == "movie":
        session.execute(
            sa.insert(TableMovies).values(
                arr_instance_id=3,
                radarrId=1,
                tmdbId="1",
                path=str(video),
                title="Event",
            )
        )
    else:
        session.execute(
            sa.insert(TableShows).values(
                id=1,
                arr_instance_id=3,
                sonarrSeriesId=1,
                title="Show",
                path=str(legacy_folder),
            )
        )
        session.execute(
            sa.insert(TableEpisodes).values(
                arr_instance_id=3,
                series_id=1,
                sonarrSeriesId=1,
                sonarrEpisodeId=1,
                path=str(video),
                title="Event",
                season=1,
                episode=1,
            )
        )
    assert (
        sync_output_owner_is_unique(
            str(video),
            str(shared / "event.en.srt"),
            ownership_index=SyncOutputOwnerIndex(),
        )
        is False
    )


def test_owner_specific_scan_schedules_and_removal(indexed_library, monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.database import TableArrInstances
    from sportarr.scheduler import configure_sports_jobs
    from app.get_args import args

    session, _ = indexed_library
    monkeypatch.setattr(args, "no_signalr", True)
    # configure_sports_jobs is gated on the master toggle, so a job test
    # has to turn it on the way a configured install does.
    from app.config import settings

    monkeypatch.setattr(settings.general, "use_sportarr", True)
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(
            options=json.dumps(
                {
                    "sports_settings": {
                        "full_update": "Weekly",
                        "full_update_day": 2,
                        "full_update_hour": 8,
                    }
                }
            )
        )
    )
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 2)
        .values(options=json.dumps({"sports_settings": {"full_update": "Manually"}}))
    )
    scheduler = BackgroundScheduler()
    configure_sports_jobs(scheduler, session)
    first = scheduler.get_job("sports_full_scan_subtitles_1")
    second = scheduler.get_job("sports_full_scan_subtitles_2")
    assert first is not None and second is not None
    assert "day_of_week='2'" in str(first.trigger) and "hour='8'" in str(first.trigger)
    assert first.kwargs == {"arr_instance_id": 1, "wait_for_completion": True}
    assert "year='21" in str(second.trigger)
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 1).values(enabled=0)
    )
    session.execute(sa.delete(TableArrInstances).where(TableArrInstances.id == 2))
    configure_sports_jobs(scheduler, session)
    assert scheduler.get_jobs() == []


def test_authenticated_reindex_updates_exact_local_event(indexed_library, monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys
    from types import ModuleType
    from flask import Flask
    from flask_restx import Api
    from app.config import settings

    session, _ = indexed_library
    sports(monkeypatch, session)
    root = Path(__file__).resolve().parents[2] / "bazarr/api"
    for name in ("_sports_index_api", "_sports_index_api.sports"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, path in [
        ("utils", "utils.py"),
        ("sports.leagues", "sports/leagues.py"),
        ("sports.events", "sports/events.py"),
    ]:
        spec = importlib.util.spec_from_file_location(
            "_sports_index_api." + name, root / path
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "database", session)
    app = Flask(__name__)
    Api(app).add_namespace(module.api_ns_sports_events, path="/")
    client = app.test_client()
    headers = {"X-API-KEY": settings.auth.apikey}
    url = "/sports/events/61/subtitles"
    assert client.post(url, json={"arr_instance_id": 1}).status_code == 401
    # An event another owner holds, and an event that does not exist, are both
    # NOT FOUND now, matching the episodes and movies equivalents. They were
    # reported as malformed requests because every sports resolution helper
    # raised a bare ValueError and every handler mapped that onto 400.
    assert (
        client.post(url, json={"arr_instance_id": 2}, headers=headers).status_code
        == 404
    )
    assert (
        client.post(
            "/sports/events/8/subtitles", json={"arr_instance_id": 1}, headers=headers
        ).status_code
        == 404
    )
    response = client.post(url, json={"arr_instance_id": 1}, headers=headers)
    assert response.status_code == 200
    assert {item[0] for item in response.json["subtitles"]} == {"fr", "en:hi"}
    assert response.json["id"] == 61 and response.json["arr_instance_id"] == 1
    detail = client.get("/sports/events/61?arr_instance_id=1", headers=headers)
    assert detail.json["subtitles"] == response.json["subtitles"]
    listing = client.get("/sports/leagues/51/events?arr_instance_id=1", headers=headers)
    assert listing.json["data"][0]["subtitles"] == response.json["subtitles"]
    assert row(session, 62).ffprobe_cache is None


def test_full_scan_executes_only_selected_enabled_owner(indexed_library, monkeypatch):
    from app.jobs_queue import jobs_queue
    from app.database import TableArrInstances

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    monkeypatch.setattr(jobs_queue, "update_job_progress", lambda **kw: None)
    monkeypatch.setattr(jobs_queue, "update_job_name", lambda **kw: None)
    module.sports_full_scan_subtitles(job_id=7, arr_instance_id=1)
    assert row(session, 61).ffprobe_cache is not None
    assert row(session, 62).ffprobe_cache is None
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 2).values(enabled=0)
    )
    with pytest.raises(ValueError):
        module.sports_full_scan_subtitles(job_id=7, arr_instance_id=2)


def test_scan_queue_preserves_owner_and_valid_signature(indexed_library, monkeypatch):
    from app.jobs_queue import jobs_queue

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    queued = []
    monkeypatch.setattr(
        jobs_queue, "feed_jobs_pending_queue", lambda **kw: queued.append(kw)
    )
    # Exercise the actual stack/signature capture, without starting its worker.
    monkeypatch.setattr(
        jobs_queue, "wait_for_job", lambda *a, **kw: None, raising=False
    )
    module.sports_full_scan_subtitles(arr_instance_id=2)
    assert len(queued) == 1 and queued[0]["kwargs"]["arr_instance_id"] == 2


@pytest.mark.parametrize("destination", ["relative", "absolute"])
def test_destination_discovery_and_language_variants(
    indexed_library, monkeypatch, destination
):
    from app.config import settings

    session, path = indexed_library
    module = sports(monkeypatch, session)
    folder = path / "1/subs" if destination == "relative" else path / "subtitles"
    folder.mkdir()
    monkeypatch.setattr(settings.general, "subfolder", destination)
    monkeypatch.setattr(
        settings.general,
        "subfolder_custom",
        "subs" if destination == "relative" else str(folder),
    )
    for name in ("event.pt-BR.srt", "event.zh-Hant.srt", "event.en.combined-de.srt"):
        (folder / name).write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nThese are subtitles for a sporting event.\n"
        )
    # The untagged sidecar remains beside the video, even with a custom destination.
    (path / "1/event.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n"
        "Dies ist eine deutsche Untertiteldatei für eine Sportveranstaltung. "
        "Die Spieler gehen auf das Spielfeld und beginnen mit dem Spiel.\n"
    )
    actual = module.store_subtitles_sports(61, 1)
    assert {x[0] for x in actual} == {"fr", "en:hi", "pb", "zt", "en:combined-de", "de"}
    assert next(x[1] for x in actual if x[0] == "de") == "/sports/event.srt"


def test_missing_file_after_mapping_change_clears_old_subtitle_state(
    indexed_library, monkeypatch
):
    from app.database import TableArrInstances

    session, path = indexed_library
    module = sports(monkeypatch, session)
    module.store_subtitles_sports(61, 1)
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(path / "offline")]]))
    )
    module.refresh_sports_files([61], 1)
    assert row(session, 61).subtitles == "[]" and row(session, 61).ffprobe_cache is None


def test_disabled_sports_files_still_prevent_ambiguous_publication(
    indexed_library, monkeypatch
):
    from app.database import TableArrInstances, TableMovies
    from app.config import settings
    from subtitles.tools.subsync_engines import sync_output_owner_is_unique

    session, path = indexed_library
    shared = path / "subtitles"
    shared.mkdir()
    monkeypatch.setattr(settings.general, "subfolder", "absolute")
    monkeypatch.setattr(settings.general, "subfolder_custom", str(shared))
    session.execute(sa.update(TableArrInstances).values(enabled=0))
    session.execute(
        sa.insert(TableArrInstances).values(
            id=3, kind="radarr", name="Movies", stable_key="movies", port=1
        )
    )
    video = path / "event.mkv"
    shutil.copyfile(path / "1/event.mkv", video)
    session.execute(
        sa.insert(TableMovies).values(
            arr_instance_id=3, radarrId=1, tmdbId="1", title="Event", path=str(video)
        )
    )
    assert (
        sync_output_owner_is_unique(str(video), str(shared / "event.en.srt")) is False
    )


def test_profile_editor_changes_recompute_sports_missing(indexed_library, monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys
    from types import ModuleType
    from flask import Flask
    from flask_restx import Api
    from app import database as db
    from app.config import settings

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    item = dict(
        id=1,
        language="de",
        hi="False",
        forced="False",
        audio_exclude="False",
        audio_only_include="False",
    )
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="Sports", items=json.dumps([item])
        )
    )
    session.execute(
        sa.update(db.TableSportsLeagues)
        .where(db.TableSportsLeagues.id == 51)
        .values(profileId=5)
    )
    db.update_profile_id_list.invalidate()
    module.store_subtitles_sports(61, 1)
    assert row(session, 61).missing_subtitles == "['de']"
    root = Path(__file__).resolve().parents[2] / "bazarr/api"
    for name in ("_sports_profile_api", "_sports_profile_api.system"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, filename in [
        ("utils", "utils.py"),
        ("password_confirm", "password_confirm.py"),
        ("system.settings", "system/settings.py"),
    ]:
        spec = importlib.util.spec_from_file_location(
            "_sports_profile_api." + name, root / filename
        )
        endpoint = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, endpoint)
        if name == "system.settings":
            # This endpoint's absolute utils import otherwise starts the full API
            # package and its startup jobs. Only the real HTTP boundary is needed.
            package = ModuleType("api")
            package.__path__ = [str(root)]
            monkeypatch.setitem(sys.modules, "api", package)
            monkeypatch.setitem(
                sys.modules, "api.utils", sys.modules["_sports_profile_api.utils"]
            )
            scheduler = ModuleType("app.scheduler")
            scheduler.scheduler = None
            monkeypatch.setitem(sys.modules, "app.scheduler", scheduler)
        spec.loader.exec_module(endpoint)
    monkeypatch.setattr(endpoint, "database", session)
    monkeypatch.setattr(endpoint, "event_stream", lambda *a, **kw: None)
    monkeypatch.setattr(endpoint, "save_settings", lambda *a: None)
    monkeypatch.setattr(endpoint, "forget_deleted_language_profiles", lambda *a: None)
    # The save queues the recalculation instead of running it; the job is run
    # below, which is where the sports rows are recomputed now.
    queued = []

    def queue(**kwargs):
        queued.append(kwargs)
        return len(queued)  # a job id, as the real helper returns

    monkeypatch.setattr(endpoint, "queue_missing_subtitles_recalculation", queue)
    monkeypatch.setattr(settings.general, "use_sonarr", False)
    monkeypatch.setattr(settings.general, "use_radarr", False)
    # The sports recompute is gated on the master toggle now, like the sonarr
    # and radarr ones. This fixture has an enabled Sportarr instance, which in
    # a real install means the toggle is on.
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    app = Flask(__name__)
    Api(app).add_namespace(endpoint.api_ns_system_settings, path="/")
    response = app.test_client().post(
        "/system/settings",
        headers={"X-API-KEY": settings.auth.apikey},
        data={
            "languages-profiles": json.dumps(
                [
                    dict(
                        profileId=5,
                        name="French",
                        items=[item | {"language": "fr"}],
                        cutoff=None,
                        mustContain=[],
                        mustNotContain=[],
                        originalFormat=False,
                    )
                ]
            )
        },
    )
    assert response.status_code == 204
    assert row(session, 61).missing_subtitles == "['de']", (
        "the save recomputed inside the request"
    )
    assert queued == [{}]
    from subtitles.indexer import missing_refresh

    missing_refresh.recalculate_missing_subtitles(job_id=1)
    assert row(session, 61).missing_subtitles == "[]"


@pytest.mark.parametrize("operation", ["index", "probe", "missing"])
def test_checked_subtitle_writes_lock_owner_until_commit(
    indexed_library, monkeypatch, operation
):
    import threading
    from app.database import TableArrInstances
    from sportarr.db import error_sqlstate

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    engine = session.get_bind()
    attempted, committed = threading.Event(), threading.Event()
    results, errors, workers = [], [], []
    original = module.require_sportarr
    checked = 0

    def compete():
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql(
                    "PRAGMA busy_timeout=0"
                    if engine.dialect.name == "sqlite"
                    else "SET lock_timeout='100ms'"
                )
                statement = (
                    sa.update(TableArrInstances)
                    .where(TableArrInstances.id == 1)
                    .values(enabled=0)
                )
                try:
                    connection.execute(statement)
                    results.append("committed-before-subtitles")
                except sa.exc.OperationalError as error:
                    expected_lock_error = (
                        error.orig.sqlite_errorcode == 5
                        if engine.dialect.name == "sqlite"
                        else error_sqlstate(error) == "55P03"
                    )
                    if not expected_lock_error:
                        raise RuntimeError(
                            f"Unexpected operational error while competing for lock: {error!r}"
                        ) from error
                    connection.rollback()
                    results.append("blocked")
                attempted.set()
                if not committed.wait(5):
                    raise TimeoutError("committed event was not set")
                connection.execute(statement)
                results.append("committed-after-subtitles")
        except BaseException as error:
            errors.append(error)
            attempted.set()

    def checked_owner(transaction, owner):
        nonlocal checked
        result = original(transaction, owner)
        if transaction is not session:
            checked += 1
            if checked == (2 if operation == "index" else 1):
                if engine.dialect.name == "sqlite":
                    assert transaction.connection().connection.driver_connection.in_transaction
                worker = threading.Thread(target=compete)
                workers.append(worker)
                worker.start()
                assert attempted.wait(5)
        return result

    monkeypatch.setattr(module, "require_sportarr", checked_owner)
    try:
        if operation == "index":
            module.store_subtitles_sports(61, 1)
        elif operation == "probe":
            module.parse_sports_video_metadata(61, 1)
        else:
            module.list_missing_subtitles_sports(event_id=61, arr_instance_id=1)
    finally:
        committed.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    assert not errors
    assert results == ["blocked", "committed-after-subtitles"]
    if operation in ("index", "probe"):
        assert row(session, 61).ffprobe_cache is not None
    assert row(session, 62).ffprobe_cache is None


@pytest.mark.parametrize(
    "cutoff,audio_exclude,audio_only,expected",
    [
        (None, "False", "False", ["de", "en:forced"]),
        (1, "False", "False", []),
        (2, "False", "True", ["en:forced"]),
        (2, "True", "False", ["de", "en:forced"]),
    ],
)
def test_profiles_cutoffs_variants_and_audio_rules(
    indexed_library, monkeypatch, cutoff, audio_exclude, audio_only, expected
):
    from app import database as db

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    items = [
        dict(
            id=1,
            language="fr",
            hi="False",
            forced="False",
            audio_exclude="False",
            audio_only_include="False",
        ),
        dict(
            id=2,
            language="de",
            hi="False",
            forced="False",
            audio_exclude=audio_exclude,
            audio_only_include=audio_only,
        ),
        dict(
            id=3,
            language="en",
            hi="False",
            forced="True",
            audio_exclude="False",
            audio_only_include="False",
        ),
    ]
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="Profile", items=json.dumps(items), cutoff=cutoff
        )
    )
    session.execute(
        sa.update(db.TableSportsLeagues)
        .where(db.TableSportsLeagues.id == 51)
        .values(profileId=5)
    )
    db.update_profile_id_list.invalidate()
    module.store_subtitles_sports(61, 1)
    assert ast.literal_eval(row(session, 61).missing_subtitles) == expected
    with pytest.raises(ValueError):
        module.list_missing_subtitles_sports(event_id=61, arr_instance_id=2)
    with pytest.raises(ValueError):
        module.list_missing_subtitles_sports(league_id=51, arr_instance_id=2)


@pytest.mark.parametrize("master_enabled", [True, False])
def test_global_embedded_setting_refreshes_sports_missing(
    indexed_library, monkeypatch, master_enabled
):
    import sys
    from types import SimpleNamespace
    from app import config, database as db

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    item = dict(
        id=1,
        language="fr",
        hi="False",
        forced="False",
        audio_exclude="False",
        audio_only_include="False",
    )
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="French", items=json.dumps([item])
        )
    )
    session.execute(
        sa.update(db.TableSportsLeagues)
        .where(db.TableSportsLeagues.id == 51)
        .values(profileId=5)
    )
    db.update_profile_id_list.invalidate()
    module.store_subtitles_sports(61, 1)
    assert row(session, 61).missing_subtitles == "[]"
    # A write that reached disk: the refactored save refuses a falsy return.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setattr(config.settings.general, "use_sonarr", False)
    monkeypatch.setattr(config.settings.general, "use_radarr", False)
    monkeypatch.setitem(sys.modules, "app.scheduler", SimpleNamespace(scheduler=None))
    from app.jobs_queue import jobs_queue

    queued = []

    def record_enqueue(**job):
        queued.append(job)
        return len(queued)

    monkeypatch.setattr(jobs_queue, "feed_jobs_pending_queue", record_enqueue)
    monkeypatch.setattr(config.settings.general, "use_sportarr", master_enabled)
    config.save_settings([("settings-general-use_embedded_subs", ["false"])])
    # The missing-subtitles recalculation is queued, not run inside the save,
    # and it is the job that honours the Sportarr master toggle. It is queued
    # once the save is written, so after the rescan the save queued on the way.
    recalculation = queued[-1]
    assert recalculation["func"] == "recalculate_missing_subtitles"
    assert row(session, 61).missing_subtitles == "[]"
    from subtitles.indexer import missing_refresh

    missing_refresh.recalculate_missing_subtitles(
        **recalculation["kwargs"], job_id=len(queued)
    )
    if master_enabled:
        assert [entry["func"] for entry in queued] == [
            "sports_full_scan_subtitles",
            "recalculate_missing_subtitles",
        ]
        assert row(session, 61).missing_subtitles == "['fr']"
    else:
        assert [entry["func"] for entry in queued] == ["recalculate_missing_subtitles"]
        assert row(session, 61).missing_subtitles == "[]"


@pytest.mark.parametrize("master_enabled", [True, False])
def test_embedded_parser_setting_queues_sports_reindex(
    indexed_library, monkeypatch, master_enabled
):
    from app import config
    from app.jobs_queue import jobs_queue

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    module.store_subtitles_sports(61, 1)
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setattr(config.settings.general, "use_sonarr", False)
    monkeypatch.setattr(config.settings.general, "use_radarr", False)
    monkeypatch.setattr(config.settings.general, "use_sportarr", master_enabled)
    monkeypatch.setattr(config.settings.sportarr, "full_update", "Manually")
    queued = []
    monkeypatch.setattr(
        jobs_queue, "feed_jobs_pending_queue", lambda **kw: queued.append(kw)
    )

    config.save_settings(
        [("settings-general-embedded_subtitles_parser", ["mediainfo"])]
    )

    assert config.settings.general.embedded_subtitles_parser == "mediainfo"
    assert [job["func"] for job in queued] == (
        ["sports_full_scan_subtitles"] if master_enabled else []
    )
    if master_enabled:
        assert queued[0]["kwargs"]["arr_instance_id"] is None
        assert queued[0]["kwargs"]["refresh_audio"] is False
    count = len(queued)
    config.save_settings(
        [("settings-general-embedded_subtitles_parser", ["mediainfo"])]
    )
    assert len(queued) == count


def test_changed_parser_reindexes_files_already_processed_by_running_scan(
    indexed_library, monkeypatch
):
    from app import config
    from app.database import TableArrInstances
    from sportarr.sync import events
    from test_sportarr_workflows import private_queue

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    queue = private_queue(monkeypatch)
    monkeypatch.setattr(module, "jobs_queue", queue)
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setattr(config.settings.general, "use_sonarr", False)
    monkeypatch.setattr(config.settings.general, "use_radarr", False)
    monkeypatch.setattr(config.settings.general, "use_sportarr", True)
    monkeypatch.setattr(config.settings.general, "parse_embedded_audio_track", False)
    monkeypatch.setattr(config.settings.sportarr, "full_update", "Manually")
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 2).values(enabled=0)
    )
    session.commit()
    sibling = row(session, 62).to_dict()
    monkeypatch.setattr(
        events,
        "sync_events",
        lambda *a, **kw: pytest.fail("Parser edit refreshed upstream audio"),
    )
    original_store = module.store_subtitles_sports

    def change_parser_after_index(*args, **kwargs):
        result = original_store(*args, **kwargs)
        cached = pickle.loads(row(session, 61).ffprobe_cache)
        assert cached.get("ffprobe") and cached["sports_indexed"]
        config.save_settings(
            [("settings-general-embedded_subtitles_parser", ["mediainfo"])]
        )
        return result

    monkeypatch.setattr(module, "store_subtitles_sports", change_parser_after_index)
    assert module.sports_full_scan_subtitles()
    running = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(running)
    assert queue._run_job(running)
    assert len(queue.jobs_pending_queue) == 1, (
        "Parser change lost the required follow-up scan"
    )

    monkeypatch.setattr(module, "store_subtitles_sports", original_store)
    monkeypatch.setattr(
        module,
        "parse_video_metadata",
        lambda *a, **kw: {"mediainfo": {"subtitle": [], "audio": [], "video": [{}]}},
    )
    followup = queue.jobs_pending_queue.popleft()
    assert followup.kwargs["refresh_audio"] is False
    queue.jobs_running_queue.append(followup)
    assert queue._run_job(followup)
    cached = pickle.loads(row(session, 61).ffprobe_cache)
    assert (
        cached.get("mediainfo")
        and not cached.get("ffprobe")
        and cached["sports_indexed"]
    )
    assert row(session, 62).to_dict() == sibling
    assert (
        not queue.jobs_pending_queue
        and not queue.jobs_running_queue
        and not queue.jobs_failed_queue
    )


def test_shared_embedded_readers_accept_exact_sports_identity(
    indexed_library, monkeypatch
):
    from utilities.video_analyzer import embedded_subs_reader, embedded_audio_reader

    session, path = indexed_library
    sports(monkeypatch, session)
    tracks = embedded_subs_reader(
        str(path / "1/event.mkv"), 1, sports_event_id=61, arr_instance_id=1
    )
    assert tracks[0][0:3] == ["fra", False, False]
    assert (
        embedded_audio_reader(
            str(path / "1/event.mkv"), 1, sports_event_id=61, arr_instance_id=1
        )
        == []
    )
    assert (
        row(session, 61).ffprobe_cache is not None
        and row(session, 62).ffprobe_cache is None
    )


def test_deleted_owner_between_identity_reads_is_rejected(indexed_library, monkeypatch):
    from app.database import TableArrInstances

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    resolve = module.resolve_event_in_session

    def deleted_owner(*args, **kwargs):
        context = resolve(*args, **kwargs)
        session.execute(sa.delete(TableArrInstances).where(TableArrInstances.id == 1))
        return context

    monkeypatch.setattr(module, "resolve_event_in_session", deleted_owner)
    with pytest.raises(ValueError):
        module.store_subtitles_sports(61, 1)
    assert row(session, 62).ffprobe_cache is None


def test_explicit_no_profile_ignores_instance_and_legacy_defaults(
    indexed_library, monkeypatch
):
    from app import database as db
    from app.config import settings

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    item = dict(
        id=1,
        language="de",
        hi="False",
        forced="False",
        audio_exclude="False",
        audio_only_include="False",
    )
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="German", items=json.dumps([item])
        )
    )
    session.execute(
        sa.update(db.TableArrInstances)
        .where(db.TableArrInstances.id == 1)
        .values(
            options=json.dumps(
                {"media_defaults": {"default_enabled": True, "default_profile": 5}}
            )
        )
    )
    db.update_profile_id_list.invalidate()
    for noun in ("serie", "movie"):
        monkeypatch.setattr(settings.general, f"{noun}_default_enabled", True)
        monkeypatch.setattr(settings.general, f"{noun}_default_profile", 5)
    module.store_subtitles_sports(61, 1)
    assert row(session, 61).missing_subtitles == "[]"


@pytest.mark.parametrize("enabled", [False, True])
def test_audio_setting_save_repairs_indexed_rows_and_preserves_upstream_fallback(
    indexed_library, monkeypatch, enabled
):
    import sys
    from types import SimpleNamespace
    from app import config, database as db
    from sportarr.sync import events
    from test_sportarr_events import event, file, remote

    session, folder = indexed_library
    module = sports(monkeypatch, session)
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setattr(config.settings.general, "use_sonarr", False)
    monkeypatch.setattr(config.settings.general, "use_radarr", False)
    monkeypatch.setattr(config.settings.general, "use_sportarr", True)
    monkeypatch.setattr(
        config.settings.general, "parse_embedded_audio_track", not enabled
    )
    monkeypatch.setattr(config.settings.general, "use_embedded_subs", False)
    monkeypatch.setitem(sys.modules, "app.scheduler", SimpleNamespace(scheduler=None))
    monkeypatch.setattr(
        module,
        "jobs_queue",
        SimpleNamespace(
            update_job_progress=lambda **kwargs: None,
            update_job_name=lambda **kwargs: None,
        ),
    )
    session.execute(
        sa.update(db.TableArrInstances)
        .where(db.TableArrInstances.id == 2)
        .values(enabled=0)
    )
    session.execute(
        sa.update(db.TableArrInstances)
        .where(db.TableArrInstances.id == 1)
        .values(options=json.dumps({"sports_settings": {"search_on_sync": False}}))
    )
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=1,
            name="English",
            items=json.dumps(
                [
                    dict(
                        id=1,
                        language="en",
                        hi="False",
                        forced="False",
                        audio_exclude="True",
                    )
                ]
            ),
            originalFormat=0,
        )
    )
    session.execute(
        sa.update(db.TableSportsLeagues)
        .where(db.TableSportsLeagues.id == 51)
        .values(profileId=1)
    )
    db.update_profile_id_list.invalidate()
    for sidecar in (folder / "1").glob("*.srt"):
        sidecar.unlink()
    monkeypatch.setattr(
        module,
        "_metadata",
        lambda context, signature, cached, use_cache, cancel: dict(
            sports_file=signature, ffprobe={"audio": [{"language": "eng"}]}
        ),
    )
    module.store_subtitles_sports(61, 1)
    before = row(session, 61)
    assert ast.literal_eval(before.audio_language) == (
        ["French"] if enabled else ["English"]
    )
    assert pickle.loads(before.ffprobe_cache)["sports_indexed"] is True
    sibling = row(session, 62).to_dict()
    remote_calls = remote(
        monkeypatch,
        events,
        [
            event(
                files=[
                    file(
                        filePath="/sports/event.mkv",
                        size=(folder / "1/event.mkv").stat().st_size,
                        languages=["French"],
                    )
                ]
            )
        ],
    )
    scan = module.sports_full_scan_subtitles
    monkeypatch.setattr(
        module,
        "sports_full_scan_subtitles",
        lambda **kwargs: scan(job_id="fixture", **kwargs),
    )

    config.save_settings(
        [("settings-general-parse_embedded_audio_track", [str(enabled).lower()])]
    )

    current = row(session, 61)
    assert ast.literal_eval(current.audio_language) == (
        ["English"] if enabled else ["French"]
    )
    assert ast.literal_eval(current.missing_subtitles) == ([] if enabled else ["en"])
    assert pickle.loads(current.ffprobe_cache)["sports_indexed"] is True
    assert row(session, 62).to_dict() == sibling
    assert len(remote_calls) == (0 if enabled else 1)


def test_audio_refresh_is_not_discarded_by_an_existing_full_scan(
    indexed_library, monkeypatch
):
    from test_sportarr_workflows import private_queue

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    queue = private_queue(monkeypatch)
    monkeypatch.setattr(module, "jobs_queue", queue)
    ordinary = module.sports_full_scan_subtitles(arr_instance_id=1)
    refreshing = module.sports_full_scan_subtitles(
        arr_instance_id=1, refresh_audio=True
    )
    assert ordinary and refreshing and ordinary != refreshing
    assert len(queue.jobs_pending_queue) == 2
    assert [job.kwargs["refresh_audio"] for job in queue.jobs_pending_queue] == [
        False,
        True,
    ]
    assert module.sports_full_scan_subtitles(arr_instance_id=1) is False
    assert (
        module.sports_full_scan_subtitles(arr_instance_id=1, refresh_audio=True)
        is False
    )


def test_audio_refresh_failure_preserves_local_rows_and_fails_the_scan(
    indexed_library, monkeypatch
):
    from app.config import settings
    from app.database import TableSportsEvents
    from sportarr.sync import events
    from types import SimpleNamespace

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    monkeypatch.setattr(settings.general, "parse_embedded_audio_track", False)
    monkeypatch.setattr(
        events.ArrClientFactory,
        "from_row",
        lambda *args, **kwargs: SimpleNamespace(
            get=lambda path: SimpleNamespace(status_code=503, json=lambda: [])
        ),
    )
    before = [
        row.to_dict()
        for row in session.execute(
            sa.select(TableSportsEvents).order_by(TableSportsEvents.id)
        ).scalars()
    ]
    with pytest.raises(ValueError, match="Could not read complete Sportarr events"):
        module.sports_full_scan_subtitles(
            job_id="fixture", arr_instance_id=1, refresh_audio=True
        )
    after = [
        row.to_dict()
        for row in session.execute(
            sa.select(TableSportsEvents).order_by(TableSportsEvents.id)
        ).scalars()
    ]
    assert after == before


def test_ordinary_full_scan_does_not_refresh_upstream_audio(
    indexed_library, monkeypatch
):
    from app.config import settings
    from sportarr.sync import events

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    from test_sportarr_workflows import private_queue

    monkeypatch.setattr(module, "jobs_queue", private_queue(monkeypatch))
    monkeypatch.setattr(settings.general, "parse_embedded_audio_track", False)
    monkeypatch.setattr(
        events,
        "sync_events",
        lambda *args, **kwargs: pytest.fail("Ordinary scan refreshed upstream"),
    )
    module.sports_full_scan_subtitles(job_id="fixture", arr_instance_id=1)
    assert pickle.loads(row(session, 61).ffprobe_cache)["sports_indexed"] is True
    assert row(session, 62).ffprobe_cache is None


@pytest.fixture
def queued_audio_refresh(indexed_library, monkeypatch):
    import sys
    from types import SimpleNamespace
    from app import config, database as db
    from sportarr.sync import events
    from test_sportarr_events import event, file, remote
    from test_sportarr_workflows import private_queue

    session, folder = indexed_library
    module = sports(monkeypatch, session)
    queue = private_queue(monkeypatch)
    monkeypatch.setattr(module, "jobs_queue", queue)
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setattr(config.settings.general, "use_sonarr", False)
    monkeypatch.setattr(config.settings.general, "use_radarr", False)
    monkeypatch.setattr(config.settings.general, "use_sportarr", True)
    monkeypatch.setattr(config.settings.general, "use_embedded_subs", False)
    monkeypatch.setattr(config.settings.general, "parse_embedded_audio_track", True)
    monkeypatch.setitem(sys.modules, "app.scheduler", SimpleNamespace(scheduler=None))
    session.execute(
        sa.update(db.TableArrInstances)
        .where(db.TableArrInstances.id == 2)
        .values(enabled=0)
    )
    session.execute(
        sa.update(db.TableArrInstances)
        .where(db.TableArrInstances.id == 1)
        .values(options=json.dumps({"sports_settings": {"search_on_sync": False}}))
    )
    monkeypatch.setattr(
        module,
        "_metadata",
        lambda context, signature, cached, use_cache, cancel: dict(
            sports_file=signature, ffprobe={"audio": [{"language": "eng"}]}
        ),
    )
    payload = [
        event(
            files=[
                file(
                    filePath="/sports/event.mkv",
                    size=(folder / "1/event.mkv").stat().st_size,
                    languages=["French"],
                )
            ]
        )
    ]
    calls = remote(monkeypatch, events, payload)
    return config, module, session, queue, calls, payload


def run_pending_audio_jobs(queue):
    count = 0
    while queue.jobs_pending_queue:
        count += 1
        assert count <= 5, "Settings changes repeatedly queued more scans"
        job = queue.jobs_pending_queue.popleft()
        queue.jobs_running_queue.append(job)
        queue._run_job(job)
    return count


@pytest.mark.parametrize(
    "initial, transitions, upstream_count",
    [
        (True, [False], 1),
        (True, [False, True], 0),
        (True, [False, True, False], 3),
        (False, [True], 1),
        (False, [True, False], 3),
    ],
)
def test_running_audio_scan_preserves_the_last_settings_transition(
    queued_audio_refresh, monkeypatch, initial, transitions, upstream_count
):
    config, module, session, queue, calls, _ = queued_audio_refresh
    config.settings.general.parse_embedded_audio_track = initial
    original = module.store_subtitles_sports
    switched = []
    sibling = row(session, 62).to_dict()

    def finish_then_change(*args, **kwargs):
        result = original(*args, **kwargs)
        if not switched:
            switched.append(True)
            assert ast.literal_eval(row(session, 61).audio_language) == (
                ["English"] if initial else ["French"]
            )
            for enabled in transitions:
                config.save_settings(
                    [
                        (
                            "settings-general-parse_embedded_audio_track",
                            [str(enabled).lower()],
                        )
                    ]
                )
        return result

    monkeypatch.setattr(module, "store_subtitles_sports", finish_then_change)
    assert module.sports_full_scan_subtitles(refresh_audio=True)

    assert run_pending_audio_jobs(queue) == 1 + len(transitions)
    assert config.settings.general.parse_embedded_audio_track is transitions[-1]
    assert ast.literal_eval(row(session, 61).audio_language) == (
        ["English"] if transitions[-1] else ["French"]
    )
    assert len(calls) == upstream_count
    assert row(session, 62).to_dict() == sibling
    assert not queue.jobs_failed_queue


@pytest.mark.parametrize(
    "initial, repeated", [(True, False), (False, False), (True, True), (False, True)]
)
def test_concurrent_audio_scans_preserve_later_settings_saves(
    queued_audio_refresh, monkeypatch, initial, repeated
):
    config, module, session, queue, calls, _ = queued_audio_refresh
    monkeypatch.setattr(config.settings.general, "concurrent_jobs", 2)
    config.settings.general.parse_embedded_audio_track = initial
    original = module.store_subtitles_sports
    sibling = row(session, 62).to_dict()
    state = {"stage": "first", "stores": 0}
    transitions = [initial, not initial, initial] if repeated else [initial]

    def after_store(*args, **kwargs):
        result = original(*args, **kwargs)
        state["stores"] += 1
        # Disabled parsing stores once during reconciliation and once in the scan.
        if state["stage"] == "first" and state["stores"] == (1 if initial else 2):
            state.update(stage="second", stores=0)
            config.save_settings(
                [
                    (
                        "settings-general-parse_embedded_audio_track",
                        [str(not initial).lower()],
                    )
                ]
            )
            second_job = queue._reserve_next_job()
            assert second_job is not None
            assert len(queue.jobs_running_queue) == 2
            assert queue._run_job(second_job) is True
        elif state["stage"] == "second" and state["stores"] == (2 if initial else 1):
            state["stage"] = "saved_again"
            assert ast.literal_eval(row(session, 61).audio_language) == (
                ["French"] if initial else ["English"]
            )
            # Both previous jobs remain running, after releasing their file locks.
            for enabled in transitions:
                config.save_settings(
                    [
                        (
                            "settings-general-parse_embedded_audio_track",
                            [str(enabled).lower()],
                        )
                    ]
                )
        return result

    monkeypatch.setattr(module, "store_subtitles_sports", after_store)
    assert module.sports_full_scan_subtitles(refresh_audio=True)
    first_job = queue._reserve_next_job()
    assert first_job is not None
    assert queue._run_job(first_job) is True
    run_pending_audio_jobs(queue)

    assert state["stage"] == "saved_again"
    assert config.settings.general.parse_embedded_audio_track is initial
    assert ast.literal_eval(row(session, 61).audio_language) == (
        ["English"] if initial else ["French"]
    )
    assert len(calls) == 1 + (0 if initial else len(transitions))
    assert len(queue.jobs_completed_queue) == 2 + len(transitions)
    assert (
        not queue.jobs_pending_queue
        and not queue.jobs_running_queue
        and not queue.jobs_failed_queue
    )
    assert row(session, 62).to_dict() == sibling


@pytest.mark.parametrize(
    "stage", ["before_execution", "during_response", "during_reconciliation"]
)
def test_audio_scan_cancellation_preserves_owned_rows(
    queued_audio_refresh, monkeypatch, stage
):
    from sqlalchemy.orm import Session
    from app.database import TableSportsEvents
    from sportarr.sync import events
    from test_sportarr_events import event, file, remote

    config, module, session, queue, calls, payload = queued_audio_refresh
    module.store_subtitles_sports(61, 1)
    before = [row(session, event_id).to_dict() for event_id in (61, 62)]
    config.save_settings([("settings-general-parse_embedded_audio_track", ["false"])])
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    if stage == "before_execution":
        job.cancelled = True
    elif stage == "during_response":
        calls = remote(
            monkeypatch, events, payload, change=lambda: setattr(job, "cancelled", True)
        )
    else:
        # Cancel after an actual row mutation was flushed, before the next row.
        payload.append(
            event(id=9, files=[file(10, eventId=9, filePath="/sports/another.mkv")])
        )

        def cancel_after_write(transaction, context):
            if any(
                isinstance(value, TableSportsEvents)
                and value.audio_language == "['French']"
                for value in transaction.dirty
            ):
                job.cancelled = True

        sa.event.listen(Session, "after_flush", cancel_after_write)
    try:
        assert queue._run_job(job) is False
    finally:
        if stage == "during_reconciliation":
            sa.event.remove(Session, "after_flush", cancel_after_write)
    assert job.progress_message == "Cancelled by user"
    assert [row(session, event_id).to_dict() for event_id in (61, 62)] == before
    assert session.execute(
        sa.select(TableSportsEvents.id).order_by(TableSportsEvents.id)
    ).scalars().all() == [61, 62]
    assert len(calls) == (0 if stage == "before_execution" else 1)
    assert not queue.jobs_failed_queue


def test_ordinary_scan_cancellation_reaches_the_indexer_before_publication(
    queued_audio_refresh, monkeypatch
):
    config, module, session, queue, _, _ = queued_audio_refresh
    before = row(session, 61).to_dict()
    assert module.sports_full_scan_subtitles(arr_instance_id=1)
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    metadata = module._metadata

    def cancel_after_probe(*args, **kwargs):
        data = metadata(*args, **kwargs)
        job.cancelled = True
        return data

    monkeypatch.setattr(module, "_metadata", cancel_after_probe)
    assert queue._run_job(job) is False
    current = row(session, 61)
    assert job.progress_message == "Cancelled by user"
    assert current.audio_language == before["audio_language"]
    assert current.missing_subtitles == before["missing_subtitles"]
    # An interrupted scan remains retryable, with no completed index flag.
    assert (
        not current.ffprobe_cache
        or not pickle.loads(current.ffprobe_cache)["sports_indexed"]
    )


@pytest.mark.parametrize("master_enabled", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_audio_save_honors_sports_master_with_retained_enabled_owner(
    queued_audio_refresh, monkeypatch, master_enabled, enabled
):
    config, module, session, queue, calls, _ = queued_audio_refresh
    from app.database import TableArrInstances

    monkeypatch.setattr(config.settings.general, "use_sportarr", master_enabled)
    monkeypatch.setattr(
        config.settings.general, "parse_embedded_audio_track", not enabled
    )
    module.store_subtitles_sports(61, 1)
    before = row(session, 61).audio_language
    assert session.get(TableArrInstances, 1).enabled == 1
    config.save_settings(
        [("settings-general-parse_embedded_audio_track", [str(enabled).lower()])]
    )
    assert len(queue.jobs_pending_queue) == int(master_enabled)
    run_pending_audio_jobs(queue)
    assert config.settings.general.parse_embedded_audio_track is enabled
    if master_enabled:
        assert row(session, 61).audio_language == (
            "['English']" if enabled else "['French']"
        )
        assert bool(calls) is (not enabled)
    else:
        assert row(session, 61).audio_language == before
        assert calls == []
    assert row(session, 62).audio_language == "['French']"


def test_a_probe_that_cannot_run_leaves_the_recording_wanted(
    indexed_library, monkeypatch
):
    """The first transaction commits before the file is read, so whatever it
    writes is what an unprobeable recording is left with.

    missing_subtitles was hard-coded to '[]' there. The Wanted query filters on
    missing_subtitles != '[]', so a recording whose probe failed left Wanted
    permanently and was never searched again, and every retry reproduced it.
    """
    from app import database as db
    from sportarr import library

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    items = [
        dict(
            id=i,
            language=language,
            hi="False",
            forced="False",
            audio_exclude="False",
            audio_only_include="False",
        )
        for i, language in enumerate(("fr", "en", "de"), 1)
    ]
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="Sports", items=json.dumps(items)
        )
    )
    db.update_profile_id_list.invalidate()
    assert library.assign_profile(session, 51, 1, 5)
    monkeypatch.setattr(
        module,
        "search_external_subtitles",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("offline")),
    )

    with pytest.raises(OSError):
        module.store_subtitles_sports(61, 1)

    assert ast.literal_eval(row(session, 61).missing_subtitles) == ["fr", "en", "de"], (
        "an unprobeable recording must stay wanted"
    )
    assert ast.literal_eval(row(session, 61).subtitles) == []


def test_indexing_retires_a_release_type_mismatch_that_is_no_longer_missing(
    indexed_library, monkeypatch
):
    """series and movies both prune here, with the same reasoning: every way a
    subtitle can arrive ends at the indexer.

    The manual save and upload paths clear their own language separately,
    through clear_mismatch_after_manual_save, and that overlap is deliberate.
    What had no cover was every OTHER arrival: a scan, a sync, a translation or
    a file dropped next to the recording, after which a resolved mismatch
    badged the event forever and the reporter deduped a genuinely new one away.
    """
    from app.database import TableReleaseTypeMismatch, select
    from subtitles import mismatch

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    monkeypatch.setattr(mismatch, "database", session)
    session.add(
        TableReleaseTypeMismatch(
            media_type="sports",
            media_id=61,
            arr_instance_id=1,
            language="fr",
            video_release_type="web",
            subtitle_release_type="bluray",
        )
    )
    session.commit()

    assert {item[0] for item in module.store_subtitles_sports(61, 1)} == {"fr", "en:hi"}

    session.expire_all()
    assert session.execute(select(TableReleaseTypeMismatch)).scalars().all() == []


# A stored index entry is [language, path, size], but a row another build wrote
# can hold an embedded entry with more, such as the track's codec. Every
# sports path that recomputes missing languages from the stored column goes
# through _missing, which must take the language and path and ignore whatever
# follows them.
STORED_ENTRIES = {
    "three": [["en:hi", "/sports/event.en.hi.srt", 60], ["fr", None, None]],
    "four": [["en:hi", "/sports/event.en.hi.srt", 60], ["fr", None, None, "subrip"]],
}


def stored_entry_event(session, monkeypatch, shape):
    """Event 61 of owner 1 under a fr/en/de profile, holding a stored index."""
    from app import database as db
    from sportarr import library

    module = sports(monkeypatch, session)
    items = [
        dict(
            id=i,
            language=language,
            hi="False",
            forced="False",
            audio_exclude="False",
            audio_only_include="False",
        )
        for i, language in enumerate(("fr", "en", "de"), 1)
    ]
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="Sports", items=json.dumps(items)
        )
    )
    db.update_profile_id_list.invalidate()
    assert library.assign_profile(session, 51, 1, 5)
    session.execute(
        sa.update(db.TableSportsEvents)
        .where(db.TableSportsEvents.id == 61)
        .values(subtitles=str(STORED_ENTRIES[shape]), missing_subtitles="[]")
    )
    return module


def test_missing_ignores_elements_after_the_path(indexed_library, monkeypatch):
    session, _ = indexed_library
    module = stored_entry_event(session, monkeypatch, "three")

    three = module._missing(5, STORED_ENTRIES["three"], "['French']", "[]")
    four = module._missing(5, STORED_ENTRIES["four"], "['French']", "[]")

    assert three == ["de"]
    assert four == three


@pytest.mark.parametrize("caller", ["event", "league", "recalculation"])
@pytest.mark.parametrize("shape", sorted(STORED_ENTRIES))
def test_missing_recompute_reads_every_stored_entry_shape(
    indexed_library, monkeypatch, shape, caller
):
    from app.config import settings
    from sportarr import library
    from subtitles.indexer import missing_refresh

    session, _ = indexed_library
    module = stored_entry_event(session, monkeypatch, shape)
    if caller == "event":
        module.list_missing_subtitles_sports(event_id=61, arr_instance_id=1)
    elif caller == "league":
        library.refresh_league_profiles([51], 1)
    else:
        monkeypatch.setattr(settings.general, "use_sonarr", False)
        monkeypatch.setattr(settings.general, "use_radarr", False)
        missing_refresh.recalculate_missing_subtitles(job_id=1)

    assert ast.literal_eval(row(session, 61).missing_subtitles) == ["de"]
    assert ast.literal_eval(row(session, 61).subtitles) == STORED_ENTRIES[shape]


def test_embedded_tracks_store_their_codec_and_wanted_reads_them_back(
    indexed_library, monkeypatch
):
    """Each embedded entry carries the codec knowit reported, and the Wanted
    recompute that profile saves and league profile changes run reads the four
    element entries back without failing."""
    from app import database as db
    from sportarr import library

    session, _ = indexed_library
    module = sports(monkeypatch, session)
    real = module.embedded_subtitles_from_metadata
    # ffmpeg cannot encode a bitmap track from text, so the PGS stream is added
    # to what the real probe of the fixture reports.
    monkeypatch.setattr(
        module,
        "embedded_subtitles_from_metadata",
        lambda data: real(data) + [["deu", False, False, "PGS"]],
    )
    items = [
        dict(
            id=i,
            language=language,
            hi="False",
            forced="False",
            audio_exclude="False",
            audio_only_include="False",
        )
        for i, language in enumerate(("fr", "de", "zh"), 1)
    ]
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=5, name="Sports", items=json.dumps(items)
        )
    )
    db.update_profile_id_list.invalidate()
    assert library.assign_profile(session, 51, 1, 5)

    returned = module.store_subtitles_sports(61, 1)

    stored = ast.literal_eval(row(session, 61).subtitles)
    assert stored == returned
    assert ["fr", None, None, "subrip", None, 0] in stored
    assert ["de", None, None, "pgs"] in stored
    assert ast.literal_eval(row(session, 61).missing_subtitles) == ["zh"]
    library.refresh_league_profiles([51], 1)
    assert ast.literal_eval(row(session, 61).missing_subtitles) == ["zh"]


@pytest.fixture(autouse=True)
def _seed_sportarr_bootstrap_admin(monkeypatch):
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch)
