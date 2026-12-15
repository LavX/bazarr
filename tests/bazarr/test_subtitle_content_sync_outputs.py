# coding=utf-8

import importlib
import os
import sys
from datetime import datetime
from types import SimpleNamespace

from flask import Flask
import pytest

import app.database  # noqa: F401


def _real_module(module_name):
    module = sys.modules.get(module_name)
    if module is not None and not getattr(module, "__file__", None):
        sys.modules.pop(module_name, None)
    return importlib.import_module(module_name)


def test_sync_modifier_language_code_is_valid():
    content = _real_module("api.subtitles.content")

    assert content._is_valid_language_code("hu:sync-ffsubsync")
    assert content._is_valid_language_code("hu:hi:sync-ffsubsync")
    assert content._is_valid_language_code("hu:forced:sync-alass")
    assert content._is_valid_language_code("pt-BR:sync-autosubsync")
    assert content._is_valid_language_code("eng:sync-alass")


def test_resolve_movie_subtitle_path_scopes_by_arr_instance(
    schema_session, tmp_path, monkeypatch
):
    content = _real_module("api.subtitles.content")
    from app.database import TableMovies

    default_dir = tmp_path / "default"
    alt_dir = tmp_path / "alt"
    default_dir.mkdir()
    alt_dir.mkdir()
    default_video = default_dir / "Movie.mkv"
    alt_video = alt_dir / "Movie.mkv"
    default_subtitle = default_dir / "Movie.en.srt"
    alt_subtitle = alt_dir / "Movie.en.srt"
    default_video.write_text("", encoding="utf-8")
    alt_video.write_text("", encoding="utf-8")
    default_subtitle.write_text("default", encoding="utf-8")
    alt_subtitle.write_text("alt", encoding="utf-8")

    schema_session.add_all(
        [
            TableMovies(
                id=10,
                arr_instance_id=1,
                radarrId=50,
                path=str(default_video),
                title="Default Movie",
                tmdbId="100",
                subtitles=str([["en", str(default_subtitle)]]),
            ),
            TableMovies(
                id=20,
                arr_instance_id=2,
                radarrId=50,
                path=str(alt_video),
                title="Alt Movie",
                tmdbId="200",
                subtitles=str([["en", str(alt_subtitle)]]),
            ),
        ]
    )
    schema_session.flush()

    monkeypatch.setattr(content, "database", schema_session)
    monkeypatch.setattr(
        content.path_mappings, "path_replace_movie", lambda value: value
    )

    subtitle_path, metadata = content.resolve_subtitle_path(
        media_type="movie",
        media_id=50,
        language_code="en",
        arr_instance_id=2,
    )

    assert subtitle_path == str(alt_subtitle)
    assert metadata["mediaId"] == 20
    assert metadata["mediaUpstreamId"] == 50
    assert metadata["arrInstanceId"] == 2


def test_resolve_episode_subtitle_path_scopes_by_arr_instance(
    schema_session, tmp_path, monkeypatch
):
    content = _real_module("api.subtitles.content")
    from app.database import TableEpisodes, TableShows

    default_dir = tmp_path / "default-show"
    alt_dir = tmp_path / "alt-show"
    default_dir.mkdir()
    alt_dir.mkdir()
    default_video = default_dir / "Show.S01E01.mkv"
    alt_video = alt_dir / "Show.S01E01.mkv"
    default_subtitle = default_dir / "Show.S01E01.en.srt"
    alt_subtitle = alt_dir / "Show.S01E01.en.srt"
    default_video.write_text("", encoding="utf-8")
    alt_video.write_text("", encoding="utf-8")
    default_subtitle.write_text("default", encoding="utf-8")
    alt_subtitle.write_text("alt", encoding="utf-8")

    schema_session.add_all(
        [
            TableShows(
                id=100,
                arr_instance_id=1,
                sonarrSeriesId=70,
                path=str(default_dir),
                title="Default Show",
                tags="[]",
            ),
            TableShows(
                id=200,
                arr_instance_id=2,
                sonarrSeriesId=70,
                path=str(alt_dir),
                title="Alt Show",
                tags="[]",
            ),
        ]
    )
    schema_session.flush()
    schema_session.add_all(
        [
            TableEpisodes(
                id=101,
                series_id=100,
                arr_instance_id=1,
                sonarrSeriesId=70,
                sonarrEpisodeId=80,
                path=str(default_video),
                title="Pilot",
                season=1,
                episode=1,
                monitored="True",
                subtitles=str([["en", str(default_subtitle)]]),
            ),
            TableEpisodes(
                id=201,
                series_id=200,
                arr_instance_id=2,
                sonarrSeriesId=70,
                sonarrEpisodeId=80,
                path=str(alt_video),
                title="Pilot",
                season=1,
                episode=1,
                monitored="True",
                subtitles=str([["en", str(alt_subtitle)]]),
            ),
        ]
    )
    schema_session.flush()

    monkeypatch.setattr(content, "database", schema_session)
    monkeypatch.setattr(content.path_mappings, "path_replace", lambda value: value)

    subtitle_path, metadata = content.resolve_subtitle_path(
        media_type="episode",
        media_id=80,
        language_code="en",
        arr_instance_id=2,
    )

    assert subtitle_path == str(alt_subtitle)
    assert metadata["mediaId"] == 200
    assert metadata["mediaUpstreamId"] == 70
    assert metadata["episodeId"] == 201
    assert metadata["episodeUpstreamId"] == 80
    assert metadata["arrInstanceId"] == 2


def test_promote_sync_output_overwrites_target_atomically(tmp_path, monkeypatch):
    content = _real_module("api.subtitles.content")

    original = tmp_path / "Movie.hu.srt"
    generated = tmp_path / "Movie.hu.ffsubsync.srt"
    original.write_text("original subtitle", encoding="utf-8")
    generated.write_text("synced subtitle", encoding="utf-8")

    metadata = {"mediaPath": "/movies/Movie.mkv", "mediaId": 1203}

    def fake_resolve(media_type, media_id, language_code, arr_instance_id=None):
        if language_code == "hu":
            return str(original), metadata
        if language_code == "hu:sync-ffsubsync":
            return str(generated), metadata
        raise AssertionError(language_code)

    store_calls = []
    events = []
    history_calls = []
    monkeypatch.setattr(content, "resolve_subtitle_path", fake_resolve)
    monkeypatch.setattr(
        content, "language_from_alpha2", lambda value: {"hu": "Hungarian"}[value]
    )
    monkeypatch.setattr(
        content.path_mappings, "path_replace_movie", lambda value: value
    )
    monkeypatch.setattr(
        content,
        "store_subtitles_movie",
        lambda *args, **kwargs: store_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(
        content,
        "history_log_movie",
        lambda *args, **kwargs: history_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(content, "event_stream", lambda **kwargs: events.append(kwargs))

    response, status_code = content.promote_sync_subtitle(
        media_type="movie",
        media_id=1203,
        target_language="hu",
        source_language="hu:sync-ffsubsync",
    )

    assert status_code == 200
    assert response["sourceLanguage"] == "hu:sync-ffsubsync"
    assert response["targetLanguage"] == "hu"
    assert original.read_text(encoding="utf-8") == "synced subtitle"
    assert store_calls == [
        (
            (metadata["mediaPath"], metadata["mediaPath"]),
            {"use_cache": False, "arr_instance_id": metadata.get("arrInstanceId")},
        )
    ]
    assert history_calls[0][1]["action"] == 5
    assert history_calls[0][1]["radarr_id"] == 1203
    assert history_calls[0][1]["result"].subs_path == str(original)
    assert "ffsubsync" in history_calls[0][1]["result"].message
    assert events == [{"type": "movie", "payload": 1203}]


@pytest.mark.parametrize("media_type", ["movie", "episode"])
@pytest.mark.parametrize("failure", ["index", "event", "history"])
def test_promotion_preserves_confirmation_and_refresh_attempts_on_failure(
    schema_session, tmp_path, monkeypatch, media_type, failure
):
    from app.database import TableHistory, TableHistoryMovie, select
    from radarr import history as movie_history
    from sonarr import history as episode_history

    content = _real_module("api.subtitles.content")
    video = tmp_path / "Video.mkv"
    original = tmp_path / "Video.en.srt"
    generated = tmp_path / "Video.en.alass.srt"
    video.touch()
    original.write_text("original subtitle")
    generated.write_text("selected subtitle")
    metadata = {
        "mediaPath": str(video),
        "mediaId": 10,
        "mediaUpstreamId": 20,
        "episodeId": 30,
        "episodeUpstreamId": 40,
        "arrInstanceId": 7,
    }
    media_id = 40 if media_type == "episode" else 20
    table = TableHistory if media_type == "episode" else TableHistoryMovie
    refreshed = []

    monkeypatch.setattr(
        content,
        "resolve_subtitle_path",
        lambda kind, item_id, lang, **kw: (
            str(generated if ":sync-" in lang else original),
            metadata,
        ),
    )
    monkeypatch.setattr(content, "database", schema_session)
    for module in (movie_history, episode_history):
        monkeypatch.setattr(module, "database", schema_session)
        monkeypatch.setattr(module, "event_stream", lambda **kw: None)
    for name in ("path_replace_reverse", "path_replace_reverse_movie"):
        monkeypatch.setattr(content.path_mappings, name, lambda path: path)
    monkeypatch.setattr(
        content.path_mappings, "path_replace_instance", lambda path, *a: path
    )
    monkeypatch.setattr(content, "_active_sync_job_for_path", lambda path: None)

    def refresh_step(step):
        refreshed.append(step)
        if step == failure:
            raise RuntimeError("controlled refresh failure")

    for name in ("store_subtitles", "store_subtitles_movie"):
        monkeypatch.setattr(content, name, lambda *a, **kw: refresh_step("index"))
    monkeypatch.setattr(content, "event_stream", lambda **kw: refresh_step("event"))
    if failure == "history":
        execute = schema_session.execute

        def fail_history_insert(statement, *args, **kwargs):
            if getattr(statement, "is_insert", False):
                raise RuntimeError("controlled refresh failure")
            return execute(statement, *args, **kwargs)

        monkeypatch.setattr(schema_session, "execute", fail_history_insert)

    if failure == "history":
        # History is written in a finally and is the confirmation itself, so
        # losing it is a real failure and still propagates.
        with pytest.raises(RuntimeError, match="controlled refresh failure"):
            content.promote_sync_subtitle(
                media_type, media_id, "en", "en:sync-alass", arr_instance_id=7
            )
    else:
        # A reindex or an event-stream fault must not undo a publication that
        # completed: the bytes are on disk and the action-5 row is written, so
        # raising answered 500 for a promotion that succeeded, and the retry
        # then came back 409 against the file this request had just written.
        body, code = content.promote_sync_subtitle(
            media_type, media_id, "en", "en:sync-alass", arr_instance_id=7
        )
        assert code == 200
        assert body["targetPath"] == str(original)
        assert failure in refreshed, "the refresh step was not even attempted"

    assert original.read_text() == "selected subtitle"
    rows = schema_session.execute(select(table)).scalars().all()
    if failure == "history":
        assert refreshed == (
            ["index", "event", "event"]
            if media_type == "episode"
            else ["index", "event"]
        )
        assert rows == []
        return
    assert len(rows) == 1, "a completed publication lost its action-5 confirmation"
    assert (rows[0].action, rows[0].arr_instance_id, rows[0].subtitles_path) == (
        5,
        7,
        str(original),
    )
    status, code = content.get_subtitle_sync_status(
        media_type, media_id, "en", arr_instance_id=7
    )
    assert code == 200
    assert status["confirmed"] is True


def test_promote_sync_output_rejects_different_base_language(monkeypatch):
    content = _real_module("api.subtitles.content")

    def fail_resolve(*args, **kwargs):
        raise AssertionError("path resolution should not run")

    monkeypatch.setattr(content, "resolve_subtitle_path", fail_resolve)

    response, status_code = content.promote_sync_subtitle(
        media_type="movie",
        media_id=1203,
        target_language="hu",
        source_language="en:sync-ffsubsync",
    )

    assert status_code == 400
    assert response == "Source and target languages do not match"


def test_postprocess_preserves_sync_language_modifier(monkeypatch):
    utils = _real_module("api.utils")

    monkeypatch.setattr(utils.path_mappings, "path_replace_movie", lambda value: value)
    monkeypatch.setattr(
        utils,
        "language_from_alpha2",
        lambda value: {"hu": "Hungarian"}[value],
    )
    monkeypatch.setattr(utils, "alpha3_from_alpha2", lambda value: {"hu": "hun"}[value])

    item = utils.postprocess(
        {
            "radarrId": 1203,
            "title": "Movie",
            "subtitles": "[['hu:sync-ffsubsync', '/movies/Movie.hu.ffsubsync.srt', 128]]",
        }
    )

    assert item["subtitles"] == [
        {
            "path": "/movies/Movie.hu.ffsubsync.srt",
            "name": "Hungarian",
            "code2": "hu",
            "code3": "hun",
            "language": "hu:sync-ffsubsync",
            "modifier": "sync-ffsubsync",
            "forced": False,
            "hi": False,
            "file_size": 128,
            "codec": None,
        }
    ]


def test_sync_status_marks_subtitle_unconfirmed_when_file_changed_after_sync(
    tmp_path, monkeypatch
):
    content = _real_module("api.subtitles.content")

    subtitle = tmp_path / "Movie.hu.srt"
    subtitle.write_text("edited subtitle", encoding="utf-8")
    modified_at = datetime(2026, 5, 27, 12, 0, 10).timestamp()
    os.utime(subtitle, (modified_at, modified_at))

    monkeypatch.setattr(
        content,
        "resolve_subtitle_path",
        lambda *args, **kwargs: (str(subtitle), {"mediaPath": "/movies/Movie.mkv"}),
    )
    monkeypatch.setattr(
        content,
        "_latest_sync_history_for_path",
        lambda *args, **kwargs: SimpleNamespace(
            timestamp=datetime(2026, 5, 27, 12, 0, 0)
        ),
    )

    response, status_code = content.get_subtitle_sync_status(
        media_type="movie",
        media_id=1203,
        language_code="hu",
    )

    assert status_code == 200
    assert response["synced"] is True
    assert response["confirmed"] is False
    assert response["editedAfterSync"] is True
    assert response["lastSyncTimestamp"] == "2026-05-27T12:00:00"


def test_sync_status_confirms_subtitle_when_sync_history_is_newer_than_file(
    tmp_path, monkeypatch
):
    content = _real_module("api.subtitles.content")

    subtitle = tmp_path / "Movie.hu.srt"
    subtitle.write_text("synced subtitle", encoding="utf-8")
    modified_at = datetime(2026, 5, 27, 12, 0, 0).timestamp()
    os.utime(subtitle, (modified_at, modified_at))

    monkeypatch.setattr(
        content,
        "resolve_subtitle_path",
        lambda *args, **kwargs: (str(subtitle), {"mediaPath": "/movies/Movie.mkv"}),
    )
    monkeypatch.setattr(
        content,
        "_latest_sync_history_for_path",
        lambda *args, **kwargs: SimpleNamespace(
            timestamp=datetime(2026, 5, 27, 12, 0, 10)
        ),
    )

    response, status_code = content.get_subtitle_sync_status(
        media_type="movie",
        media_id=1203,
        language_code="hu",
    )

    assert status_code == 200
    assert response["synced"] is True
    assert response["confirmed"] is True
    assert response["editedAfterSync"] is False


def test_sync_status_reports_running_job_as_unconfirmed(tmp_path, monkeypatch):
    content = _real_module("api.subtitles.content")

    subtitle = tmp_path / "Movie.hu.srt"
    subtitle.write_text("subtitle", encoding="utf-8")
    modified_at = datetime(2026, 5, 27, 12, 0, 0).timestamp()
    os.utime(subtitle, (modified_at, modified_at))

    monkeypatch.setattr(
        content,
        "resolve_subtitle_path",
        lambda *args, **kwargs: (str(subtitle), {"mediaPath": "/movies/Movie.mkv"}),
    )
    monkeypatch.setattr(
        content,
        "_latest_sync_history_for_path",
        lambda *args, **kwargs: SimpleNamespace(
            timestamp=datetime(2026, 5, 27, 12, 0, 10)
        ),
    )
    monkeypatch.setattr(
        content,
        "jobs_queue",
        SimpleNamespace(
            jobs_pending_queue=[],
            jobs_running_queue=[
                SimpleNamespace(
                    job_id=42,
                    status="running",
                    job_name=f"Syncing {subtitle}",
                    kwargs={"srt_path": str(subtitle)},
                )
            ],
        ),
    )

    response, status_code = content.get_subtitle_sync_status(
        media_type="movie",
        media_id=1203,
        language_code="hu",
    )

    assert status_code == 200
    assert response["jobStatus"] == "running"
    assert response["jobId"] == 42
    assert response["confirmed"] is False


def test_movie_subtitle_content_routes_pass_arr_instance_id(monkeypatch):
    content = _real_module("api.subtitles.content")
    app = Flask(__name__)
    calls = []

    def fake_get(media_type, media_id, language_code, arr_instance_id=None):
        calls.append(("get", media_type, media_id, language_code, arr_instance_id))
        return "ok-get", 200

    def fake_put(media_type, media_id, language_code, arr_instance_id=None):
        calls.append(("put", media_type, media_id, language_code, arr_instance_id))
        return "ok-put", 204

    def fake_promote(media_type, media_id, language_code, arr_instance_id=None):
        calls.append(("promote", media_type, media_id, language_code, arr_instance_id))
        return "ok-promote", 200

    def fake_status(media_type, media_id, language_code, arr_instance_id=None):
        calls.append(("status", media_type, media_id, language_code, arr_instance_id))
        return {"synced": True}, 200

    def fake_create(media_type, media_id, arr_instance_id=None):
        calls.append(("create", media_type, media_id, None, arr_instance_id))
        return "ok-create", 201

    monkeypatch.setattr(content, "_get_subtitle_content", fake_get)
    monkeypatch.setattr(content, "_save_subtitle_content", fake_put)
    monkeypatch.setattr(content, "_promote_sync_subtitle_content", fake_promote)
    monkeypatch.setattr(content, "get_subtitle_sync_status", fake_status)
    monkeypatch.setattr(content, "_create_subtitle", fake_create)

    with app.test_request_context(
        "/api/movies/50/subtitles/en/content?arr_instance_id=7"
    ):
        assert content.MovieSubtitleContent.get.__wrapped__(
            content.MovieSubtitleContent(), 50, "en"
        ) == ("ok-get", 200)
    with app.test_request_context(
        "/api/movies/50/subtitles/en/content?arr_instance_id=7", method="PUT"
    ):
        assert content.MovieSubtitleContent.put.__wrapped__(
            content.MovieSubtitleContent(), 50, "en"
        ) == ("ok-put", 204)
    with app.test_request_context(
        "/api/movies/50/subtitles/en/promote?arr_instance_id=7", method="POST"
    ):
        assert content.MovieSubtitlePromote.post.__wrapped__(
            content.MovieSubtitlePromote(), 50, "en"
        ) == ("ok-promote", 200)
    with app.test_request_context(
        "/api/movies/50/subtitles/en/sync-status?arr_instance_id=7"
    ):
        response = content.MovieSubtitleSyncStatus.get.__wrapped__(
            content.MovieSubtitleSyncStatus(), 50, "en"
        )
        assert response.get_json() == {"synced": True}
    with app.test_request_context(
        "/api/movies/50/subtitles?arr_instance_id=7", method="POST"
    ):
        assert content.MovieSubtitleCreate.post.__wrapped__(
            content.MovieSubtitleCreate(), 50
        ) == ("ok-create", 201)

    assert calls == [
        ("get", "movie", 50, "en", 7),
        ("put", "movie", 50, "en", 7),
        ("promote", "movie", 50, "en", 7),
        ("status", "movie", 50, "en", 7),
        ("create", "movie", 50, None, 7),
    ]


def _sync_rows_fixture(schema_session, monkeypatch, media, stored_paths):
    """A movie or an episode of instance 7 with one sync row per stored path, and
    a per-instance mapping that differs from the global one."""
    import utilities.path_mappings as mapping_module
    from utilities.path_mappings import path_mappings

    from app.database import (
        TableEpisodes,
        TableHistory,
        TableHistoryMovie,
        TableMovies,
        TableShows,
    )

    content = _real_module("api.subtitles.content")
    monkeypatch.setattr(content, "database", schema_session)
    monkeypatch.setattr(
        mapping_module,
        "_instance_path_mapping",
        lambda arr_instance_id, media_type: [["/remote", "/local"]],
    )
    monkeypatch.setattr(path_mappings, "path_mapping_movies", [["/global", "/local"]])
    monkeypatch.setattr(path_mappings, "path_mapping_series", [["/global", "/local"]])
    if media == "movie":
        schema_session.add(
            TableMovies(
                id=1,
                radarrId=30,
                arr_instance_id=7,
                title="m",
                path="/remote/m.mkv",
                tmdbId="1",
                monitored="True",
                subtitles="[]",
                tags="[]",
            )
        )
        schema_session.flush()
        rows = [
            TableHistoryMovie(
                id=index + 1,
                movie_id=1,
                radarrId=30,
                arr_instance_id=7,
                action=5,
                language="hu",
                description="sync",
                subtitles_path=path,
                video_path="/remote/m.mkv",
                timestamp=datetime(2026, 5, 27, 12, 0, index),
            )
            for index, path in enumerate(stored_paths)
        ]
    else:
        schema_session.add(
            TableShows(
                id=1,
                sonarrSeriesId=10,
                arr_instance_id=7,
                title="s",
                path="/remote",
                tags="[]",
                seriesType="standard",
                monitored="True",
            )
        )
        schema_session.flush()
        schema_session.add(
            TableEpisodes(
                id=1,
                series_id=1,
                sonarrSeriesId=10,
                sonarrEpisodeId=20,
                arr_instance_id=7,
                title="e",
                path="/remote/e.mkv",
                season=1,
                episode=1,
                subtitles="[]",
                monitored="True",
            )
        )
        schema_session.flush()
        rows = [
            TableHistory(
                id=index + 1,
                series_id=1,
                episode_id=1,
                sonarrSeriesId=10,
                sonarrEpisodeId=20,
                arr_instance_id=7,
                action=5,
                language="hu",
                description="sync",
                subtitles_path=path,
                video_path="/remote/e.mkv",
                timestamp=datetime(2026, 5, 27, 12, 0, index),
            )
            for index, path in enumerate(stored_paths)
        ]
    schema_session.add_all(rows)
    schema_session.flush()
    return content, (30 if media == "movie" else 20)


@pytest.mark.parametrize("media", ["movie", "episode"])
def test_a_fresh_sync_row_stored_through_the_instance_mapping_is_found(
    schema_session, monkeypatch, media
):
    """The sync row names the file through the instance's mapping. Looking it up
    through the global mapping missed it and reported the file as not synced."""
    content, media_id = _sync_rows_fixture(
        schema_session, monkeypatch, media, ["/remote/a.hu.srt"]
    )

    found = content._latest_sync_history_for_path(
        media, media_id, "/local/a.hu.srt", arr_instance_id=7
    )

    assert found is not None
    assert found.timestamp == datetime(2026, 5, 27, 12, 0, 0)


@pytest.mark.parametrize("media", ["movie", "episode"])
def test_an_older_sync_row_stored_through_the_global_mapping_is_still_found(
    schema_session, monkeypatch, media
):
    content, media_id = _sync_rows_fixture(
        schema_session, monkeypatch, media, ["/global/a.hu.srt"]
    )

    found = content._latest_sync_history_for_path(
        media, media_id, "/local/a.hu.srt", arr_instance_id=7
    )

    assert found is not None


@pytest.mark.parametrize("media", ["movie", "episode"])
def test_the_newest_sync_row_wins_across_both_path_forms(
    schema_session, monkeypatch, media
):
    content, media_id = _sync_rows_fixture(
        schema_session, monkeypatch, media, ["/global/a.hu.srt", "/remote/a.hu.srt"]
    )

    found = content._latest_sync_history_for_path(
        media, media_id, "/local/a.hu.srt", arr_instance_id=7
    )

    assert found.timestamp == datetime(2026, 5, 27, 12, 0, 1)


def test_another_files_sync_row_is_not_found(schema_session, monkeypatch):
    content, media_id = _sync_rows_fixture(
        schema_session, monkeypatch, "movie", ["/remote/b.hu.srt"]
    )

    assert (
        content._latest_sync_history_for_path(
            "movie", media_id, "/local/a.hu.srt", arr_instance_id=7
        )
        is None
    )
