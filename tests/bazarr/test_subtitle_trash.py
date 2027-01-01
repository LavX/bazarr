# coding=utf-8
"""Tests for Subtitle Trash archival, restore, path-containment guards, and purge."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import (
    Base,
    TableArrInstances,
    TableMovies,
    TableSportsEvents,
    TableSportsLeagues,
    TableSubtitleTrash,
)
from subtitles.tools import trash as trash_mod


def _make_session(tmp_path):
    pg_url = os.environ.get("BAZARR_PG_TEST_URL")
    return create_engine(f"sqlite:///{tmp_path / 'trash_test.db'}"), pg_url


@pytest.fixture
def trash_env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'trash_test.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()

    trash_dir = tmp_path / "trash_store"
    library_dir = tmp_path / "movies" / "Example"
    library_dir.mkdir(parents=True)

    monkeypatch.setattr(settings.general, "subtitle_trash_enabled", True)
    monkeypatch.setattr(settings.general, "subtitle_trash_dir", str(trash_dir))
    monkeypatch.setattr(settings.general, "subtitle_trash_retention_days", 30)
    monkeypatch.setattr(settings.general, "subtitle_trash_max_size_mb", 256)
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(trash_mod, "database", session)
    monkeypatch.setattr(trash_mod, "store_subtitles_movie", lambda *a, **kw: None)
    monkeypatch.setattr(trash_mod, "history_log_movie", lambda *a, **kw: None)
    monkeypatch.setattr(trash_mod, "notify_radarr", lambda *a, **kw: None)
    monkeypatch.setattr(trash_mod, "event_stream", lambda *a, **kw: None)
    monkeypatch.setattr(
        trash_mod, "publication_callback", lambda *a, **kw: lambda _p: None
    )
    monkeypatch.setattr(
        trash_mod.path_mappings,
        "path_replace_instance",
        lambda p, *_a, **_kw: p,
    )

    try:
        yield {
            "session": session,
            "trash_dir": trash_dir,
            "library_dir": library_dir,
            "tmp_path": tmp_path,
        }
    finally:
        session.close()
        engine.dispose()


def _seed_movie(session, media_path: str, radarr_id: int = 101):
    movie = TableMovies(
        radarrId=radarr_id,
        tmdbId=str(radarr_id),
        title="Example",
        path=media_path,
        monitored="True",
    )
    session.add(movie)
    session.commit()
    return movie


def test_archive_list_and_restore_roundtrip(trash_env):
    session = trash_env["session"]
    library_dir = trash_env["library_dir"]
    media_file = library_dir / "Example.mkv"
    media_file.write_bytes(b"video")
    sub_file = library_dir / "Example.en.srt"
    original_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
    sub_file.write_bytes(original_bytes)
    _seed_movie(session, str(media_file), radarr_id=101)

    trash_id = trash_mod.archive_subtitle_to_trash(
        str(sub_file),
        media_path=str(media_file),
        original_path=str(sub_file),
        media_type="movie",
        language="en",
        action_type="manual_delete",
        radarr_id=101,
        session=session,
    )
    assert trash_id is not None
    sub_file.unlink()

    listing = trash_mod.list_trashed_subtitles(session=session)
    assert listing["total"] == 1
    assert listing["total_size_bytes"] == len(original_bytes)
    assert listing["data"][0]["id"] == trash_id
    assert listing["data"][0]["filename"] == "Example.en.srt"

    result = trash_mod.restore_trashed_subtitle(trash_id, session=session)
    assert result["restored"] is True
    assert sub_file.exists()
    assert sub_file.read_bytes() == original_bytes
    assert trash_mod.list_trashed_subtitles(session=session)["total"] == 0


def test_restore_conflict_and_reversible_overwrite(trash_env):
    session = trash_env["session"]
    library_dir = trash_env["library_dir"]
    media_file = library_dir / "Example.mkv"
    media_file.write_bytes(b"video")
    sub_file = library_dir / "Example.en.srt"
    v1_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nOriginal\n"
    v2_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nUpgraded\n"
    sub_file.write_bytes(v1_bytes)
    _seed_movie(session, str(media_file), radarr_id=102)

    trash_id = trash_mod.archive_subtitle_to_trash(
        str(sub_file),
        media_path=str(media_file),
        original_path=str(sub_file),
        media_type="movie",
        language="en",
        action_type="upgrade_replace",
        radarr_id=102,
        session=session,
    )
    assert trash_id is not None
    sub_file.write_bytes(v2_bytes)

    with pytest.raises(trash_mod.SubtitleTrashError) as exc_info:
        trash_mod.restore_trashed_subtitle(trash_id, overwrite=False, session=session)
    assert exc_info.value.status == 409
    assert exc_info.value.code == "target_exists"
    assert sub_file.read_bytes() == v2_bytes

    result = trash_mod.restore_trashed_subtitle(
        trash_id, overwrite=True, session=session
    )
    assert result["restored"] is True
    assert sub_file.read_bytes() == v1_bytes

    # The displaced v2 file was archived to Trash so undo is itself reversible.
    listing = trash_mod.list_trashed_subtitles(session=session)
    assert listing["total"] == 1
    assert listing["data"][0]["action_type"] == "undo_replace"


def test_security_guards_refuse_symlinks_traversal_and_outside_library(trash_env):
    session = trash_env["session"]
    library_dir = trash_env["library_dir"]
    outside_dir = trash_env["tmp_path"] / "outside"
    outside_dir.mkdir()
    media_file = library_dir / "Example.mkv"
    media_file.write_bytes(b"video")
    _seed_movie(session, str(media_file), radarr_id=103)

    # 1. Symlink source is refused by archive_subtitle_to_trash.
    real_outside = outside_dir / "secret.srt"
    real_outside.write_bytes(b"secret")
    symlink_sub = library_dir / "link.en.srt"
    symlink_sub.symlink_to(real_outside)
    assert (
        trash_mod.archive_subtitle_to_trash(
            str(symlink_sub),
            media_path=str(media_file),
            original_path=str(symlink_sub),
            media_type="movie",
            language="en",
            radarr_id=103,
            session=session,
        )
        is None
    )

    # 2. Tampered DB original_path outside authorized library directory is rejected on restore.
    valid_sub = library_dir / "Example.en.srt"
    valid_sub.write_bytes(b"hello")
    trash_id = trash_mod.archive_subtitle_to_trash(
        str(valid_sub),
        media_path=str(media_file),
        original_path=str(outside_dir / "escape.en.srt"),
        media_type="movie",
        language="en",
        radarr_id=103,
        session=session,
    )
    assert trash_id is not None
    with pytest.raises(trash_mod.SubtitleTrashError) as exc_info:
        trash_mod.restore_trashed_subtitle(trash_id, session=session)
    assert exc_info.value.status == 403
    assert exc_info.value.code == "destination_outside_library"

    # 3. Tampered trash_filename traversal is rejected.
    row = session.execute(
        select(TableSubtitleTrash).where(TableSubtitleTrash.id == trash_id)
    ).scalar_one()
    row.trash_filename = "../escape.srt"
    session.commit()
    with pytest.raises(trash_mod.SubtitleTrashError) as exc_info:
        trash_mod.restore_trashed_subtitle(trash_id, session=session)
    assert exc_info.value.code == "invalid_trash_filename"


def test_purge_respects_expiry_size_cap_and_disabled_setting(trash_env, monkeypatch):
    session = trash_env["session"]
    library_dir = trash_env["library_dir"]
    media_file = library_dir / "Example.mkv"
    media_file.write_bytes(b"video")

    sub1 = library_dir / "a.en.srt"
    sub2 = library_dir / "b.en.srt"
    sub1.write_bytes(b"a" * 1024)
    sub2.write_bytes(b"b" * 1024)

    now = datetime(2026, 12, 31, 12, 0, 0)
    id1 = trash_mod.archive_subtitle_to_trash(
        str(sub1),
        media_path=str(media_file),
        media_type="movie",
        language="en",
        radarr_id=104,
        session=session,
        now=now - timedelta(days=40),
    )
    id2 = trash_mod.archive_subtitle_to_trash(
        str(sub2),
        media_path=str(media_file),
        media_type="movie",
        language="en",
        radarr_id=104,
        session=session,
        now=now,
    )
    assert id1 is not None and id2 is not None

    # Expired entry (40 days old > 30 day retention) is purged, recent entry stays.
    res = trash_mod.purge_trashed_subtitles(mode="expired", session=session, now=now)
    assert res["purged"] == 1
    assert res["freed_bytes"] == 1024
    listing = trash_mod.list_trashed_subtitles(session=session)
    assert listing["total"] == 1
    assert listing["data"][0]["id"] == id2

    # Empty all purges remaining entry.
    res_all = trash_mod.purge_trashed_subtitles(mode="all", session=session, now=now)
    assert res_all["purged"] == 1
    assert trash_mod.list_trashed_subtitles(session=session)["total"] == 0

    # Disabled setting skips Trash archival.
    monkeypatch.setattr(settings.general, "subtitle_trash_enabled", False)
    assert (
        trash_mod.archive_subtitle_to_trash(
            str(sub1),
            media_path=str(media_file),
            media_type="movie",
            language="en",
            radarr_id=104,
            session=session,
        )
        is None
    )


def test_purge_all_only_sweeps_trash_owned_files_and_setting_is_gated(trash_env):
    from api.system import settings as settings_api

    assert "settings-general-subtitle_trash_dir" in settings_api.GATED_SETTINGS_KEYS

    session = trash_env["session"]
    trash_dir = trash_env["trash_dir"]
    trash_dir.mkdir(parents=True, exist_ok=True)

    # Non-Trash files in the configured trash_dir must never be touched by purge(mode="all").
    config_file = trash_dir / "config.yaml"
    db_file = trash_dir / "bazarr.db"
    video_file = trash_dir / "movie.mkv"
    unrelated_staging = trash_dir / ".staging-not-a-sub.tmp"
    for p in (config_file, db_file, video_file, unrelated_staging):
        p.write_text("keep-me", encoding="utf-8")

    # Orphaned Trash-owned blobs and subtitle staging files should be cleaned up.
    orphan_blob = trash_dir / ("a" * 32 + ".srt")
    orphan_staging = trash_dir / ".staging-leftover.srt"
    orphan_blob.write_text("orphan", encoding="utf-8")
    orphan_staging.write_text("staging", encoding="utf-8")

    trash_mod.purge_trashed_subtitles(mode="all", session=session)

    assert config_file.exists()
    assert db_file.exists()
    assert video_file.exists()
    assert unrelated_staging.exists()
    assert not orphan_blob.exists()
    assert not orphan_staging.exists()


def test_sports_archive_and_restore_uses_local_event_pk(trash_env, monkeypatch):
    session = trash_env["session"]
    lib = trash_env["library_dir"]
    media_file = lib / "Match.2026.mkv"
    media_file.write_bytes(b"video")
    sub_file = lib / "Match.2026.en.srt"
    sub_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nGoal!\n", encoding="utf-8")

    arr = TableArrInstances(
        id=1,
        kind="sportarr",
        stable_key="sportarr-1",
        name="Sportarr",
        port=8868,
    )
    session.add(arr)
    session.flush()
    league = TableSportsLeagues(
        sportarrLeagueId=77,
        title="Test League",
        path=str(lib),
        arr_instance_id=1,
    )
    session.add(league)
    session.flush()
    event = TableSportsEvents(
        id=42,
        league_id=league.id,
        file_id=1001,
        sportarrEventId=999999,
        sportarrLeagueId=77,
        title="Finals",
        path=str(media_file),
        arr_instance_id=1,
    )
    session.add(event)
    session.commit()

    reindexed: list[tuple] = []
    monkeypatch.setattr(
        "subtitles.indexer.sports.store_subtitles_sports",
        lambda event_id, arr_id: reindexed.append((event_id, arr_id)),
    )
    monkeypatch.setattr(
        "sportarr.history.sports_history_log",
        lambda *a, **kw: None,
    )

    trash_id = trash_mod.archive_subtitle_to_trash(
        str(sub_file),
        media_path=str(media_file),
        original_path=str(sub_file),
        media_type="sports",
        language="en",
        arr_instance_id=1,
        sports_event_id=event.id,
        session=session,
    )
    assert trash_id is not None
    sub_file.unlink()

    restored = trash_mod.restore_trashed_subtitle(trash_id, session=session)
    assert restored["restored"] is True
    assert sub_file.exists()
    assert "Goal!" in sub_file.read_text(encoding="utf-8")
    assert reindexed == [(42, 1)]


def test_restore_write_failure_rolls_back_claim_and_undo_replace(
    trash_env, monkeypatch
):
    session = trash_env["session"]
    lib = trash_env["library_dir"]
    media_file = lib / "Rollback.2026.mkv"
    media_file.write_bytes(b"video")
    sub_file = lib / "Rollback.2026.en.srt"
    sub_file.write_text("original-v1", encoding="utf-8")
    _seed_movie(session, str(media_file), radarr_id=205)

    trash_id = trash_mod.archive_subtitle_to_trash(
        str(sub_file),
        media_path=str(media_file),
        original_path=str(sub_file),
        media_type="movie",
        language="en",
        radarr_id=205,
        session=session,
    )
    assert trash_id is not None
    sub_file.write_text("replacement-v2", encoding="utf-8")

    # Simulate os.replace failing during overwrite restore.
    real_replace = os.replace

    def _boom(_src, _dst):
        raise OSError("simulated disk full")

    monkeypatch.setattr(trash_mod.os, "replace", _boom)
    with pytest.raises(trash_mod.SubtitleTrashError) as exc_info:
        trash_mod.restore_trashed_subtitle(trash_id, overwrite=True, session=session)
    assert exc_info.value.code == "write_failed"

    # Original entry must still be active (claim released), and undo_replace discarded.
    active = trash_mod.list_trashed_subtitles(session=session)
    assert active["total"] == 1
    assert active["data"][0]["id"] == trash_id
    undo_rows = (
        session.execute(
            select(TableSubtitleTrash).where(
                TableSubtitleTrash.action_type == "undo_replace"
            )
        )
        .scalars()
        .all()
    )
    assert undo_rows == []

    # After the transient I/O error clears, restore succeeds once and a second call fails 409.
    monkeypatch.setattr(trash_mod.os, "replace", real_replace)

    res = trash_mod.restore_trashed_subtitle(trash_id, overwrite=True, session=session)
    assert res["restored"] is True
    assert sub_file.read_text(encoding="utf-8") == "original-v1"
    with pytest.raises(trash_mod.SubtitleTrashError) as second_exc:
        trash_mod.restore_trashed_subtitle(trash_id, overwrite=True, session=session)
    assert second_exc.value.code == "already_restored"


def test_alembic_migration_roundtrip_sqlite_and_postgres(tmp_path):
    import importlib.util
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = (
        os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        + "/migrations/versions/c6a4e8d2f910_subtitle_trash.py"
    )
    spec = importlib.util.spec_from_file_location("_sub_trash_mig", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    urls = [f"sqlite:///{tmp_path / 'mig.db'}"]
    pg_url = os.environ.get("BAZARR_PG_TEST_URL")
    if pg_url:
        urls.append(pg_url)

    for url in urls:
        eng = create_engine(url)
        try:
            with eng.begin() as conn:
                ctx = MigrationContext.configure(conn)
                with Operations.context(ctx):
                    # Ensure clean slate on shared throwaway Postgres.
                    mod.downgrade()
                    mod.upgrade()
                    # Idempotent second upgrade succeeds cleanly.
                    mod.upgrade()
                    mod.downgrade()
        finally:
            eng.dispose()
