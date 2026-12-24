# coding=utf-8
"""Tests for wanted/indexer language-variant matching fixes.

Covers:
- LavX/bazarr#1047: auto-translate source subtitle selection only accepts plain
  or :hi subtitles, never :forced, :combined-*, :sync-*, or multi-modifier
  variants such as :hi:forced.
- LavX/bazarr#1048: adaptive_searching_max_age tracks plain, :hi, and :forced
  variants independently across series, movies, sports, and media sources.
"""

# ruff: noqa: F401, F811

import ast
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy import insert, select as sa_select

from test_sportarr_indexer import indexed_library
from test_sportarr_kind_migration import migration_engine
from test_sportarr_manual import manual_library
from test_sportarr_profile_hooks import profile_library

pytestmark = pytest.mark.usefixtures("languages_loaded")


# ---------------------------------------------------------------------------
# LavX/bazarr#1047: _find_existing_subtitle_path and auto-translate callers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored_code", "expected_picked"),
    [
        ("ja", True),
        ("ja:hi", True),
        ("ja:HI", True),
        ("ja:forced", False),
        ("ja:FORCED", False),
        ("ja:combined-en", False),
        ("ja:combined-en-fr", False),
        ("ja:hi:forced", False),
        ("ja:forced:hi", False),
        ("ja:sync-alass", False),
        ("ja:sync-ffsubsync", False),
        ("ja:hi:combined-en", False),
        ("ja:hi:sync-alass", False),
        ("en", False),
        ("en:hi", False),
    ],
)
def test_find_existing_subtitle_path_variant_matrix(
    tmp_path, stored_code, expected_picked
):
    from subtitles.wanted.utils import _find_existing_subtitle_path

    sub_file = tmp_path / "episode.sub.srt"
    sub_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n", encoding="utf-8")
    raw = repr([[stored_code, str(sub_file), 32]])

    result = _find_existing_subtitle_path(raw, "ja")

    if expected_picked:
        assert result == str(sub_file)
    else:
        assert result is None


def test_find_existing_subtitle_path_prefers_plain_over_hi_and_falls_back(tmp_path):
    from subtitles.wanted.utils import _find_existing_subtitle_path

    plain = tmp_path / "show.ja.srt"
    hi = tmp_path / "show.ja.hi.srt"
    forced = tmp_path / "show.ja.forced.srt"
    combined = tmp_path / "show.ja.combined-en.srt"
    plain.write_text("plain", encoding="utf-8")
    hi.write_text("hi", encoding="utf-8")
    forced.write_text("forced", encoding="utf-8")
    combined.write_text("combined", encoding="utf-8")

    # Plain wins even when :hi appears first in the stored list.
    both = repr(
        [
            ["ja:forced", str(forced), 10],
            ["ja:combined-en", str(combined), 10],
            ["ja:hi", str(hi), 10],
            ["ja", str(plain), 10],
        ]
    )
    assert _find_existing_subtitle_path(both, "ja") == str(plain)

    # When the plain path is gone on disk, fall back to :hi.
    plain.unlink()
    assert _find_existing_subtitle_path(both, "ja") == str(hi)

    # When :hi is also gone, :forced and :combined-en are never picked.
    hi.unlink()
    assert _find_existing_subtitle_path(both, "ja") is None


def test_find_existing_subtitle_path_handles_path_mapping_and_regional_codes(tmp_path):
    from subtitles.wanted.utils import _find_existing_subtitle_path

    local_hi = tmp_path / "movie.zh-TW.hi.srt"
    local_forced = tmp_path / "movie.zh-TW.forced.srt"
    local_hi.write_text("hi", encoding="utf-8")
    local_forced.write_text("forced", encoding="utf-8")

    def remap(path):
        return path.replace("/remote", str(tmp_path))

    forced_only = repr([["zh-TW:forced", "/remote/movie.zh-TW.forced.srt", 10]])
    assert (
        _find_existing_subtitle_path(forced_only, "zh-TW", path_replace_fn=remap)
        is None
    )

    with_hi = repr(
        [
            ["zh-TW:forced", "/remote/movie.zh-TW.forced.srt", 10],
            ["zh-TW:hi", "/remote/movie.zh-TW.hi.srt", 10],
        ]
    )
    assert _find_existing_subtitle_path(with_hi, "zh-TW", path_replace_fn=remap) == str(
        local_hi
    )


def test_find_existing_subtitle_path_rejects_embedded_empty_and_malformed():
    from subtitles.wanted.utils import _find_existing_subtitle_path

    assert _find_existing_subtitle_path(None, "ja") is None
    assert _find_existing_subtitle_path("", "ja") is None
    assert _find_existing_subtitle_path("not-a-literal(", "ja") is None
    assert _find_existing_subtitle_path("123", "ja") is None
    assert _find_existing_subtitle_path("[['ja', '/tmp/x.srt', 10]]", "") is None
    assert _find_existing_subtitle_path("[['ja', '/tmp/x.srt', 10]]", None) is None
    assert _find_existing_subtitle_path("[['ja', None, None, 'pgs']]", "ja") is None
    assert _find_existing_subtitle_path("[['ja:hi', None, None, 'srt']]", "ja") is None


@pytest.mark.parametrize("bad_code", ["ja:forced", "ja:combined-en", "ja:hi:forced"])
def test_wanted_series_skips_non_full_source_and_falls_back_to_providers(
    tmp_path, bad_code
):
    from subtitles.wanted.series import _wanted_episode

    video = tmp_path / "episode.mkv"
    bad_source = tmp_path / "episode.ja.bad.srt"
    bad_source.write_text("1\n00:00:01,000 --> 00:00:02,000\nsign\n", encoding="utf-8")

    episode = SimpleNamespace(
        audio_language="Japanese",
        failedAttempts="[]",
        missing_subtitles="['en']",
        path=str(video),
        profileId=1,
        sceneName="Show.S01E01",
        sonarrEpisodeId=20,
        sonarrSeriesId=10,
        subtitles=repr([[bad_code, str(bad_source), 32]]),
        title="Pilot",
    )

    with (
        patch(
            "subtitles.wanted.series.get_audio_profile_languages",
            return_value=[{"name": "Japanese"}],
        ),
        patch(
            "subtitles.wanted.series.get_profiles_list",
            return_value={
                "items": [
                    {
                        "language": "en",
                        "translate_from": "ja",
                        "forced": "False",
                        "hi": "False",
                    }
                ]
            },
        ),
        patch("subtitles.wanted.series.path_mappings") as mock_pm,
        patch("subtitles.wanted.series.is_search_active", return_value=True),
        patch(
            "subtitles.tools.translate.main.translate_subtitles_file"
        ) as mock_translate,
        patch(
            "subtitles.wanted.series.generate_subtitles", return_value=[]
        ) as mock_gen,
    ):
        mock_pm.path_replace.side_effect = lambda p: p
        _wanted_episode(episode, providers_list=[])

    mock_translate.assert_not_called()
    mock_gen.assert_called_once()
    assert mock_gen.call_args.args[1] == [("en", "False", "False")]


def test_wanted_series_accepts_hi_fallback_source(tmp_path):
    from subtitles.wanted.series import _wanted_episode

    video = tmp_path / "episode.mkv"
    hi_source = tmp_path / "episode.ja.hi.srt"
    hi_source.write_text("1\n00:00:01,000 --> 00:00:02,000\nline\n", encoding="utf-8")

    episode = SimpleNamespace(
        audio_language="Japanese",
        failedAttempts="[]",
        missing_subtitles="['en']",
        path=str(video),
        profileId=1,
        sceneName="Show.S01E01",
        sonarrEpisodeId=20,
        sonarrSeriesId=10,
        subtitles=repr([["ja:hi", str(hi_source), 32]]),
        title="Pilot",
    )

    with (
        patch(
            "subtitles.wanted.series.get_audio_profile_languages",
            return_value=[{"name": "Japanese"}],
        ),
        patch(
            "subtitles.wanted.series.get_profiles_list",
            return_value={
                "items": [
                    {
                        "language": "en",
                        "translate_from": "ja",
                        "forced": "False",
                        "hi": "False",
                    }
                ]
            },
        ),
        patch("subtitles.wanted.series.path_mappings") as mock_pm,
        patch("subtitles.wanted.series.settings") as mock_settings,
        patch("subtitles.wanted.series.database") as mock_db,
        patch("subtitles.wanted.series.jobs_queue") as mock_jobs,
        patch(
            "subtitles.tools.translate.main.translate_subtitles_file"
        ) as mock_translate,
        patch(
            "subtitles.wanted.series.generate_subtitles", return_value=[]
        ) as mock_gen,
    ):
        mock_pm.path_replace.side_effect = lambda p: p
        mock_settings.translator.min_source_score = 0
        mock_settings.general.local_subtitle_score = 0
        mock_db.execute.return_value.first.side_effect = [
            None,
            None,
            SimpleNamespace(
                sonarrSeriesId=10, season=1, episode=1, imdbId="tt1", tvdbId="1"
            ),
        ]
        mock_jobs._is_an_existing_job.return_value = False

        _wanted_episode(episode, providers_list=[])

    mock_translate.assert_called_once()
    assert mock_translate.call_args.kwargs["source_srt_file"] == str(hi_source)
    assert mock_translate.call_args.kwargs["from_lang"] == "ja"
    assert mock_translate.call_args.kwargs["to_lang"] == "en"
    assert mock_gen.call_args.args[1] == []


@pytest.mark.parametrize("bad_code", ["ja:forced", "ja:combined-en", "ja:sync-alass"])
def test_wanted_movie_skips_non_full_source_and_falls_back_to_providers(
    tmp_path, bad_code
):
    from subtitles.wanted.movies import _wanted_movie

    video = tmp_path / "movie.mkv"
    bad_source = tmp_path / "movie.ja.bad.srt"
    bad_source.write_text("1\n00:00:01,000 --> 00:00:02,000\nsign\n", encoding="utf-8")

    movie = SimpleNamespace(
        audio_language="Japanese",
        failedAttempts="[]",
        missing_subtitles="['en']",
        path=str(video),
        profileId=1,
        radarrId=30,
        sceneName="Movie.2026",
        subtitles=repr([[bad_code, str(bad_source), 32]]),
        title="Movie",
    )

    with (
        patch(
            "subtitles.wanted.movies.get_audio_profile_languages",
            return_value=[{"name": "Japanese"}],
        ),
        patch(
            "subtitles.wanted.movies.get_profiles_list",
            return_value={
                "items": [
                    {
                        "language": "en",
                        "translate_from": "ja",
                        "forced": "False",
                        "hi": "False",
                    }
                ]
            },
        ),
        patch("subtitles.wanted.movies.path_mappings") as mock_pm,
        patch("subtitles.wanted.movies.is_search_active", return_value=True),
        patch(
            "subtitles.tools.translate.main.translate_subtitles_file"
        ) as mock_translate,
        patch(
            "subtitles.wanted.movies.generate_subtitles", return_value=[]
        ) as mock_gen,
    ):
        mock_pm.path_replace_movie.side_effect = lambda p: p
        _wanted_movie(movie, providers_list=[])

    mock_translate.assert_not_called()
    mock_gen.assert_called_once()
    assert mock_gen.call_args.args[1] == [("en", "False", "False")]


@pytest.mark.parametrize("bad_code", ["en:forced", "en:combined-hu"])
def test_sports_translate_from_existing_rejects_forced_and_combined_sources(
    profile_library, bad_code
):
    from app import database as db
    from sportarr.profile_hooks import translate_from_existing

    event = profile_library.session.get(db.TableSportsEvents, 61)
    profile_library.session.execute(
        sa.update(db.TableSportsEvents)
        .where(db.TableSportsEvents.id == 61)
        .values(subtitles=repr([[bad_code, str(profile_library.source), 40]]))
    )
    profile_library.session.commit()
    assert event is not None

    assert translate_from_existing(profile_library.base.context, "hu") is False
    queued = [
        job
        for job in profile_library.queue.jobs_pending_queue
        + profile_library.queue.jobs_running_queue
        if job.module == "subtitles.tools.translate.main"
    ]
    assert queued == []


def test_sports_translate_from_existing_accepts_hi_fallback(profile_library):
    from app import database as db
    from sportarr.profile_hooks import translate_from_existing

    profile_library.session.execute(
        sa.update(db.TableSportsEvents)
        .where(db.TableSportsEvents.id == 61)
        .values(subtitles=repr([["en:hi", str(profile_library.source), 40]]))
    )
    profile_library.session.commit()

    assert translate_from_existing(profile_library.base.context, "hu") is True


def test_media_sources_source_paths_rejects_forced_combined_and_sync(tmp_path):
    from media_sources.translation import _source_paths

    plain = tmp_path / "item.ja.srt"
    hi = tmp_path / "item.ja.hi.srt"
    forced = tmp_path / "item.ja.forced.srt"
    combined = tmp_path / "item.ja.combined-en.srt"
    synced = tmp_path / "item.ja.alass.srt"
    for p in (plain, hi, forced, combined, synced):
        p.write_text("1\n00:00:01,000 --> 00:00:02,000\nline\n", encoding="utf-8")

    only_non_full = SimpleNamespace(
        subtitles=repr(
            [
                ["ja:forced", str(forced), 10],
                ["ja:combined-en", str(combined), 10],
                ["ja:sync-alass", str(synced), 10],
                ["ja:hi:forced", str(forced), 10],
            ]
        )
    )
    assert list(_source_paths(only_non_full, "ja")) == []

    with_full = SimpleNamespace(
        subtitles=repr(
            [
                ["ja:forced", str(forced), 10],
                ["ja:hi", str(hi), 10],
                ["ja", str(plain), 10],
            ]
        )
    )
    assert list(_source_paths(with_full, "ja")) == [str(plain), str(hi)]


# ---------------------------------------------------------------------------
# LavX/bazarr#1048: adaptive_searching_max_age for plain, :hi, and :forced
# ---------------------------------------------------------------------------


def _expired_attempts(*codes, days_old=400):
    now = datetime.now()
    first = (now - timedelta(days=days_old)).timestamp()
    latest = now.timestamp()
    entries = []
    for code in codes:
        entries.append([code, first])
        entries.append([code, latest])
    return str(entries)


def _three_variant_profile_items():
    return [
        {
            "id": 1,
            "language": "en",
            "forced": "False",
            "hi": "False",
            "audio_exclude": "False",
            "audio_only_include": "False",
        },
        {
            "id": 2,
            "language": "en",
            "forced": "False",
            "hi": "True",
            "audio_exclude": "False",
            "audio_only_include": "False",
        },
        {
            "id": 3,
            "language": "en",
            "forced": "True",
            "hi": "False",
            "audio_exclude": "False",
            "audio_only_include": "False",
        },
    ]


@pytest.mark.parametrize("stored_code", ["en", "en:hi", "en:forced"])
def test_is_search_given_up_matches_only_exact_variant_code(monkeypatch, stored_code):
    from app.config import settings
    from subtitles.adaptive_searching import is_search_given_up

    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "6m")
    attempts = _expired_attempts(stored_code)

    for queried in ("en", "en:hi", "en:forced"):
        assert is_search_given_up(queried, attempts) is (queried == stored_code)


def test_is_search_given_up_handles_empty_and_malformed_attempts(monkeypatch):
    from app.config import settings
    from subtitles.adaptive_searching import is_search_given_up

    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "6m")

    assert is_search_given_up("en:hi", "") is False
    assert is_search_given_up("en:hi", None) is False
    assert is_search_given_up("en:hi", "['previous attempt']") is False
    assert is_search_given_up("en:hi", "[[], ['en:hi']]") is False


@pytest.fixture
def indexer_db(schema_session, monkeypatch):
    import app.database as database_module
    from languages import get_languages

    monkeypatch.setattr(database_module, "database", schema_session)
    database_module.update_profile_id_list.invalidate()
    monkeypatch.setattr(
        get_languages,
        "languages_dict",
        [{"code3": "eng", "code2": "en", "name": "English", "code3b": None}],
        raising=False,
    )
    yield schema_session
    database_module.update_profile_id_list.invalidate()


@pytest.mark.parametrize(
    ("given_up_code", "expected_missing"),
    [
        ("en", ["en:hi", "en:forced"]),
        ("en:hi", ["en", "en:forced"]),
        ("en:forced", ["en", "en:hi"]),
    ],
)
def test_series_indexer_gives_up_variants_independently(
    indexer_db, monkeypatch, given_up_code, expected_missing
):
    from app.config import settings
    from app.database import TableEpisodes, TableLanguagesProfiles, TableShows
    from subtitles.indexer import series as series_indexer

    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "6m")
    monkeypatch.setattr(settings.general, "use_embedded_subs", False)
    monkeypatch.setattr(series_indexer, "database", indexer_db)
    monkeypatch.setattr(series_indexer, "event_stream", lambda *a, **kw: None)
    monkeypatch.setattr(
        series_indexer, "prune_mismatches_for_media", lambda *a, **kw: None
    )

    indexer_db.execute(
        insert(TableLanguagesProfiles).values(
            profileId=1,
            name="English Variants",
            items=json.dumps(_three_variant_profile_items()),
            cutoff=None,
        )
    )
    indexer_db.execute(
        insert(TableShows).values(
            id=10,
            sonarrSeriesId=10,
            arr_instance_id=None,
            path="/series/10",
            title="Show",
            imdbId="tt-10",
            tvdbId=10,
            profileId=1,
        )
    )
    indexer_db.execute(
        insert(TableEpisodes).values(
            id=100,
            series_id=10,
            sonarrSeriesId=10,
            sonarrEpisodeId=20,
            arr_instance_id=None,
            path="/series/10/100.mkv",
            title="Pilot",
            season=1,
            episode=1,
            audio_language="[]",
            sceneName="Show.S01E01",
            missing_subtitles="[]",
            failedAttempts=_expired_attempts(given_up_code),
            subtitles="[]",
        )
    )
    indexer_db.commit()

    series_indexer.list_missing_subtitles(epno=20)

    missing_raw = indexer_db.execute(
        sa_select(TableEpisodes.missing_subtitles).where(
            TableEpisodes.sonarrEpisodeId == 20
        )
    ).scalar_one()
    assert ast.literal_eval(missing_raw) == expected_missing


@pytest.mark.parametrize(
    ("given_up_code", "expected_missing"),
    [
        ("en", ["en:hi", "en:forced"]),
        ("en:hi", ["en", "en:forced"]),
        ("en:forced", ["en", "en:hi"]),
    ],
)
def test_movies_indexer_gives_up_variants_independently(
    indexer_db, monkeypatch, given_up_code, expected_missing
):
    from app.config import settings
    from app.database import TableLanguagesProfiles, TableMovies
    from subtitles.indexer import movies as movies_indexer

    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "6m")
    monkeypatch.setattr(settings.general, "use_embedded_subs", False)
    monkeypatch.setattr(movies_indexer, "database", indexer_db)
    monkeypatch.setattr(movies_indexer, "event_stream", lambda *a, **kw: None)
    monkeypatch.setattr(
        movies_indexer, "prune_mismatches_for_media", lambda *a, **kw: None
    )

    indexer_db.execute(
        insert(TableLanguagesProfiles).values(
            profileId=1,
            name="English Variants",
            items=json.dumps(_three_variant_profile_items()),
            cutoff=None,
        )
    )
    indexer_db.execute(
        insert(TableMovies).values(
            id=100,
            radarrId=30,
            arr_instance_id=None,
            path="/movies/100.mkv",
            title="Movie",
            tmdbId="100",
            imdbId="tt-100",
            audio_language="[]",
            sceneName="Movie.2026",
            missing_subtitles="[]",
            failedAttempts=_expired_attempts(given_up_code),
            subtitles="[]",
            profileId=1,
        )
    )
    indexer_db.commit()

    movies_indexer.list_missing_subtitles_movies(no=30)

    missing_raw = indexer_db.execute(
        sa_select(TableMovies.missing_subtitles).where(TableMovies.radarrId == 30)
    ).scalar_one()
    assert ast.literal_eval(missing_raw) == expected_missing


@pytest.mark.parametrize(
    ("given_up_code", "expected_missing"),
    [
        ("en", ["en:hi", "en:forced"]),
        ("en:hi", ["en", "en:forced"]),
        ("en:forced", ["en", "en:hi"]),
    ],
)
def test_sports_indexer_gives_up_variants_independently(
    monkeypatch, given_up_code, expected_missing
):
    from app.config import settings
    from subtitles.indexer.sports import _missing

    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "6m")
    monkeypatch.setattr(settings.general, "use_embedded_subs", False)

    profile = {"cutoff": None, "items": _three_variant_profile_items()}
    result = _missing(
        1,
        [],
        "[]",
        _expired_attempts(given_up_code),
        profile=profile,
    )
    assert result == expected_missing


@pytest.mark.parametrize(
    ("given_up_code", "expected_missing"),
    [
        ("en", ["en:hi", "en:forced"]),
        ("en:hi", ["en", "en:forced"]),
        ("en:forced", ["en", "en:hi"]),
    ],
)
def test_media_sources_indexer_gives_up_variants_independently(
    monkeypatch, given_up_code, expected_missing
):
    from app.config import settings
    from media_sources.indexer import compute_missing_subtitles

    monkeypatch.setattr(settings.general, "adaptive_searching_max_age", "6m")
    monkeypatch.setattr(settings.general, "use_embedded_subs", False)

    profile = {"items": _three_variant_profile_items()}
    result = compute_missing_subtitles(
        profile,
        None,
        [],
        _expired_attempts(given_up_code),
        matches_audio=lambda language: False,
    )
    assert result == expected_missing
