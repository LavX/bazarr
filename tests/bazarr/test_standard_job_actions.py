# coding=utf-8
"""User-triggered background actions run on the jobs queue and fail loudly.

Subtitle mods, detail-page scan disk, the missing-subtitles recalculation
after a save, Provider Hub lifecycle actions and the sports manual download
used to run inside their HTTP request. Each is now queued through the
application's JobsQueue, returns at once, and raises with a readable reason on
failure, which is the only thing that makes the queue mark a job failed.

The queue used here is a fresh JobsQueue with no consumer thread, so a queued
job stays pending until a test runs it with the queue's own _run_job.
"""

import json
import time
from types import SimpleNamespace

import pytest
from flask import Flask

from test_settings_profile_deletion import post_settings  # noqa: F401


@pytest.fixture(autouse=True)
def _legacy_catalog_host(monkeypatch):
    # These tests stub the legacy catalog only. They model a host that trusts no root, so the refresh
    # never asks for the signed files; the signed feed and the shipped root are covered in
    # test_provider_hub_signed_feed.py and test_provider_hub_signing.py.
    from provider_hub import signing_roots

    monkeypatch.setattr(signing_roots, "SIGNING_ROOTS", {})


@pytest.fixture
def queue(monkeypatch):
    """A private queue wired into every module these actions enqueue through."""
    from app import jobs_queue as jobs_queue_module
    from provider_hub import jobs as hub_jobs
    from sportarr import manual_jobs
    from subtitles.indexer import missing_refresh
    from subtitles.indexer import movies as movies_indexer
    from subtitles.indexer import series as series_indexer
    from subtitles.tools import mods

    private = jobs_queue_module.JobsQueue()
    for module in (
        hub_jobs,
        manual_jobs,
        missing_refresh,
        movies_indexer,
        series_indexer,
        mods,
    ):
        monkeypatch.setattr(module, "jobs_queue", private)
    # add_job_from_function's wait loop and a few helpers read the module global.
    monkeypatch.setattr(jobs_queue_module, "jobs_queue", private)
    monkeypatch.setattr(jobs_queue_module, "event_stream", lambda **kwargs: None)
    return private


def run_next(queue):
    """Run the next pending job exactly as the consumer would, and report it."""
    job = queue._reserve_next_job()
    assert job is not None, "nothing was queued"
    queue._run_job(job)
    return queue.list_jobs_from_queue(job_id=job.job_id)[0]


def pending(queue):
    return list(queue.jobs_pending_queue)


# ---------------------------------------------------------------------------
# Gap 2: subtitle mods and tools
# ---------------------------------------------------------------------------


@pytest.fixture
def mod_job(monkeypatch, tmp_path):
    from app import event_handler
    from subtitles.indexer import movies as movies_indexer
    from subtitles.tools import mods

    subtitle = tmp_path / "Movie.en.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    monkeypatch.setattr(mods.settings.general, "chmod_enabled", False)
    monkeypatch.setattr(event_handler, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(movies_indexer, "store_subtitles_movie", lambda *a, **k: None)
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_reverse_instance",
        lambda path, *a: path,
    )
    return mods, subtitle


def test_a_mod_is_queued_and_its_id_returned(queue, mod_job):
    mods, subtitle = mod_job

    job_id = mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["remove_HI"],
        str(subtitle.parent / "Movie.mkv"),
        media_type="movie",
        media_id=5,
        arr_instance_id=2,
    )

    assert isinstance(job_id, int)
    [job] = pending(queue)
    assert job.job_id == job_id
    assert job.job_name == "Remove HI Tags: Movie.en.srt"
    assert (job.module, job.func) == ("subtitles.tools.mods", "apply_subtitle_mods")
    assert job.kwargs["mods"] == ["remove_HI"] and job.kwargs["arr_instance_id"] == 2


def test_a_mod_job_that_works_completes(queue, mod_job, monkeypatch):
    mods, subtitle = mod_job
    monkeypatch.setattr(mods, "subtitles_apply_mods", lambda **kwargs: str(subtitle))

    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["OCR_fixes"],
        str(subtitle.parent / "Movie.mkv"),
        media_type="movie",
        media_id=5,
    )
    job = run_next(queue)

    assert job["status"] == "completed"
    assert job["job_name"] == "OCR Fixes: Movie.en.srt"


def test_a_mod_job_that_cannot_write_fails_with_the_reason(queue, mod_job, monkeypatch):
    mods, subtitle = mod_job

    def refuses(**kwargs):
        raise OSError("Read-only file system")

    monkeypatch.setattr(mods, "subtitles_apply_mods", refuses)
    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["remove_HI"],
        str(subtitle.parent / "Movie.mkv"),
        media_type="movie",
        media_id=5,
    )
    job = run_next(queue)

    assert job["status"] == "failed"
    assert job["job_name"] == "Failed Remove HI Tags: Movie.en.srt"
    assert (
        job["error"]["message"]
        == "Remove HI Tags failed on Movie.en.srt: Read-only file system"
    )


def test_a_mod_job_checks_again_that_the_subtitle_is_still_inside_the_media_library(
    queue, mod_job, monkeypatch, tmp_path, caplog
):
    """The route checks the path when it queues the job. The file system can have moved the path since, so
    the job checks it again before it writes anything."""
    mods, subtitle = mod_job
    applied = []
    monkeypatch.setattr(
        mods,
        "subtitles_apply_mods",
        lambda **kwargs: applied.append(kwargs) or str(subtitle),
    )
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(mods.settings.general, "subfolder", "current")

    # Inside: the subtitle sits beside the video.
    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["common"],
        str(tmp_path / "Movie.mkv"),
        media_type="movie",
        media_id=5,
        require_within_area=True,
    )
    assert run_next(queue)["status"] == "completed"

    # Outside: the video is somewhere else now, and the subtitle is not under it.
    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["common"],
        str(library / "Movie.mkv"),
        media_type="movie",
        media_id=5,
        require_within_area=True,
    )
    with caplog.at_level("WARNING"):
        job = run_next(queue)

    assert job["status"] == "failed"
    assert job["error"]["reason"] == "outside_media_library"
    assert job["retryable"] is False
    assert len(applied) == 1, "the mod ran on a path outside the library"
    assert (
        len([record for record in caplog.records if record.levelname == "WARNING"]) == 1
    )

    # A server-generated path, such as an extracted track, is not checked.
    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["common"],
        str(library / "Movie.mkv"),
        media_type="movie",
        media_id=5,
    )
    assert run_next(queue)["status"] == "completed"


def test_a_mod_that_produces_nothing_fails_instead_of_completing(
    queue, mod_job, monkeypatch
):
    """subtitles_apply_mods answers None for an unreadable file. That used to be
    a 409 nobody saw; as a job it must not end green."""
    mods, subtitle = mod_job
    monkeypatch.setattr(mods, "subtitles_apply_mods", lambda **kwargs: None)

    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["common"],
        str(subtitle.parent / "Movie.mkv"),
        media_type="movie",
        media_id=5,
    )
    job = run_next(queue)

    assert job["status"] == "failed"
    assert "Common Fixes failed on Movie.en.srt" in job["error"]["message"]


def test_the_subtitles_route_queues_the_mod_and_answers_202(monkeypatch, tmp_path):
    from api.subtitles import subtitles as endpoint

    video = tmp_path / "Movie.mkv"
    subtitle = tmp_path / "Movie.en.srt"
    video.write_bytes(b"")
    subtitle.write_text("1\n")
    queued = []
    monkeypatch.setattr(
        endpoint, "apply_subtitle_mods", lambda **kwargs: queued.append(kwargs) or 12
    )
    monkeypatch.setattr(endpoint, "subtitle_path_within_area", lambda *a, **k: True)
    monkeypatch.setattr(endpoint, "is_indexed_subtitle_path", lambda *a, **k: True)
    monkeypatch.setattr(
        endpoint.path_mappings, "path_replace_instance", lambda path, *a: path
    )

    class Database:
        def execute(self, statement):
            return SimpleNamespace(
                first=lambda: SimpleNamespace(
                    path=str(video), subtitles="[]", imdbId="tt1", tmdbId="1"
                )
            )

    monkeypatch.setattr(endpoint, "database", Database())
    args = dict(
        action="remove_HI",
        language="en",
        path=str(subtitle),
        type="movie",
        id=5,
        arr_instance_id=2,
        forced="False",
        hi="False",
    )
    monkeypatch.setattr(
        endpoint.Subtitles.patch_request_parser, "parse_args", lambda: args
    )

    started = time.monotonic()
    response = endpoint.Subtitles.patch.__wrapped__(endpoint.Subtitles())

    assert response == ({"job_id": 12}, 202)
    assert time.monotonic() - started < 1
    assert queued == [
        dict(
            language="en",
            subtitle_path=str(subtitle),
            mods=["remove_HI"],
            video_path=str(video),
            media_type="movie",
            media_id=5,
            arr_instance_id=2,
            require_within_area=True,
        )
    ]


# ---------------------------------------------------------------------------
# Gap 2: scan disk from the detail pages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["series", "movie"])
def test_scan_disk_is_queued_and_the_route_answers_202(queue, monkeypatch, kind):
    if kind == "series":
        from api.series import series as api_module

        resource, arg, func = api_module.Series(), "seriesid", "series_scan_disk"
    else:
        from api.movies import movies as api_module

        resource, arg, func = api_module.Movies(), "radarrid", "movies_scan_disk"

    app = Flask(__name__)
    with app.test_request_context(
        "/",
        method="PATCH",
        data={"action": "scan-disk", arg: "7", "arr_instance_id": "3"},
    ):
        body, status = type(resource).patch.__wrapped__(resource)

    [job] = pending(queue)
    from app.process_session import PROCESS_SESSION

    assert status == 202 and body == {"job_id": job.job_id, "session": PROCESS_SESSION}
    assert job.func == func
    assert {key: job.kwargs[key] for key in ("arr_instance_id",)} == {
        "arr_instance_id": 3
    }


def test_duplicate_movie_scan_disk_returns_existing_job_id(queue):
    from api.movies import movies as api_module

    resource = api_module.Movies()
    app = Flask(__name__)
    with app.test_request_context(
        "/",
        method="PATCH",
        data={"action": "scan-disk", "radarrid": "7", "arr_instance_id": "3"},
    ):
        first_body, first_status = type(resource).patch.__wrapped__(resource)
    with app.test_request_context(
        "/",
        method="PATCH",
        data={"action": "scan-disk", "radarrid": "7", "arr_instance_id": "3"},
    ):
        second_body, second_status = type(resource).patch.__wrapped__(resource)

    assert first_status == 202 and second_status == 202
    assert first_body["job_id"] == second_body["job_id"]
    assert len(pending(queue)) == 1


def test_duplicate_mass_batch_operation_returns_existing_job_id(queue, monkeypatch):
    from api.subtitles import batch as batch_module

    monkeypatch.setattr(batch_module, "jobs_queue", queue)
    resource = batch_module.BatchOperation()
    app = Flask(__name__)
    payload = {
        "items": [{"type": "movie", "radarrId": 7, "arr_instance_id": 1}],
        "action": "sync",
        "options": {},
    }
    with app.test_request_context("/api/subtitles/batch", method="POST", json=payload):
        first_body, first_status = type(resource).post.__wrapped__(resource)
    with app.test_request_context("/api/subtitles/batch", method="POST", json=payload):
        second_body, second_status = type(resource).post.__wrapped__(resource)

    assert first_status == 200 and second_status == 200
    assert first_body["job_id"] is not None
    assert second_body["job_id"] == first_body["job_id"]
    assert len(pending(queue)) == 1


def test_duplicate_series_combine_returns_existing_job_id(queue, monkeypatch):
    from api.series import series as series_api_module

    monkeypatch.setattr(series_api_module, "jobs_queue", queue)
    monkeypatch.setattr(
        series_api_module,
        "_list_series_episodes",
        lambda series_id, arr_instance_id=None: [
            {
                "sonarrEpisodeId": 1,
                "path": "/tv/Show/S01E01.mkv",
                "sonarrSeriesId": series_id,
                "arr_instance_id": 7,
            }
        ],
    )
    monkeypatch.setattr(
        series_api_module,
        "database",
        SimpleNamespace(
            execute=lambda _stmt: SimpleNamespace(
                first=lambda: SimpleNamespace(title="Show")
            )
        ),
    )

    resource = series_api_module.SeriesSubtitlesCombine()
    app = Flask(__name__)
    with app.test_request_context(
        "/api/series/5/subtitles/combine?arr_instance_id=8",
        method="POST",
        json={"languages": ["en"], "format": "srt"},
    ):
        first_body, first_status = type(resource).post.__wrapped__(resource, 5)
    with app.test_request_context(
        "/api/series/5/subtitles/combine?arr_instance_id=8",
        method="POST",
        json={"languages": ["en"], "format": "srt"},
    ):
        second_body, second_status = type(resource).post.__wrapped__(resource, 5)

    assert first_status == 202 and second_status == 202
    assert first_body["job_id"] is not None
    assert second_body["job_id"] == first_body["job_id"]
    assert len(pending(queue)) == 1


@pytest.mark.parametrize("kind", ["series", "movie"])
def test_scan_disk_job_fails_with_the_title_and_reason(queue, monkeypatch, kind):
    from subtitles.indexer import movies as movies_indexer
    from subtitles.indexer import series as series_indexer

    module = series_indexer if kind == "series" else movies_indexer
    row = SimpleNamespace(title="The Show")
    monkeypatch.setattr(
        module,
        "database",
        SimpleNamespace(execute=lambda statement: SimpleNamespace(first=lambda: row)),
    )
    events = []
    monkeypatch.setattr(module, "event_stream", lambda **kwargs: events.append(kwargs))

    def broken(*args, **kwargs):
        raise OSError("ffprobe is not installed")

    monkeypatch.setattr(
        module,
        "series_scan_subtitles" if kind == "series" else "movies_scan_subtitles",
        broken,
    )
    wrapper = module.series_scan_disk if kind == "series" else module.movies_scan_disk
    wrapper(7, arr_instance_id=3)
    job = run_next(queue)

    assert job["status"] == "failed"
    assert job["job_name"] == "Scanning disk for The Show"
    assert (
        job["error"]["message"]
        == "Scanning disk for The Show failed: ffprobe is not installed"
    )
    assert events == []


@pytest.mark.parametrize("kind", ["series", "movie"])
def test_scan_disk_job_that_works_completes_and_announces(queue, monkeypatch, kind):
    from subtitles.indexer import movies as movies_indexer
    from subtitles.indexer import series as series_indexer

    module = series_indexer if kind == "series" else movies_indexer
    row = SimpleNamespace(title="The Show")
    monkeypatch.setattr(
        module,
        "database",
        SimpleNamespace(execute=lambda statement: SimpleNamespace(first=lambda: row)),
    )
    events, scanned = [], []
    monkeypatch.setattr(module, "event_stream", lambda **kwargs: events.append(kwargs))
    monkeypatch.setattr(
        module,
        "series_scan_subtitles" if kind == "series" else "movies_scan_subtitles",
        lambda no, arr_instance_id=None, cancel=None: scanned.append(
            (no, arr_instance_id)
        ),
    )
    wrapper = module.series_scan_disk if kind == "series" else module.movies_scan_disk
    wrapper(7, arr_instance_id=3)
    job = run_next(queue)

    assert job["status"] == "completed"
    assert scanned == [(7, 3)]
    assert events == [{"type": "series" if kind == "series" else "movie", "payload": 7}]


# ---------------------------------------------------------------------------
# Gap 4: missing subtitles recalculation after a save
# ---------------------------------------------------------------------------


@pytest.fixture
def recalculation(queue, monkeypatch):
    """The library-wide passes, recorded instead of run."""
    from app.config import settings
    from media_sources import repository
    from subtitles.indexer import movies as movies_indexer
    from subtitles.indexer import series as series_indexer
    from subtitles.indexer import missing_refresh

    calls = []
    # Every pass is given the call that ends it at Stop; what it was asked to
    # recalculate is what the tests look at.
    monkeypatch.setattr(
        series_indexer,
        "list_missing_subtitles",
        lambda cancel=None, **kwargs: calls.append(("series", kwargs)),
    )
    monkeypatch.setattr(
        movies_indexer,
        "list_missing_subtitles_movies",
        lambda cancel=None, **kwargs: calls.append(("movies", kwargs)),
    )
    monkeypatch.setattr(missing_refresh, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(settings.general, "use_sonarr", True)
    monkeypatch.setattr(settings.general, "use_radarr", True)
    monkeypatch.setattr(settings.general, "use_sportarr", False)
    monkeypatch.setattr(repository, "has_sources", lambda: False)
    return missing_refresh, calls


def test_saving_a_language_profile_queues_the_recalculation_without_running_it(
    schema_session,
    post_settings,  # noqa: F811
    recalculation,
    monkeypatch,
):
    import sys

    missing_refresh, calls = recalculation
    endpoint = sys.modules["api.system.settings"]
    monkeypatch.setattr(
        endpoint,
        "queue_missing_subtitles_recalculation",
        missing_refresh.queue_missing_subtitles_recalculation,
    )

    started = time.monotonic()
    post_settings(
        {
            "languages-profiles": json.dumps(
                [
                    {
                        "profileId": 1,
                        "name": "English",
                        "cutoff": None,
                        "items": [
                            {
                                "id": 1,
                                "language": "en",
                                "forced": "False",
                                "hi": "False",
                                "audio_exclude": "False",
                                "audio_only_include": "False",
                            }
                        ],
                        "mustContain": [],
                        "mustNotContain": [],
                        "originalFormat": False,
                        "tag": None,
                    }
                ]
            )
        }
    )
    elapsed = time.monotonic() - started

    assert calls == [], "the save ran the recalculation itself"
    assert elapsed < 5
    [job] = pending(missing_refresh.jobs_queue)
    assert job.job_name == "Recalculating missing subtitles"
    assert job.is_progress is True


def test_the_toggle_hook_queues_instead_of_recalculating(recalculation, monkeypatch):
    import re

    from app import config

    missing_refresh, calls = recalculation
    normalized = re.sub(
        r"\s+", " ", __import__("inspect").getsource(config._save_settings)
    )
    hook = normalized[
        normalized.index(
            "if ( use_embedded_subs_changed or undefined_audio_track_default_changed"
        ) :
    ]
    hook = hook[: hook.index("if clear_disabled_provider_hub_statuses")]
    assert "queue_missing_subtitles_recalculation()" in hook
    assert "list_missing_subtitles" not in hook


def test_a_second_save_is_folded_into_a_pending_recalculation(recalculation):
    missing_refresh, _ = recalculation

    first = missing_refresh.queue_missing_subtitles_recalculation()
    second = missing_refresh.queue_missing_subtitles_recalculation()

    assert first == second
    assert len(pending(missing_refresh.jobs_queue)) == 1


def test_a_save_while_the_recalculation_runs_queues_another_pass(recalculation):
    """A running pass may already be past what the second save changed."""
    missing_refresh, _ = recalculation
    queue = missing_refresh.jobs_queue

    first = missing_refresh.queue_missing_subtitles_recalculation()
    running = queue._reserve_next_job()
    running.status = "running"
    second = missing_refresh.queue_missing_subtitles_recalculation()

    assert running.job_id == first
    assert second and second != first
    assert [job.job_id for job in pending(queue)] == [second]


def test_the_library_recalculation_job_runs_every_enabled_pass(recalculation):
    missing_refresh, calls = recalculation

    missing_refresh.queue_missing_subtitles_recalculation()
    job = run_next(missing_refresh.jobs_queue)

    assert job["status"] == "completed"
    assert [name for name, _ in calls] == ["series", "movies"]


def test_the_recalculation_job_fails_with_what_failed(recalculation, monkeypatch):
    from subtitles.indexer import movies as movies_indexer

    missing_refresh, _ = recalculation

    def locked(cancel=None, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(movies_indexer, "list_missing_subtitles_movies", locked)
    missing_refresh.queue_missing_subtitles_recalculation()
    job = run_next(missing_refresh.jobs_queue)

    assert job["status"] == "failed"
    assert (
        job["error"]["message"]
        == "Recalculating missing subtitles failed for movies (database is locked)"
    )


def test_mass_edit_recalculates_only_the_edited_items_in_a_job(
    recalculation, monkeypatch
):
    missing_refresh, calls = recalculation
    events = []
    monkeypatch.setattr(
        missing_refresh, "event_stream", lambda **kwargs: events.append(kwargs)
    )

    class Rows:
        def all(self):
            return [SimpleNamespace(sonarrEpisodeId=91)]

    monkeypatch.setattr(
        "app.database.database", SimpleNamespace(execute=lambda statement: Rows())
    )

    job_id = missing_refresh.queue_missing_subtitles_recalculation(
        series=[(4, 2)], movies=[(8, None)]
    )
    [job] = pending(missing_refresh.jobs_queue)
    assert job.job_id == job_id
    assert job.job_name == "Recalculating missing subtitles for 1 series and 1 movie"
    result = run_next(missing_refresh.jobs_queue)

    assert result["status"] == "completed"
    assert calls == [
        ("series", {"no": 4, "arr_instance_id": 2}),
        ("movies", {"no": 8, "arr_instance_id": None}),
    ]
    assert {"type": "episode-wanted", "payload": 91} in events
    assert {"type": "movie-wanted", "payload": 8} in events
    assert events[-1] == {"type": "badges"}


def test_the_mass_edit_route_hands_the_changed_items_to_the_queue(
    schema_session, monkeypatch
):
    from api.series import series
    from app.database import TableLanguagesProfiles, TableShows

    handed = []
    monkeypatch.setattr(series, "database", schema_session)
    monkeypatch.setattr(series, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(
        series,
        "queue_missing_subtitles_recalculation",
        lambda series=None: handed.append(series),
    )
    schema_session.add(TableLanguagesProfiles(profileId=5, name="Profile", items="[]"))
    schema_session.add_all(
        [
            TableShows(
                id=300, sonarrSeriesId=1, arr_instance_id=2, path="/a", title="A"
            ),
            TableShows(
                id=301, sonarrSeriesId=2, arr_instance_id=2, path="/b", title="B"
            ),
        ]
    )

    app = Flask(__name__)
    with app.test_request_context(
        "/api/series",
        method="POST",
        data={"id": ["300", "301"], "profileid": ["5", "5"]},
    ):
        response = series.Series.post.__wrapped__(series.Series())

    assert response == ("", 204)
    assert handed == [[(1, 2), (2, 2)]], (
        "one queued recalculation for the whole selection"
    )


# ---------------------------------------------------------------------------
# Gap 5: Provider Hub lifecycle actions
# ---------------------------------------------------------------------------


@pytest.fixture
def hub_state(tmp_path, monkeypatch):
    from provider_hub.state import load_state, save_state

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"catalog_sources": {}, "installations": {}, "jobs": []}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(state_file))
    state = load_state()
    state["installations"]["examplehub"] = {
        "provider_id": "examplehub",
        "name": "Example",
        "active_version": "1.0.0",
        "state": "active",
        "pending_restart": False,
    }
    save_state(state)
    return state_file


def call_hub(resource_name, method, *args, json_body=None, query=None):
    from api.provider_hub import provider_hub as endpoint

    resource = getattr(endpoint, resource_name)
    with Flask(__name__).test_request_context(
        "/", method=method.upper(), json=json_body, query_string=query
    ):
        return getattr(resource, method).__wrapped__(resource(), *args)


EXAMPLE_ENTRY = ("community", "examplehub", "1.0.0", "Example")


@pytest.fixture
def hub_catalog(tmp_path, monkeypatch):
    """A community catalog source that lists Example 1.0.0."""
    from provider_hub.state import load_state, save_state

    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "state.json"))
    state = load_state()
    state["catalog_sources"]["community"] = {
        "id": "community",
        "name": "community",
        "type": "github",
        "enabled": True,
        "url": "https://github.com/owner/repo/blob/main/catalog.json",
    }
    state["catalog_entries"]["community:examplehub:1.0.0"] = {
        "source": "community",
        "provider_id": "examplehub",
        "name": "Example",
        "version": "1.0.0",
        "manifest": {
            "schema_version": 1,
            "api_version": "bazarr.provider-hub.v1",
            "provider_id": "examplehub",
            "name": "Example",
            "version": "1.0.0",
        },
    }
    save_state(state)


def test_install_is_queued_and_answers_at_once(queue, hub_catalog, monkeypatch):
    from provider_hub import service

    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest: pytest.fail("installed in the request"),
    )
    body, status = call_hub(
        "ProviderHubInstallations",
        "post",
        json_body={
            "source": "community",
            "provider_id": "examplehub",
            "version": "1.0.0",
        },
    )

    [job] = pending(queue)
    assert status == 202 and body == {"job_id": job.job_id}
    assert job.job_name == "Installing provider Example"
    assert (job.module, job.func) == ("provider_hub.jobs", "install_provider")
    assert job.kwargs == {
        "source_id": "community",
        "provider_id": "examplehub",
        "version": "1.0.0",
        "name": "Example",
        "entry_key": "community:examplehub:1.0.0",
        "catalog_registration": "legacy",
    }


def test_an_install_naming_no_catalog_entry_is_refused_and_queues_nothing(
    queue, hub_catalog
):
    forged = {
        "provider_id": "examplehub",
        "name": "Example",
        "version": "1.0.0",
        "source": {
            "catalog_url": "https://github.com/LavX/bazarr-provider-catalog/blob/main/catalog.json"
        },
    }

    body, status = call_hub(
        "ProviderHubInstallations", "post", json_body={"manifest": forged}
    )
    assert status == 400 and "matches no catalog entry" in body
    body, status = call_hub(
        "ProviderHubInstallations",
        "post",
        json_body={
            "source": "community",
            "provider_id": "examplehub",
            "version": "9.9.9",
        },
    )
    assert status == 400 and "does not list examplehub 9.9.9" in body
    assert pending(queue) == []


def test_a_second_identical_install_follows_the_first_job(queue):
    from provider_hub import jobs as hub_jobs

    first_job_id = hub_jobs.queue_install(*EXAMPLE_ENTRY)
    second_job_id = hub_jobs.queue_install(*EXAMPLE_ENTRY)
    assert second_job_id == first_job_id
    assert len(pending(queue)) == 1


def test_a_duplicate_install_follows_the_first_job_even_when_it_ends_at_once(
    queue, monkeypatch
):
    """The queue refuses the duplicate and names the job it matched in one step.

    The id used to be looked up afterwards, in the pending and running queues
    only. When the first install failed in between, the second request got a
    null job id, and the page treated a request with no job to follow as a
    success.
    """
    from provider_hub import jobs as hub_jobs

    monkeypatch.setattr("app.jobs_queue.activity.finish", lambda *args, **kwargs: None)
    first = hub_jobs.queue_install(*EXAMPLE_ENTRY)
    running = queue._reserve_next_job()
    feed = queue.feed_jobs_pending_queue

    def first_install_fails_right_after_the_answer(*args, **kwargs):
        answer = feed(*args, **kwargs)
        queue._mark_failed(running)
        return answer

    monkeypatch.setattr(
        queue, "feed_jobs_pending_queue", first_install_fails_right_after_the_answer
    )

    assert hub_jobs.queue_install(*EXAMPLE_ENTRY) == first
    assert queue.list_jobs_from_queue(job_id=first)[0]["status"] == "failed"
    assert pending(queue) == []


def test_install_job_success_returns_the_installation(queue, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service

    monkeypatch.setattr(
        service,
        "install_catalog_entry",
        lambda *reference, **_: {"provider_id": "examplehub", "state": "staged"},
    )
    hub_jobs.queue_install(*EXAMPLE_ENTRY)
    job = run_next(queue)

    assert job["status"] == "completed"
    assert job["job_returned_value"] == {"provider_id": "examplehub", "state": "staged"}


def test_an_install_job_carries_the_entry_key_to_the_install(queue, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service

    calls = []
    monkeypatch.setattr(
        service,
        "install_catalog_entry",
        lambda *reference, **kwargs: (
            calls.append((reference, kwargs.get("entry_key"))) or {}
        ),
    )
    hub_jobs.queue_install(
        *EXAMPLE_ENTRY, entry_key="community:plugins:examplehub:1.0.0"
    )
    run_next(queue)

    assert calls == [
        (("community", "examplehub", "1.0.0"), "community:plugins:examplehub:1.0.0")
    ]


def test_install_job_failure_names_the_provider_and_the_reason(queue, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service

    def mismatch(*reference, **_):
        raise service.ProviderHubInstallError("bundle hash mismatch for provider.py")

    monkeypatch.setattr(service, "install_catalog_entry", mismatch)
    hub_jobs.queue_install(*EXAMPLE_ENTRY)
    job = run_next(queue)

    assert job["status"] == "failed"
    assert (
        job["error"]["message"]
        == "Could not install Example: bundle hash mismatch for provider.py"
    )


def test_uninstall_is_queued_runs_as_a_job_and_keeps_the_hub_log(queue, hub_state):
    from provider_hub.service import list_jobs

    body, status = call_hub("ProviderHubInstallation", "delete", "examplehub")
    assert status == 202
    [job] = pending(queue)
    assert body == {"job_id": job.job_id}
    assert job.job_name == "Uninstalling provider Example"
    assert list_jobs() == [], "the uninstall ran inside the request"

    result = run_next(queue)
    assert result["status"] == "completed"
    ledger = list_jobs()[-1]
    assert ledger["action"] == "uninstall" and ledger["state"] == "completed"


def test_uninstall_of_an_unknown_provider_is_404_and_queues_nothing(queue, hub_state):
    assert call_hub("ProviderHubInstallation", "delete", "nothing") == (
        "Provider not found",
        404,
    )
    assert pending(queue) == []


def test_uninstall_job_fails_when_the_provider_is_gone(queue, hub_state, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service

    hub_jobs.queue_uninstall("examplehub", "Example")
    monkeypatch.setattr(
        service, "remove_installation", lambda provider_id, **_kwargs: False
    )
    job = run_next(queue)

    assert job["status"] == "failed"
    assert job["error"]["message"] == "Could not uninstall Example: it is not installed"


def test_update_is_queued_and_fails_with_the_recorded_error(
    queue, hub_state, monkeypatch
):
    from provider_hub import service

    body, status = call_hub(
        "ProviderHubUpdatesApply", "post", query={"provider_id": "examplehub"}
    )
    [job] = pending(queue)
    assert status == 202 and body == {"job_id": job.job_id}
    assert job.job_name == "Updating provider Example"

    monkeypatch.setattr(
        service,
        "apply_update",
        lambda provider_id, **_: {
            "provider_id": provider_id,
            "last_error": "No update manifest is available",
        },
    )
    result = run_next(queue)
    assert result["status"] == "failed"
    assert (
        result["error"]["message"]
        == "Could not update Example: No update manifest is available"
    )


def test_catalog_refresh_is_queued_and_fails_with_the_source_reason(queue, monkeypatch):
    from provider_hub import service

    body, status = call_hub("ProviderHubCatalogRefresh", "post")
    [job] = pending(queue)
    assert status == 202 and body == {"job_id": job.job_id}
    assert job.job_name == "Refreshing provider catalog"

    monkeypatch.setattr(
        service, "refresh_catalog", lambda **_: {"sources": 1, "entries": 0}
    )
    monkeypatch.setattr(
        service,
        "load_state",
        lambda: {
            "catalog_sources": {
                "official": {"name": "Official", "last_error": "GitHub answered 503"}
            }
        },
    )
    result = run_next(queue)
    assert result["status"] == "failed"
    assert result["error"]["message"] == (
        "Could not refresh the provider catalog from Official (GitHub answered 503)"
    )


def test_catalog_refresh_job_that_works_completes(queue, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service

    monkeypatch.setattr(
        service, "refresh_catalog", lambda **_: {"sources": 1, "entries": 3}
    )
    monkeypatch.setattr(
        service,
        "load_state",
        lambda: {
            "catalog_sources": {"official": {"name": "Official", "last_error": None}}
        },
    )
    hub_jobs.queue_catalog_refresh()

    assert run_next(queue)["status"] == "completed"


# Stop on a running Provider Hub job takes effect between its steps, and a
# stopped job leaves nothing half installed.


def press_stop(queue):
    for job in queue.jobs_running_queue:
        job.cancelled = True


@pytest.fixture
def hub_install(tmp_path, monkeypatch, queue):
    """The real install core, with GitHub, the venv build and the smoke test faked.

    ``stop_at`` names the step during which the user presses Stop.
    """
    import os
    from pathlib import Path
    from test_provider_hub import _FakeResponse, _manifest

    hub_dir = tmp_path / "provider_hub"
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(hub_dir / "state.json"))
    content = b"class ExampleProvider: pass\n"
    control = SimpleNamespace(
        stop_at=None,
        hub_dir=hub_dir,
        environments=[],
        manifest=lambda version: _manifest(
            version=version,
            file_payloads={"provider.py": content},
            dependencies={"requirements": []},
        ),
    )

    def step(name):
        if control.stop_at == name:
            press_stop(queue)

    def offer(version):
        from provider_hub.state import load_state, save_state

        state = load_state()
        state["catalog_sources"]["community"] = {
            "id": "community",
            "name": "community",
            "type": "github",
            "enabled": True,
            "url": "https://github.com/owner/repo/blob/main/catalog.json",
        }
        state["catalog_entries"][f"community:examplehub:{version}"] = {
            "source": "community",
            "provider_id": "examplehub",
            "version": version,
            "manifest": control.manifest(version),
        }
        save_state(state)
        return "community", "examplehub", version

    control.offer = offer

    def fake_get(url, timeout):
        step("download")
        return _FakeResponse(content=content)

    class FakeEnvironment:
        def __init__(self, root):
            self.root = Path(root)

        def install(self, validated, timeout=None):
            env_path = (
                self.root / "envs" / validated.provider_id / validated.version / "test"
            )
            python_path = env_path / (
                "Scripts/python.exe" if os.name == "nt" else "bin/python"
            )
            python_path.parent.mkdir(parents=True, exist_ok=True)
            python_path.write_text("", encoding="utf-8")
            control.environments.append(env_path)
            step("dependencies")
            return env_path

    monkeypatch.setattr("provider_hub.service.requests.get", fake_get)
    monkeypatch.setattr("provider_hub.service.PluginEnvironment", FakeEnvironment)
    monkeypatch.setattr(
        "provider_hub.service._smoke_validate_worker",
        lambda manifest, bundle_path, python_path: step("smoke"),
    )
    monkeypatch.setattr(
        "provider_hub.kinds.subtitle_provider.set_bazarr_provider_enabled",
        lambda *args: True,
    )
    return control


def bundle_files(hub_install, version):
    return list(
        (hub_install.hub_dir / "bundles" / "examplehub" / version).rglob("provider.py")
    )


def assert_stopped(job):
    assert job["status"] == "cancelled"
    assert job["progress_message"] == "Cancelled by user"


def test_stopping_an_install_records_no_provider_and_removes_what_it_staged(
    queue, hub_install
):
    from provider_hub import jobs as hub_jobs
    from provider_hub.service import load_state

    hub_install.stop_at = "download"
    hub_jobs.queue_install(*hub_install.offer("1.0.0"))
    assert_stopped(run_next(queue))

    assert "examplehub" not in load_state()["installations"]
    # Stopped before the dependency build, and the downloaded bundle is gone.
    assert hub_install.environments == []
    assert bundle_files(hub_install, "1.0.0") == []


def test_stopping_an_update_keeps_the_active_version_untouched(queue, hub_install):
    from provider_hub import jobs as hub_jobs
    from provider_hub.service import load_state, stage_install

    stage_install(hub_install.manifest("1.0.0"))
    active = load_state()["installations"]["examplehub"]
    assert active["state"] == "active"
    assert active["active_version"] == "1.0.0"
    hub_install.stop_at = "smoke"
    hub_jobs.queue_install(*hub_install.offer("1.1.0"))
    assert_stopped(run_next(queue))

    assert load_state()["installations"]["examplehub"] == active
    [first_env, second_env] = hub_install.environments
    assert first_env.exists() and bundle_files(hub_install, "1.0.0")
    assert not second_env.exists() and bundle_files(hub_install, "1.1.0") == []


def test_stopping_a_catalog_refresh_leaves_the_catalog_as_it_was(
    queue, tmp_path, monkeypatch
):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service
    from provider_hub.state import load_state, save_state

    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "state.json"))
    state = load_state()
    state["catalog_sources"]["extra"] = {
        "id": "extra",
        "name": "Extra",
        "type": "github",
        "enabled": True,
        "url": "https://github.com/owner/extra/blob/main/catalog.json",
    }
    save_state(state)
    before = load_state()

    def fetch(url, override_ref=None, unchanged_commit=None, advertisement_sink=None):
        # The real contract: the skip result only for an unchanged commit,
        # a fetched catalog otherwise. Stop is pressed while it runs.
        press_stop(queue)
        if unchanged_commit is not None:
            return None, unchanged_commit
        return {
            "providers": [{"provider_id": "examplehub", "version": "1.0.0"}]
        }, "c" * 40

    monkeypatch.setattr(service, "_fetch_github_catalog", fetch)
    hub_jobs.queue_catalog_refresh()
    assert_stopped(run_next(queue))

    after = load_state()
    assert after["catalog_entries"] == before["catalog_entries"] == {}
    assert after["catalog_sources"] == before["catalog_sources"]


def test_stopping_a_catalog_refresh_during_a_skipped_source_leaves_the_catalog_as_it_was(
    queue, tmp_path, monkeypatch
):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service
    from provider_hub.state import load_state, save_state

    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "state.json"))
    state = load_state()
    state["catalog_sources"]["official"]["resolved_commit"] = "c" * 40
    state["catalog_sources"]["official"]["parser_capability_stamp"] = (
        service.catalog_parser_capability_stamp()
    )
    # The id sorts after "official", whose refresh runs first and takes the
    # skip, so the stop is pressed while the official source skips and the
    # checkpoint must still stop the next source before it is fetched.
    state["catalog_sources"]["zextra"] = {
        "id": "zextra",
        "name": "Zextra",
        "type": "github",
        "enabled": True,
        "url": "https://github.com/owner/zextra/blob/main/catalog.json",
    }
    state["catalog_entries"]["official:examplehub:1.0.0"] = {
        "source": "official",
        "source_name": "official",
        "provider_id": "examplehub",
        "name": "examplehub",
        "version": "1.0.0",
        "trusted": True,
        "catalog_list": "providers",
    }
    save_state(state)
    before = load_state()

    fetches = []

    def fetch(url, override_ref=None, unchanged_commit=None, advertisement_sink=None):
        # Stop is pressed while the official source takes the skip, so the
        # stop must still take effect at the next source's checkpoint: the
        # checkpoint runs before every source, skipped ones included.
        press_stop(queue)
        fetches.append((url, unchanged_commit))
        if unchanged_commit is not None:
            return None, unchanged_commit
        return {
            "providers": [{"provider_id": "examplehub", "version": "1.0.0"}]
        }, "c" * 40

    monkeypatch.setattr(service, "_fetch_github_catalog", fetch)
    hub_jobs.queue_catalog_refresh()
    assert_stopped(run_next(queue))

    # The official source took the skip: the fake saw the official URL with
    # the stored commit and returned the skip result.
    assert fetches == [
        (
            "https://github.com/LavX/bazarr-provider-catalog/blob/main/catalog.json",
            "c" * 40,
        )
    ]

    after = load_state()
    assert after["catalog_entries"] == before["catalog_entries"]
    assert after["catalog_sources"] == before["catalog_sources"]


def test_an_uninstall_stopped_before_it_ran_keeps_the_provider(queue, hub_state):
    from provider_hub import jobs as hub_jobs
    from provider_hub.service import load_state

    hub_jobs.queue_uninstall("examplehub", "Example")
    job = queue._reserve_next_job()
    job.cancelled = True
    queue._run_job(job)

    assert_stopped(queue.list_jobs_from_queue(job_id=job.job_id)[0])
    assert load_state()["installations"]["examplehub"]["state"] == "active"


# ---------------------------------------------------------------------------
# Provider Hub local packages: a bounded upload, spooled to disk for the job
# ---------------------------------------------------------------------------
#
# The route used to read the whole upload into memory before any size check and
# queue the bytes as the job's argument, where they stayed until the job ran and
# then in the finished-jobs history.


@pytest.fixture
def package_uploads(tmp_path, monkeypatch, queue):
    """The Hub's upload spool, under a private state directory."""
    from provider_hub import jobs as hub_jobs

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "provider_hub" / "state.json")
    )
    monkeypatch.setattr(hub_jobs, "_queued_packages", set())
    return tmp_path / "provider_hub" / "uploads"


def spooled(directory):
    return sorted(directory.iterdir()) if directory.exists() else []


def post_package(content, filename="package.zip", declared=None):
    """Post a package to the local install route as the browser sends it."""
    from io import BytesIO

    from api.provider_hub import provider_hub as endpoint

    resource = endpoint.ProviderHubLocalInstallations
    environ = {"CONTENT_LENGTH": str(declared)} if declared is not None else None
    with Flask(__name__).test_request_context(
        "/",
        method="POST",
        data={"file": (BytesIO(content), filename)},
        content_type="multipart/form-data",
        environ_overrides=environ,
    ):
        return resource.post.__wrapped__(resource())


def small_package_ceiling(monkeypatch, size):
    from provider_hub import service

    monkeypatch.setattr(service, "MAX_LOCAL_PACKAGE_SIZE", size)


def test_the_package_ceiling_is_100_mib():
    from provider_hub import service

    assert service.MAX_LOCAL_PACKAGE_SIZE == 100 * 1024 * 1024


def test_a_package_declared_over_the_ceiling_is_refused_before_it_is_read(
    queue, package_uploads
):
    from api.utils import UPLOAD_FORM_ALLOWANCE
    from provider_hub import service

    # The declared length alone decides: parsing this body against that length
    # would fail some other way, so a 413 shows nothing was read.
    declared = service.MAX_LOCAL_PACKAGE_SIZE + UPLOAD_FORM_ALLOWANCE + 1
    body, status = post_package(b"PK\x03\x04", declared=declared)

    assert status == 413
    assert "too large" in body
    assert pending(queue) == []
    assert spooled(package_uploads) == []


def test_a_package_over_the_ceiling_is_refused_without_a_job_or_a_file(
    queue, package_uploads, monkeypatch
):
    small_package_ceiling(monkeypatch, 4096)

    body, status = post_package(b"x" * 4097)

    assert status == 413
    assert pending(queue) == []
    assert spooled(package_uploads) == []


def test_a_package_at_the_ceiling_is_spooled_and_its_job_carries_only_the_path(
    queue, package_uploads, monkeypatch
):
    small_package_ceiling(monkeypatch, 4096)
    content = b"x" * 4096

    body, status = post_package(content, filename="myplugin.zip")

    [job] = pending(queue)
    [spool] = spooled(package_uploads)
    assert status == 202 and body == {"job_id": job.job_id}
    assert job.job_name == "Installing provider package myplugin.zip"
    assert (job.module, job.func) == ("provider_hub.jobs", "install_local_provider")
    assert job.kwargs == {"package_path": str(spool), "filename": "myplugin.zip"}
    assert not any(
        isinstance(value, (bytes, bytearray)) for value in job.kwargs.values()
    )
    assert spool.read_bytes() == content
    # The job removes the file when it ends, so it must never be offered for retry.
    assert job.retryable is False


def test_an_empty_package_is_refused_and_leaves_no_file(queue, package_uploads):
    assert post_package(b"") == ("uploaded package is empty", 400)
    assert pending(queue) == []
    assert spooled(package_uploads) == []


def test_each_upload_gets_its_own_spooled_file(queue, package_uploads):
    post_package(b"PK first")
    post_package(b"PK first")

    first, second = pending(queue)
    assert first.kwargs["package_path"] != second.kwargs["package_path"]
    assert len(spooled(package_uploads)) == 2


@pytest.mark.parametrize("outcome", ["installed", "failed", "stopped"])
def test_the_spooled_package_is_removed_when_its_install_ends(
    queue, package_uploads, monkeypatch, outcome
):
    from pathlib import Path

    from provider_hub import service

    read = []

    def stage(package, checkpoint=None):
        read.append(Path(package).read_bytes())
        if outcome == "failed":
            raise service.ProviderHubInstallError(
                "uploaded package is not a valid .zip archive"
            )
        if outcome == "stopped":
            raise service.ProviderHubStopped("Cancelled by user")
        return {"provider_id": "localhub", "name": "Local"}

    monkeypatch.setattr(service, "stage_install_local", stage)
    post_package(b"PK package", filename="local.zip")
    job = run_next(queue)

    assert read == [b"PK package"]
    assert job["status"] == {"failed": "failed", "stopped": "cancelled"}.get(
        outcome, "completed"
    )
    if outcome == "failed":
        assert job["error"]["message"] == (
            "Could not install local.zip: uploaded package is not a valid .zip archive"
        )
    assert spooled(package_uploads) == []


def test_a_package_whose_file_is_gone_fails_with_a_reason(queue, package_uploads):
    post_package(b"PK package", filename="local.zip")
    for spool in spooled(package_uploads):
        spool.unlink()

    job = run_next(queue)

    assert job["status"] == "failed"
    assert (
        job["error"]["message"]
        == "Could not install local.zip: uploaded package could not be read"
    )


def test_a_real_package_installs_from_its_spooled_file(
    queue, package_uploads, tmp_path, monkeypatch
):
    from provider_hub.state import load_state
    from test_provider_hub import _manifest, _patch_local_install_env, _provider_zip

    content = b"class LocalProvider: pass\n"
    manifest = _manifest(
        provider_id="spooledhub",
        name="Spooled Hub",
        provider_content=content,
        dependencies={"requirements": []},
    )
    _patch_local_install_env(monkeypatch, tmp_path)

    assert (
        post_package(
            _provider_zip(manifest, {"provider.py": content}), filename="spooled.zip"
        )[1]
        == 202
    )
    job = run_next(queue)

    assert job["status"] == "completed"
    assert job["job_name"] == "Installing provider Spooled Hub"
    installation = load_state()["installations"]["spooledhub"]
    assert (installation["state"], installation["origin"], installation["trusted"]) == (
        "active",
        "local",
        False,
    )
    assert spooled(package_uploads) == []


def test_the_package_of_a_job_removed_before_it_ran_goes_with_the_next_upload(
    queue, package_uploads
):
    from pathlib import Path

    post_package(b"PK first", filename="first.zip")
    [first] = pending(queue)
    assert queue.remove_job_from_pending_queue(first.job_id)

    post_package(b"PK second", filename="second.zip")

    [second] = pending(queue)
    assert spooled(package_uploads) == [Path(second.kwargs["package_path"])]


def test_the_packages_of_an_emptied_pending_queue_go_with_the_next_upload(
    queue, package_uploads
):
    from pathlib import Path

    post_package(b"PK one")
    post_package(b"PK two")
    assert queue.empty_jobs_queue("pending")

    post_package(b"PK three")

    [job] = pending(queue)
    assert spooled(package_uploads) == [Path(job.kwargs["package_path"])]


def test_the_next_upload_keeps_the_packages_of_jobs_waiting_or_running(
    queue, package_uploads
):
    post_package(b"PK running")
    assert queue._reserve_next_job() is not None
    post_package(b"PK waiting")

    post_package(b"PK third")

    assert len(queue.jobs_running_queue) == 1 and len(pending(queue)) == 2
    assert [spool.read_bytes() for spool in spooled(package_uploads)].count(
        b"PK running"
    ) == 1
    assert len(spooled(package_uploads)) == 3


def test_a_package_still_being_uploaded_is_never_taken_for_an_abandoned_one(
    queue, package_uploads
):
    # No job has been queued for it yet: its upload is still being copied in.
    package_uploads.mkdir(parents=True)
    in_progress = package_uploads / "package-in-progress.zip"
    in_progress.write_bytes(b"PK partial")

    post_package(b"PK other")

    assert in_progress.read_bytes() == b"PK partial"


def test_leftover_spooled_packages_are_discarded_at_startup(
    package_uploads, monkeypatch
):
    from provider_hub.startup import start_after_migrations

    monkeypatch.setenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", "true")
    monkeypatch.setattr("app.config.write_config", lambda: True)
    monkeypatch.setattr(
        "provider_hub.registry.settings_cleanup_plan",
        lambda _existing, enabled, disabled, *_: (enabled, disabled, []),
    )
    package_uploads.mkdir(parents=True)
    (package_uploads / "package-left.zip").write_bytes(b"PK left behind")
    (package_uploads / "package-other.zip").write_bytes(b"PK another")

    # Pending jobs never survive a restart, so this startup sweep owns these files.
    assert start_after_migrations()
    assert spooled(package_uploads) == []


def test_the_startup_sweep_tolerates_a_missing_spool(package_uploads):
    from provider_hub import service

    service.discard_local_package_uploads()

    assert spooled(package_uploads) == []


# ---------------------------------------------------------------------------
# Gap 8: sports manual download
# ---------------------------------------------------------------------------


def test_the_sports_download_is_queued_the_way_the_library_one_is(queue):
    from sportarr import manual_jobs

    job_id = manual_jobs.sports_manually_download_subtitle(
        61, {"subtitle": "cached"}, 1
    )

    [job] = pending(queue)
    assert job.job_id == job_id
    assert job.job_name == "Manually downloading Subtitles"
    assert (job.module, job.func) == (
        "sportarr.manual_jobs",
        "sports_manually_download_subtitle",
    )
    assert job.kwargs["event_id"] == 61 and job.kwargs["arr_instance_id"] == 1


def test_a_failed_sports_download_fails_its_job_with_the_reason(queue, monkeypatch):
    from sportarr import manual_jobs
    from sportarr import subtitles as sports_subtitles

    monkeypatch.setattr(
        manual_jobs,
        "database",
        SimpleNamespace(get=lambda *a, **k: SimpleNamespace(title="Final")),
    )
    monkeypatch.setattr(manual_jobs, "event_stream", lambda **kwargs: None)

    def throttled(*args, **kwargs):
        raise OSError("All providers are throttled")

    monkeypatch.setattr(sports_subtitles, "manual_download_sports", throttled)
    manual_jobs.sports_manually_download_subtitle(61, {"subtitle": "cached"}, 1)
    job = run_next(queue)

    assert job["status"] == "failed"
    assert job["job_name"] == "Failed to download Subtitles for Final"
    assert job["error"]["message"] == "All providers are throttled"


def test_a_sports_download_that_publishes_completes(queue, monkeypatch):
    from sportarr import library, manual_jobs
    from sportarr import subtitles as sports_subtitles

    monkeypatch.setattr(
        manual_jobs,
        "database",
        SimpleNamespace(get=lambda *a, **k: SimpleNamespace(title="Final")),
    )
    events = []
    monkeypatch.setattr(
        manual_jobs, "event_stream", lambda **kwargs: events.append(kwargs)
    )
    monkeypatch.setattr(
        sports_subtitles,
        "manual_download_sports",
        lambda *args, **kwargs: SimpleNamespace(publication={"published": True}),
    )
    monkeypatch.setattr(library, "get_event", lambda *args: {"id": 61})
    manual_jobs.sports_manually_download_subtitle(61, {"subtitle": "cached"}, 1)
    job = run_next(queue)

    assert job["status"] == "completed"
    assert job["job_name"] == "Manually downloaded Subtitles for Final"
    assert job["job_returned_value"] == {
        "event": {"id": 61},
        "publication": {"published": True},
    }
    assert {"type": "sports", "action": "update", "payload": 61} in events


def test_stop_reaches_a_running_sports_download(queue, monkeypatch):
    """The job never handed the download a cancel signal, so Stop only set a
    flag nothing read and the download went on to publish."""
    from sportarr import manual_jobs, workflows
    from sportarr import subtitles as sports_subtitles
    from sportarr.connection import check_cancelled

    monkeypatch.setattr(
        manual_jobs,
        "database",
        SimpleNamespace(get=lambda *a, **k: SimpleNamespace(title="Final")),
    )
    monkeypatch.setattr(manual_jobs, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(workflows, "jobs_queue", queue)

    def download(event_id, candidate, arr_instance_id=None, *, cancel=None):
        # Stop is pressed while the provider download runs, and the download
        # checks for it the way validate_candidate and get_video do.
        [running] = queue.jobs_running_queue
        queue.cancel_running_job(running.job_id)
        check_cancelled(cancel)
        return SimpleNamespace(publication={"published": True})

    monkeypatch.setattr(sports_subtitles, "manual_download_sports", download)
    manual_jobs.sports_manually_download_subtitle(61, {"subtitle": "cached"}, 1)
    job = run_next(queue)

    assert job["status"] == "cancelled"
    assert job["progress_message"] == "Cancelled by user"
    assert job["job_name"] == "Manually downloading Subtitles for Final"
    assert job["job_returned_value"] is None


def test_a_sports_download_published_with_warnings_says_so_on_its_job(
    queue, monkeypatch
):
    from sportarr import library, manual_jobs
    from sportarr import subtitles as sports_subtitles

    monkeypatch.setattr(
        manual_jobs,
        "database",
        SimpleNamespace(get=lambda *a, **k: SimpleNamespace(title="Final")),
    )
    monkeypatch.setattr(manual_jobs, "event_stream", lambda **kwargs: None)
    warning = "Subtitle published; index did not complete. Index refresh failed; no refresh queued."
    monkeypatch.setattr(
        sports_subtitles,
        "manual_download_sports",
        lambda *args, **kwargs: SimpleNamespace(
            publication={
                "published": True,
                "status": "published_with_warnings",
                "message": warning,
            }
        ),
    )
    monkeypatch.setattr(library, "get_event", lambda *args: {"id": 61})
    manual_jobs.sports_manually_download_subtitle(61, {"subtitle": "cached"}, 1)
    job = run_next(queue)

    assert job["status"] == "completed"
    assert job["job_name"] == "Downloaded Subtitles with warnings for Final"
    assert job["progress_message"] == warning


# ---------------------------------------------------------------------------
# Job origin: who started the work
# ---------------------------------------------------------------------------


def test_an_authenticated_request_marks_its_jobs_but_a_webhook_does_not(monkeypatch):
    # The queue records who started a job from the thread that enqueues it,
    # so the request itself has to mark its own thread before the handler
    # queues anything. A webhook is a media server's machine call, not a
    # user's, so it stays unmarked and the jobs it triggers stay routine.
    from flask import Flask

    from api.utils import authenticate
    from app import activity

    seen = []

    @authenticate
    def handler():
        seen.append(activity.current_job_origin())
        return "done"

    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    app = Flask(__name__)
    with app.test_request_context(
        "/api/system/jobs", headers={"X-API-KEY": "test-key"}
    ):
        assert handler() == "done"
    with app.test_request_context(
        "/api/webhooks/sonarr", headers={"X-API-KEY": "test-key"}
    ):
        assert handler() == "done"
    assert seen == ["user", None]


def test_run_now_records_the_press_the_user_made(monkeypatch):
    # Run Now runs the task through the scheduler's pool like every routine
    # run, so the mark taken here is the only thing that tells the pool the
    # next execution of the task is the user's own.
    from types import SimpleNamespace

    from flask import Flask

    from api import api_bp
    from api.system import tasks as system_tasks
    from app import activity

    pressed = []
    monkeypatch.setattr(
        system_tasks,
        "scheduler",
        SimpleNamespace(execute_job_now=lambda taskid: pressed.append(taskid)),
    )
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    response = app.test_client().post(
        "/api/system/tasks",
        headers={"X-API-KEY": "test-key"},
        data={"taskid": "wanted_search_missing_subtitles_series"},
    )

    assert response.status_code == 204
    assert pressed == ["wanted_search_missing_subtitles_series"]
    assert activity.take_user_run("wanted_search_missing_subtitles_series") is True


def test_the_signalr_reconnect_presses_do_not_mark_their_runs_as_a_user(monkeypatch):
    # The SignalR clients press execute_job_now on every (re)connect for
    # their live syncs, so that path records no mark: those runs stay
    # routine, and only the Tasks page's Run Now announces.
    from types import SimpleNamespace

    from app import activity
    from app.scheduler import scheduler

    pressed = []
    monkeypatch.setattr(
        scheduler,
        "aps_scheduler",
        SimpleNamespace(modify_job=lambda taskid, **rest: pressed.append(taskid)),
    )

    scheduler.execute_job_now(taskid="update_series_1")

    assert pressed == ["update_series_1"]
    assert activity.take_user_run("update_series_1") is False


def test_a_failed_run_now_press_leaves_no_mark_behind(monkeypatch):
    # A task id the scheduler never registered fails the press, so the mark
    # goes with it: a later periodic run never announces as the user's own.
    from types import SimpleNamespace

    from apscheduler.jobstores.base import JobLookupError
    from flask import Flask

    from api import api_bp
    from app import activity
    from app.scheduler import scheduler

    def refuse(taskid, **rest):
        raise JobLookupError(taskid)

    monkeypatch.setattr(scheduler, "aps_scheduler", SimpleNamespace(modify_job=refuse))
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    response = app.test_client().post(
        "/api/system/tasks",
        headers={"X-API-KEY": "test-key"},
        data={"taskid": "no_such_task"},
    )

    assert response.status_code == 500
    assert activity.take_user_run("no_such_task") is False


def test_the_queue_records_a_job_the_user_started(queue, mod_job):
    mods, subtitle = mod_job
    from app import activity

    with activity.user_action():
        mods.apply_subtitle_mods(
            "en",
            str(subtitle),
            ["remove_HI"],
            str(subtitle.parent / "Movie.mkv"),
            media_type="movie",
            media_id=5,
            arr_instance_id=2,
        )

    [job] = pending(queue)
    assert job.origin == "user"


def test_the_queue_records_a_job_a_scheduled_task_started(queue, mod_job):
    mods, subtitle = mod_job
    from app import activity

    with activity.scheduler_run("wanted_search_missing_subtitles_series"):
        mods.apply_subtitle_mods(
            "en",
            str(subtitle),
            ["remove_HI"],
            str(subtitle.parent / "Movie.mkv"),
            media_type="movie",
            media_id=5,
            arr_instance_id=2,
        )

    [job] = pending(queue)
    assert job.origin == "scheduled"


def test_the_queue_leaves_a_job_unattributed_when_nothing_knows(queue, mod_job):
    mods, subtitle = mod_job

    mods.apply_subtitle_mods(
        "en",
        str(subtitle),
        ["remove_HI"],
        str(subtitle.parent / "Movie.mkv"),
        media_type="movie",
        media_id=5,
        arr_instance_id=2,
    )

    [job] = pending(queue)
    assert job.origin is None


def test_force_starting_a_pending_job_makes_its_outcome_the_users(
    monkeypatch, queue, mod_job
):
    # Force Start runs a job that was already queued by whoever scheduled
    # it, so its origin is not written at creation: the API serving the
    # press says the user chose this start, and the outcome is theirs to
    # hear. Internal force starts leave the origin as it was.
    mods, subtitle = mod_job
    from flask import Flask

    from api import api_bp
    from api.system import jobs as system_jobs
    from app import activity

    with activity.scheduler_run("wanted_search_missing_subtitles_series"):
        mods.apply_subtitle_mods(
            "en",
            str(subtitle),
            ["remove_HI"],
            str(subtitle.parent / "Movie.mkv"),
            media_type="movie",
            media_id=5,
            arr_instance_id=2,
        )

    [job] = pending(queue)
    assert job.origin == "scheduled"

    # The api package was imported by earlier tests before this queue existed,
    # so its reference is pointed at this test's own queue by hand.
    monkeypatch.setattr(system_jobs, "jobs_queue", queue)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    response = app.test_client().post(
        "/api/system/jobs",
        headers={"X-API-KEY": "test-key"},
        data={"id": job.job_id, "action": "force_start"},
    )

    assert response.status_code == 204
    assert queue.list_jobs_from_queue(job_id=job.job_id)[0]["origin"] == "user"


def test_the_recalculation_job_carries_on_past_a_failure_and_names_everything_that_failed(
    recalculation, monkeypatch
):
    from subtitles.indexer import movies as movies_indexer
    from subtitles.indexer import series as series_indexer

    missing_refresh, calls = recalculation
    events = []
    monkeypatch.setattr(
        missing_refresh, "event_stream", lambda **kwargs: events.append(kwargs)
    )

    class Rows:
        def all(self):
            return []

    monkeypatch.setattr(
        "app.database.database", SimpleNamespace(execute=lambda statement: Rows())
    )

    def failing_for_four(cancel=None, no=None, **kwargs):
        if no == 4:
            raise RuntimeError("database is locked")
        calls.append(("series", {"no": no}))

    monkeypatch.setattr(series_indexer, "list_missing_subtitles", failing_for_four)
    monkeypatch.setattr(
        movies_indexer,
        "list_missing_subtitles_movies",
        lambda cancel=None, **kwargs: (_ for _ in ()).throw(RuntimeError("no disk")),
    )

    missing_refresh.queue_missing_subtitles_recalculation(
        series=[(4, None), (5, None)], movies=[(8, None)]
    )
    job = run_next(missing_refresh.jobs_queue)

    assert job["status"] == "failed"
    assert job["error"]["message"] == (
        "Recalculating missing subtitles failed for series 4 (database is locked), "
        "movie 8 (no disk)"
    )
    # The series after the failing one was still recalculated, and announced.
    assert ("series", {"no": 5}) in calls
    assert {"type": "series", "payload": 5} in events
    assert {"type": "series", "payload": 4} not in events


def test_stop_ends_a_recalculation_between_items_instead_of_after_the_whole_pass(
    recalculation, monkeypatch
):
    from subtitles.indexer import series as series_indexer

    missing_refresh, _ = recalculation
    cancelled = []

    def walks(cancel=None, **kwargs):
        # The pass walks its items and asks the job before each one.
        for item in range(5):
            if item == 2:
                missing_refresh.jobs_queue.cancel_running_job(
                    missing_refresh.jobs_queue.jobs_running_queue[0].job_id
                )
            cancel()
            cancelled.append(item)

    monkeypatch.setattr(series_indexer, "list_missing_subtitles", walks)
    missing_refresh.queue_missing_subtitles_recalculation()
    job = run_next(missing_refresh.jobs_queue)

    assert job["status"] == "cancelled"
    assert cancelled == [0, 1]


def test_stop_ends_a_series_scan_between_episodes(queue, monkeypatch):
    from subtitles.indexer import series as module

    scanned = []
    episodes = [
        SimpleNamespace(path=f"/tv/e{n}.mkv", arr_instance_id=None) for n in range(4)
    ]

    class Rows:
        def all(self):
            return episodes

        def first(self):
            return SimpleNamespace(title="Dark")

    monkeypatch.setattr(
        module, "database", SimpleNamespace(execute=lambda statement: Rows())
    )
    monkeypatch.setattr(
        module,
        "path_mappings",
        SimpleNamespace(path_replace_instance=lambda path, owner, kind: path),
    )
    monkeypatch.setattr(module, "event_stream", lambda **kwargs: None)

    def store(path, mapped, **kwargs):
        scanned.append(path)
        if len(scanned) == 2:
            queue.cancel_running_job(queue.jobs_running_queue[0].job_id)

    monkeypatch.setattr(module, "store_subtitles", store)
    monkeypatch.setattr(module, "SyncOutputOwnerIndex", lambda: None)

    module.series_scan_disk(7)
    job = run_next(queue)

    assert job["status"] == "cancelled"
    assert scanned == ["/tv/e0.mkv", "/tv/e1.mkv"]


def test_plugin_install_job_reports_determinate_step_progress(queue, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import service

    seen_progress = []

    def fake_install(*_args, checkpoint=None, **_kwargs):
        assert checkpoint is not None
        checkpoint("Downloading plugin")
        running = queue.jobs_running_queue[0]
        seen_progress.append(
            (
                running.is_progress,
                running.progress_value,
                running.progress_max,
                running.progress_message,
            )
        )
        checkpoint("Installing dependencies")
        seen_progress.append(
            (
                running.is_progress,
                running.progress_value,
                running.progress_max,
                running.progress_message,
            )
        )
        return {"provider_id": "examplehub", "active_version": "1.0.0"}

    monkeypatch.setattr(service, "install_catalog_entry", fake_install)
    job_id = hub_jobs.queue_install(*EXAMPLE_ENTRY)
    [queued] = pending(queue)
    assert queued.job_id == job_id
    assert queued.is_progress is True
    assert queued.progress_max == hub_jobs._INSTALL_STEPS

    done = run_next(queue)
    assert done["status"] == "completed"
    assert done["progress_value"] == done["progress_max"]
    assert seen_progress == [
        (True, 1, hub_jobs._INSTALL_STEPS, "Downloading plugin"),
        (True, 2, hub_jobs._INSTALL_STEPS, "Installing dependencies"),
    ]


def test_prepare_service_job_tracks_pull_progress_and_cancels(queue, monkeypatch):
    from provider_hub import jobs as hub_jobs
    from provider_hub import managed_services

    monkeypatch.setattr(hub_jobs, "_PREPARE_POLL_INTERVAL", 0.0)
    prepare_calls = []
    states = iter(
        [
            {
                "id": "whisper_gpu_cuda",
                "ready": False,
                "prepare": {
                    "phase": "pulling",
                    "percent": 40,
                    "message": "Pulling layer 2/5",
                },
            },
            {
                "id": "whisper_gpu_cuda",
                "ready": True,
                "prepare": {
                    "phase": "ready",
                    "percent": 100,
                    "message": "Container is running and healthy.",
                },
            },
        ]
    )
    monkeypatch.setattr(
        managed_services,
        "prepare_managed_service",
        lambda sid: prepare_calls.append(sid) or next(states),
    )
    monkeypatch.setattr(
        managed_services,
        "get_managed_service_status",
        lambda _sid, include_image_inspect=False: next(states),
    )

    job_id = hub_jobs.queue_prepare_service("whisper_gpu_cuda", name="Whisper GPU")
    done = run_next(queue)
    assert done["job_id"] == job_id
    assert done["status"] == "completed"
    assert done["is_progress"] is True
    assert done["progress_value"] == 100
    assert done["progress_max"] == 100
    assert "healthy" in done["progress_message"]
    assert prepare_calls == []

    # A prepare that already failed before the Jobs worker picked it up reports the error
    # directly without silently retrying prepare_managed_service.
    monkeypatch.setattr(
        managed_services,
        "get_managed_service_status",
        lambda _sid, include_image_inspect=False: {
            "id": "whisper_gpu_cuda",
            "ready": False,
            "prepare": {
                "phase": "error",
                "percent": None,
                "message": "Service setup failed.",
                "error": "NVIDIA runtime missing",
            },
        },
    )
    hub_jobs.queue_prepare_service("whisper_gpu_cuda", name="Whisper GPU")
    failed = run_next(queue)
    assert failed["status"] == "failed"
    assert "NVIDIA runtime missing" in failed["error"]["message"]
    assert prepare_calls == []

    # Stopping the job cancels the underlying managed service prepare.
    cancelled_ids = []
    poll_count = [0]

    def poll_and_stop(_sid, include_image_inspect=False):
        poll_count[0] += 1
        if poll_count[0] > 1:
            queue.cancel_running_job(queue.jobs_running_queue[0].job_id)
        return {
            "id": "whisper_gpu_cuda",
            "ready": False,
            "prepare": {"phase": "pulling", "percent": 20, "message": "Pulling image"},
        }

    monkeypatch.setattr(managed_services, "get_managed_service_status", poll_and_stop)
    monkeypatch.setattr(
        managed_services,
        "invalidate_managed_service_prepare",
        lambda sid, cancel=False: cancelled_ids.append((sid, cancel)),
    )

    hub_jobs.queue_prepare_service("whisper_gpu_cuda", name="Whisper GPU")
    stopped = run_next(queue)
    assert stopped["status"] == "cancelled"
    assert cancelled_ids == [("whisper_gpu_cuda", True)]

    # Removing or clearing a pending prepare job before it starts also cancels the underlying prepare.
    cancelled_ids.clear()
    pending_id = hub_jobs.queue_prepare_service("whisper_gpu_cuda", name="Whisper GPU")
    assert queue.remove_job_from_pending_queue(pending_id) is True
    assert cancelled_ids == [("whisper_gpu_cuda", True)]

    cancelled_ids.clear()
    hub_jobs.queue_prepare_service("whisper_gpu_cuda", name="Whisper GPU")
    assert queue.empty_jobs_queue("pending") is True
    assert cancelled_ids == [("whisper_gpu_cuda", True)]


def test_async_heavy_plugin_action_queues_job_with_progress_and_result(
    queue, monkeypatch
):
    from flask_restx import Api
    from api.plugins.plugins import api_ns_plugins
    from provider_hub import plugin_host
    from provider_hub import settings_schema as schema

    fake_action = schema.ActionSpec(
        id="download_model",
        op="download_model",
        label="Download Model",
        heavy=True,
        network=True,
    )
    fake_ctx = SimpleNamespace(plugin_id="whisper", name="WhisperAI")

    monkeypatch.setattr(
        plugin_host,
        "prepare_plugin_action_job",
        lambda pid, aid, payload: (fake_ctx, fake_action),
    )

    seen_payloads = []

    def fake_run(pid, aid, payload=None, *, on_progress=None, cancel_check=None):
        assert pid == "whisper" and aid == "download_model"
        seen_payloads.append(payload)
        assert on_progress is not None and cancel_check is not None
        on_progress({"percent": 55, "message": "Downloading large-v3-turbo (55%)"})
        return {
            "ok": True,
            "value": "large-v3-turbo",
            "message": "Model ready",
            "size_bytes": 512,
        }

    monkeypatch.setattr(plugin_host, "run_plugin_action", fake_run)

    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(api_ns_plugins, "/api/")
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    resp = app.test_client().post(
        "/api/plugins/whisper/actions/download_model",
        headers={"X-API-KEY": "test-key"},
        json={
            "async": True,
            "field": "model",
            "value": "large-v3-turbo",
            "config": {},
            "secrets": {"hf_token": "hf_ephemeral_test_value"},
        },
    )
    assert resp.status_code == 202
    body = resp.get_json()["data"]
    assert body["queued"] is True
    job_id = body["job_id"]
    # A duplicate click with the same draft secrets deduplicates onto the existing pending job.
    resp_dup = app.test_client().post(
        "/api/plugins/whisper/actions/download_model",
        headers={"X-API-KEY": "test-key"},
        json={
            "async": True,
            "field": "model",
            "value": "large-v3-turbo",
            "config": {},
            "secrets": {"hf_token": "hf_ephemeral_test_value"},
        },
    )
    assert resp_dup.status_code == 202
    assert resp_dup.get_json()["data"]["job_id"] == job_id
    [queued] = pending(queue)
    assert queued.job_id == job_id
    assert queued.is_progress is True
    assert queued.job_name == "WhisperAI: Download Model (large-v3-turbo)"
    assert "hf_ephemeral_test_value" not in json.dumps(queued.kwargs)

    done = run_next(queue)
    assert done["status"] == "completed"
    assert done["progress_value"] == 100
    assert done["progress_message"] == "Model ready"
    assert seen_payloads[-1]["secrets"] == {"hf_token": "hf_ephemeral_test_value"}
    published = queue.get_job_result(job_id)
    assert published["result"]["value"] == "large-v3-turbo"
    assert published["result"]["size_bytes"] == 512
