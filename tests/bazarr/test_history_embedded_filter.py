# coding=utf-8

"""General history must not drown real events in Embedded Source records.

"Treat Embedded Subtitles as Downloaded" writes one action=7 history row per
episode/language combination. A large library produces six figures of them in
a single indexing pass, and the History pages become unusable: meaningful
events (downloads, uploads, upgrades, translations) are buried, and every
page load pays to sort the whole flood. The endpoints therefore exclude
action=7 from both the rows and the total by default, and only include them
when the caller asks with include_embedded=true.
"""

from datetime import datetime

from flask import Flask
import pytest


EMBEDDED_ACTION = 7


def _series_fixture(schema_session):
    from app.database import TableEpisodes, TableHistory, TableShows

    show = TableShows(
        id=1,
        sonarrSeriesId=10,
        arr_instance_id=1,
        title="alpha show",
        path="/tv/alpha",
        profileId=None,
        tags="[]",
        seriesType="standard",
        monitored="True",
    )
    episode = TableEpisodes(
        id=1,
        series_id=1,
        sonarrSeriesId=10,
        sonarrEpisodeId=100,
        arr_instance_id=1,
        title="pilot",
        path="/tv/alpha/s01e01.mkv",
        season=1,
        episode=1,
        # The history rows carry this same subtitles_path, so the endpoint's
        # upgradable check sees the track as still on disk.
        subtitles="[['en', '/tv/alpha/s01e01.en.srt']]",
        missing_subtitles="[]",
        monitored="True",
    )
    # Two flushes on purpose: the FK from episodes to shows must be satisfied
    # before the episode row goes in (matching test_history_blacklist_scope).
    schema_session.add(show)
    schema_session.flush()
    schema_session.add(episode)
    schema_session.flush()

    def history_row(history_id, action, description):
        return TableHistory(
            id=history_id,
            series_id=1,
            episode_id=1,
            sonarrSeriesId=10,
            sonarrEpisodeId=100,
            arr_instance_id=1,
            action=action,
            description=description,
            language="en",
            provider="embedded" if action == EMBEDDED_ACTION else "provider",
            subtitles_path="/tv/alpha/s01e01.en.srt",
            video_path="/tv/alpha/s01e01.mkv",
            timestamp=datetime(2026, 8, 29, 12, 0, history_id),
        )

    schema_session.add_all(
        [
            history_row(1, 1, "downloaded"),
            history_row(2, EMBEDDED_ACTION, "embedded detected"),
            history_row(3, EMBEDDED_ACTION, "embedded detected again"),
        ]
    )
    schema_session.flush()


def _movie_fixture(schema_session):
    from app.database import TableHistoryMovie, TableMovies

    movie = TableMovies(
        id=1,
        radarrId=1,
        arr_instance_id=1,
        title="alpha movie",
        path="/movies/alpha.mkv",
        tmdbId="1",
        profileId=None,
        tags="[]",
        monitored="True",
        subtitles="[]",
        missing_subtitles="[]",
    )
    schema_session.add(movie)
    schema_session.flush()

    def history_row(history_id, action, description):
        return TableHistoryMovie(
            id=history_id,
            movie_id=1,
            radarrId=1,
            arr_instance_id=1,
            action=action,
            description=description,
            language="en",
            provider="embedded" if action == EMBEDDED_ACTION else "provider",
            subtitles_path="/movies/alpha.en.srt",
            video_path="/movies/alpha.mkv",
            timestamp=datetime(2026, 8, 29, 12, 0, history_id),
        )

    schema_session.add_all(
        [
            history_row(1, 1, "downloaded"),
            history_row(2, EMBEDDED_ACTION, "embedded detected"),
        ]
    )
    schema_session.flush()


@pytest.mark.parametrize("include_embedded", [False, True])
def test_series_history_filter_scopes_rows_and_total(
    schema_session, monkeypatch, include_embedded
):
    _extended_series_fixture(schema_session)
    _patch_episode_endpoint(monkeypatch, schema_session)

    embedded_query = f"include_embedded={str(include_embedded).lower()}"
    result = _get_episode_history(f"?series_id=1&{embedded_query}&length=-1")

    assert {item["series_id"] for item in result["data"]} == {1}
    assert {item["id"] for item in result["data"]} == {1, 2}
    assert result["total"] == len(result["data"]) == (4 if include_embedded else 2)
    assert (7 in {item["action"] for item in result["data"]}) is include_embedded

    page = _get_episode_history(f"?series_id=1&{embedded_query}&length=1&start=1")
    assert len(page["data"]) == 1
    assert page["data"][0]["history_id"] == result["data"][1]["history_id"]
    assert page["total"] == result["total"]

    unknown = _get_episode_history(f"?series_id=999&{embedded_query}")
    assert unknown == {"data": [], "total": 0}
    unfiltered = _get_episode_history(f"?{embedded_query}&length=-1")
    assert unfiltered["total"] == len(unfiltered["data"]) == result["total"] + 1


def _patch_episode_endpoint(monkeypatch, schema_session):
    from api import utils
    from api.episodes import history

    monkeypatch.setattr(history, "database", schema_session)
    monkeypatch.setattr(
        history, "get_upgradable_episode_subtitles", lambda history_id_list: {}
    )
    monkeypatch.setattr(
        history, "_language_still_desired", lambda language, profile_id: True
    )
    monkeypatch.setattr(history, "pretty_date", lambda value: "pretty")
    monkeypatch.setattr(utils, "language_from_alpha2", lambda value: "English")
    monkeypatch.setattr(utils, "alpha3_from_alpha2", lambda value: "eng")


def _patch_movie_endpoint(monkeypatch, schema_session):
    from api import utils
    from api.movies import history

    monkeypatch.setattr(history, "database", schema_session)
    monkeypatch.setattr(
        history, "get_upgradable_movies_subtitles", lambda history_id_list: {}
    )
    monkeypatch.setattr(
        history, "_language_still_desired", lambda language, profile_id: True
    )
    monkeypatch.setattr(history, "pretty_date", lambda value: "pretty")
    monkeypatch.setattr(utils, "language_from_alpha2", lambda value: "English")
    monkeypatch.setattr(utils, "alpha3_from_alpha2", lambda value: "eng")


def _get_episode_history(query_string):
    from api.episodes import history

    app = Flask(__name__)
    with app.test_request_context(f"/api/episodes/history{query_string}"):
        return history.EpisodesHistory.get.__wrapped__(history.EpisodesHistory())


def _get_movie_history(query_string):
    from api.movies import history

    app = Flask(__name__)
    with app.test_request_context(f"/api/movies/history{query_string}"):
        return history.MoviesHistory.get.__wrapped__(history.MoviesHistory())


def test_episode_history_excludes_embedded_by_default(schema_session, monkeypatch):
    _series_fixture(schema_session)
    _patch_episode_endpoint(monkeypatch, schema_session)

    result = _get_episode_history("?start=0&length=25")

    assert [item["description"] for item in result["data"]] == ["downloaded"]
    # The total must agree with the rows: a count that still includes the
    # flood makes the pager claim pages that render empty.
    assert result["total"] == 1


def test_episode_history_includes_embedded_on_request(schema_session, monkeypatch):
    _series_fixture(schema_session)
    _patch_episode_endpoint(monkeypatch, schema_session)

    result = _get_episode_history("?start=0&length=25&include_embedded=true")

    assert sorted(item["action"] for item in result["data"]) == [1, 7, 7]
    assert result["total"] == 3


def test_episode_scoped_history_applies_the_same_default(schema_session, monkeypatch):
    """The per-episode listing uses the same default: embedded track state is
    media state, not an event, so it stays out unless asked for."""
    _series_fixture(schema_session)
    _patch_episode_endpoint(monkeypatch, schema_session)

    result = _get_episode_history("?episodeid=100")

    assert [item["action"] for item in result["data"]] == [1]
    assert result["total"] == 1


def _extended_series_fixture(schema_session):
    from app.database import TableEpisodes, TableHistory, TableShows

    _series_fixture(schema_session)
    schema_session.add(
        TableShows(
            id=2,
            sonarrSeriesId=20,
            arr_instance_id=2,
            title="other show",
            path="/tv/other",
            profileId=None,
            tags="[]",
            seriesType="standard",
        )
    )
    schema_session.flush()
    schema_session.add_all(
        [
            TableEpisodes(
                id=2,
                series_id=1,
                sonarrSeriesId=10,
                sonarrEpisodeId=101,
                arr_instance_id=1,
                title="second episode",
                path="/tv/alpha/s01e02.mkv",
                season=1,
                episode=2,
                subtitles="[]",
                monitored="True",
            ),
            TableEpisodes(
                id=3,
                series_id=2,
                sonarrSeriesId=20,
                sonarrEpisodeId=200,
                arr_instance_id=2,
                title="other pilot",
                path="/tv/other/s01e01.mkv",
                season=1,
                episode=1,
                subtitles="[]",
                monitored="True",
            ),
        ]
    )
    schema_session.flush()
    schema_session.add_all(
        [
            TableHistory(
                id=4,
                series_id=1,
                episode_id=2,
                sonarrSeriesId=10,
                sonarrEpisodeId=101,
                arr_instance_id=1,
                action=1,
                language="en",
                description="second download",
                timestamp=datetime(2026, 8, 29, 12, 0, 4),
            ),
            TableHistory(
                id=5,
                series_id=2,
                episode_id=3,
                sonarrSeriesId=20,
                sonarrEpisodeId=200,
                arr_instance_id=2,
                action=1,
                language="en",
                description="other download",
                timestamp=datetime(2026, 8, 29, 12, 0, 5),
            ),
        ]
    )
    schema_session.flush()


def test_episode_history_legacy_seriesid_spelling_is_not_a_filter(
    schema_session, monkeypatch
):
    """The legacy seriesid spelling filtered on the per-instance
    sonarrSeriesId, which two Sonarr instances can share, and no caller sends
    it. It is not an accepted filter, so a request that still carries it
    behaves as unfiltered."""
    _extended_series_fixture(schema_session)
    _patch_episode_endpoint(monkeypatch, schema_session)

    legacy = _get_episode_history("?seriesid=10&include_embedded=false&length=-1")
    unfiltered = _get_episode_history("?include_embedded=false&length=-1")

    assert {item["id"] for item in legacy["data"]} == {1, 2, 3}
    assert {item["series_id"] for item in legacy["data"]} == {1, 2}
    assert legacy["total"] == unfiltered["total"]


def test_episode_history_can_skip_the_upgradable_computation(
    schema_session, monkeypatch
):
    """The upgradable computation aggregates the whole history table, and the
    series detail page reads only score, provider and matches. A request that
    opts out does not pay for the scan and gets upgradable False on every row."""
    from api.episodes import history

    _series_fixture(schema_session)
    _patch_episode_endpoint(monkeypatch, schema_session)

    calls = []
    still_desired_calls = []

    def spy(history_id_list):
        calls.append(list(history_id_list))
        return {1: 999}

    def still_desired(language, profile_id):
        still_desired_calls.append((language, profile_id))
        return True

    monkeypatch.setattr(history, "get_upgradable_episode_subtitles", spy)
    monkeypatch.setattr(history, "_language_still_desired", still_desired)

    default = _get_episode_history("?series_id=1&include_embedded=false&length=-1")
    assert calls == [[1]]
    assert still_desired_calls == [("en", None)]
    assert [item["upgradable"] for item in default["data"]] == [True]

    skipped = _get_episode_history(
        "?series_id=1&include_embedded=false&length=-1&include_upgradable=false"
    )
    assert calls == [[1]]
    assert still_desired_calls == [("en", None)]
    assert skipped["total"] == default["total"]
    assert [item["upgradable"] for item in skipped["data"]] == [False]
    for item in default["data"] + skipped["data"]:
        del item["upgradable"]
    assert skipped["data"] == default["data"]


def test_movie_history_excludes_embedded_by_default(schema_session, monkeypatch):
    _movie_fixture(schema_session)
    _patch_movie_endpoint(monkeypatch, schema_session)

    result = _get_movie_history("?start=0&length=25")

    assert [item["description"] for item in result["data"]] == ["downloaded"]
    assert result["total"] == 1


def test_movie_history_includes_embedded_on_request(schema_session, monkeypatch):
    _movie_fixture(schema_session)
    _patch_movie_endpoint(monkeypatch, schema_session)

    result = _get_movie_history("?start=0&length=25&include_embedded=true")

    assert sorted(item["action"] for item in result["data"]) == [1, 7]
    assert result["total"] == 2


@pytest.mark.parametrize("media_type", ["movie", "episode"])
def test_history_exposes_event_identity_and_precise_timestamp(
    media_type, schema_session, monkeypatch
):
    from app.database import TableHistory, TableHistoryMovie, select

    if media_type == "movie":
        _movie_fixture(schema_session)
        _patch_movie_endpoint(monkeypatch, schema_session)
        model, get_history = TableHistoryMovie, _get_movie_history
    else:
        _series_fixture(schema_session)
        _patch_episode_endpoint(monkeypatch, schema_session)
        model, get_history = TableHistory, _get_episode_history

    timestamp = datetime(2026, 9, 13, 12, 0, 0, 123456)
    rows = schema_session.execute(select(model)).scalars().all()
    for row in rows:
        row.timestamp = timestamp
        if row.action == 1:
            row.ai_translated = True
    schema_session.flush()

    result = get_history("?id=1&length=-1&include_embedded=true")

    assert [item["history_id"] for item in result["data"]] == sorted(
        [row.id for row in rows], reverse=True
    )
    assert {item["id"] for item in result["data"]} == {1}
    assert [
        item["ai_translated"] for item in result["data"] if item["action"] == 1
    ] == [True]
    assert all(
        item["ai_translated"] is False for item in result["data"] if item["action"] == 7
    )
    assert {item["timestamp_iso"] for item in result["data"]} == {
        "2026-09-13T12:00:00.123456"
    }
    assert {item["timestamp"] for item in result["data"]} == {"pretty"}
    assert {item["parsed_timestamp"] for item in result["data"]} == {
        timestamp.strftime("%x %X")
    }
    assert len(schema_session.execute(select(model)).scalars().all()) == result["total"]


@pytest.mark.parametrize("media_type", ["movie", "episode"])
def test_history_pagination_orders_timestamp_ties_by_event_id(
    media_type, schema_session, monkeypatch
):
    from app.database import TableHistory, TableHistoryMovie, select

    if media_type == "movie":
        _movie_fixture(schema_session)
        _patch_movie_endpoint(monkeypatch, schema_session)
        model, get_history = TableHistoryMovie, _get_movie_history
    else:
        _series_fixture(schema_session)
        _patch_episode_endpoint(monkeypatch, schema_session)
        model, get_history = TableHistory, _get_episode_history

    rows = schema_session.execute(select(model)).scalars().all()
    for row in rows:
        row.timestamp = datetime(2026, 9, 13, 12, 0)
    schema_session.flush()

    pages = [
        get_history(f"?id=1&start={index}&length=1&include_embedded=true")
        for index in range(len(rows))
    ]

    assert [page["data"][0]["action"] for page in pages] == [
        row.action for row in sorted(rows, key=lambda row: row.id, reverse=True)
    ]
    assert {page["total"] for page in pages} == {len(rows)}


def test_a_zero_score_with_a_scale_is_formatted_as_a_percentage(
    schema_session, monkeypatch
):
    """A manual score of 0 is stored as 0 out of the full scale. A falsy check
    skipped it, so the detail pages showed the old score or none."""
    from app.database import TableHistory, TableHistoryMovie, TableMovies

    _series_fixture(schema_session)
    schema_session.add(
        TableHistory(
            id=9,
            series_id=1,
            episode_id=1,
            sonarrSeriesId=10,
            sonarrEpisodeId=100,
            arr_instance_id=1,
            action=9,
            language="en",
            description="pinned",
            score=0,
            score_out_of=360,
            subtitles_path="/tv/alpha/s01e01.en.srt",
            timestamp=datetime(2026, 8, 29, 13, 0, 0),
        )
    )
    schema_session.add(
        TableMovies(
            id=1,
            radarrId=1,
            arr_instance_id=1,
            title="alpha movie",
            path="/movies/alpha.mkv",
            tmdbId="1",
            profileId=None,
            tags="[]",
            monitored="True",
            subtitles="[]",
            missing_subtitles="[]",
        )
    )
    schema_session.flush()
    schema_session.add(
        TableHistoryMovie(
            id=1,
            movie_id=1,
            radarrId=1,
            arr_instance_id=1,
            action=9,
            language="en",
            description="pinned",
            score=0,
            score_out_of=180,
            subtitles_path="/movies/alpha.en.srt",
            video_path="/movies/alpha.mkv",
            timestamp=datetime(2026, 8, 29, 13, 0, 0),
        )
    )
    schema_session.flush()
    _patch_episode_endpoint(monkeypatch, schema_session)
    _patch_movie_endpoint(monkeypatch, schema_session)

    episode = _get_episode_history("?episodeid=100")
    movie = _get_movie_history("?id=1")

    assert [item["score"] for item in episode["data"] if item["action"] == 9] == [
        "0.0%"
    ]
    assert [item["score"] for item in movie["data"]] == ["0.0%"]
