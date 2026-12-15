# coding=utf-8
"""Tests for NULL-safe exclusion clauses, explicit vs automated search reporting,
and fallback provider ordering (autotranslate, whisperai)."""

from __future__ import annotations

import logging
import operator
import types
from functools import reduce

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from subliminal_patch.core import Episode, SZAsyncProviderPool
from subliminal_patch.core_persistent import download_best_subtitles
from subliminal_patch.extensions import provider_registry
from subliminal_patch.providers import Provider
from subliminal_patch.subtitle import Subtitle
from subzero.language import Language

from app import database as db_mod
from app import get_providers as gp_mod
from app.database import Base, TableEpisodes, TableMovies, TableShows
from subtitles.mass_download import movies as mass_movies
from subtitles.mass_download import series as mass_series


def _in_memory_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_get_exclusion_clause_preserves_null_tag_rows_for_movies_and_series(
    monkeypatch,
):
    session = _in_memory_session()
    try:
        session.add_all(
            [
                TableMovies(
                    radarrId=1,
                    tmdbId="1001",
                    title="Null Tags Movie",
                    path="/movies/null.mkv",
                    monitored="True",
                    tags=None,
                ),
                TableMovies(
                    radarrId=2,
                    tmdbId="1002",
                    title="Allowed Movie",
                    path="/movies/ok.mkv",
                    monitored="True",
                    tags="['keep']",
                ),
                TableMovies(
                    radarrId=3,
                    tmdbId="1003",
                    title="Excluded Movie",
                    path="/movies/skip.mkv",
                    monitored="True",
                    tags="['anime']",
                ),
                TableShows(
                    id=10,
                    sonarrSeriesId=10,
                    tvdbId=10010,
                    title="Null Tags Show",
                    path="/tv/null",
                    monitored="True",
                    seriesType="standard",
                    tags=None,
                ),
                TableShows(
                    id=11,
                    sonarrSeriesId=11,
                    tvdbId=10011,
                    title="Excluded Show",
                    path="/tv/skip",
                    monitored="True",
                    seriesType="standard",
                    tags="['anime']",
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                TableEpisodes(
                    sonarrSeriesId=10,
                    sonarrEpisodeId=101,
                    series_id=10,
                    title="Ep Null",
                    path="/tv/null/s01e01.mkv",
                    season=1,
                    episode=1,
                    monitored="True",
                ),
                TableEpisodes(
                    sonarrSeriesId=11,
                    sonarrEpisodeId=111,
                    series_id=11,
                    title="Ep Skip",
                    path="/tv/skip/s01e01.mkv",
                    season=1,
                    episode=1,
                    monitored="True",
                ),
            ]
        )
        session.commit()

        monkeypatch.setattr(db_mod.settings.radarr, "excluded_tags", ["anime"])
        monkeypatch.setattr(db_mod.settings.radarr, "only_monitored", False)
        monkeypatch.setattr(db_mod.settings.sonarr, "excluded_tags", ["anime"])
        monkeypatch.setattr(db_mod.settings.sonarr, "only_monitored", False)
        monkeypatch.setattr(db_mod.settings.sonarr, "excluded_series_types", [])
        monkeypatch.setattr(db_mod.settings.sonarr, "exclude_season_zero", False)

        movie_ids = session.scalars(
            select(TableMovies.radarrId).where(
                reduce(operator.and_, db_mod.get_exclusion_clause("movie"))
            )
        ).all()
        assert sorted(movie_ids) == [1, 2]

        episode_ids = session.scalars(
            select(TableEpisodes.sonarrEpisodeId)
            .select_from(TableEpisodes)
            .join(TableShows)
            .where(reduce(operator.and_, db_mod.get_exclusion_clause("series")))
        ).all()
        assert episode_ids == [101]
    finally:
        session.close()


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


def test_movies_download_subtitles_distinguishes_excluded_missing_and_explicit(
    monkeypatch, caplog, tmp_path
):
    video = tmp_path / "Antebellum.mkv"
    video.write_bytes(b"video")

    unmonitored_movie = types.SimpleNamespace(
        path=str(video),
        missing_subtitles="[]",
        audio_language="[]",
        radarrId=42,
        sceneName=None,
        title="Antebellum",
        year="2020",
        tags=None,
        monitored="False",
        profileId=1,
        arr_instance_id=None,
        subtitles="[]",
        whisper_fallback=None,
    )

    progress_messages: list[str] = []
    monkeypatch.setattr(
        mass_movies.jobs_queue,
        "update_job_progress",
        lambda **kw: progress_messages.append(str(kw.get("progress_message") or "")),
    )
    monkeypatch.setattr(
        mass_movies.path_mappings,
        "path_replace_instance",
        lambda path, *_a: path,
    )
    monkeypatch.setattr(mass_movies, "get_audio_profile_languages", lambda _v: [])
    monkeypatch.setattr(db_mod.settings.radarr, "only_monitored", True)
    monkeypatch.setattr(db_mod.settings.radarr, "excluded_tags", [])

    # 1. Automated search on an unmonitored movie: first query (with exclusions) returns None,
    #    second existence lookup returns the row -> reports exclusion reason, not "not found".
    seq = iter([None, unmonitored_movie])
    monkeypatch.setattr(
        mass_movies.database,
        "execute",
        lambda *_a, **_k: _FakeResult(next(seq)),
    )
    with caplog.at_level(logging.INFO):
        mass_movies.movies_download_subtitles(42, job_id=1, job_sub_function=True)
    assert progress_messages[-1] == "Movie skipped by exclusion settings (unmonitored)."
    assert "not found in database" not in progress_messages[-1].lower()

    # 2. Explicit user search (ignore_exclusions=True) proceeds past exclusion checks.
    progress_messages.clear()
    monkeypatch.setattr(
        mass_movies.database,
        "execute",
        lambda *_a, **_k: _FakeResult(unmonitored_movie),
    )
    mass_movies.movies_download_subtitles(
        42, job_id=1, job_sub_function=True, ignore_exclusions=True
    )
    assert all("skipped by exclusion" not in m for m in progress_messages)
    assert all("not found in database" not in m.lower() for m in progress_messages)

    # 3. Truly missing row reports "Movie not found in database." at WARNING level.
    progress_messages.clear()
    caplog.clear()
    monkeypatch.setattr(
        mass_movies.database, "execute", lambda *_a, **_k: _FakeResult(None)
    )
    with caplog.at_level(logging.WARNING):
        mass_movies.movies_download_subtitles(999, job_id=1, job_sub_function=True)
    assert progress_messages[-1] == "Movie not found in database."
    assert any(
        rec.levelno == logging.WARNING and "999" in rec.getMessage()
        for rec in caplog.records
    )


def test_episode_download_subtitles_distinguishes_excluded_and_missing(
    monkeypatch, caplog, tmp_path
):
    video = tmp_path / "Show.S00E01.mkv"
    video.write_bytes(b"video")

    special_episode = types.SimpleNamespace(
        path=str(video),
        arr_instance_id=None,
        missing_subtitles="[]",
        monitored="True",
        series_monitored="True",
        sonarrEpisodeId=77,
        sceneName=None,
        tags="['skipme']",
        title="Show",
        sonarrSeriesId=7,
        audio_language="[]",
        seriesType="anime",
        episodeTitle="OVA",
        season=0,
        episode=1,
        profileId=1,
        subtitles="[]",
        forced_search_requested_at=None,
        failedAttempts=0,
        whisper_fallback=None,
        series_whisper_fallback=None,
    )

    progress_messages: list[str] = []
    monkeypatch.setattr(
        mass_series.jobs_queue,
        "update_job_progress",
        lambda **kw: progress_messages.append(str(kw.get("progress_message") or "")),
    )
    monkeypatch.setattr(db_mod.settings.sonarr, "only_monitored", False)
    monkeypatch.setattr(db_mod.settings.sonarr, "excluded_tags", ["skipme"])
    monkeypatch.setattr(db_mod.settings.sonarr, "excluded_series_types", ["anime"])
    monkeypatch.setattr(db_mod.settings.sonarr, "exclude_season_zero", True)

    seq = iter([None, special_episode])
    monkeypatch.setattr(
        mass_series.database,
        "execute",
        lambda *_a, **_k: _FakeResult(next(seq)),
    )
    mass_series.episode_download_subtitles(77, job_id=1, job_sub_function=True)
    assert "Episode skipped by exclusion settings" in progress_messages[-1]
    assert "excluded tag 'skipme'" in progress_messages[-1]
    assert "excluded series type 'anime'" in progress_messages[-1]
    assert "excluded season 0" in progress_messages[-1]

    # Missing row logs cleanly with %s formatting (no TypeError) at WARNING level.
    progress_messages.clear()
    caplog.clear()
    monkeypatch.setattr(
        mass_series.database, "execute", lambda *_a, **_k: _FakeResult(None)
    )
    with caplog.at_level(logging.WARNING):
        mass_series.episode_download_subtitles(888, job_id=1, job_sub_function=True)
    assert progress_messages[-1] == "Episode not found in database."
    assert any(
        rec.levelno == logging.WARNING and "888" in rec.getMessage()
        for rec in caplog.records
    )


def test_default_provider_priorities_place_fallback_providers_at_tail(monkeypatch):
    monkeypatch.setattr(
        gp_mod,
        "get_providers",
        lambda include_throttled=False: [
            "whisperai",
            "autotranslate",
            "subdl",
            "opensubtitlescom",
        ],
    )
    monkeypatch.setattr(gp_mod.settings.general, "provider_priorities", {})

    assert gp_mod.get_providers_sorted() == [
        "subdl",
        "opensubtitlescom",
        "autotranslate",
        "whisperai",
    ]
    assert gp_mod.get_provider_priority("subdl") < gp_mod.get_provider_priority(
        "autotranslate"
    )
    assert gp_mod.get_provider_priority("autotranslate") < gp_mod.get_provider_priority(
        "whisperai"
    )

    # Explicit user priority override (e.g. autotranslate ahead of subtitlecat) is respected.
    monkeypatch.setattr(
        gp_mod,
        "get_providers",
        lambda include_throttled=False: [
            "subtitlecat",
            "autotranslate",
            "opensubtitlescom",
            "whisperai",
        ],
    )
    monkeypatch.setattr(
        gp_mod.settings.general,
        "provider_priorities",
        {"opensubtitlescom": 10, "autotranslate": 20, "subtitlecat": 30},
    )
    assert gp_mod.get_providers_sorted() == [
        "opensubtitlescom",
        "autotranslate",
        "subtitlecat",
        "whisperai",
    ]


class _RegularSub(Subtitle):
    provider_name = "test_regular"
    hash_verifiable = False

    def __init__(self, language, video, matches):
        super().__init__(language)
        self._video = video
        self._matches = set(matches)
        self.release_info = "Regular.Release.1080p"

    @property
    def id(self):
        return f"regular:{self.language}"

    def get_matches(self, video):
        del video
        return set(self._matches)


class _WhisperSub(Subtitle):
    provider_name = "whisperai"
    hash_verifiable = False

    def __init__(self, language, video):
        super().__init__(language)
        self._video = video
        self.matches = {"hash"}
        self.release_info = "WhisperAI"

    @property
    def id(self):
        return f"whisperai:{self.language}"

    def get_matches(self, video):
        del video
        return {"hash"}


def _episode(tmp_path):
    p = tmp_path / "Show.S01E01.mkv"
    p.write_bytes(b"video")
    ep = Episode(str(p), "Show", 1, [1])
    ep.original_path = str(p)
    ep.subtitle_languages = set()
    return ep


def test_score_mode_prefers_regular_over_autotranslate_and_whisper_last(
    tmp_path, monkeypatch
):
    video = _episode(tmp_path)
    lang = Language("hun")
    candidate = types.SimpleNamespace(
        kind="file",
        source_path=str(tmp_path / "Show.S01E01.en.srt"),
        effective_lang="en",
        display_name="Show.S01E01.en.srt",
    )

    state = {
        "regular_matches": {"series", "season", "episode"},
        "regular_ok": True,
        "at_ok": True,
    }

    class _FakeRegular(Provider):
        provider_name = "test_regular"
        languages = {lang}
        video_types = (Episode,)

        def initialize(self):
            return True

        def terminate(self):
            return True

        def list_subtitles(self, vid, langs):
            if not state["regular_matches"]:
                return []
            return [_RegularSub(lang, vid, state["regular_matches"])]

        def download_subtitle(self, subtitle):
            if state["regular_ok"]:
                subtitle.content = b"1\n00:00:01,000 --> 00:00:02,000\nRegular\n"

    class _FakeAutoTranslateSubtitle(Subtitle):
        provider_name = "autotranslate"
        hash_verifiable = False
        hearing_impaired_verifiable = True

        def __init__(self, target_language, cand, vid):
            super().__init__(
                target_language,
                hearing_impaired=bool(getattr(target_language, "hi", False)),
                page_link=getattr(vid, "original_path", None),
            )
            self.candidate = cand
            self.ai_translated = True
            self.matches = {"hash"}

        def get_matches(self, vid):
            matches = {"hash"}
            if self.language.hi:
                matches.add("hearing_impaired")
            return matches

        @property
        def id(self):
            return f"autotranslate:file:{self.candidate.source_path}:{self.language}"

    class _FakeAutoTranslate(Provider):
        provider_name = "autotranslate"
        languages = {lang}
        video_types = (Episode,)

        def initialize(self):
            return True

        def terminate(self):
            return True

        def list_subtitles(self, vid, langs):
            return [_FakeAutoTranslateSubtitle(lang, candidate, vid)]

        def download_subtitle(self, subtitle):
            if state["at_ok"]:
                subtitle.content = b"1\n00:00:01,000 --> 00:00:02,000\nTranslated\n"

    whisper_list_calls = 0

    class _FakeWhisper(Provider):
        provider_name = "whisperai"
        languages = {lang}
        video_types = (Episode,)

        def initialize(self):
            return True

        def terminate(self):
            return True

        def list_subtitles(self, vid, langs):
            nonlocal whisper_list_calls
            whisper_list_calls += 1
            return [_WhisperSub(lang, vid)]

        def download_subtitle(self, subtitle):
            subtitle.content = b"1\n00:00:01,000 --> 00:00:02,000\nWhisper\n"

    monkeypatch.setitem(provider_registry._providers, "test_regular", _FakeRegular)
    monkeypatch.setitem(
        provider_registry._providers, "autotranslate", _FakeAutoTranslate
    )
    monkeypatch.setitem(provider_registry._providers, "whisperai", _FakeWhisper)

    # Case 1: Score-only mode (use_provider_priority=False): regular provider meets min_score
    # -> regular beats autotranslate even though autotranslate has a hash match score, and
    # whisperai is not even listed.
    pool = SZAsyncProviderPool(providers=["test_regular", "autotranslate", "whisperai"])
    try:
        res1 = download_best_subtitles(
            {video},
            {lang},
            pool,
            min_score=100,
            use_provider_priority=False,
            fallback_allowed=True,
        )
        assert [s.provider_name for s in res1[video]] == ["test_regular"]
        assert whisper_list_calls == 0

        # Case 2: Regular returns nothing -> autotranslate runs before whisperai, and
        # whisperai is still not listed.
        state["regular_matches"] = set()
        res2 = download_best_subtitles(
            {video},
            {lang},
            pool,
            min_score=100,
            use_provider_priority=False,
            fallback_allowed=True,
        )
        assert [s.provider_name for s in res2[video]] == ["autotranslate"]
        assert whisper_list_calls == 0

        # Case 3: Both regular and autotranslate fail -> whisperai is listed and runs
        # when fallback_allowed=True.
        state["at_ok"] = False
        res3 = download_best_subtitles(
            {video},
            {lang},
            pool,
            min_score=100,
            use_provider_priority=False,
            fallback_allowed=True,
        )
        assert [s.provider_name for s in res3[video]] == ["whisperai"]
        assert whisper_list_calls == 1

        # Case 4: Both fail and fallback_allowed=False -> whisperai is neither listed nor run.
        res4 = download_best_subtitles(
            {video},
            {lang},
            pool,
            min_score=100,
            use_provider_priority=False,
            fallback_allowed=False,
        )
        assert res4[video] == []
        assert whisper_list_calls == 1
    finally:
        pool.terminate()


def test_deduplicating_explicit_search_preserves_ignore_exclusions_override(
    monkeypatch,
):
    from app import jobs_queue as jq_mod

    monkeypatch.setattr(jq_mod, "_job_event", lambda *_a, **_k: None)
    queue = jq_mod.JobsQueue()
    # 1. Automated search queues with ignore_exclusions=False; explicit user Search upgrades it in place.
    first_id = queue.feed_jobs_pending_queue(
        job_name="Downloading missing subtitles for Movie (2020)",
        module="subtitles.mass_download.movies",
        func="movies_download_subtitles",
        kwargs={
            "no": 42,
            "job_sub_function": False,
            "arr_instance_id": 1,
            "ignore_exclusions": False,
        },
        is_progress=True,
    )
    assert first_id == 1
    second_id = queue.feed_jobs_pending_queue(
        job_name="Downloading missing subtitles for Movie (2020)",
        module="subtitles.mass_download.movies",
        func="movies_download_subtitles",
        kwargs={
            "no": 42,
            "job_sub_function": False,
            "arr_instance_id": 1,
            "ignore_exclusions": True,
        },
        is_progress=True,
    )
    assert second_id is False
    assert len(queue.jobs_pending_queue) == 1
    assert queue.jobs_pending_queue[0].kwargs["ignore_exclusions"] is True

    # 2. If a non-override job is already running, an explicit Search with ignore_exclusions=True
    #    is queued separately rather than silently dropped.
    running_job = queue.jobs_pending_queue.popleft()
    running_job.kwargs["ignore_exclusions"] = False
    queue.jobs_running_queue.append(running_job)
    third_id = queue.feed_jobs_pending_queue(
        job_name="Downloading missing subtitles for Movie (2020)",
        module="subtitles.mass_download.movies",
        func="movies_download_subtitles",
        kwargs={
            "no": 42,
            "job_sub_function": False,
            "arr_instance_id": 1,
            "ignore_exclusions": True,
        },
        is_progress=True,
    )
    assert third_id == 2
    assert len(queue.jobs_pending_queue) == 1
    assert queue.jobs_pending_queue[0].kwargs["ignore_exclusions"] is True
