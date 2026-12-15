"""Source tools use the same subtitle directories and ownership as source indexing."""

import ast
from pathlib import Path

import pytest

from media_source_helpers import add_item, video
import test_media_sources_tools as tools

world = tools.world
isolated_jobs = tools.isolated_jobs
toolbox = tools.toolbox


@pytest.mark.parametrize(
    "layout", ["current", "relative-child", "relative-parent", "absolute"]
)
def test_indexed_source_sidecars_remain_editable_in_supported_folders(
    toolbox, monkeypatch, layout
):
    from app.config import settings
    from media_sources import repository
    from media_sources.indexer import index_item

    context = tools.pipeline._movie(toolbox.world)
    media_folder = Path(context.path).parent
    if layout == "current":
        mode, custom, directory = "current", "", media_folder
    elif layout == "relative-child":
        mode, custom, directory = "relative", "Subs", media_folder / "Subs"
    elif layout == "relative-parent":
        mode, custom, directory = "relative", "../Subs", media_folder / ".." / "Subs"
    else:
        directory = toolbox.world.tmp_path / "Shared subtitles"
        mode, custom = "absolute", str(directory)
    monkeypatch.setattr(settings.general, "subfolder", mode)
    monkeypatch.setattr(settings.general, "subfolder_custom", custom)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / Path(context.path).with_suffix(".en.srt").name
    path.write_text(tools.SRT)
    assert index_item(context.item_id) is not None
    assert str(path) in repository.get_item(context.item_id).subtitles

    listing = toolbox.client.get(
        "/api/editor/subtitles",
        headers=tools.HEADERS,
        query_string={"mediaType": "source", "mediaId": context.item_id},
    )
    assert listing.status_code == 200
    assert listing.json["subtitles"] == [{"language": "en", "format": "srt"}]
    url = f"/api/sources/items/{context.item_id}/subtitles/en/content"
    opened = toolbox.client.get(url, headers=tools.HEADERS)
    assert opened.status_code == 200 and opened.json["content"] == tools.SRT
    edited = tools.SRT.replace("Original cue", "Edited cue")
    saved = toolbox.client.put(
        url,
        headers={**tools.HEADERS, "If-Match": opened.headers["ETag"]},
        json={"content": edited},
    )
    assert saved.status_code == 204
    assert path.read_text() == edited

    tools._run(toolbox, tools._request(toolbox, context, path, "remove_tags"))
    assert "Edited cue" in path.read_text() and "<i>" not in path.read_text()
    assert {
        entry[1]
        for entry in ast.literal_eval(repository.get_item(context.item_id).subtitles)
    } == {str(path)}


@pytest.mark.parametrize(
    "location", ["unconfigured-child", "configured-descendant", "different-name"]
)
def test_source_tools_reject_listed_paths_without_exact_directory_and_video_ownership(
    toolbox, monkeypatch, location
):
    from app.config import settings
    from media_sources import repository

    context = tools.pipeline._movie(toolbox.world)
    media_folder = Path(context.path).parent
    monkeypatch.setattr(settings.general, "subfolder", "relative")
    monkeypatch.setattr(settings.general, "subfolder_custom", "Subs")
    if location == "unconfigured-child":
        directory = media_folder / "Archive"
    elif location == "configured-descendant":
        directory = media_folder / "Subs" / "Archive"
    else:
        directory = media_folder / "Subs"
    directory.mkdir(parents=True, exist_ok=True)
    name = (
        "Different.en.srt"
        if location == "different-name"
        else Path(context.path).with_suffix(".en.srt").name
    )
    path = directory / name
    path.write_text(tools.SRT)
    repository.update_item(
        context.item_id,
        toolbox.db,
        subtitles=repr([["en", str(path), path.stat().st_size]]),
    )

    refused = tools._request(toolbox, context, path, "remove_tags")
    assert refused.status_code == 409
    assert (
        toolbox.client.get(
            f"/api/sources/items/{context.item_id}/subtitles/en/content",
            headers=tools.HEADERS,
        ).status_code
        == 409
    )
    assert not toolbox.jobs.jobs_pending_queue
    assert path.read_text() == tools.SRT


@pytest.mark.parametrize("second_owner", ["source", "relative-radarr"])
def test_shared_relative_folder_refuses_sidecar_with_two_video_owners(
    toolbox, monkeypatch, second_owner
):
    from json import dumps

    from app.config import settings
    from app.database import TableArrInstances, TableMovies
    from media_sources import repository
    from sqlalchemy import insert

    monkeypatch.setattr(settings.general, "subfolder", "relative")
    monkeypatch.setattr(settings.general, "subfolder_custom", "../Subs")
    context = tools.pipeline._movie(toolbox.world, "A/Film.mkv")
    second = video(toolbox.world.root / "B" / "Film.mkv")
    if second_owner == "relative-radarr":
        monkeypatch.chdir(toolbox.world.root)
        toolbox.db.execute(
            insert(TableArrInstances).values(
                id=42,
                kind="radarr",
                name="Cinema",
                stable_key="cinema",
                port=9800,
                enabled=1,
                path_mappings=dumps([["/remote", "B"]]),
            )
        )
        toolbox.db.execute(
            insert(TableMovies).values(
                id=73,
                arr_instance_id=42,
                radarrId=9000,
                title="Film",
                path="/remote/Film.mkv",
                tmdbId="73",
            )
        )
    else:
        add_item(toolbox.db, context.source_id, context.library_id, second)
    directory = toolbox.world.root / "Subs"
    directory.mkdir()
    path = directory / "Film.en.srt"
    path.write_text(tools.SRT)
    repository.update_item(
        context.item_id,
        toolbox.db,
        subtitles=repr([["en", str(path), path.stat().st_size]]),
    )

    assert tools._request(toolbox, context, path, "remove_tags").status_code == 409
    assert not toolbox.jobs.jobs_pending_queue
    assert path.read_text() == tools.SRT


def test_source_tool_validation_rechecks_shared_sidecar_ownership(toolbox, monkeypatch):
    from app.config import settings
    from media_sources.indexer import index_item
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        indexed_sidecar,
        tool_item,
    )
    from subtitles.tools.subsync_engines import SubtitleSourceChanged

    directory = toolbox.world.tmp_path / "Shared subtitles"
    directory.mkdir()
    monkeypatch.setattr(settings.general, "subfolder", "absolute")
    monkeypatch.setattr(settings.general, "subfolder_custom", str(directory))
    context = tools.pipeline._movie(toolbox.world, "A/Film.mkv")
    path = directory / "Film.en.srt"
    path.write_text(tools.SRT)
    assert index_item(context.item_id) is not None
    source, item = tool_item(context.item_id)
    captured = SourceSubtitleTool.capture(
        source, indexed_sidecar(source, item, path=str(path))
    )
    captured.validate()

    second = video(toolbox.world.root / "B" / "Film.mkv")
    add_item(toolbox.db, context.source_id, context.library_id, second)
    with pytest.raises(SubtitleSourceChanged):
        captured.validate()
    assert path.read_text() == tools.SRT


def test_source_tool_validation_rechecks_reference_ownership(toolbox):
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        indexed_sidecar,
        tool_item,
    )
    from subtitles.tools.subsync_engines import SubtitleSourceChanged

    context = tools.pipeline._movie(toolbox.world, "Film.mkv")
    path, reference = tools._sidecars(toolbox, context)
    source, item = tool_item(context.item_id)
    selected = indexed_sidecar(source, item, path=str(path))
    captured = SourceSubtitleTool.capture(
        source, selected, indexed_sidecar(source, item, path=str(reference))
    )
    captured.validate()

    other_video = video(toolbox.world.root / "Film.de.mkv")
    add_item(toolbox.db, context.source_id, context.library_id, other_video)
    assert indexed_sidecar(source, item, path=str(path)).read() == tools.SRT.encode()
    with pytest.raises(SubtitleSourceChanged):
        captured.validate()
    assert reference.read_text() == tools.SRT


def test_queued_source_mod_rechecks_the_configured_subtitle_folder(
    toolbox, monkeypatch
):
    from app.config import settings
    from media_sources.indexer import index_item

    monkeypatch.setattr(settings.general, "subfolder", "relative")
    monkeypatch.setattr(settings.general, "subfolder_custom", "Subs")
    context = tools.pipeline._movie(toolbox.world)
    directory = Path(context.path).parent / "Subs"
    directory.mkdir()
    path = directory / Path(context.path).with_suffix(".en.srt").name
    path.write_text(tools.SRT)
    assert index_item(context.item_id) is not None
    queued = tools._request(toolbox, context, path, "remove_tags")
    assert queued.status_code == 202

    monkeypatch.setattr(settings.general, "subfolder_custom", "Other subtitles")
    job = toolbox.jobs._reserve_next_job()
    assert job.job_id == queued.json["job_id"]
    assert toolbox.jobs._run_job(job) is False
    assert toolbox.jobs.get_job_status(job.job_id) == "failed"
    assert path.read_text() == tools.SRT


@pytest.mark.parametrize("custom", ["Subs", "../Subs"])
@pytest.mark.parametrize("linked_name", ["Film.mkv", "Alias.mkv"])
def test_source_video_links_use_the_stored_video_directory_for_relative_sidecars(
    toolbox, monkeypatch, custom, linked_name
):
    from app.config import settings
    from media_sources import repository
    from media_sources.context import resolve_item
    from media_sources.indexer import index_item

    context = tools.pipeline._movie(toolbox.world, "Storage/Video/Film.mkv")
    linked_video = toolbox.world.root / "Linked" / linked_name
    linked_video.parent.mkdir()
    linked_video.symlink_to(context.path)
    repository.update_item(context.item_id, toolbox.db, path=str(linked_video))
    context = resolve_item(context.item_id)
    monkeypatch.setattr(settings.general, "subfolder", "relative")
    monkeypatch.setattr(settings.general, "subfolder_custom", custom)
    directory = linked_video.parent / custom
    directory.mkdir(exist_ok=True)
    path = directory / linked_video.with_suffix(".en.srt").name
    path.write_text(tools.SRT)
    assert index_item(context.item_id) is not None
    assert str(path) in repository.get_item(context.item_id).subtitles

    opened = toolbox.client.get(
        f"/api/sources/items/{context.item_id}/subtitles/en/content",
        headers=tools.HEADERS,
    )
    assert opened.status_code == 200 and opened.json["content"] == tools.SRT
    tools._run(toolbox, tools._request(toolbox, context, path, "remove_tags"))
    assert "<i>" not in path.read_text()


def _sportarr_claim(
    toolbox, context, monkeypatch, *, enabled=True, path=None, size=None, mappings=()
):
    import json
    import sqlalchemy as sa
    from app.config import settings
    from app.database import TableArrInstances, TableSportsEvents, TableSportsLeagues

    monkeypatch.setattr(settings.general, "use_sportarr", True)
    toolbox.db.execute(
        sa.insert(TableArrInstances).values(
            id=71,
            kind="sportarr",
            name="Native sports",
            stable_key="native-sports",
            port=7171,
            enabled=int(enabled),
            is_default=0,
            path_mappings=json.dumps(mappings),
        )
    )
    toolbox.db.execute(
        sa.insert(TableSportsLeagues).values(
            id=71, arr_instance_id=71, sportarrLeagueId=71, title="Formula 1"
        )
    )
    toolbox.db.execute(
        sa.insert(TableSportsEvents).values(
            id=71,
            arr_instance_id=71,
            league_id=71,
            sportarrEventId=71,
            file_id=71,
            path=str(path or context.path),
            file_size=size,
            title="Monaco Grand Prix",
        )
    )


def test_source_file_tool_admission_checks_a_fresh_enabled_native_owner(
    toolbox, monkeypatch
):
    import sqlalchemy as sa
    from app.database import TableArrInstances
    from media_sources import repository

    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    url = f"/api/sources/items/{context.item_id}/subtitles/en/content"
    _sportarr_claim(toolbox, context, monkeypatch, enabled=False)
    opened = toolbox.client.get(url, headers=tools.HEADERS)
    assert opened.status_code == 200
    toolbox.db.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 71).values(enabled=1)
    )
    assert repository.get_item(context.item_id).arr_shadow == 0

    refused = tools._request(toolbox, context, path, "remove_tags")
    assert refused.status_code == 409
    saved = toolbox.client.put(
        url,
        headers={**tools.HEADERS, "If-Match": opened.headers["ETag"]},
        json={"content": tools.SRT.replace("Original", "Edited")},
    )
    assert saved.status_code == 409
    assert not toolbox.jobs.jobs_pending_queue
    assert path.read_text() == tools.SRT


def test_queued_source_file_tool_rechecks_a_native_owner_before_running(
    toolbox, monkeypatch
):
    import sqlalchemy as sa
    from media_sources import repository

    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    queued = tools._request(toolbox, context, path, "remove_tags")
    assert queued.status_code == 202
    _sportarr_claim(toolbox, context, monkeypatch)
    job = toolbox.jobs._reserve_next_job()
    assert job.job_id == queued.json["job_id"]
    assert toolbox.jobs._run_job(job) is False
    assert toolbox.jobs.get_job_status(job.job_id) == "failed"
    assert path.read_text() == tools.SRT
    assert not toolbox.db.execute(sa.select(repository.History)).all()
    assert not toolbox.world.published


def test_running_source_sync_rechecks_a_native_owner_before_publication(
    toolbox, monkeypatch
):
    import sqlalchemy as sa
    from media_sources import repository
    from subtitles.tools import subsyncer

    context = tools.pipeline._sports(toolbox.world)
    path, reference = tools._sidecars(toolbox, context)
    aligned = []

    def align(self, engine, output_path, video_path, no_fix_framerate):
        aligned.append(video_path)
        _sportarr_claim(toolbox, context, monkeypatch)
        output_path.write_text(tools.SYNCED)
        return {"offset_seconds": 0.25}

    monkeypatch.setattr(subsyncer.SubSyncer, "_run_external_engine", align)
    queued = tools._request(
        toolbox,
        context,
        path,
        "sync",
        reference=str(reference),
        output_mode="overwrite",
        enabled_engines="alass",
    )
    assert queued.status_code == 202
    job = toolbox.jobs._reserve_next_job()
    assert job.job_id == queued.json["job_id"]
    # A changed source is a skipped Sync outcome. The queue still completes it.
    assert toolbox.jobs._run_job(job)
    assert toolbox.jobs.get_job_status(job.job_id) == "completed"
    assert aligned == [context.path]
    assert path.read_text() == reference.read_text() == tools.SRT
    assert not toolbox.db.execute(sa.select(repository.History)).all()
    assert not toolbox.world.published


@pytest.mark.parametrize(
    ("kind", "global_mapping"),
    [
        pytest.param("sonarr", False, id="sonarr"),
        pytest.param("radarr", False, id="radarr"),
        pytest.param("radarr", True, id="radarr-global"),
    ],
)
def test_running_source_sync_rechecks_an_exact_mapped_arr_claim_with_stale_size(
    toolbox, monkeypatch, kind, global_mapping
):
    import json
    import os
    import sqlalchemy as sa
    from app.config import settings
    from app.database import TableArrInstances, TableEpisodes, TableMovies
    from media_sources import repository
    from subtitles.tools import subsyncer
    from utilities.path_mappings import path_mappings

    library = toolbox.world.root.name
    context = tools.pipeline._movie(toolbox.world, name=f"Shows/{library}/Match.mkv")
    path, reference = tools._sidecars(toolbox, context)
    remote_root = toolbox.world.root.with_name("arr-media")
    remote_path = remote_root / "Shows" / library / "Match.mkv"
    rules = [[f"{os.sep}arr-media", f"{os.sep}{library}"]]
    if kind == "sonarr":
        model, mapping_key = TableEpisodes, "series"
        row = dict(sonarrEpisodeId=71, episode_file_id=71, season=1, episode=1)
    else:
        model, mapping_key = TableMovies, "movies"
        row = dict(radarrId=71, movie_file_id=71, tmdbId="71")
    instance_mapping = json.dumps({mapping_key: rules})
    if global_mapping:
        monkeypatch.setattr(path_mappings, f"path_mapping_{mapping_key}", rules)
        instance_mapping = None
    monkeypatch.setattr(settings.general, f"use_{kind}", True)
    toolbox.db.execute(
        sa.insert(TableArrInstances).values(
            id=71,
            kind=kind,
            name=kind,
            stable_key=f"native-{kind}",
            port=7171,
            enabled=1,
            is_default=0,
            path_mappings=instance_mapping,
        )
    )
    aligned = []

    def align(self, engine, output_path, video_path, no_fix_framerate):
        aligned.append(video_path)
        toolbox.db.execute(
            sa.insert(model).values(
                id=71,
                arr_instance_id=71,
                path=str(remote_path),
                title="Match",
                file_size=5,
                **row,
            )
        )
        assert repository.get_item(context.item_id).arr_shadow == 0
        output_path.write_text(tools.SYNCED)
        return {"offset_seconds": 0.25}

    monkeypatch.setattr(subsyncer.SubSyncer, "_run_external_engine", align)
    tools._run(
        toolbox,
        tools._request(
            toolbox,
            context,
            path,
            "sync",
            reference=str(reference),
            output_mode="overwrite",
            enabled_engines="alass",
        ),
    )

    assert aligned == [context.path]
    assert path.read_text() == reference.read_text() == tools.SRT
    assert not toolbox.db.execute(sa.select(repository.History)).all()
    assert not toolbox.world.published


def test_captured_source_editor_write_rechecks_a_native_owner(toolbox, monkeypatch):
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        indexed_sidecar,
        tool_item,
    )
    from subtitles.tools.subsync_engines import SubtitleSourceChanged

    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    source, item = tool_item(context.item_id)
    captured = SourceSubtitleTool.capture(
        source, indexed_sidecar(source, item, path=str(path))
    )
    _sportarr_claim(toolbox, context, monkeypatch)

    with pytest.raises(SubtitleSourceChanged, match="Arr owner"):
        captured.write(tools.SRT.replace("Original", "Edited").encode(), "edit")
    assert path.read_text() == tools.SRT
    assert not toolbox.world.published


@pytest.mark.parametrize(
    "claim_at", ["before-request", "before-publication", "shadowed"]
)
def test_source_delete_rechecks_native_ownership_before_unlink(
    toolbox, monkeypatch, claim_at
):
    from contextlib import contextmanager
    import sqlalchemy as sa
    from media_sources import indexer, repository

    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    if claim_at == "before-publication":
        publication = indexer.source_item_publication

        @contextmanager
        def claim_before_publication(*args, **kwargs):
            _sportarr_claim(toolbox, context, monkeypatch)
            assert repository.get_item(context.item_id).arr_shadow == 0
            with publication(*args, **kwargs) as current:
                yield current

        monkeypatch.setattr(
            indexer, "source_item_publication", claim_before_publication
        )
    else:
        _sportarr_claim(toolbox, context, monkeypatch)
        if claim_at == "shadowed":
            repository.update_item(context.item_id, toolbox.db, arr_shadow=1)
        else:
            assert repository.get_item(context.item_id).arr_shadow == 0

    refused = toolbox.client.delete(
        f"/api/sources/items/{context.item_id}/subtitles",
        headers=tools.HEADERS,
        json={"language": "en", "subtitles_path": str(path)},
    )

    assert refused.status_code == 409
    assert "Arr owner" in refused.json["message"]
    assert path.read_text() == tools.SRT
    assert not toolbox.db.execute(sa.select(repository.History)).all()
    assert not toolbox.db.execute(sa.select(repository.Blacklist)).all()
    assert not toolbox.world.published


def test_source_delete_pins_native_ownership_on_postgresql(toolbox, monkeypatch):
    import sqlalchemy as sa
    from subtitles.tools import delete

    engine = toolbox.db.get_bind()
    if engine.dialect.name != "postgresql":
        pytest.skip(
            "PostgreSQL registry lock; SQLite serializes source write transactions"
        )
    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    _sportarr_claim(toolbox, context, monkeypatch, enabled=False)
    remove = delete.os.remove
    unlinked = []

    def try_claim_before_unlink(subtitle_path):
        with pytest.raises(sa.exc.OperationalError) as blocked:
            with (
                engine.connect().execution_options(
                    isolation_level="READ COMMITTED"
                ) as native,
                native.begin(),
            ):
                native.exec_driver_sql("SET LOCAL lock_timeout = '100ms'")
                native.exec_driver_sql(
                    "UPDATE arr_instances SET enabled = 1 WHERE id = 71"
                )
        assert getattr(blocked.value.orig, "pgcode", None) == "55P03"
        unlinked.append(subtitle_path)
        remove(subtitle_path)

    monkeypatch.setattr(delete.os, "remove", try_claim_before_unlink)
    removed = toolbox.client.delete(
        f"/api/sources/items/{context.item_id}/subtitles",
        headers=tools.HEADERS,
        json={"language": "en", "subtitles_path": str(path)},
    )
    assert removed.status_code == 204
    assert unlinked == [str(path)]
    assert not path.exists()
    assert [event.operation for event in toolbox.world.published] == ["delete"]


@pytest.mark.parametrize(
    "layout", ["current", "absolute"], ids=["beside-video", "custom-folder"]
)
def test_source_blacklist_delete_pins_arr_master_toggle_through_unlink(
    toolbox, monkeypatch, layout
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import sqlalchemy as sa
    from app import config
    from media_sources import indexer, repository
    from subtitles.tools import delete
    from subtitles.tools.subsync_engines import regular_subtitle_version

    context = tools.pipeline._sports(toolbox.world)
    directory = Path(context.path).parent
    if layout == "absolute":
        directory = toolbox.world.tmp_path / "Shared subtitles"
        directory.mkdir()
        monkeypatch.setattr(config.settings.general, "subfolder", "absolute")
        monkeypatch.setattr(config.settings.general, "subfolder_custom", str(directory))
    path = directory / Path(context.path).with_suffix(".en.srt").name
    path.write_text(tools.SRT)
    assert indexer.index_item(context.item_id) is not None
    acquired = repository.insert_history(
        toolbox.db,
        item_id=context.item_id,
        source_id=context.source_id,
        item_kind=context.kind,
        video_path=context.path,
        subtitles_path=str(path),
        language="en",
        action=2,
        provider="fake",
        subs_id="release-to-delete",
        description="Fixture acquisition",
        published_file_version=list(regular_subtitle_version(path)),
    )
    _sportarr_claim(toolbox, context, monkeypatch)
    monkeypatch.setattr(config.settings.general, "use_sportarr", False)
    assert repository.get_item(context.item_id).arr_shadow == 0
    remove_file = delete.os.remove
    changed = Event()
    saving_or_waiting = Event()
    checks = []
    unlinked = []
    wait_for_settings = config._subtitle_settings_condition.wait

    def wake_on_save_wait(timeout=None):
        saving_or_waiting.set()
        return wait_for_settings(timeout)

    monkeypatch.setattr(config._subtitle_settings_condition, "wait", wake_on_save_wait)

    def enable_native_owner():
        with config._subtitle_settings_write_guard():
            config.settings.general.use_sportarr = True
            changed.set()
            saving_or_waiting.set()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def remove(subtitle_path):
            if Path(subtitle_path) == path:
                checks.append(pool.submit(enable_native_owner))
                assert saving_or_waiting.wait(timeout=2)
                assert not changed.is_set(), (
                    "Arr master toggle changed before the keyed subtitle unlink"
                )
                assert config.settings.general.use_sportarr is False
                unlinked.append(subtitle_path)
            return remove_file(subtitle_path)

        monkeypatch.setattr(delete.os, "remove", remove)
        removed = toolbox.client.post(
            f"/api/sources/items/{context.item_id}/blacklist",
            headers=tools.HEADERS,
            json={
                "language": "en",
                "subtitles_path": str(path),
                "provider": "fake",
                "subs_id": "release-to-delete",
                "history_id": acquired,
            },
        )
        assert removed.status_code == 204, removed.get_data(as_text=True)
        (save,) = checks
        save.result(timeout=2)

    assert changed.is_set() and config.settings.general.use_sportarr is True
    assert unlinked == [str(path)]
    assert not path.exists()
    assert list(
        toolbox.db.scalars(
            sa.select(repository.History.c.action).order_by(repository.History.c.id)
        )
    ) == [2, 0]
    (blacklisted,) = toolbox.db.execute(sa.select(repository.Blacklist)).all()
    assert (
        blacklisted.item_id,
        blacklisted.provider,
        blacklisted.subs_id,
        blacklisted.language,
    ) == (context.item_id, "fake", "release-to-delete", "en")
    assert [event.operation for event in toolbox.world.published] == ["delete"]


def test_shadowed_recording_keeps_manual_search_and_upload_available(
    toolbox, monkeypatch
):
    from io import BytesIO
    from unittest.mock import Mock
    from media_sources import repository
    from subtitles import manual, upload

    context = tools.pipeline._sports(toolbox.world)
    _sportarr_claim(toolbox, context, monkeypatch)
    repository.update_item(context.item_id, toolbox.db, arr_shadow=1)
    monkeypatch.setattr(manual, "jobs_queue", toolbox.jobs)
    monkeypatch.setattr(upload, "jobs_queue", toolbox.jobs)
    monkeypatch.setattr(toolbox.jobs, "force_start_pending_job", Mock())
    monkeypatch.setattr(upload, "sync_subtitles", Mock())

    search = toolbox.client.post(
        f"/api/sources/items/{context.item_id}/manual/search", headers=tools.HEADERS
    )
    assert search.status_code == 202
    search_job = toolbox.jobs._reserve_next_job()
    assert search_job.job_id == search.json["job_id"]
    assert search_job.kwargs["source"].item_id == context.item_id

    uploaded = toolbox.client.post(
        f"/api/sources/items/{context.item_id}/subtitles",
        headers=tools.HEADERS,
        data={
            "file": (BytesIO(tools.SRT.encode()), "fixture.srt"),
            "language": "en",
            "forced": "False",
            "hi": "False",
        },
    )
    tools._run(toolbox, uploaded)
    assert Path(context.path).with_suffix(".en.srt").read_text() == tools.SRT
    assert [event.operation for event in toolbox.world.published] == ["upload"]


def test_source_file_publication_pins_native_ownership_on_postgresql(
    toolbox, monkeypatch
):
    import sqlalchemy as sa
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        indexed_sidecar,
        tool_item,
    )

    engine = toolbox.db.get_bind()
    if engine.dialect.name != "postgresql":
        pytest.skip(
            "PostgreSQL registry lock; SQLite serializes source write transactions"
        )
    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    _sportarr_claim(toolbox, context, monkeypatch, enabled=False)
    source, item = tool_item(context.item_id)
    captured = SourceSubtitleTool.capture(
        source, indexed_sidecar(source, item, path=str(path))
    )

    with captured.publication(str(path)):
        with pytest.raises(sa.exc.OperationalError) as blocked:
            with (
                engine.connect().execution_options(
                    isolation_level="READ COMMITTED"
                ) as native,
                native.begin(),
            ):
                native.exec_driver_sql("SET LOCAL lock_timeout = '100ms'")
                native.exec_driver_sql(
                    "UPDATE arr_instances SET enabled = 1 WHERE id = 71"
                )
        assert getattr(blocked.value.orig, "pgcode", None) == "55P03"


def test_source_file_tools_recheck_server_missing_even_when_the_video_remains(toolbox):
    from media_sources import repository
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        indexed_sidecar,
        tool_item,
    )
    from subtitles.tools.subsync_engines import SubtitleSourceChanged

    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    source, item = tool_item(context.item_id)
    captured = SourceSubtitleTool.capture(
        source, indexed_sidecar(source, item, path=str(path))
    )
    repository.update_item(context.item_id, toolbox.db, server_missing=1)

    assert Path(context.path).is_file()
    assert tools._request(toolbox, context, path, "remove_tags").status_code == 404
    with pytest.raises(SubtitleSourceChanged, match="no longer available"):
        captured.validate()
    with pytest.raises(SubtitleSourceChanged, match="no longer available"):
        captured.write(tools.SRT.replace("Original", "Edited").encode(), "edit")
    assert path.read_text() == tools.SRT
    assert not toolbox.world.published


@pytest.mark.parametrize("mapped", [False, True], ids=["sized", "unsized-mapped"])
def test_source_file_tools_recheck_a_fresh_native_hardlink_owner(
    toolbox, monkeypatch, mapped
):
    import os
    from media_sources import repository
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        indexed_sidecar,
        tool_item,
    )
    from subtitles.tools.subsync_engines import SubtitleSourceChanged

    context = tools.pipeline._sports(toolbox.world)
    path, _ = tools._sidecars(toolbox, context)
    source, item = tool_item(context.item_id)
    captured = SourceSubtitleTool.capture(
        source, indexed_sidecar(source, item, path=str(path))
    )
    native_name = Path(context.path).name if mapped else "Native recording.mkv"
    native_path = toolbox.world.tmp_path / native_name
    os.link(context.path, native_path)
    if mapped:
        remote = "/remote/Original name.mkv"
        _sportarr_claim(
            toolbox,
            context,
            monkeypatch,
            path=remote,
            mappings=[(remote, str(native_path))],
        )
    else:
        _sportarr_claim(
            toolbox,
            context,
            monkeypatch,
            path=native_path,
            size=native_path.stat().st_size,
        )
    assert repository.get_item(context.item_id).arr_shadow == 0

    assert tools._request(toolbox, context, path, "remove_tags").status_code == 409
    with pytest.raises(SubtitleSourceChanged, match="Arr owner"):
        captured.validate()
    with pytest.raises(SubtitleSourceChanged, match="Arr owner"):
        captured.write(tools.SRT.replace("Original", "Edited").encode(), "edit")
    assert path.read_text() == tools.SRT
    assert not toolbox.world.published
