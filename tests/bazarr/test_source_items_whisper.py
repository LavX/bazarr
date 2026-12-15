# coding=utf-8
"""Standalone Media Sources WhisperAI transcription and per-item fallback tests."""

from types import SimpleNamespace

import sqlalchemy as sa

from media_source_helpers import add_group, add_item, add_source, video
from test_media_sources_no_change import HEADERS
import test_media_sources_no_change as legacy
import test_media_sources_pipeline as pipeline

arr_library = legacy.arr_library
client = legacy.client
everything_uses_the_test_database = legacy.everything_uses_the_test_database
isolated_jobs = pipeline.isolated_jobs


def _seed_source_item(db, tmp_path, kind, *, folder="whisper_src"):
    from media_sources import indexer
    from media_sources.context import resolve_item

    content_kind = {"episode": "series", "sports_event": "sports"}.get(kind, kind)
    source, library, root = add_source(
        db,
        tmp_path,
        content_kind=content_kind,
        name=f"{folder}_{kind}",
        folder=f"{folder}_{kind}",
        profile_id=1,
    )
    group = None
    if kind == "episode":
        group = add_group(
            db, source, library, kind="show", title="Bluey", tvdb_id=387380
        )
    elif kind == "sports_event":
        group = add_group(db, source, library, kind="league", title="NHL")

    filename = {
        "movie": "Film.2001.mkv",
        "episode": "Bluey.S01E02.mkv",
        "sports_event": "NHL.2026.Sharks.vs.Wild.mkv",
    }[kind]
    path = video(root / filename)
    item_id = add_item(
        db,
        source,
        library,
        path,
        kind=kind,
        group_id=group,
        title="Sharks vs Wild"
        if kind == "sports_event"
        else ("Mum School" if group else "Film"),
        season=1 if kind == "episode" else (2026 if kind == "sports_event" else None),
        episode=2 if kind == "episode" else (449 if kind == "sports_event" else None),
    )
    indexer.index_item(item_id)
    return resolve_item(item_id), group


def test_source_whisper_fallback_migration_is_idempotent_and_reversible(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import importlib.util
    from pathlib import Path

    migration_path = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "versions"
        / "d8f1b3c4e509_source_whisper_fallback.py"
    )
    spec = importlib.util.spec_from_file_location("d8f1b3c4e509", migration_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE TABLE table_source_groups (id INTEGER PRIMARY KEY)")
            )
            connection.execute(
                sa.text("CREATE TABLE table_source_items (id INTEGER PRIMARY KEY)")
            )

        with engine.begin() as connection:
            ctx = MigrationContext.configure(connection)
            with Operations.context(ctx):
                module.upgrade()
                # Re-running upgrade is a no-op
                module.upgrade()

        for tbl in ("table_source_groups", "table_source_items"):
            cols = {c["name"] for c in sa.inspect(engine).get_columns(tbl)}
            assert "whisper_fallback" in cols

        with engine.begin() as connection:
            ctx = MigrationContext.configure(connection)
            with Operations.context(ctx):
                module.downgrade()

        for tbl in ("table_source_groups", "table_source_items"):
            cols = {c["name"] for c in sa.inspect(engine).get_columns(tbl)}
            assert "whisper_fallback" not in cols
    finally:
        engine.dispose()


def test_source_item_and_group_whisper_fallback_patch_and_inheritance(
    client, arr_library, tmp_path, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings.general, "use_whisper_fallback", False, raising=False)
    monkeypatch.setattr(
        settings.general, "use_whisper_fallback_series", False, raising=False
    )

    source, group_id = _seed_source_item(arr_library, tmp_path, "episode")

    # Initial GET exposes inherited effective_whisper_fallback=False and group_whisper_fallback=None
    r = client.get(f"/api/sources/items/{source.item_id}?kind=episode", headers=HEADERS)
    assert r.status_code == 200
    assert r.json["whisper_fallback"] is None
    assert r.json["group_whisper_fallback"] is None
    assert r.json["effective_whisper_fallback"] is False

    # Group override propagates to episode
    r = client.patch(
        f"/api/sources/groups/{group_id}?kind=show",
        json={"whisper_fallback": True},
        headers=HEADERS,
    )
    assert r.status_code == 200
    assert r.json["whisper_fallback"] is True
    assert r.json["effective_whisper_fallback"] is True

    r = client.get(f"/api/sources/items/{source.item_id}?kind=episode", headers=HEADERS)
    assert r.status_code == 200
    assert r.json["whisper_fallback"] is None
    assert r.json["group_whisper_fallback"] is True
    assert r.json["effective_whisper_fallback"] is True

    # Item override beats group override
    r = client.patch(
        f"/api/sources/items/{source.item_id}?kind=episode",
        json={"whisper_fallback": False},
        headers=HEADERS,
    )
    assert r.status_code == 200
    assert r.json["whisper_fallback"] is False
    assert r.json["group_whisper_fallback"] is True
    assert r.json["effective_whisper_fallback"] is False

    # Resetting item override to None restores group inheritance
    r = client.patch(
        f"/api/sources/items/{source.item_id}?kind=episode",
        json={"whisper_fallback": None},
        headers=HEADERS,
    )
    assert r.status_code == 200
    assert r.json["whisper_fallback"] is None
    assert r.json["effective_whisper_fallback"] is True

    # Combined profile_id + whisper_fallback PATCH is rejected with 400
    r = client.patch(
        f"/api/sources/items/{source.item_id}?kind=episode",
        json={"profile_id": 1, "whisper_fallback": True},
        headers=HEADERS,
    )
    assert r.status_code == 400
    r = client.patch(
        f"/api/sources/groups/{group_id}?kind=show",
        json={"profile_id": 1, "whisper_fallback": True},
        headers=HEADERS,
    )
    assert r.status_code == 400

    # Invalid value rejected with 400
    r = client.patch(
        f"/api/sources/items/{source.item_id}?kind=episode",
        json={"whisper_fallback": "maybe"},
        headers=HEADERS,
    )
    assert r.status_code == 400


def test_download_source_subtitles_passes_resolved_fallback_allowed(
    arr_library, tmp_path, monkeypatch
):
    from media_sources import repository, service
    import subtitles.download as download_mod
    import subtitles.whisper as whisper_mod

    source, group_id = _seed_source_item(arr_library, tmp_path, "sports_event")
    item = repository.get_item(source.item_id)

    seen_fallbacks = []

    def fake_generate_subtitles(*args, **kwargs):
        seen_fallbacks.append(kwargs.get("fallback_allowed"))
        return iter(())

    monkeypatch.setattr(download_mod, "generate_subtitles", fake_generate_subtitles)
    monkeypatch.setattr(
        whisper_mod,
        "whisper_fallback_available_for",
        lambda media_type, **kw: whisper_mod.resolve_whisper_fallback(media_type, **kw),
    )

    # League group allows fallback -> item inherits True
    service.update_group_whisper_fallback(
        group_id, {"whisper_fallback": True}, expected_kind="league"
    )
    service._download_source_subtitles(source, item, [("en", False, False)], job_id=1)
    assert seen_fallbacks[-1] is True

    # Upgrades never allow WhisperAI fallback
    upgrade_stub = SimpleNamespace(minimum_score=50, subtitles_path="/tmp/old.srt")
    service._download_source_subtitles(
        source, item, [("en", False, False)], job_id=1, upgrade=upgrade_stub
    )
    assert seen_fallbacks[-1] is False

    # Item deny overrides league allow
    item = service.update_item_whisper_fallback(
        source.item_id, {"whisper_fallback": False}, expected_kind="sports_event"
    )
    service._download_source_subtitles(source, item, [("en", False, False)], job_id=1)
    assert seen_fallbacks[-1] is False

    # Episode inherits show group override; movie uses its own override
    ep_source, ep_group_id = _seed_source_item(
        arr_library, tmp_path, "episode", folder="whisper_ep"
    )
    ep_item = repository.get_item(ep_source.item_id)
    service.update_group_whisper_fallback(
        ep_group_id, {"whisper_fallback": True}, expected_kind="show"
    )
    service._download_source_subtitles(
        ep_source, ep_item, [("en", False, False)], job_id=1
    )
    assert seen_fallbacks[-1] is True

    mv_source, _ = _seed_source_item(
        arr_library, tmp_path, "movie", folder="whisper_mv"
    )
    mv_item = service.update_item_whisper_fallback(
        mv_source.item_id, {"whisper_fallback": True}, expected_kind="movie"
    )
    service._download_source_subtitles(
        mv_source, mv_item, [("en", False, False)], job_id=1
    )
    assert seen_fallbacks[-1] is True


def test_search_source_item_and_wanted_proceed_without_providers_when_whisper_allowed(
    arr_library, tmp_path, monkeypatch
):
    from media_sources import repository, service
    import subtitles.whisper as whisper_mod

    source, _ = _seed_source_item(
        arr_library, tmp_path, "movie", folder="whisper_noprov"
    )
    item = repository.get_item(source.item_id)
    arr_library.execute(
        repository.Items.update()
        .where(repository.Items.c.id == source.item_id)
        .values(missing_subtitles='["en"]')
    )
    arr_library.commit()

    called = []
    monkeypatch.setattr(service, "get_providers", lambda: [])
    monkeypatch.setattr(
        whisper_mod,
        "whisper_fallback_available_for",
        lambda media_type, **kw: whisper_mod.resolve_whisper_fallback(media_type, **kw),
    )

    def fake_download(src, itm, langs, job_id=None, **kw):
        called.append((src.item_id, list(langs)))
        return {"en"}

    monkeypatch.setattr(service, "_download_source_subtitles", fake_download)

    # Disabled fallback + no providers -> returns early without calling downloader
    service.update_item_whisper_fallback(
        source.item_id, {"whisper_fallback": False}, expected_kind="movie"
    )
    service._search_source_item(
        source.item_id, 1, translation_gate=False, expected_source=None
    )
    assert called == []
    service.search_wanted_item(
        source.item_id, item.created_at, 1, translation_gate=False, target_language="en"
    )
    assert called == []

    # Enabled fallback + no providers -> proceeds into downloader
    service.update_item_whisper_fallback(
        source.item_id, {"whisper_fallback": True}, expected_kind="movie"
    )
    service._search_source_item(
        source.item_id, 1, translation_gate=False, expected_source=None
    )
    assert len(called) == 1
    service.search_wanted_item(
        source.item_id, item.created_at, 1, translation_gate=False, target_language="en"
    )
    assert len(called) == 2


def test_source_item_whisper_endpoint_validates_and_queues(
    client, arr_library, tmp_path, monkeypatch
):
    import subtitles.whisper as whisper_mod

    source, _ = _seed_source_item(arr_library, tmp_path, "sports_event")

    # Non-dict JSON body rejected with 400
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json=["not", "an", "object"],
        headers=HEADERS,
    )
    assert r.status_code == 400

    # Non-boolean flag rejected with 400
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": "en", "translate": "yes"},
        headers=HEADERS,
    )
    assert r.status_code == 400

    # Unavailable WhisperAI surfaces 409 and 503
    monkeypatch.setattr(
        whisper_mod,
        "ensure_whisper_available",
        lambda: (_ for _ in ()).throw(
            whisper_mod.WhisperUnavailableError("WhisperAI not ready", 409)
        ),
    )
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": "en"},
        headers=HEADERS,
    )
    assert r.status_code == 409

    monkeypatch.setattr(
        whisper_mod,
        "ensure_whisper_available",
        lambda: (_ for _ in ()).throw(
            whisper_mod.WhisperUnavailableError("WhisperAI service offline", 503)
        ),
    )
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": "en"},
        headers=HEADERS,
    )
    assert r.status_code == 503

    # Missing or invalid language rejected with 400 when WhisperAI is ready
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": ""},
        headers=HEADERS,
    )
    assert r.status_code == 400
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": "zzz"},
        headers=HEADERS,
    )
    assert r.status_code == 400

    # Missing item surfaces 404 when WhisperAI is ready
    r = client.post(
        "/api/sources/items/999999/whisper",
        json={"language": "en"},
        headers=HEADERS,
    )
    assert r.status_code == 404

    # Disabled media source surfaces 409
    from media_sources import repository

    arr_library.execute(
        repository.Sources.update()
        .where(repository.Sources.c.id == source.source_id)
        .values(enabled=False)
    )
    arr_library.commit()
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": "en"},
        headers=HEADERS,
    )
    assert r.status_code == 409
    arr_library.execute(
        repository.Sources.update()
        .where(repository.Sources.c.id == source.source_id)
        .values(enabled=True)
    )
    arr_library.commit()

    # Valid source item queues job with media_type="source" and item_id
    queued = []
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "feed_jobs_pending_queue",
        lambda **kw: (queued.append(kw), 42)[1],
    )
    r = client.post(
        f"/api/sources/items/{source.item_id}/whisper",
        json={"language": "en", "translate": True},
        headers=HEADERS,
    )
    assert r.status_code == 202
    assert r.json["job_id"] == 42
    assert queued[0]["kwargs"]["media_type"] == "source"
    assert queued[0]["kwargs"]["item_id"] == source.item_id
    assert queued[0]["kwargs"]["translate"] is True


def test_transcribe_source_writes_processes_and_logs_history(
    arr_library, tmp_path, monkeypatch
):
    from pathlib import Path
    from subzero.language import Language
    from media_sources import repository
    import subtitles.whisper as whisper_mod

    source, _ = _seed_source_item(arr_library, tmp_path, "movie")
    srt_path = Path(source.path).with_suffix(".en.srt")

    fake_sub = whisper_mod.WhisperSubtitle(
        Language("eng"), b"1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
    )

    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda *a, **kw: SimpleNamespace(
            original_path=source.path, name=source.path, audio_languages=set()
        ),
    )
    monkeypatch.setattr(whisper_mod, "_run_whisper_pool", lambda *a, **kw: [fake_sub])

    seen_process = {}

    def fake_process(**kwargs):
        seen_process.update(kwargs)
        saved_path = kwargs["subtitle"].storage_path
        return SimpleNamespace(
            path=source.path,
            subs_path=saved_path,
            language_code="en",
            language="English",
            provider="whisperai",
            score=120,
            subs_id=fake_sub.id,
            message="",
            matched=set(),
            not_matched=set(),
            source_indexed=False,
        )

    monkeypatch.setattr(whisper_mod, "process_subtitle", fake_process)
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **kw: None)

    result = whisper_mod.transcribe_item_with_whisper(
        media_type="source",
        item_id=source.item_id,
        language="en",
        translate=True,
    )

    assert result is not None
    assert srt_path.is_file()
    assert seen_process["source"].item_id == source.item_id
    assert seen_process["auto_translate"] is True
    assert seen_process["published_file_version"] is not None
    assert result.provider == "whisperai"

    history_rows = arr_library.execute(
        sa.select(repository.History).where(
            repository.History.c.item_id == source.item_id
        )
    ).all()
    assert len(history_rows) == 1
    assert history_rows[0].action == 2
    assert history_rows[0].provider == "whisperai"
    assert history_rows[0].subtitles_path == str(srt_path)

    refreshed = repository.get_item(source.item_id)
    assert str(srt_path) in (refreshed.subtitles or "")


def test_transcribe_source_propagates_job_cancelled(arr_library, tmp_path, monkeypatch):
    import pytest
    from app.jobs_queue import JobCancelled
    import subtitles.whisper as whisper_mod

    source, _ = _seed_source_item(
        arr_library, tmp_path, "movie", folder="whisper_cancel"
    )
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda *a, **kw: SimpleNamespace(
            original_path=source.path, name=source.path, audio_languages=set()
        ),
    )

    def raise_cancel(*a, **kw):
        raise JobCancelled("Cancelled by user", job_id=99)

    monkeypatch.setattr(whisper_mod, "_run_whisper_pool", raise_cancel)

    with pytest.raises(JobCancelled):
        whisper_mod.transcribe_item_with_whisper(
            media_type="source",
            item_id=source.item_id,
            language="en",
            job_id=None,
        )
