"""Exercise the public Wanted entry points on SQLite and PostgreSQL."""

import ast
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from media_source_helpers import add_group, add_item, add_profile, add_source, video
import test_media_sources_no_change as legacy
from test_media_sources_no_change import HEADERS
import test_media_sources_pipeline as pipeline

arr_library = legacy.arr_library
client = legacy.client
everything_uses_the_test_database = legacy.everything_uses_the_test_database
isolated_jobs = pipeline.isolated_jobs
world = pipeline.world


@pytest.mark.parametrize(
    "kind,endpoint", [("movie", "movies"), ("episode", "episodes")]
)
def test_mixed_wanted_orders_pages_and_filters_without_colliding_ids(
    client, arr_library, tmp_path, kind, endpoint
):
    from app.database import (
        TableEpisodes,
        TableMovies,
        TableReleaseTypeMismatch,
        TableShows,
    )

    source, library, root = add_source(
        arr_library,
        tmp_path,
        content_kind="movie" if kind == "movie" else "series",
        profile_id=1,
    )
    group = (
        add_group(arr_library, source, library, title="Tied")
        if kind == "episode"
        else None
    )
    item = add_item(
        arr_library,
        source,
        library,
        root / "Tied.mkv",
        kind=kind,
        group_id=group,
        title="Tied",
        season=1 if group else None,
        episode=1 if group else None,
        missing_subtitles="['en']",
    )
    item2 = add_item(
        arr_library,
        source,
        library,
        root / "Other.mkv",
        kind=kind,
        group_id=group,
        title="Tied",
        season=1 if group else None,
        episode=1 if group else None,
        missing_subtitles="['en:hi']",
    )
    table = TableMovies if kind == "movie" else TableShows
    arr_library.execute(sa.update(table).values(title="Tied"))
    # A local Arr row and a source row share their numeric ID.
    arr_id = arr_library.execute(
        sa.select((TableMovies if kind == "movie" else TableEpisodes).id)
    ).scalar_one()
    assert arr_id == item
    owner = 2 if kind == "movie" else 1
    arr_library.execute(
        sa.insert(TableReleaseTypeMismatch).values(
            media_type="movie" if kind == "movie" else "series",
            media_id=arr_id,
            arr_instance_id=owner,
            language="en",
            video_release_type="WEB",
            subtitle_release_type="BluRay",
        )
    )

    def get(*params):
        return client.get(
            f"/api/{endpoint}/wanted", query_string=params, headers=HEADERS
        )

    rows = []
    for start in (0, 1, 2):
        data = get(("sources", "1"), ("start", start), ("length", "1")).get_json()
        assert data["total"] == 3
        assert len(data["data"]) == 1
        rows += data["data"]
    assert [(row["origin"], row["id"], row["source_key"]) for row in rows] == [
        ("arr", arr_id, f"arr:{owner}"),
        ("source", item, f"source:{source}"),
        ("source", item2, f"source:{source}"),
    ]
    assert [row["release_mismatch"] for row in rows] == [True, False, False]
    assert rows[1]["arr_instance_id"] is None
    assert rows[1]["identity_state"] == "parsed"
    assert rows[2]["missing_subtitles"][0]["hi"] is True
    assert (
        get(("sources", 1), ("source_key[]", f"source:{source}")).get_json()["total"]
        == 2
    )
    assert (
        get(
            ("sources", 1),
            ("source_key[]", f"source:{source}"),
            ("source_key[]", f"arr:{owner}"),
        ).get_json()["total"]
        == 3
    )
    assert get(("source_key[]", f"source:{source}")).get_json()["total"] == 0
    assert get(("source_key[]", "source:removed")).get_json()["total"] == 0
    assert get(("source_key[]", "source:-9")).status_code == 400
    assert get(("source_key[]", f"arr:{owner}")).data == get().data


def test_wanted_job_and_badges_use_the_same_active_items(
    client, arr_library, tmp_path, monkeypatch
):
    from media_sources import repository
    from media_sources import wanted
    from subtitles import download
    from app.config import settings

    source, library, root = add_source(
        arr_library,
        tmp_path,
        profile_id=add_profile(
            arr_library,
            [("en", "False", "False"), ("fr", "False", "True")],
            profile_id=2,
        ),
    )
    disabled_source, disabled_library, disabled_root = add_source(
        arr_library,
        tmp_path,
        name="Disabled source",
        folder="Disabled source",
        profile_id=2,
    )
    repository.update_source(disabled_source, arr_library, enabled=0)
    other_source, other_library, other_root = add_source(
        arr_library,
        tmp_path,
        name="Disabled library",
        folder="Disabled library",
        profile_id=2,
    )
    repository.update_library(other_library, arr_library, enabled=0)
    no_profile, no_profile_library, no_profile_root = add_source(
        arr_library, tmp_path, name="No profile", folder="No profile"
    )
    cases = {
        "parsed": (source, library, root, {}),
        "identified": (source, library, root, {"identity_state": "identified"}),
        "ambiguous": (source, library, root, {"identity_state": "ambiguous"}),
        "unmatched": (source, library, root, {"identity_state": "unmatched"}),
        "server missing": (source, library, root, {"server_missing": 1}),
        "unmonitored": (source, library, root, {"monitored": 0}),
        "complete": (source, library, root, {"missing_subtitles": "[]"}),
        "not indexed": (source, library, root, {"missing_subtitles": None}),
        "disabled source": (disabled_source, disabled_library, disabled_root, {}),
        "disabled library": (other_source, other_library, other_root, {}),
        "no profile": (no_profile, no_profile_library, no_profile_root, {}),
    }
    for title, (owner, lib, folder, extra) in cases.items():
        attributes = {"missing_subtitles": "['en', 'fr:hi']", **extra}
        add_item(
            arr_library,
            owner,
            lib,
            video(folder / f"{title}.mkv"),
            title=title,
            **attributes,
        )

    calls = {}

    def providers(path, languages, *args, source, **kwargs):
        calls[source.title] = languages
        return iter(())

    monkeypatch.setattr(download, "generate_subtitles", providers)
    monkeypatch.setattr(
        "media_sources.service.get_providers", lambda: ["fake-provider"]
    )
    monkeypatch.setattr(settings.general, "adaptive_searching", False)
    expected = {"parsed", "identified"}

    rows = client.get("/api/movies/wanted?sources=1", headers=HEADERS).get_json()[
        "data"
    ]
    assert {row["title"] for row in rows if row["origin"] == "source"} == expected
    assert (
        client.get("/api/badges?sources=1", headers=HEADERS).get_json()["movies"] == 5
    )
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id="test")
    assert calls == {
        title: [("en", "False", "False"), ("fr", "True", "False")] for title in expected
    }
    for row in repository.list_items(library_id=library):
        if row.title in expected:
            assert {code for code, _ in ast.literal_eval(row.failed_attempts)} == {
                "en",
                "fr:hi",
            }
        else:
            assert row.failed_attempts is None


def test_legacy_filter_uses_owner_and_keeps_upstream_descending_order(
    client, arr_library
):
    from app.database import TableArrInstances, TableEpisodes, TableMovies, TableShows

    for instance_id, kind in ((4, "sonarr"), (5, "radarr")):
        arr_library.execute(
            sa.insert(TableArrInstances).values(
                id=instance_id,
                kind=kind,
                name=f"Other {kind}",
                stable_key=f"other-{kind}",
                port=9000 + instance_id,
                enabled=1,
                is_default=0,
                path_mappings="[]",
            )
        )
    arr_library.execute(
        sa.insert(TableShows).values(
            id=2,
            arr_instance_id=4,
            sonarrSeriesId=20,
            title="AAA Show",
            path="/other/show",
            profileId=1,
            monitored="True",
            seriesType="standard",
            tags="[]",
        )
    )
    arr_library.execute(
        sa.insert(TableEpisodes).values(
            id=2,
            series_id=2,
            arr_instance_id=4,
            sonarrSeriesId=20,
            sonarrEpisodeId=990,
            title="Pilot",
            season=1,
            episode=1,
            path="/other/show/Pilot.mkv",
            monitored="True",
            missing_subtitles="['en']",
        )
    )
    arr_library.execute(
        sa.insert(TableMovies).values(
            id=2,
            arr_instance_id=5,
            radarrId=99,
            tmdbId="700",
            title="ZZZ Movie",
            path="/other/movie.mkv",
            profileId=1,
            monitored="True",
            missing_subtitles="['en']",
        )
    )

    for endpoint, key, ids, owner in (
        ("episodes", "sonarrEpisodeId", [990, 111], 4),
        ("movies", "radarrId", [99, 21], 5),
    ):
        url = f"/api/{endpoint}/wanted?length=2"
        legacy = client.get(url, headers=HEADERS)
        assert client.get(url + "&sources=1", headers=HEADERS).data == legacy.data
        assert [row[key] for row in legacy.get_json()["data"]] == ids
        assert all("origin" not in row for row in legacy.get_json()["data"])
        filtered = client.get(
            url + f"&sources=1&source_key[]=arr:{owner}", headers=HEADERS
        ).get_json()
        assert (
            filtered["total"] == 1 and [row[key] for row in filtered["data"]] == ids[:1]
        )
        assert (
            client.get(
                url + "&sources=1&source_key[]=source:7", headers=HEADERS
            ).get_json()["total"]
            == 0
        )
        assert (
            client.get(url + "&source_key[]=nonsense", headers=HEADERS).status_code
            == 400
        )


def test_source_row_format_preserves_local_paths_and_absolute_posters(
    languages_loaded, monkeypatch
):
    from api import utils
    from media_sources.api_rows import postprocess_source

    monkeypatch.setattr(
        utils.path_mappings,
        "path_replace",
        Mock(side_effect=AssertionError("Arr path mapping")),
    )
    monkeypatch.setattr(
        utils.path_mappings,
        "path_replace_movie",
        Mock(side_effect=AssertionError("Arr path mapping")),
    )
    poster = "https://example.test/poster.jpg"
    path = "/mnt/folder/Movie.mkv"
    result = postprocess_source(
        {
            "path": path,
            "video_path": path,
            "poster": poster,
            "monitored": 1,
            "subtitles": "[['en', '/mnt/folder/Movie.en.srt', 42]]",
            "missing_subtitles": "['hu:forced']",
        }
    )
    assert result["path"] == result["video_path"] == path
    assert result["poster"] == poster
    assert result["monitored"] is True
    assert result["subtitles"][0]["path"] == "/mnt/folder/Movie.en.srt"
    assert result["missing_subtitles"][0]["forced"] is True
    assert postprocess_source({"monitored": 0})["monitored"] is False


def test_wanted_refreshes_stale_shadows_and_retains_mount_shadows(
    client, arr_library, tmp_path, monkeypatch
):
    from app.database import TableArrInstances, TableMovies, TableSportsEvents
    from media_sources import repository, wanted
    from media_sources import identity
    from subtitles import download

    source, library, root = add_source(arr_library, tmp_path, profile_id=1)
    arr_library.execute(
        sa.update(TableMovies).where(TableMovies.id == 1).values(movie_file_id=100)
    )
    for row_id, name in ((2, "second"), (3, "same path"), (4, "mapped path")):
        paths = {3: root / "same path.mkv", 4: "/incoming/mapped path.mkv"}
        path = paths.get(row_id, f"/arr/movies/{name}.mkv")
        arr_library.execute(
            sa.insert(TableMovies).values(
                id=row_id,
                arr_instance_id=2,
                radarrId=50 + row_id,
                tmdbId=str(700 + row_id),
                title=f"Arr {name}",
                path=str(path),
                profileId=1,
                monitored="True",
                movie_file_id=100,
                missing_subtitles="['en']",
            )
        )
    arr_library.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 2)
        .values(
            path_mappings=json.dumps(
                [["/earlier", str(root)], ["/incoming", str(root)]]
            )
        )
    )
    arr_library.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 3)
        .values(path_mappings=json.dumps([[r"D:\Races", str(root)]]))
    )
    arr_library.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id == 1)
        .values(path="D:/Races/cross-kind path.mkv")
    )
    cases = {
        "bind": {
            "shadow_rung": "inode",
            "shadow_arr_row_id": 1,
            "shadow_arr_path": "/arr/movies/Arr Movie.mkv",
        },
        "second": {
            "shadow_rung": "attributes",
            "shadow_arr_row_id": 2,
            "shadow_arr_path": "/arr/movies/second.mkv",
        },
        "gone": {
            "shadow_rung": "inode",
            "shadow_arr_row_id": 999,
            "shadow_arr_path": "/arr/removed.mkv",
        },
        "owner gone": {
            "shadow_rung": "inode",
            "shadow_instance_id": None,
            "shadow_arr_row_id": 1,
        },
        "same path": {"arr_shadow": 0},
        "mapped path": {"arr_shadow": 0},
        "cross-kind path": {"arr_shadow": 0},
    }
    item_ids = {}
    for title, values in cases.items():
        shadow = dict(
            arr_shadow=1,
            shadow_instance_id=2,
            shadow_arr_table="movie",
            shadow_arr_file_id=100,
        )
        item_ids[title] = add_item(
            arr_library,
            source,
            library,
            video(root / f"{title}.mkv"),
            title=title,
            missing_subtitles="['en']",
            **{**shadow, **values},
        )

    providers = Mock(return_value=[])
    monkeypatch.setattr(download, "generate_subtitles", providers)
    monkeypatch.setattr("media_sources.service.get_providers", lambda: ["fake"])
    monkeypatch.setattr("app.event_handler.socketio.emit", Mock())
    stat = Mock(
        side_effect=AssertionError("unchanged mount shadows should not be statted")
    )
    monkeypatch.setattr(identity, "stat_file", stat)

    before = client.get("/api/movies/wanted?sources=1", headers=HEADERS).get_json()[
        "data"
    ]
    assert all(row["origin"] == "arr" for row in before)
    assert (
        client.get("/api/badges?sources=1", headers=HEADERS).get_json()["movies"] == 4
    )
    assert repository.get_item(item_ids["mapped path"]).arr_shadow == 0

    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=23)

    assert {call.kwargs["source"].title for call in providers.call_args_list} == {
        "gone",
        "owner gone",
    }
    stat.assert_not_called()
    assert {
        title
        for title, item_id in item_ids.items()
        if repository.get_item(item_id).arr_shadow
    } == {"bind", "second", "same path", "mapped path", "cross-kind path"}
    assert (
        repository.get_item(item_ids["cross-kind path"]).shadow_arr_table
        == "sports_event"
    )
    rows = client.get("/api/movies/wanted?sources=1", headers=HEADERS).get_json()[
        "data"
    ]
    assert {row["title"] for row in rows if row["origin"] == "source"} == {
        "gone",
        "owner gone",
    }
    assert (
        client.get("/api/badges?sources=1", headers=HEADERS).get_json()["movies"] == 6
    )


@pytest.mark.parametrize(
    "windows,local,stored,claimed",
    [
        pytest.param(
            True, "C:/Media", r"c:\MEDIA\épreuve.mkv", True, id="windows-filename-case"
        ),
        pytest.param(
            True, "C:/Vidéos", r"c:\VIDÉOS\Épreuve.mkv", True, id="windows-prefix-case"
        ),
        pytest.param(
            True, "C:/ΟΣ", r"c:\ος\Épreuve.mkv", True, id="windows-final-sigma"
        ),
        pytest.param(
            True, "C:/ος", r"c:\οσ\Épreuve.mkv", True, id="windows-medial-sigma"
        ),
        pytest.param(
            True, "C:/STRASSE", r"c:\Straße\Épreuve.mkv", True, id="windows-sharp-s"
        ),
        pytest.param(
            True,
            "C:/İzmir",
            r"c:\İzmir\Épreuve.mkv",
            True,
            id="windows-expanding-prefix",
        ),
        pytest.param(
            True,
            "C:/İzmir",
            r"c:\i̇zmir\épreuve.mkv",
            True,
            id="windows-longer-path-prefix",
        ),
        pytest.param(
            True,
            "C:/i̇zmir",
            r"c:\İzmir\Épreuve.mkv",
            True,
            id="windows-shorter-path-prefix",
        ),
        pytest.param(
            True,
            "C:/İzmir",
            r"c:\i̇zmir2\épreuve.mkv",
            False,
            id="windows-prefix-boundary",
        ),
        pytest.param(False, "/media", "/media/Épreuve.mkv", True, id="posix-exact"),
        pytest.param(
            False, "/media", "/media/épreuve.mkv", False, id="posix-distinct-case"
        ),
        pytest.param(
            False, "/media", r"/media\Épreuve.mkv", False, id="posix-distinct-separator"
        ),
    ],
)
def test_sportarr_claim_matches_the_local_filesystem(
    client, arr_library, tmp_path, monkeypatch, windows, local, stored, claimed
):
    from app.database import TableArrInstances, TableSportsEvents
    from media_sources import identity

    monkeypatch.setattr(identity, "_LOCAL_WINDOWS_PATHS", windows)
    source, library, _ = add_source(arr_library, tmp_path, profile_id=1)
    item = add_item(arr_library, source, library, stored, missing_subtitles="['en']")
    arr_library.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 3)
        .values(path_mappings=json.dumps([[r"D:\Races", local]]))
    )
    arr_library.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id == 1)
        .values(path="D:/Races/Épreuve.mkv")
    )

    assert (identity.ArrOwners.load().path_stage(stored) is not None) == claimed
    result = client.get("/api/movies/wanted?sources=1", headers=HEADERS).get_json()
    assert [row["id"] for row in result["data"] if row["origin"] == "source"] == (
        [] if claimed else [item]
    )
    badges = client.get("/api/badges?sources=1", headers=HEADERS).get_json()
    assert badges["source_movies"] == (0 if claimed else 1)


@pytest.mark.parametrize(
    "state",
    [
        "ready",
        "waiting",
        "recent failure",
        "translated",
        "moved translation",
        "low score",
    ],
)
def test_wanted_checks_translation_before_asking_providers(
    world, isolated_jobs, monkeypatch, state
):
    from app.config import settings
    from app.database import TableLanguagesProfiles, update_profile_id_list
    from media_sources import indexer, repository, wanted
    from subtitles import download
    from subtitles.tools.translate import availability, failure_record

    monkeypatch.setattr(wanted, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(
        availability, "translation_available", lambda: SimpleNamespace(available=True)
    )
    monkeypatch.setattr(
        settings.translator, "min_source_wait_minutes", 10 if state == "waiting" else 0
    )
    monkeypatch.setattr(
        settings.translator, "min_source_score", 50 if state == "low score" else 0
    )
    context = pipeline._movie(world)
    source_subtitle = Path(context.path).with_suffix(".en.srt")
    source_subtitle.write_bytes(pipeline.CONTENT)
    items = [
        {"id": 1, "language": "en", "forced": "False", "hi": "False"},
        {
            "id": 2,
            "language": "hu",
            "forced": "False",
            "hi": "False",
            "translate_from": "en",
        },
    ]
    world.db.execute(sa.update(TableLanguagesProfiles).values(items=json.dumps(items)))
    update_profile_id_list.invalidate()
    repository.update_item(
        context.item_id,
        world.db,
        subtitles=str([["en", str(source_subtitle), 100]]),
        missing_subtitles="['hu']",
    )
    sidecar_scan = Mock(
        side_effect=AssertionError("Wanted must use indexed subtitle tracks")
    )
    monkeypatch.setattr(indexer, "list_external_subtitles", sidecar_scan)
    if state in ("translated", "moved translation"):
        recorded_video = Path(context.path)
        if state == "moved translation":
            recorded_video = world.tmp_path / "before-move" / recorded_video.name
            recorded_video.parent.mkdir()
        translated = recorded_video.with_suffix(".hu.ass")
        translated.write_bytes(pipeline.CONTENT)
        repository.insert_history(
            world.db,
            item_id=context.item_id,
            source_id=context.source_id,
            item_kind="movie",
            action=6,
            description="translated",
            language="hu",
            subtitles_path=str(translated),
            video_path=str(recorded_video),
            source_name="Local",
            item_title="Film",
        )
    if state == "low score":
        repository.insert_history(
            world.db,
            item_id=context.item_id,
            source_id=context.source_id,
            item_kind="movie",
            action=1,
            description="downloaded",
            language="en",
            subtitles_path=str(source_subtitle),
            score=10,
            score_out_of=100,
            video_path=context.path,
            source_name="Local",
            item_title="Film",
        )
    failure_args = (None, "source", context.item_id, "en", "hu", False, False)
    if state == "recent failure":
        failure_record.record_failed_translation(
            *failure_args, source_created_at=context.created_at
        )
    providers = Mock(return_value=[])
    monkeypatch.setattr(download, "generate_subtitles", providers)
    try:
        wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)
        pending = isolated_jobs.jobs_pending_queue
        if state in ("ready", "moved translation"):
            assert len(pending) == 1 and pending[0].func == "translate_subtitles_file"
            queued_source = pending[0].kwargs["source"]
            assert queued_source.same_item(context)
            assert queued_source.wanted_file_stamp is not None
            wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=2)
            assert len(isolated_jobs.jobs_pending_queue) == 1
        else:
            assert not pending
        sidecar_scan.assert_not_called()
        assert providers.call_count == (
            1 if state in ("recent failure", "low score") else 0
        )
    finally:
        failure_record.clear_failed_translation(
            *failure_args, source_created_at=context.created_at
        )


def test_adaptive_search_and_provider_throttle_use_existing_attempts(
    world, monkeypatch
):
    from app.config import settings
    from media_sources import repository, wanted
    from subtitles import download

    adaptive = datetime.now()
    attempts = str(
        [
            ["en", (adaptive - timedelta(days=30)).timestamp()],
            ["en", adaptive.timestamp()],
        ]
    )
    monkeypatch.setattr(settings.general, "adaptive_searching", True)
    monkeypatch.setattr(settings.general, "adaptive_searching_delay", "1w")
    monkeypatch.setattr(settings.general, "adaptive_searching_delta", "1w")
    held = pipeline._movie(world)
    repository.update_item(held.item_id, world.db, failed_attempts=attempts)
    available = pipeline._movie(world, "Another.2002.mkv")
    providers = Mock(return_value=[])
    monkeypatch.setattr(download, "generate_subtitles", providers)
    throttled = Mock(return_value=[])
    monkeypatch.setattr("media_sources.service.get_providers", throttled)

    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert throttled.call_count == 1
    providers.assert_not_called()
    assert repository.get_item(held.item_id).failed_attempts == attempts
    assert repository.get_item(available.item_id).failed_attempts is None


@pytest.mark.parametrize(
    "expired,waiting,ready",
    [
        ("en", "en:hi", "en:forced"),
        ("en:hi", "en:forced", "en"),
        ("en:forced", "en", "en:hi"),
    ],
)
@pytest.mark.parametrize("recalculate", [True, False])
def test_wanted_adaptive_attempts_keep_subtitle_variants_independent(
    world, monkeypatch, expired, waiting, ready, recalculate
):
    from app.config import settings
    from media_sources import indexer, repository, wanted
    from subtitles import download

    now = datetime.now()
    attempts = [
        [expired, (now - timedelta(days=60)).timestamp()],
        [expired, (now - timedelta(days=9)).timestamp()],
        [waiting, (now - timedelta(days=14)).timestamp()],
        [waiting, now.timestamp()],
    ]
    monkeypatch.setattr(settings.general, "adaptive_searching", True)
    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "4w")
    monkeypatch.setattr(settings.general, "adaptive_searching_delay", "1w")
    monkeypatch.setattr(settings.general, "adaptive_searching_delta", "1w")
    profile = add_profile(
        world.db,
        [
            ("en", "False", "False"),
            ("en", "False", "True"),
            ("en", "True", "False"),
        ],
        profile_id=2,
    )
    item = pipeline._movie(world)
    repository.update_item(item.item_id, world.db, profile_id=profile)
    indexer.recalculate_missing_subtitles(library_id=world.library_id)
    repository.update_item(item.item_id, world.db, failed_attempts=str(attempts))
    if recalculate:
        indexer.recalculate_missing_subtitles(library_id=world.library_id)
    stored = {waiting, ready} if recalculate else {waiting, ready, expired}
    assert (
        set(ast.literal_eval(repository.get_item(item.item_id).missing_subtitles))
        == stored
    )

    providers = Mock(return_value=[])
    monkeypatch.setattr(download, "generate_subtitles", providers)
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)
    providers.assert_called_once()
    languages = {
        "en": ("en", "False", "False"),
        "en:hi": ("en", "True", "False"),
        "en:forced": ("en", "False", "True"),
    }
    assert providers.call_args.args[1] == [languages[ready]]
    recorded = ast.literal_eval(repository.get_item(item.item_id).failed_attempts)
    assert [row for row in recorded if row[0] != ready] == sorted(
        attempts, key=lambda row: row[0]
    )
    assert sum(code == ready for code, _ in recorded) == 1


def test_wanted_waits_for_the_index_of_a_replaced_recording(world, monkeypatch):
    from media_sources import indexer, wanted
    from subtitles import download

    item = pipeline._movie(world)
    path = Path(item.path)
    replacement = path.with_name("Replacement.mkv")
    replacement.write_bytes(path.read_bytes() + b"new recording")
    replacement.replace(path)
    providers = Mock(return_value=[])
    monkeypatch.setattr(download, "generate_subtitles", providers)

    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)
    providers.assert_not_called()

    assert indexer.index_item(item.item_id) is not None
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=2)
    providers.assert_called_once()


@pytest.mark.parametrize("change", ["language", "cutoff"])
def test_wanted_respects_profile_saved_before_missing_index_refresh(
    world, monkeypatch, change
):
    from flask import Flask
    from subzero.language import Language

    from api import api_bp
    from api.system import settings as settings_api
    from app.database import get_profiles_list
    from media_sources import indexer, repository, wanted

    item = pipeline._movie(world)
    video_path = Path(item.path)
    profile = get_profiles_list(world.profile)
    english = dict(profile["items"][0])
    hungarian = dict(english, id=2, language="hu")
    if change == "cutoff":
        video_path.with_suffix(".hu.srt").write_bytes(pipeline.CONTENT)
        assert indexer.index_item(item.item_id) is not None
        profile = dict(profile, items=[hungarian, english], cutoff=hungarian["id"])
    else:
        profile = dict(profile, items=[hungarian])
    assert ast.literal_eval(repository.get_item(item.item_id).missing_subtitles) == [
        "en"
    ]

    queued_refresh = Mock(return_value="missing-refresh")
    monkeypatch.setattr(settings_api, "database", world.db)
    monkeypatch.setattr(settings_api, "save_settings", Mock())
    monkeypatch.setattr(
        settings_api, "queue_missing_subtitles_recalculation", queued_refresh
    )
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=HEADERS["X-API-KEY"])
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    response = app.test_client().post(
        "/api/system/settings",
        headers=HEADERS,
        data={"languages-profiles": json.dumps([profile])},
    )
    assert response.status_code == 204
    queued_refresh.assert_called_once_with()
    assert ast.literal_eval(repository.get_item(item.item_id).missing_subtitles) == [
        "en"
    ]

    provider = pipeline._download(monkeypatch)
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert not video_path.with_suffix(".en.srt").exists()
    assert not provider
    assert (
        world.db.scalar(sa.select(sa.func.count()).select_from(repository.History)) == 0
    )
    assert repository.get_item(item.item_id).failed_attempts is None

    if change == "language":
        assert indexer.index_item(item.item_id) is not None
        pipeline._download(monkeypatch, pipeline.FakeSubtitle(Language("hun")))
        wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=2)
        assert video_path.with_suffix(".hu.srt").read_bytes() == pipeline.CONTENT


def test_wanted_adjacent_subtitle_publication_blocks_arr_admission(world, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    from media_sources import wanted
    from media_sources.db import source_transaction
    from subtitles import download

    if world.db.get_bind().dialect.name != "postgresql":
        pytest.skip("SQLite already serializes registry writers")
    item = pipeline._movie(world)
    pipeline._download(monkeypatch)
    insertion = pipeline._legacy_owner_insert(world, "radarr", Path(item.path))
    started = Event()
    writes = []
    can_publish = download._wanted_source_can_publish

    def admit():
        started.set()
        with source_transaction() as connection:
            connection.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            connection.execute(insertion)

    with ThreadPoolExecutor(max_workers=1) as pool:

        def check(*args, target=None, **kwargs):
            allowed = can_publish(*args, target=target, **kwargs)
            if allowed and target is not None:
                writes.append(pool.submit(admit))
                assert started.wait(2)
                with pytest.raises(TimeoutError):
                    writes[-1].result(timeout=0.15)
            return allowed

        monkeypatch.setattr(download, "_wanted_source_can_publish", check)
        wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)
        (writer,) = writes
        writer.result(timeout=4)

    assert Path(item.path).with_suffix(".en.srt").read_bytes() == pipeline.CONTENT


def test_registry_contention_does_not_age_a_wanted_provider_result(world, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.config import settings
    from media_sources import repository, wanted
    from media_sources.db import source_transaction

    if world.db.get_bind().dialect.name != "postgresql":
        pytest.skip("Registry table lock contention is PostgreSQL-specific")
    item = pipeline._movie(world)
    target = Path(item.path).with_suffix(".en.srt")
    pipeline._download(monkeypatch)
    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "4w")
    now = datetime.now()
    attempts = str(
        [
            ["en", (now - timedelta(days=29)).timestamp()],
            ["en", (now - timedelta(days=28)).timestamp()],
        ]
    )
    repository.update_item(item.item_id, world.db, failed_attempts=attempts)
    other = video(world.tmp_path / "Unrelated.mkv")
    insertion = pipeline._legacy_owner_insert(world, "radarr", other)
    entered, release = Event(), Event()

    def update_registry():
        with source_transaction() as connection:
            connection.execute(insertion)
            entered.set()
            assert release.wait(12)

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(update_registry)
        try:
            assert entered.wait(2)
            wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)
            assert not target.exists()
            assert repository.get_item(item.item_id).failed_attempts == attempts
        finally:
            release.set()
            writer.result(timeout=4)

    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=2)
    assert target.read_bytes() == pipeline.CONTENT


def test_search_all_queues_both_jobs_and_source_job_saves_through_shared_pipeline(
    client, arr_library, isolated_jobs, tmp_path, monkeypatch
):
    from app.config import settings
    from media_sources import repository, service, wanted
    from subtitles.wanted import movies

    monkeypatch.setattr(wanted, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(movies, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(service, "get_providers", lambda: ["fake"])
    monkeypatch.setattr(settings.general, "use_embedded_subs", False)
    from subtitles import download, processing, sync
    from subzero.language import Language

    monkeypatch.setattr(
        "media_sources.indexer.get_language_set", lambda: {Language("eng")}
    )
    monkeypatch.setattr(
        download,
        "_get_pool",
        lambda *args, **kwargs: SimpleNamespace(
            providers=["fake"], discarded_providers=[]
        ),
    )
    monkeypatch.setattr(download.subliminal, "region", Mock())
    monkeypatch.setattr(processing, "_defaul_sync_checker", lambda subtitle: False)
    monkeypatch.setattr(processing, "call_external_webhook", Mock())
    monkeypatch.setattr(
        sync,
        "_resolve_subsync_overrides",
        lambda *args, **kwargs: (True, False, 0, None, "60"),
    )
    monkeypatch.setattr("app.event_handler.socketio.emit", Mock())
    monkeypatch.setattr("app.notifier.send_notifications_source", Mock())
    monkeypatch.setattr("media_servers.dispatcher.notify_subtitle_mutation", Mock())
    source, library, root = add_source(arr_library, tmp_path, profile_id=1)
    path = video(root / "Film.2001.1080p.BluRay.x264-GRP.mkv")
    item = add_item(
        arr_library,
        source,
        library,
        path,
        title="Film",
        year="2001",
        missing_subtitles="['en']",
        scene_name=path.stem,
    )
    asked = pipeline._download(monkeypatch)
    response = client.patch(
        "/api/movies", headers=HEADERS, data={"action": "search-wanted", "sources": 1}
    )
    assert response.status_code == 204
    jobs = isolated_jobs.jobs_pending_queue
    assert {(job.module, job.func) for job in jobs} == {
        ("media_sources.wanted", wanted.WANTED_JOB_ID),
        ("subtitles.wanted.movies", "wanted_search_missing_subtitles_movies"),
    }
    queued = isolated_jobs._reserve_next_job()
    assert queued.module == "media_sources.wanted"
    assert isolated_jobs._run_job(queued)
    assert asked["video"].source_context.item_id == item
    assert path.with_suffix(".en.srt").read_bytes() == pipeline.CONTENT
    assert repository.get_item(item).missing_subtitles == "[]"
    assert arr_library.scalar(sa.select(repository.History.c.item_id)) == item
    monkeypatch.setattr(settings.general, "use_radarr", False)
    response = client.patch(
        "/api/movies", headers=HEADERS, data={"action": "search-wanted", "sources": 1}
    )
    assert response.status_code == 204
    assert (
        len(
            [
                job
                for job in isolated_jobs.jobs_pending_queue
                if job.module == "subtitles.wanted.movies"
            ]
        )
        == 1
    )


def test_automatic_search_leaves_a_subtitle_that_arrived_during_provider_search(
    world, monkeypatch
):
    from app.config import settings
    from media_sources import repository, wanted
    from subtitles import download

    context = pipeline._movie(world)
    destination = Path(context.path).with_suffix(".en.srt")
    monkeypatch.setattr(settings.general, "chmod_enabled", True)
    monkeypatch.setattr(settings.general, "chmod", "0644")
    arriving_content = b"a subtitle saved by another operation"
    provider_result = pipeline.FakeSubtitle()

    def download_best(videos, **kwargs):
        (found,) = videos
        destination.write_bytes(arriving_content)
        destination.chmod(0o600)
        return {found: [provider_result]}

    monkeypatch.setattr(download, "download_best_subtitles", download_best)
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert destination.read_bytes() == arriving_content
    assert destination.stat().st_mode & 0o777 == 0o600
    assert world.db.execute(sa.select(repository.History.c.id)).all() == []


@pytest.mark.parametrize("kind", ["movie", "episode"])
@pytest.mark.parametrize(
    "exclude_at,multiple",
    [
        ("provider", False),
        ("publication", False),
        ("automatic", False),
        ("provider", True),
        ("publication", True),
    ],
)
def test_wanted_rechecks_a_release_excluded_on_another_source_item(
    world, everything_uses_the_test_database, monkeypatch, kind, exclude_at, multiple
):
    from flask import Flask
    from api import api_bp
    from app.database import TableLanguagesProfiles, update_profile_id_list
    from media_sources import indexer, repository, wanted
    from media_source_helpers import add_group
    from media_sources.context import resolve_item
    from subzero.language import Language
    from subtitles import download
    from subtitles.tools.subsync_engines import regular_subtitle_version

    context = pipeline._episode(world) if kind == "episode" else pipeline._movie(world)
    other_source, other_library, other_root = add_source(
        world.db, world.tmp_path, name="Other", folder="Other", profile_id=world.profile
    )
    if kind == "episode":
        group = add_group(
            world.db, other_source, other_library, kind="show", title="Other"
        )
        other_path = video(other_root / "Other.S01E02.mkv")
        other_id = add_item(
            world.db,
            other_source,
            other_library,
            other_path,
            kind=kind,
            group_id=group,
            title="Other",
            season=1,
            episode=2,
        )
    else:
        other_path = video(other_root / "Other.2002.mkv")
        other_id = add_item(
            world.db,
            other_source,
            other_library,
            other_path,
            title="Other",
            year="2002",
        )
    sidecar = other_path.with_suffix(".en.srt")
    sidecar.write_bytes(pipeline.CONTENT)
    indexer.index_item(other_id)
    assert repository.get_item(other_id).missing_subtitles == "[]"
    if multiple:
        world.db.execute(
            sa.update(TableLanguagesProfiles).values(
                items=json.dumps(
                    [
                        {"id": 1, "language": "en", "forced": "True", "hi": "False"},
                    ]
                )
            )
        )
        update_profile_id_list.invalidate()
        indexer.index_item(context.item_id)
    other = resolve_item(other_id)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="synthetic-bazarr-key")
    monkeypatch.setattr("subtitles.tools.delete.call_external_webhook", Mock())
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    candidate = pipeline.FakeSubtitle(Language("eng", forced=multiple))
    regular = pipeline.FakeSubtitle()
    regular.id = "regular-release"
    candidates = [regular, candidate] if multiple else [candidate]
    history_id = repository.insert_history(
        world.db,
        item_id=other.item_id,
        source_id=other.source_id,
        item_kind=other.kind,
        video_path=other.path,
        subtitles_path=str(sidecar),
        language="en",
        action=1,
        provider=candidate.provider_name,
        subs_id=candidate.id,
        description="Fixture acquisition",
        published_file_version=list(regular_subtitle_version(sidecar)),
    )
    releases = []

    def exclude():
        response = app.test_client().post(
            f"/api/sources/items/{other.item_id}/blacklist",
            headers=HEADERS,
            json={
                "subtitles_path": str(sidecar),
                "language": "en",
                "provider": candidate.provider_name,
                "subs_id": candidate.id,
                "history_id": history_id,
            },
        )
        assert response.status_code == 204, response.get_json()
        assert not sidecar.exists()

    publication = indexer.source_item_publication

    @contextmanager
    def observe_publication(source, **kwargs):
        if source.item_id == context.item_id:
            releases.append(kwargs.get("release"))
            if exclude_at == "publication" and len(releases) == 1:
                exclude()
        with publication(source, **kwargs) as result:
            yield result

    def download_best(videos, **kwargs):
        (found,) = videos
        if found.original_path != context.path:
            return {}
        if exclude_at in ("provider", "automatic"):
            exclude()
        return {found: candidates}

    monkeypatch.setattr(indexer, "source_item_publication", observe_publication)
    monkeypatch.setattr(download, "download_best_subtitles", download_best)
    if exclude_at == "automatic":
        assert pipeline._generate(context) == []
    else:
        wanted.wanted_search_missing_subtitles_sources(kind=kind, job_id=1)

    assert not Path(context.path).with_suffix(".en.forced.srt").exists()
    assert Path(context.path).with_suffix(".en.srt").exists() == multiple
    assert releases == [
        (context.kind, subtitle.provider_name, subtitle.id) for subtitle in candidates
    ]
    assert world.db.execute(
        sa.select(repository.Blacklist.c.item_id)
    ).scalars().all() == [other.item_id]
    assert world.db.execute(
        sa.select(repository.History.c.action).order_by(repository.History.c.id)
    ).scalars().all() == ([1, 0, 1] if multiple else [1, 0])
    assert [event.operation for event in world.published] == (
        ["delete", "download"] if multiple else ["delete"]
    )


def test_keyed_wanted_publication_keeps_the_subtitle_folder_stable(world, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app import config
    from media_sources import repository, wanted
    from subtitles.tools import subsync_engines

    settings = config.settings
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "subfolder_custom", "Subtitles")
    context = pipeline._movie(world)
    destination = Path(context.path).with_suffix(".en.srt")
    pipeline._download(monkeypatch)
    real_replace = subsync_engines.os.replace
    changed = Event()
    checks = []

    def save_settings():
        with config._subtitle_settings_write_guard():
            settings.general.subfolder = "relative"
            changed.set()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def replace(staged, installed):
            if Path(installed) == destination:
                checks.append(pool.submit(save_settings))
                with config._subtitle_settings_condition:
                    assert config._subtitle_settings_condition.wait_for(
                        lambda: (
                            config._subtitle_settings_writer is not None
                            or changed.is_set()
                        ),
                        timeout=2,
                    )
                assert not changed.is_set()
                assert settings.general.subfolder == "current"
            return real_replace(staged, installed)

        monkeypatch.setattr(subsync_engines.os, "replace", replace)
        wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)
        (save,) = checks
        save.result(timeout=2)

    assert changed.is_set() and settings.general.subfolder == "relative"
    assert destination.read_bytes() == pipeline.CONTENT
    assert world.db.execute(sa.select(repository.History.c.action)).scalars().all() == [
        1
    ]


@pytest.mark.parametrize(
    "single,language,forced,hi,change",
    [
        (False, "en", False, False, None),
        (True, "en", False, False, None),
        (True, "en", True, False, None),
        (True, "en", False, True, None),
        (True, "pb", True, False, None),
        (True, "en", True, False, "indexed sibling"),
        (True, "en", True, False, "postprocess"),
        (True, "en", True, False, "large"),
    ],
    ids=[
        "tagged",
        "single-regular",
        "single-forced",
        "single-hi",
        "single-brazilian",
        "single-indexed-sibling",
        "single-postprocessed",
        "single-large",
    ],
)
def test_wanted_leaves_a_real_uploaded_language_sibling_before_upload_indexing(
    world, monkeypatch, single, language, forced, hi, change
):
    import pysubs2
    from app.config import settings
    from app.database import TableLanguagesProfiles, update_profile_id_list
    from languages import get_languages
    from media_sources import indexer, repository, wanted
    from subtitles import download, processing, upload
    from subzero.language import Language

    monkeypatch.setattr(settings.general, "single_language", single)
    monkeypatch.setattr(
        get_languages,
        "languages_dict",
        [
            *get_languages.languages_dict,
            {"code2": "pt", "code3": "por", "name": "Portuguese", "code3b": "por"},
            {
                "code2": "pb",
                "code3": "pob",
                "name": "Portuguese (Brazil)",
                "code3b": "pob",
            },
        ],
    )
    lang_obj = Language("por", country="BR") if language == "pb" else Language("eng")
    monkeypatch.setattr(indexer, "get_language_set", lambda: {lang_obj})
    profile = [{"id": 1, "language": language, "forced": str(forced), "hi": str(hi)}]
    world.db.execute(
        sa.update(TableLanguagesProfiles).values(
            originalFormat=1, items=json.dumps(profile)
        )
    )
    update_profile_id_list.invalidate()
    context = pipeline._movie(world)
    suffix = "" if single else f".{language}"
    sibling = Path(context.path).with_suffix(f"{suffix}.ass")
    language_code = language + (":forced" if forced else ":hi" if hi else "")
    existing = Path(context.path).with_suffix(".fr.srt")
    if change == "indexed sibling":
        existing.write_bytes(pipeline.CONTENT)
        indexer.index_item(context.item_id)
    subtitles = pysubs2.SSAFile.from_string(pipeline.CONTENT.decode(), format_="srt")
    if change == "large":
        subtitles[0].text = "Uploaded " * 140000
    content = subtitles.to_string("ass").encode()
    if change == "postprocess":
        monkeypatch.setattr(
            processing,
            "_postprocessing_config",
            lambda *args: (True, "fixture", None, None),
        )
        monkeypatch.setattr(upload, "pp_replace", lambda *args: "fixture")

        def postprocess(command, path, *, subtitle_path):
            with open(subtitle_path, "ab") as saved:
                saved.write(b"\n; postprocessed size change\n")

        monkeypatch.setattr(upload, "postprocessing", postprocess)
    finish_upload = upload._finish_source_upload
    pending_finish = []
    monkeypatch.setattr(
        upload, "_finish_source_upload", lambda *args: pending_finish.append(args)
    )

    def download_best(videos, **kwargs):
        (found,) = videos
        result = upload.manual_upload_subtitle(
            context.path,
            language,
            forced,
            hi,
            context.media_type,
            BytesIO(content),
            "uploaded.ass",
            "None",
            job_id=1,
            source=context,
        )
        assert result == ("", 204)
        assert sibling.exists()
        assert repository.get_item(context.item_id).missing_subtitles == str(
            [language_code]
        )
        return {
            found: [
                pipeline.FakeSubtitle(Language.rebuild(lang_obj, forced=forced, hi=hi))
            ]
        }

    monkeypatch.setattr(download, "download_best_subtitles", download_best)
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert sibling.exists()
    assert not Path(context.path).with_suffix(f"{suffix}.srt").exists()
    assert world.db.execute(sa.select(repository.History.c.id)).all() == []
    assert [event.operation for event in world.published] == ["upload"] * (
        2 if change == "postprocess" else 1
    )
    monkeypatch.setattr(upload, "sync_subtitles", Mock())
    (finish_args,) = pending_finish
    finish_upload(*finish_args)
    indexed = repository.get_item(context.item_id)
    assert indexed.missing_subtitles == "[]"
    expected = {(language_code, str(sibling))}
    if change == "indexed sibling":
        expected.add(("fr", str(existing)))
        assert existing.read_bytes() == pipeline.CONTENT
    if change == "postprocess":
        assert sibling.read_bytes().endswith(b"; postprocessed size change\n")
    if change == "large":
        assert sibling.stat().st_size > 1024 * 1024
    assert {
        (entry[0], entry[1])
        for entry in ast.literal_eval(indexed.subtitles)
        if entry[1]
    } == expected
    from api import utils

    public = utils.postprocess({"subtitles": indexed.subtitles}, source=True)[
        "subtitles"
    ]
    assert {(entry["language"], entry["path"]) for entry in public} == expected
    assert all(
        set(entry)
        == {
            "path",
            "name",
            "code2",
            "code3",
            "language",
            "modifier",
            "forced",
            "hi",
            "file_size",
            "codec",
        }
        for entry in public
    )
    assert (
        next(entry["file_size"] for entry in public if entry["path"] == str(sibling))
        == sibling.stat().st_size
    )
    assert world.db.execute(sa.select(repository.History.c.action)).scalars().all() == [
        4
    ]


def test_single_language_upload_finishes_after_metadata_write_failure(
    world, monkeypatch, caplog
):
    import sqlite3

    from app.config import settings
    from media_sources import indexer, repository
    from subtitles import upload

    monkeypatch.setattr(settings.general, "single_language", True)
    monkeypatch.setattr(upload, "sync_subtitles", Mock())
    context = pipeline._movie(world)
    destination = Path(context.path).with_suffix(".srt")
    destination.write_bytes(
        pipeline.CONTENT.replace(b"Downloaded", b"Previous subtitle")
    )
    indexer.index_item(context.item_id)

    write_item_index = repository.write_item_index

    def unavailable(*args, indexed=True, **kwargs):
        if not indexed:
            raise sa.exc.OperationalError(
                "save upload metadata",
                {},
                sqlite3.OperationalError("database is locked"),
            )
        return write_item_index(*args, **kwargs)

    monkeypatch.setattr(repository, "write_item_index", unavailable)
    with caplog.at_level("WARNING"):
        result = upload.manual_upload_subtitle(
            context.path,
            "en",
            False,
            False,
            context.media_type,
            BytesIO(pipeline.CONTENT),
            "uploaded.srt",
            "None",
            job_id=1,
            source=context,
        )

    assert result == ("", 204)
    assert destination.read_bytes() == pipeline.CONTENT
    assert [event.operation for event in world.published] == ["upload"]
    assert world.db.execute(sa.select(repository.History.c.action)).scalars().all() == [
        4
    ]
    indexed = repository.get_item(context.item_id)
    assert indexed.missing_subtitles == "[]"
    assert [
        (entry[0], entry[1])
        for entry in ast.literal_eval(indexed.subtitles)
        if entry[1]
    ] == [("en", str(destination))]
    assert any(
        record.levelname == "WARNING" and "upload" in record.getMessage().lower()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "language,role", [("en", "forced"), ("en", "hi"), ("me", "forced"), ("ea", "hi")]
)
def test_single_language_upload_role_applies_only_to_the_published_file(
    world, monkeypatch, language, role
):
    from app.config import settings
    from app.database import TableLanguagesProfiles, update_profile_id_list
    from languages import get_languages
    from languages.custom_lang import LatinAmericanSpanish
    from languages.extra import extra_settings_language_rows, register_extra_languages
    from media_sources import indexer, repository
    from subtitles import upload

    register_extra_languages()
    monkeypatch.setattr(
        get_languages,
        "languages_dict",
        [
            *get_languages.languages_dict,
            *[dict(row, code3b=None) for row in extra_settings_language_rows()],
            {"code2": "es", "code3": "spa", "code3b": None, "name": "Spanish"},
            {
                "code2": LatinAmericanSpanish.alpha2,
                "code3": LatinAmericanSpanish.alpha3,
                "code3b": None,
                "name": LatinAmericanSpanish.name,
            },
        ],
    )
    monkeypatch.setattr(settings.general, "single_language", True)
    monkeypatch.setattr(upload, "sync_subtitles", Mock())
    profile = [
        {
            "id": 1,
            "language": language,
            "forced": str(role == "forced"),
            "hi": str(role == "hi"),
        }
    ]
    world.db.execute(
        sa.update(TableLanguagesProfiles).values(items=json.dumps(profile))
    )
    update_profile_id_list.invalidate()
    context = pipeline._movie(world)
    destination = Path(context.path).with_suffix(".srt")
    language_variant = f"{language}:{role}"
    result = upload.manual_upload_subtitle(
        context.path,
        language,
        role == "forced",
        role == "hi",
        context.media_type,
        BytesIO(pipeline.CONTENT),
        "uploaded.srt",
        "None",
        job_id=1,
        source=context,
    )
    assert result == ("", 204)
    indexed = repository.get_item(context.item_id)
    assert indexed.missing_subtitles == "[]"
    assert [entry[0] for entry in indexer.index_item(context.item_id) if entry[1]] == [
        language_variant
    ]

    previous = destination.stat()
    replacement = destination.with_suffix(".replacement")
    replacement.write_bytes(pipeline.CONTENT.replace(b"Downloaded", b"Replaced!!"))
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    os.replace(replacement, destination)
    assert destination.stat().st_size == previous.st_size
    assert destination.stat().st_mtime_ns == previous.st_mtime_ns

    assert indexer.index_item(context.item_id) is not None
    indexed = repository.get_item(context.item_id)
    assert ast.literal_eval(indexed.missing_subtitles) == [language_variant]
    assert all(
        entry[0] not in (f"{language}:forced", f"{language}:hi")
        for entry in ast.literal_eval(indexed.subtitles)
        if entry[1]
    )


@pytest.mark.parametrize("role", ["forced", "hi"])
def test_single_language_historical_role_needs_an_indexed_hint(
    world, monkeypatch, role
):
    from app.config import settings
    from media_sources import indexer

    monkeypatch.setattr(settings.general, "single_language", True)
    context = pipeline._movie(world)
    sidecar = Path(context.path).with_suffix(".srt")
    sidecar.write_bytes(pipeline.CONTENT)
    historical = [[f"en:{role}", str(sidecar), sidecar.stat().st_size]]

    assert [
        entry[0] for entry in indexer.list_external_subtitles(context.path, historical)
    ] == [f"en:{role}"]
    assert all(
        entry[0] not in ("en:forced", "en:hi")
        for entry in indexer.list_external_subtitles(context.path)
    )


def test_single_language_delayed_finish_keeps_the_replacement_upload_role(
    world, monkeypatch
):
    from app.config import settings
    from app.database import TableLanguagesProfiles, update_profile_id_list
    from media_sources import repository
    from subtitles import upload

    monkeypatch.setattr(settings.general, "single_language", True)
    monkeypatch.setattr(upload, "sync_subtitles", Mock())
    profile = [
        {"id": 1, "language": "en", "forced": "True", "hi": "False"},
        {"id": 2, "language": "en", "forced": "False", "hi": "True"},
    ]
    world.db.execute(
        sa.update(TableLanguagesProfiles).values(items=json.dumps(profile))
    )
    update_profile_id_list.invalidate()
    context = pipeline._movie(world)
    finish_upload = upload._finish_source_upload
    pending = []
    monkeypatch.setattr(
        upload, "_finish_source_upload", lambda *args: pending.append(args)
    )
    assert upload.manual_upload_subtitle(
        context.path,
        "en",
        True,
        False,
        context.media_type,
        BytesIO(pipeline.CONTENT),
        "first.srt",
        "None",
        job_id=1,
        source=context,
    ) == ("", 204)

    monkeypatch.setattr(upload, "_finish_source_upload", finish_upload)
    replacement = pipeline.CONTENT.replace(b"Downloaded", b"Replacement upload")
    assert upload.manual_upload_subtitle(
        context.path,
        "en",
        False,
        True,
        context.media_type,
        BytesIO(replacement),
        "second.srt",
        "None",
        job_id=1,
        source=context,
    ) == ("", 204)
    (first_finish,) = pending
    finish_upload(*first_finish)

    indexed = repository.get_item(context.item_id)
    assert ast.literal_eval(indexed.missing_subtitles) == ["en:forced"]
    assert [entry[0] for entry in ast.literal_eval(indexed.subtitles) if entry[1]] == [
        "en:hi"
    ]
    assert Path(context.path).with_suffix(".srt").read_bytes() == replacement
    assert world.db.execute(sa.select(repository.History.c.action)).scalars().all() == [
        4,
        4,
    ]


def test_single_language_upload_keeps_its_role_after_queued_sync_overwrites_it(
    world, isolated_jobs, monkeypatch
):
    from stat import S_IMODE

    from app.config import settings
    from app.database import TableLanguagesProfiles, update_profile_id_list
    from media_sources import indexer, repository
    from subtitles import sync, upload
    from subtitles.tools import subsyncer
    from subtitles.tools.subsync_engines import regular_subtitle_version

    monkeypatch.setattr(settings.general, "single_language", True)
    monkeypatch.setattr(settings.general, "chmod_enabled", True)
    monkeypatch.setattr(settings.general, "chmod", "0640")
    monkeypatch.setattr(settings.subsync, "output_mode", "overwrite")
    monkeypatch.setattr(sync, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(
        sync,
        "_resolve_subsync_overrides",
        lambda *args: (True, False, 0, ["alass"], "60"),
    )
    profile = [{"id": 1, "language": "en", "forced": "False", "hi": "True"}]
    world.db.execute(
        sa.update(TableLanguagesProfiles).values(items=json.dumps(profile))
    )
    update_profile_id_list.invalidate()
    context = pipeline._movie(world)
    destination = Path(context.path).with_suffix(".srt")
    aligned = pipeline.CONTENT.replace(b"Downloaded", b"Synchronized upload")

    def align(self, engine, output_path, video_path, no_fix_framerate):
        output_path.write_bytes(aligned)
        output_path.chmod(0o644)
        return {"offset_seconds": 1.0, "framerate_scale_factor": 1.0}

    monkeypatch.setattr(subsyncer.SubSyncer, "_run_external_engine", align)
    assert upload.manual_upload_subtitle(
        context.path,
        "en",
        False,
        True,
        context.media_type,
        BytesIO(pipeline.CONTENT),
        "uploaded.srt",
        "None",
        job_id=1,
        source=context,
    ) == ("", 204)
    if os.name != "nt":
        assert S_IMODE(destination.stat().st_mode) == 0o640
    job = isolated_jobs._reserve_next_job()
    assert job is not None
    assert isolated_jobs._run_job(job), job.error
    assert destination.read_bytes() == aligned
    if os.name != "nt":
        assert S_IMODE(destination.stat().st_mode) == 0o640
    indexer.index_item(context.item_id)
    indexed = repository.get_item(context.item_id)
    assert indexed.missing_subtitles == "[]"
    assert [entry for entry in ast.literal_eval(indexed.subtitles) if entry[1]] == [
        ["en:hi", str(destination), len(aligned), regular_subtitle_version(destination)]
    ]


@pytest.mark.parametrize("boundary", ["episode publication", "movie attempt"])
def test_wanted_serializes_effective_profile_changes_at_mutation(
    world, monkeypatch, boundary
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic, sleep

    from flask import Flask

    from api import api_bp
    from media_sources import repository, service, wanted
    from media_sources.context import resolve_item
    from subtitles import adaptive_searching, download
    from subtitles.tools import subsync_engines

    engine = world.db.get_bind()
    if engine.dialect.name != "postgresql":
        pytest.skip("SQLite serializes these writes at transaction entry")

    episode = boundary == "episode publication"
    item = pipeline._episode(world) if episode else pipeline._movie(world)
    profile_id = add_profile(world.db, [("hu", "False", "False")], profile_id=2)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=HEADERS["X-API-KEY"])
    queued_refresh = Mock()
    monkeypatch.setattr(
        service, "queue_missing_subtitles_recalculation", queued_refresh
    )
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    if episode:
        table = repository.Groups.name
        url = f"/api/sources/groups/{item.group_id}"
    else:
        table = repository.Libraries.name
        url = f"/api/system/media-sources/{item.source_id}/libraries/{item.library_id}"

    started = Event()
    writer_pid = []
    expected_order = []
    with ThreadPoolExecutor(max_workers=1) as browser:

        def change_profile():
            return (
                app.test_client()
                .patch(url, headers=HEADERS, json={"profile_id": profile_id})
                .status_code
            )

        def observe_statement(
            _connection, cursor, statement, _parameters, _context, _many
        ):
            statement = statement.lstrip().lower()
            updating = statement.startswith(f"update {table.lower()}")
            locking_group = (
                episode
                and f"from {table.lower()}" in statement
                and "for no key update" in statement
            )
            if not started.is_set() and (updating or locking_group):
                writer_pid.append(cursor.connection.get_backend_pid())
                started.set()

        def request_profile_at_mutation():
            edit = browser.submit(change_profile)
            observed = False
            if started.wait(3):
                until = monotonic() + 3
                with engine.connect() as observer:
                    while not edit.done() and monotonic() < until:
                        if observer.exec_driver_sql(
                            "SELECT pg_blocking_pids(%s)", (writer_pid[0],)
                        ).scalar():
                            observed = True
                            break
                        sleep(0.01)
            expected_order.append((edit, observed))

        if episode:
            pipeline._download(monkeypatch)
            destination = Path(item.path).with_suffix(".en.srt")
            replace = subsync_engines.os.replace

            def publish(staged, installed):
                if Path(installed) == destination:
                    request_profile_at_mutation()
                return replace(staged, installed)

            monkeypatch.setattr(subsync_engines.os, "replace", publish)
        else:
            monkeypatch.setattr(
                download, "download_best_subtitles", Mock(return_value={})
            )
            update = adaptive_searching.updateFailedAttempts

            def attempt(language, attempts):
                request_profile_at_mutation()
                return update(language, attempts)

            monkeypatch.setattr(adaptive_searching, "updateFailedAttempts", attempt)

        sa.event.listen(engine, "before_cursor_execute", observe_statement)
        try:
            wanted.wanted_search_missing_subtitles_sources(kind=item.kind, job_id=1)
            ((edit, waited_for_mutation),) = expected_order
            assert edit.result(timeout=5) == 200
        finally:
            sa.event.remove(engine, "before_cursor_execute", observe_statement)

    assert waited_for_mutation
    assert resolve_item(item.item_id).profile_id == profile_id
    queued_refresh.assert_called_once()
    if episode:
        assert destination.read_bytes() == pipeline.CONTENT
    else:
        attempts = ast.literal_eval(repository.get_item(item.item_id).failed_attempts)
        assert [code for code, _ in attempts] == ["en"]


@pytest.mark.parametrize(
    "change",
    [
        "file removed",
        "video replaced",
        "profile edited",
        "library profile changed",
        "arr claimed",
        "arr claimed after preparation",
    ],
)
def test_provider_return_rechecks_file_profile_and_arr_claim(
    world, monkeypatch, change
):
    from app.config import settings
    from app.database import (
        TableArrInstances,
        TableLanguagesProfiles,
        TableMovies,
        update_profile_id_list,
    )
    from media_sources import indexer, repository, wanted
    from subtitles import download

    context = pipeline._movie(world)
    video_path = Path(context.path)
    if change == "library profile changed":
        from flask import Flask

        from api import api_bp
        from media_sources import service

        other_profile = add_profile(world.db, [("hu", "False", "False")], profile_id=2)
        from auth_test_helpers import seed_bootstrap_admin

        seed_bootstrap_admin(None, monkeypatch, api_key=HEADERS["X-API-KEY"])
        app = Flask(__name__)
        app.register_blueprint(api_bp)
        browser = app.test_client()
        queued_refresh = Mock()
        monkeypatch.setattr(
            service, "queue_missing_subtitles_recalculation", queued_refresh
        )
        profile_changes = []

        def change_profile():
            url = f"/api/system/media-sources/{context.source_id}/libraries/{context.library_id}"
            response = browser.patch(
                url, headers=HEADERS, json={"profile_id": other_profile}
            )
            profile_changes.append(response.status_code)

    def claim_media():
        monkeypatch.setattr(settings.general, "use_radarr", True)
        world.db.execute(
            sa.insert(TableArrInstances).values(
                id=42,
                kind="radarr",
                name="Cinema",
                stable_key="cinema",
                port=9800,
                enabled=1,
                path_mappings="[]",
            )
        )
        world.db.execute(
            sa.insert(TableMovies).values(
                id=73,
                arr_instance_id=42,
                radarrId=9000,
                title="Film",
                path=context.path,
                tmdbId="73",
            )
        )

    if change == "arr claimed after preparation":
        publication = indexer.source_item_publication

        def claim_at_registry_lock(source, **kwargs):
            claim_media()
            return publication(source, **kwargs)

        monkeypatch.setattr(indexer, "source_item_publication", claim_at_registry_lock)

    def download_best(videos, **kwargs):
        (found,) = videos
        if change == "file removed":
            video_path.unlink()
        elif change == "video replaced":
            replacement = video(video_path.with_suffix(".new"), size=2000)
            os.replace(replacement, video_path)
        elif change == "profile edited":
            profile = json.dumps(
                [{"id": 1, "language": "hu", "forced": "False", "hi": "False"}]
            )
            world.db.execute(sa.update(TableLanguagesProfiles).values(items=profile))
            update_profile_id_list.invalidate()
        elif change == "library profile changed":
            change_profile()
        elif change == "arr claimed":
            claim_media()
        return {found: [pipeline.FakeSubtitle()]}

    monkeypatch.setattr(download, "download_best_subtitles", download_best)
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert not video_path.with_suffix(".en.srt").exists()
    assert world.db.execute(sa.select(repository.History.c.id)).all() == []
    refreshed = repository.get_item(context.item_id)
    assert bool(refreshed.arr_shadow) == change.startswith("arr claimed")
    assert refreshed.failed_attempts is None
    if change == "library profile changed":
        assert profile_changes == [200]
        queued_refresh.assert_called_once_with(
            source_scope={"library_id": context.library_id}
        )
        assert repository.get_library(context.library_id).profile_id == other_profile
        assert ast.literal_eval(refreshed.missing_subtitles) == ["en"]


@pytest.mark.parametrize(
    "new_claim", [None, "destination", "generated", "generated-after-primary"]
)
def test_wanted_rechecks_mapped_relative_claims_after_writer_admission(
    world, monkeypatch, new_claim
):
    from app.config import settings
    from media_servers import dispatcher
    from media_sources import indexer, repository, wanted
    from subtitles import download
    from subtitles.tools.subsync_engines import engine_output_path
    from utilities.path_mappings import path_mappings

    monkeypatch.setattr(settings.general, "use_radarr", True)
    monkeypatch.setattr(settings.general, "subfolder", "relative")
    monkeypatch.setattr(settings.general, "subfolder_custom", "Subs")
    context = pipeline._movie(world, "Film.mkv")
    folder = world.root / "Subs"
    folder.mkdir()
    destination = folder / "Film.en.srt"
    generated = engine_output_path(destination, "ffsubsync")
    other_generated = engine_output_path(destination, "alass")

    other_root = world.tmp_path / "arr"
    claim_name = (
        generated.with_suffix(".mkv").name
        if new_claim in ("generated", "generated-after-primary")
        else "Film.en.mkv"
    )
    other = video(other_root / claim_name)
    other_subs = other_root / "Subs"
    previous = world.tmp_path / "previous-subtitles"
    previous.mkdir()
    other_subs.symlink_to(previous, target_is_directory=True)
    monkeypatch.setattr(
        path_mappings, "path_mapping_movies", [["/remote", str(other_root)]]
    )
    world.db.execute(
        pipeline._legacy_owner_insert(world, "radarr", f"/remote/{claim_name}")
    )
    assert other.is_file() and other_subs.resolve() == previous

    def choose(videos, **kwargs):
        generated.write_bytes(b"Existing generated subtitle")
        other_generated.write_bytes(b"Other generated subtitle")
        return {next(iter(videos)): [pipeline.FakeSubtitle()]}

    admitted = []
    original_publication = indexer.source_item_publication

    def retarget():
        other_subs.unlink()
        other_subs.symlink_to(folder, target_is_directory=True)

    def after_primary(event):
        world.published.append(event)
        assert destination.read_bytes() == pipeline.CONTENT
        retarget()

    @contextmanager
    def change_folder_at_admission(source, **kwargs):
        with original_publication(source, **kwargs) as (current, connection):
            assert (
                current is not None and kwargs["shared"] and connection.in_transaction()
            )
            admitted.append(current.item_id)
            if new_claim in ("destination", "generated"):
                retarget()
            yield current, connection

    monkeypatch.setattr(download, "download_best_subtitles", choose)
    monkeypatch.setattr(indexer, "source_item_publication", change_folder_at_admission)
    if new_claim == "generated-after-primary":
        monkeypatch.setattr(dispatcher, "notify_subtitle_mutation", after_primary)
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert admitted == [context.item_id]
    history = world.db.execute(
        sa.select(repository.History.c.item_id, repository.History.c.action)
    ).all()
    if new_claim in ("destination", "generated"):
        assert not destination.exists()
        assert generated.read_bytes() == b"Existing generated subtitle"
        assert other_generated.read_bytes() == b"Other generated subtitle"
        assert not list(folder.glob(".bazarr-sync-obsolete-*"))
        assert history == []
        assert not world.published
    else:
        assert destination.read_bytes() == pipeline.CONTENT
        assert not other_generated.exists()
        assert [event.subtitle_path for event in world.published] == [str(destination)]
        assert history == [(context.item_id, 1)]
        if new_claim == "generated-after-primary":
            assert other_subs.resolve() == folder
            assert generated.read_bytes() == b"Existing generated subtitle"
        else:
            assert not generated.exists()
    assert other.exists()


@pytest.mark.parametrize(
    "setting_change", ["unchanged", "new-custom-folder", "restored-while-selecting"]
)
def test_wanted_uses_the_captured_setting_to_select_and_clean_the_save_folder(
    world, monkeypatch, setting_change
):
    from app.config import settings
    from media_sources import repository, wanted
    from subtitles import download
    from subtitles.tools.subsync_engines import engine_output_path

    custom_folder = world.tmp_path / "new-subtitle-folder"
    custom_folder.mkdir()
    restored = setting_change == "restored-while-selecting"
    monkeypatch.setattr(
        settings.general, "subfolder", "absolute" if restored else "current"
    )
    monkeypatch.setattr(settings.general, "subfolder_custom", str(custom_folder))
    context = pipeline._movie(world, "Film.mkv")
    local_destination = Path(context.path).with_suffix(".en.srt")
    custom_destination = custom_folder / local_destination.name
    local_output = engine_output_path(local_destination, "ffsubsync")
    custom_output = engine_output_path(custom_destination, "ffsubsync")
    original_save = download.save_subtitles
    selected_folders = []

    def choose(videos, **kwargs):
        local_output.write_bytes(b"Generated in the media folder")
        if restored:
            custom_output.write_bytes(b"Generated in the configured folder")
        return {next(iter(videos)): [pipeline.FakeSubtitle()]}

    def change_settings_after_folder_selection(*args, **kwargs):
        selected_folders.append(kwargs["directory"])
        if setting_change == "new-custom-folder":
            monkeypatch.setattr(settings.general, "subfolder", "absolute")
        return original_save(*args, **kwargs)

    if restored:
        original_target = download.get_target_folder

        def change_settings_during_folder_selection(*args, **kwargs):
            assert settings.general.subfolder == "absolute"
            with monkeypatch.context() as transient:
                transient.setattr(settings.general, "subfolder", "current")
                return original_target(*args, **kwargs)

        monkeypatch.setattr(
            download, "get_target_folder", change_settings_during_folder_selection
        )
    monkeypatch.setattr(download, "download_best_subtitles", choose)
    monkeypatch.setattr(
        download, "save_subtitles", change_settings_after_folder_selection
    )
    wanted.wanted_search_missing_subtitles_sources(kind="movie", job_id=1)

    assert selected_folders == [str(custom_folder) if restored else None]
    history = world.db.execute(
        sa.select(repository.History.c.item_id, repository.History.c.action)
    ).all()
    if setting_change == "new-custom-folder":
        assert not local_destination.exists()
        assert local_output.read_bytes() == b"Generated in the media folder"
        assert not list(custom_folder.iterdir())
        assert not world.published
        assert history == []
    else:
        destination, obsolete = (
            (custom_destination, custom_output)
            if restored
            else (local_destination, local_output)
        )
        assert destination.read_bytes() == pipeline.CONTENT
        assert not obsolete.exists()
        assert [event.subtitle_path for event in world.published] == [str(destination)]
        assert history == [(context.item_id, 1)]
        if restored:
            assert not local_destination.exists()
            assert local_output.read_bytes() == b"Generated in the media folder"
        else:
            assert not list(custom_folder.iterdir())


def test_explicit_api_opt_in_controls_search_all_but_not_the_source_schedule(
    client, arr_library, isolated_jobs, tmp_path, monkeypatch
):
    from app.config import settings
    from media_sources import schedule, wanted
    from subtitles.wanted import movies

    monkeypatch.setattr(wanted, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(movies, "jobs_queue", isolated_jobs)
    # An older config can still contain this key. It no longer gates the source schedule.
    monkeypatch.setitem(settings.media_sources, "visible", False)
    _, _, root = add_source(arr_library, tmp_path, profile_id=1)
    assert root.is_dir() and schedule.has_enabled_source(arr_library)
    plain = client.patch(
        "/api/movies", headers=HEADERS, data={"action": "search-wanted"}
    )
    assert plain.status_code == 204
    assert [job.module for job in isolated_jobs.jobs_pending_queue] == [
        "subtitles.wanted.movies"
    ]
    explicit = client.patch(
        "/api/movies", headers=HEADERS, data={"action": "search-wanted", "sources": 1}
    )
    assert explicit.status_code == 204
    assert any(
        job.module == "media_sources.wanted" for job in isolated_jobs.jobs_pending_queue
    )


def test_audio_filter_can_list_a_language_only_present_in_a_folder(
    client, arr_library, tmp_path
):
    source, library, root = add_source(arr_library, tmp_path, profile_id=1)
    add_item(
        arr_library,
        source,
        library,
        root / "Film.mkv",
        audio_language="['French']",
        missing_subtitles="['en']",
    )
    url = "/api/system/languages/audio"
    assert client.get(url, headers=HEADERS).get_json() == []
    assert client.get(url + "?sources=1", headers=HEADERS).get_json() == [
        {"code2": "fr", "name": "French"}
    ]


def test_audio_filter_lists_completed_and_untracked_source_items(
    client, arr_library, tmp_path
):
    movie_source, movie_library, movie_root = add_source(
        arr_library,
        tmp_path,
        name="Movies",
        folder="Movies",
        content_kind="movie",
        profile_id=1,
    )
    series_source, series_library, series_root = add_source(
        arr_library,
        tmp_path,
        name="Series",
        folder="Series",
        content_kind="series",
        profile_id=None,
    )
    group = add_group(
        arr_library, series_source, series_library, title="Untracked Show"
    )
    add_item(
        arr_library,
        movie_source,
        movie_library,
        movie_root / "Completed.mkv",
        kind="movie",
        profile_id=1,
        audio_language="['German']",
        missing_subtitles="[]",
    )
    add_item(
        arr_library,
        series_source,
        series_library,
        series_root / "Untracked.mkv",
        kind="episode",
        group_id=group,
        profile_id=None,
        audio_language="['Dutch']",
        missing_subtitles="[]",
    )
    url = "/api/system/languages/audio"
    assert client.get(url, headers=HEADERS).get_json() == []
    assert client.get(url + "?sources=1", headers=HEADERS).get_json() == [
        {"code2": "nl", "name": "Dutch"},
        {"code2": "de", "name": "German"},
    ]


def test_arr_claim_matches_mapped_path_when_local_segment_repeats_in_suffix(
    client, arr_library, tmp_path
):
    from app.database import TableArrInstances, TableMovies

    source, library, _ = add_source(arr_library, tmp_path, profile_id=1)
    arr_library.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 2)
        .values(path_mappings=json.dumps([["/downloads", "/media"]]))
    )
    arr_library.execute(
        sa.insert(TableMovies).values(
            id=2,
            arr_instance_id=2,
            radarrId=52,
            tmdbId="702",
            title="Arr Mapped",
            path="/downloads/media/Film.mkv",
            profileId=1,
            monitored="True",
            movie_file_id=100,
            missing_subtitles="['en']",
        )
    )
    add_item(
        arr_library,
        source,
        library,
        "/media/media/Film.mkv",
        title="Source Claimed Via Forward Mapping",
        arr_shadow=0,
        missing_subtitles="['en']",
    )

    wanted_rows = client.get(
        "/api/movies/wanted?sources=1", headers=HEADERS
    ).get_json()["data"]
    assert [row["title"] for row in wanted_rows if row["origin"] == "source"] == []
    assert "Arr Mapped" in [
        row["title"] for row in wanted_rows if row["origin"] == "arr"
    ]
    assert (
        client.get("/api/badges?sources=1", headers=HEADERS).get_json()["movies"] == 2
    )


def test_sports_badge_counts_folder_rows_only_with_source_opt_in(
    client, arr_library, tmp_path
):
    source, library, root = add_source(
        arr_library, tmp_path, content_kind="sports", profile_id=1
    )
    group = add_group(arr_library, source, library, kind="league", title="F1")
    add_item(
        arr_library,
        source,
        library,
        root / "Race.mkv",
        kind="sports_event",
        group_id=group,
        missing_subtitles="['en']",
    )
    legacy = client.get("/api/badges", headers=HEADERS).get_json()
    combined = client.get("/api/badges?sources=1", headers=HEADERS).get_json()
    assert legacy["sports"] == 1 and "source_sports" not in legacy
    assert combined["sports"] == 2 and combined["source_sports"] == 1


def test_folder_only_badge_does_not_reuse_legacy_arr_count(
    client, arr_library, tmp_path
):
    from app.database import TableArrInstances

    source, library, root = add_source(arr_library, tmp_path, profile_id=1)
    arr_library.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 2)
        .values(enabled=0, is_default=0)
    )
    legacy = client.get("/api/badges", headers=HEADERS)
    assert legacy.get_json()["movies"] == 1
    assert client.get("/api/badges?sources=1", headers=HEADERS).data == legacy.data

    add_item(
        arr_library,
        source,
        library,
        root / "Movie.mkv",
        missing_subtitles="['en', 'hu']",
    )
    combined = client.get("/api/badges?sources=1", headers=HEADERS).get_json()
    assert combined["movies"] == combined["source_movies"] == 2
    assert client.get("/api/badges", headers=HEADERS).data == legacy.data


@pytest.mark.parametrize(
    "after_prepare", [False, True], ids=["during-staging", "after-preparation"]
)
def test_runtime_keeps_manual_and_wanted_translation_reservations_separate(
    world, isolated_jobs, monkeypatch, after_prepare
):
    import pysubs2

    from app import database
    from app.config import settings
    from app.database import (
        TableArrInstances,
        TableLanguagesProfiles,
        TableMovies,
        update_profile_id_list,
    )
    from media_sources import indexer, repository, wanted
    from subtitles.tools.translate import main, runtime
    from subtitles.tools.translate.runtime import gate, service as runtime_service
    from subtitles.tools.translate.runtime.jobs import TranslationJobs, target_key
    from translator_dispatch_helpers import Env

    monkeypatch.setattr(wanted, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(database, "engine", world.db.get_bind())
    monkeypatch.setattr(runtime, "_tables_present", False)
    monkeypatch.setattr(runtime, "_absent_until", 0.0)
    assert runtime.runtime_v2_enabled()
    monkeypatch.setattr(settings.translator, "min_source_wait_minutes", 0)
    monkeypatch.setattr(settings.translator, "min_source_score", 0)
    profile = [
        {"id": 1, "language": "en", "forced": "False", "hi": "False"},
        {
            "id": 2,
            "language": "hu",
            "forced": "False",
            "hi": "False",
            "translate_from": "en",
        },
    ]
    world.db.execute(
        sa.update(TableLanguagesProfiles).values(items=json.dumps(profile))
    )
    update_profile_id_list.invalidate()
    context = pipeline._movie(world)
    subtitle = Path(context.path).with_suffix(".en.srt")
    pipeline._download(monkeypatch)
    env = Env(world.db, world.tmp_path)
    try:
        env.ai_engine()
        monkeypatch.setattr(
            gate,
            "translation_gate",
            lambda: gate.evaluate(env.store, env.holds, env.workers),
        )
        monkeypatch.setattr(runtime_service, "Dispatcher", env.dispatcher)

        wanted.wanted_search_missing_subtitles_sources(kind="movie")
        assert isolated_jobs._run_job(isolated_jobs._reserve_next_job())
        (automatic,) = isolated_jobs.jobs_pending_queue
        assert automatic.kwargs["source"].wanted_file_stamp is not None
        assert automatic.kwargs["source_srt_file"] == str(subtitle)
        assert main.translate_subtitles_file(**automatic.kwargs) == automatic.job_id
        manual = main.translate_subtitles_file(
            context.path,
            str(subtitle),
            "en",
            "hu",
            False,
            False,
            "movies",
            None,
            None,
            None,
            None,
            source=context,
        )
        assert manual is not None and manual != automatic.job_id
        assert [job.job_id for job in isolated_jobs.jobs_pending_queue] == [
            automatic.job_id,
            manual,
        ]
        manual_job = isolated_jobs.jobs_pending_queue[-1]
        key = main._job_source_key(
            context.path,
            subtitle,
            None,
            automatic.kwargs["source"],
            automatic.kwargs["source_video_version"],
        )
        manual_key = main._job_source_key(
            context.path,
            subtitle,
            None,
            context,
            manual_job.kwargs["source_video_version"],
        )
        target = target_key("hu", False, False)
        ledger = TranslationJobs(world.db)
        assert ledger.active_for(key, target).queue_job_id == automatic.job_id

        def claim_media():
            monkeypatch.setattr(settings.general, "use_radarr", True)
            world.db.execute(
                sa.insert(TableArrInstances).values(
                    id=42,
                    kind="radarr",
                    name="Cinema",
                    stable_key="cinema",
                    port=9800,
                    enabled=1,
                    path_mappings="[]",
                )
            )
            world.db.execute(
                sa.insert(TableMovies).values(
                    id=73,
                    arr_instance_id=42,
                    radarrId=9000,
                    title="Film",
                    path=context.path,
                    tmdbId="73",
                )
            )

        if after_prepare:
            publication = indexer.source_item_publication

            def claim_at_registry_lock(source, **kwargs):
                claim_media()
                return publication(source, **kwargs)

            monkeypatch.setattr(
                indexer, "source_item_publication", claim_at_registry_lock
            )
        else:
            save = pysubs2.SSAFile.save

            def save_and_claim(subtitles, *args, **kwargs):
                save(subtitles, *args, **kwargs)
                claim_media()

            monkeypatch.setattr(pysubs2.SSAFile, "save", save_and_claim)
        assert isolated_jobs._reserve_next_job() is automatic
        assert isolated_jobs._run_job(automatic)
        (worker_request,) = env.requests()
        assert worker_request["request"]["media"]["title"] == "Film"
        assert repository.get_item(context.item_id).arr_shadow == 1
        assert ledger.active_for(key, target) is None
        assert ledger.active_for(manual_key, target).queue_job_id == manual
        assert [job.job_id for job in isolated_jobs.jobs_pending_queue] == [manual]
        assert not Path(context.path).with_suffix(".hu.srt").exists()
        assert world.db.execute(
            sa.select(repository.History.c.action)
        ).scalars().all() == [1]
    finally:
        env.close()


@pytest.mark.parametrize(
    "change",
    [
        "translator unavailable",
        "arr claimed",
        "arr claimed during translation",
        "arr claimed after preparation",
        "mapped input owner changed",
        "mapped destination owner changed",
        "mapped generated owner changed",
        "published",
    ],
)
def test_translation_after_a_wanted_download_keeps_its_publication_scope(
    world, isolated_jobs, monkeypatch, change
):
    from app.config import settings
    from app.database import (
        TableArrInstances,
        TableLanguagesProfiles,
        TableMovies,
        update_profile_id_list,
    )
    from media_sources import indexer, repository, wanted
    from subtitles.tools.subsync_engines import (
        subtitle_source_version,
        sync_output_owner_is_unique,
    )
    from subtitles.tools.translate import availability, main

    monkeypatch.setattr(wanted, "jobs_queue", isolated_jobs)
    monkeypatch.setattr(settings.translator, "min_source_wait_minutes", 0)
    monkeypatch.setattr(settings.translator, "min_source_score", 0)

    def _available(*a, **k):
        return availability.TranslationAvailability(True, "")

    monkeypatch.setattr(availability, "translation_available", _available)
    monkeypatch.setattr(main, "translation_available", _available)
    profile = [
        {"id": 1, "language": "en", "forced": "False", "hi": "False"},
        {
            "id": 2,
            "language": "hu",
            "forced": "False",
            "hi": "False",
            "translate_from": "en",
        },
    ]
    world.db.execute(
        sa.update(TableLanguagesProfiles).values(items=json.dumps(profile))
    )
    update_profile_id_list.invalidate()
    mapped_owner = change.startswith("mapped ")
    if mapped_owner:
        monkeypatch.setattr(settings.general, "subfolder", "relative")
        monkeypatch.setattr(settings.general, "subfolder_custom", "../Subs")
    context = pipeline._movie(world, "Film.mkv")
    media = Path(context.path)
    folder = world.tmp_path / "Subs" if mapped_owner else media.parent
    original = folder / "Film.en.srt"
    destination = folder / "Film.hu.srt"
    pipeline._download(monkeypatch)
    from subtitles.tools.translate.runtime import service as runtime_service

    engine = Mock(side_effect=AssertionError("the translator should not run"))
    translates = change not in ("translator unavailable", "arr claimed")
    if not translates:
        monkeypatch.setattr(runtime_service, "RuntimeTranslatorService", engine)

    def claim_media():
        monkeypatch.setattr(settings.general, "use_radarr", True)
        world.db.execute(
            sa.insert(TableArrInstances).values(
                id=42,
                kind="radarr",
                name="Cinema",
                stable_key="cinema",
                port=9800,
                enabled=1,
                path_mappings="[]",
            )
        )
        world.db.execute(
            sa.insert(TableMovies).values(
                id=73,
                arr_instance_id=42,
                radarrId=9000,
                title="Film",
                path=context.path,
                tmdbId="73",
            )
        )

    wanted.wanted_search_missing_subtitles_sources(kind="movie")
    assert isolated_jobs._run_job(isolated_jobs._reserve_next_job())
    (translation,) = isolated_jobs.jobs_pending_queue
    assert translation.func == "translate_subtitles_file"
    assert translation.kwargs["source"].wanted_file_stamp is not None
    assert Path(translation.kwargs["source_srt_file"]).resolve() == original
    input_version = subtitle_source_version(original)
    generated = folder / "Film.hu.ffsubsync.srt"
    generated.write_bytes(pipeline.CONTENT)
    if change == "mapped generated owner changed":
        owned_generated = folder / "Film.hu.alass.srt"
        changed_generated = folder / "Film.hu.autosubsync.srt"
        owned_generated.write_bytes(pipeline.CONTENT)
        changed_generated.write_bytes(pipeline.CONTENT)
    cleanup = Mock(wraps=indexer.quarantine_sync_outputs_after_mutation)
    monkeypatch.setattr(indexer, "quarantine_sync_outputs_after_mutation", cleanup)

    if change == "arr claimed":
        claim_media()
    elif translates:
        transport = Mock()
        transport.return_value.translate.return_value = "Translated cue"

        class _StubDispatcher:
            def run(self, spec):
                return SimpleNamespace(
                    kind="translated",
                    lines=[
                        transport.return_value.translate(line) for line in spec.lines
                    ],
                    partial_error=None,
                    engine_name="Translator",
                    complete=lambda: None,
                    publication_failed=None,
                )

        monkeypatch.setattr(runtime_service, "Dispatcher", _StubDispatcher)
        monkeypatch.setattr(runtime_service, "jobs_queue", isolated_jobs)
        if change == "arr claimed during translation":
            save = runtime_service.pysubs2.SSAFile.save

            def save_and_claim(subtitles, *args, **kwargs):
                save(subtitles, *args, **kwargs)
                claim_media()

            monkeypatch.setattr(runtime_service.pysubs2.SSAFile, "save", save_and_claim)
        elif change == "arr claimed after preparation":
            publication = indexer.source_item_publication

            def claim_at_publication(source, **kwargs):
                claim_media()
                return publication(source, **kwargs)

            monkeypatch.setattr(
                indexer, "source_item_publication", claim_at_publication
            )
        elif mapped_owner:
            other = world.tmp_path / "Other"
            alias = other / "Alias.mkv"
            initial = video(other / "Nested" / "Other.mkv")
            alias.symlink_to(initial)
            owner = world.db.execute(
                sa.insert(TableArrInstances)
                .values(
                    kind="radarr",
                    name="Cinema",
                    stable_key="cinema",
                    port=9800,
                    enabled=1,
                    path_mappings=json.dumps([["/cinema", str(other)]]),
                )
                .returning(TableArrInstances.id)
            ).scalar_one()
            world.db.execute(
                sa.insert(TableMovies).values(
                    arr_instance_id=owner,
                    radarrId=9000,
                    title="Other",
                    path="/cinema/Alias.mkv",
                    tmdbId="73",
                )
            )
            monkeypatch.setattr(settings.general, "use_radarr", True)
            publication = indexer.source_item_publication
            registry = indexer.SourcePublicationOwnerIndex()._registry_snapshot()

            def change_alias_at_publication(source, **kwargs):
                alias.unlink()
                collision = {
                    "mapped input owner changed": "Film.en.mkv",
                    "mapped destination owner changed": "Film.hu.mkv",
                    "mapped generated owner changed": "Film.hu.ffsubsync.mkv",
                }[change]
                alias.symlink_to(video(world.tmp_path / "Relocated" / collision))
                owners = indexer.SourcePublicationOwnerIndex()
                assert owners._registry_snapshot() == registry
                assert subtitle_source_version(original) == input_version
                if change == "mapped destination owner changed":
                    assert sync_output_owner_is_unique(context.path, original, owners)
                    assert not sync_output_owner_is_unique(
                        context.path, destination, owners
                    )
                elif change == "mapped generated owner changed":
                    assert sync_output_owner_is_unique(context.path, original, owners)
                    assert sync_output_owner_is_unique(
                        context.path, destination, owners
                    )
                    assert not sync_output_owner_is_unique(
                        context.path, generated, owners
                    )
                    assert sync_output_owner_is_unique(
                        context.path, owned_generated, owners
                    )
                    changed_generated.write_bytes(b"Edited after cleanup was planned")
                return publication(source, **kwargs)

            monkeypatch.setattr(
                indexer, "source_item_publication", change_alias_at_publication
            )
    else:
        monkeypatch.setattr(
            main, "translation_available", lambda: SimpleNamespace(available=False)
        )
    assert isolated_jobs._run_job(isolated_jobs._reserve_next_job())
    if translates:
        transport.return_value.translate.assert_called()
    else:
        engine.assert_not_called()
    assert original.read_bytes() == pipeline.CONTENT
    actions = (
        world.db.execute(
            sa.select(repository.History.c.action).order_by(repository.History.c.id)
        )
        .scalars()
        .all()
    )
    if change in ("published", "mapped generated owner changed"):
        assert b"Translated cue" in destination.read_bytes()
        assert actions == [1, 6]
        cleanup.assert_called_once()
        if change == "mapped generated owner changed":
            assert generated.read_bytes() == pipeline.CONTENT
            assert changed_generated.read_bytes() == b"Edited after cleanup was planned"
            assert not owned_generated.exists()
        else:
            assert not generated.exists()
        assert not isolated_jobs.jobs_pending_queue
        return

    assert not destination.exists()
    assert generated.read_bytes() == pipeline.CONTENT
    cleanup.assert_not_called()
    assert actions == [1]
    item = repository.get_item(context.item_id)
    if change.startswith("arr claimed"):
        assert (
            item.arr_shadow,
            item.shadow_instance_id,
            item.shadow_arr_row_id,
            item.shadow_arr_path,
        ) == (1, 42, 73, context.path)
        assert not isolated_jobs.jobs_pending_queue
    else:
        assert item.arr_shadow == 0
        if change == "mapped destination owner changed":
            assert subtitle_source_version(original) == input_version
            assert not isolated_jobs.jobs_pending_queue
            return
        (fallback,) = isolated_jobs.jobs_pending_queue
        assert fallback.func == "search_wanted_fallback"
        assert fallback.kwargs["target_language"] == "hu"
        providers = Mock(
            side_effect=AssertionError("the replacement video should not be searched")
        )
        monkeypatch.setattr("media_sources.service.get_providers", providers)
        os.replace(video(media.with_suffix(".new"), size=3000), media)
        assert isolated_jobs._run_job(isolated_jobs._reserve_next_job())
        providers.assert_not_called()
