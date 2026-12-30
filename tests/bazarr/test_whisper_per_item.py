# coding=utf-8
"""WhisperAI per-item fallback overrides, on-demand transcription, and API endpoints."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from flask import Flask
from sqlalchemy import insert, select
from subzero.language import Language

from app.database import (
    TableArrInstances,
    TableEpisodes,
    TableHistory,
    TableHistoryMovie,
    TableHistorySports,
    TableLanguagesProfiles,
    TableMovies,
    TableShows,
    TableSportsEvents,
    TableSportsLeagues,
)

pytestmark = pytest.mark.usefixtures("languages_loaded")

HEADERS = {"X-API-KEY": "synthetic-bazarr-key"}


def _make_settings(*, use_whisper=False, use_whisper_series=False):
    return SimpleNamespace(
        general=SimpleNamespace(
            use_whisper_fallback=use_whisper,
            use_whisper_fallback_series=use_whisper_series,
            enabled_providers=["whisperai"],
            disabled_providers=[],
            utf8_encode=True,
            single_language=False,
            chmod_enabled=False,
            chmod="0644",
            dont_notify_manual_actions=False,
            minimum_score=70,
            minimum_score_movie=70,
            minimum_score_sports=70,
            use_postprocessing=False,
            postprocessing_cmd="",
            use_postprocessing_threshold=False,
            postprocessing_threshold=0,
            use_postprocessing_threshold_movie=False,
            postprocessing_threshold_movie=0,
            use_plex=False,
        ),
        translator=SimpleNamespace(min_source_score=0),
        plex=SimpleNamespace(set_episode_added=False, set_movie_added=False),
    )


def test_resolve_whisper_fallback_precedence():
    from subtitles.whisper import resolve_whisper_fallback

    s_both_off = _make_settings(use_whisper=False, use_whisper_series=False)
    s_movie_only = _make_settings(use_whisper=True, use_whisper_series=False)
    s_both_on = _make_settings(use_whisper=True, use_whisper_series=True)

    # Item override wins over series and globals
    assert (
        resolve_whisper_fallback(
            "series", series_override=False, item_override=True, settings_obj=s_both_off
        )
        is True
    )
    assert (
        resolve_whisper_fallback(
            "series", series_override=True, item_override=False, settings_obj=s_both_on
        )
        is False
    )
    assert (
        resolve_whisper_fallback(
            "movie", item_override=True, default_global=False, settings_obj=s_both_off
        )
        is True
    )
    assert (
        resolve_whisper_fallback("sports", item_override=False, settings_obj=s_both_on)
        is False
    )

    # Series override wins over globals for series only
    assert (
        resolve_whisper_fallback(
            "series", series_override=True, item_override=None, settings_obj=s_both_off
        )
        is True
    )
    assert (
        resolve_whisper_fallback(
            "series", series_override=False, item_override=None, settings_obj=s_both_on
        )
        is False
    )
    assert (
        resolve_whisper_fallback(
            "movie", series_override=True, item_override=None, settings_obj=s_both_off
        )
        is False
    )

    # Caller default_global applies when overrides are None
    assert (
        resolve_whisper_fallback(
            "movie", item_override=None, default_global=False, settings_obj=s_both_on
        )
        is False
    )
    assert (
        resolve_whisper_fallback(
            "series", item_override=None, default_global=True, settings_obj=s_both_off
        )
        is True
    )

    # Global fallback defaults when default_global is None
    assert resolve_whisper_fallback("movie", settings_obj=s_movie_only) is True
    assert resolve_whisper_fallback("sports", settings_obj=s_movie_only) is True
    assert resolve_whisper_fallback("series", settings_obj=s_movie_only) is False
    assert resolve_whisper_fallback("series", settings_obj=s_both_on) is True


def test_callers_wire_resolve_whisper_fallback(schema_session, monkeypatch, tmp_path):
    import app.database as app_db
    import sportarr.automatic as sport_auto
    import subtitles.mass_download.movies as md_movies
    import subtitles.mass_download.series as md_series
    import subtitles.wanted.forced as wanted_forced
    import subtitles.wanted.movies as wanted_movies
    import subtitles.wanted.series as wanted_series

    monkeypatch.setattr(app_db, "database", schema_session)
    app_db.region.invalidate()

    movie_path = tmp_path / "movie.mkv"
    ep_path = tmp_path / "ep.mkv"
    sport_path = tmp_path / "sport.mkv"
    for p in (movie_path, ep_path, sport_path):
        p.write_bytes(b"video")

    schema_session.execute(
        insert(TableArrInstances).values(
            id=1,
            kind="sportarr",
            stable_key="sportarr-1",
            name="Sportarr",
            enabled=1,
            port=4000,
        )
    )
    schema_session.execute(
        insert(TableLanguagesProfiles).values(
            profileId=1,
            name="En",
            items='[{"language":"en","hi":"False","forced":"False"}]',
        )
    )
    schema_session.execute(
        insert(TableShows).values(
            id=1,
            arr_instance_id=1,
            sonarrSeriesId=10,
            title="Show",
            path=str(tmp_path),
            profileId=1,
            whisper_fallback=True,
        )
    )
    schema_session.execute(
        insert(TableEpisodes).values(
            id=1,
            arr_instance_id=1,
            series_id=1,
            sonarrSeriesId=10,
            sonarrEpisodeId=101,
            title="Ep",
            path=str(ep_path),
            season=1,
            episode=1,
            missing_subtitles="['en']",
            subtitles="[]",
            monitored="True",
            whisper_fallback=False,
        )
    )
    schema_session.execute(
        insert(TableMovies).values(
            id=1,
            arr_instance_id=1,
            radarrId=20,
            tmdbId="200",
            title="Movie",
            path=str(movie_path),
            profileId=1,
            missing_subtitles="['en']",
            subtitles="[]",
            monitored="True",
            whisper_fallback=True,
        )
    )
    schema_session.execute(
        insert(TableSportsLeagues).values(
            id=1,
            arr_instance_id=1,
            sportarrLeagueId=30,
            title="League",
            profileId=1,
            monitored="True",
            tags="[]",
            sport="Soccer",
        )
    )
    schema_session.execute(
        insert(TableSportsEvents).values(
            id=1,
            arr_instance_id=1,
            league_id=1,
            sportarrEventId=40,
            file_id=400,
            path=str(sport_path),
            title="Match",
            monitored="True",
            missing_subtitles="['en']",
            subtitles="[]",
            whisper_fallback=True,
        )
    )
    schema_session.commit()

    seen_fallbacks = []

    def capture_generate(*args, **kwargs):
        seen_fallbacks.append(kwargs.get("fallback_allowed"))
        return iter([])

    # 1. wanted/movies.py: movie whisper_fallback=True overrides global False
    monkeypatch.setattr(wanted_movies, "database", schema_session)
    monkeypatch.setattr(wanted_movies, "get_providers", lambda: ["provider"])
    monkeypatch.setattr(
        wanted_movies, "get_profiles_list", lambda profile_id=None: {"items": []}
    )
    monkeypatch.setattr(wanted_movies, "get_audio_profile_languages", lambda v: [])
    monkeypatch.setattr(wanted_movies, "is_search_active", lambda **kw: True)
    monkeypatch.setattr(wanted_movies, "updateFailedAttempts", lambda **kw: "[]")
    monkeypatch.setattr(wanted_movies, "generate_subtitles", capture_generate)
    monkeypatch.setattr(wanted_movies, "settings", _make_settings(use_whisper=False))
    monkeypatch.setattr(wanted_movies.path_mappings, "path_replace_movie", lambda p: p)
    wanted_movies.wanted_download_subtitles_movie(
        20, arr_instance_id=1, translation_gate=False
    )
    assert seen_fallbacks[-1] is True

    # 2. mass_download/movies.py: inherit -> False (even if global True), override True -> True
    monkeypatch.setattr(md_movies, "database", schema_session)
    monkeypatch.setattr(md_movies, "get_providers", lambda: ["provider"])
    monkeypatch.setattr(md_movies, "get_audio_profile_languages", lambda v: [])
    monkeypatch.setattr(md_movies, "generate_subtitles", capture_generate)
    monkeypatch.setattr(md_movies, "settings", _make_settings(use_whisper=True))
    monkeypatch.setattr(
        md_movies.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(md_movies.jobs_queue, "update_job_progress", lambda **kw: None)
    monkeypatch.setattr(md_movies.jobs_queue, "update_job_name", lambda **kw: None)
    md_movies.movies_download_subtitles(20, job_id=1, arr_instance_id=1)
    assert seen_fallbacks[-1] is True

    schema_session.execute(
        sa.update(TableMovies).where(TableMovies.id == 1).values(whisper_fallback=None)
    )
    schema_session.commit()
    md_movies.movies_download_subtitles(20, job_id=1, arr_instance_id=1)
    assert seen_fallbacks[-1] is False

    # 3. wanted/series.py: series=True, episode=False -> episode wins (False)
    monkeypatch.setattr(wanted_series, "database", schema_session)
    monkeypatch.setattr(wanted_series, "get_providers", lambda: ["provider"])
    monkeypatch.setattr(
        wanted_series, "get_profiles_list", lambda profile_id=None: {"items": []}
    )
    monkeypatch.setattr(wanted_series, "get_audio_profile_languages", lambda v: [])
    monkeypatch.setattr(wanted_series, "is_search_active", lambda **kw: True)
    monkeypatch.setattr(wanted_series, "updateFailedAttempts", lambda **kw: "[]")
    monkeypatch.setattr(wanted_series, "generate_subtitles", capture_generate)
    monkeypatch.setattr(
        wanted_series,
        "settings",
        _make_settings(use_whisper=True, use_whisper_series=True),
    )
    monkeypatch.setattr(wanted_series.path_mappings, "path_replace", lambda p: p)
    wanted_series.wanted_download_subtitles(
        101, arr_instance_id=1, translation_gate=False
    )
    assert seen_fallbacks[-1] is False

    # Episode=None -> inherits series=True even with globals off
    schema_session.execute(
        sa.update(TableEpisodes)
        .where(TableEpisodes.id == 1)
        .values(whisper_fallback=None)
    )
    schema_session.commit()
    monkeypatch.setattr(
        wanted_series,
        "settings",
        _make_settings(use_whisper=False, use_whisper_series=False),
    )
    before_calls = len(seen_fallbacks)
    wanted_series.wanted_download_subtitles(
        101, arr_instance_id=1, translation_gate=False
    )
    assert len(seen_fallbacks) == before_calls + 1
    assert seen_fallbacks[-1] is True

    # Scheduled wanted series search preserves global use_whisper_fallback even when
    # use_whisper_fallback_series (single-series search toggle) is False and no item overrides exist.
    schema_session.execute(
        sa.update(TableShows).where(TableShows.id == 1).values(whisper_fallback=None)
    )
    schema_session.execute(
        sa.update(TableEpisodes)
        .where(TableEpisodes.id == 1)
        .values(whisper_fallback=None)
    )
    schema_session.commit()
    monkeypatch.setattr(
        wanted_series,
        "settings",
        _make_settings(use_whisper=True, use_whisper_series=False),
    )
    monkeypatch.setattr(wanted_series, "get_providers", lambda: [])
    monkeypatch.setattr(
        "subtitles.whisper_runtime.whisper_availability",
        lambda: {"available": True},
    )
    before_calls = len(seen_fallbacks)
    wanted_series.wanted_download_subtitles(
        101, arr_instance_id=1, translation_gate=False
    )
    assert len(seen_fallbacks) == before_calls + 1
    assert seen_fallbacks[-1] is True

    # Restore series=True for the mass_download/series.py check below.
    schema_session.execute(
        sa.update(TableShows).where(TableShows.id == 1).values(whisper_fallback=True)
    )
    schema_session.commit()
    monkeypatch.setattr(wanted_series, "get_providers", lambda: ["provider"])

    # 4. mass_download/series.py: inherits series=True with globals off -> True
    monkeypatch.setattr(md_series, "database", schema_session)
    monkeypatch.setattr(md_series, "get_providers", lambda: ["provider"])
    monkeypatch.setattr(md_series, "get_exclusion_clause", lambda kind: [])
    monkeypatch.setattr(md_series, "get_audio_profile_languages", lambda v: [])
    monkeypatch.setattr(md_series, "generate_subtitles", capture_generate)
    monkeypatch.setattr(
        md_series,
        "settings",
        _make_settings(use_whisper=False, use_whisper_series=False),
    )
    monkeypatch.setattr(
        md_series.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(md_series.jobs_queue, "update_job_progress", lambda **kw: None)
    monkeypatch.setattr(md_series.jobs_queue, "update_job_name", lambda **kw: None)
    md_series.episode_download_subtitles(
        101, job_id=1, fallback_allowed=False, arr_instance_id=1
    )
    assert seen_fallbacks[-1] is True

    # 5. wanted/forced.py: honors series_whisper_fallback / whisper_fallback when fallback_allowed is None
    forced_seen = []
    monkeypatch.setattr(
        wanted_forced,
        "_run",
        lambda ep, **kw: (
            forced_seen.append(kw.get("fallback_allowed")) or Mock(complete=True)
        ),
    )
    monkeypatch.setattr(
        wanted_forced,
        "settings",
        _make_settings(use_whisper=False, use_whisper_series=False),
    )
    wanted_forced.run_forced_search(
        SimpleNamespace(
            whisper_fallback=None, series_whisper_fallback=True, profileId=1
        )
    )
    assert forced_seen[-1] is True
    wanted_forced.run_forced_search(
        SimpleNamespace(
            whisper_fallback=False, series_whisper_fallback=True, profileId=1
        )
    )
    assert forced_seen[-1] is False

    # 6. sportarr/automatic.py: event whisper_fallback=True overrides global False
    sport_seen = []
    monkeypatch.setattr(sport_auto, "database", schema_session)
    monkeypatch.setattr(sport_auto, "settings", _make_settings(use_whisper=False))
    monkeypatch.setattr(
        sport_auto,
        "resolve_event_in_session",
        lambda db, eid, owner: SimpleNamespace(
            event_id=1,
            league_id=1,
            arr_instance_id=1,
            profile_id=1,
            mapped_path=str(sport_path),
            original_path=str(sport_path),
        ),
    )
    monkeypatch.setattr(sport_auto, "eligibility", lambda db, ctx: None)
    monkeypatch.setattr(sport_auto, "candidate_signature", lambda ctx: ("sig",))
    monkeypatch.setattr(
        sport_auto,
        "require_sportarr",
        lambda db, owner: SimpleNamespace(path_mappings="[]"),
    )
    monkeypatch.setattr(
        sport_auto,
        "get_sports_settings",
        lambda inst: {
            "minimum_score": 70,
            "only_monitored": False,
            "excluded_tags": [],
            "excluded_sports": [],
        },
    )
    monkeypatch.setattr(
        sport_auto,
        "get_profiles_list",
        lambda pid: {
            "originalFormat": False,
            "items": [{"language": "en", "hi": "False", "forced": "False"}],
        },
    )
    monkeypatch.setattr(sport_auto, "store_subtitles_sports", lambda *a, **kw: None)
    monkeypatch.setattr(
        sport_auto,
        "_init_pool",
        lambda *a, **kw: SimpleNamespace(
            providers=["whisperai"], terminate=lambda: None
        ),
    )
    monkeypatch.setattr(
        sport_auto,
        "get_video",
        lambda *a, **kw: SimpleNamespace(original_path=str(sport_path)),
    )
    monkeypatch.setattr(
        sport_auto,
        "_provider_result",
        lambda *a, **kw: sport_seen.append(kw.get("fallback_allowed")) or [],
    )
    sport_auto.search_event(1, 1, language="en")
    assert sport_seen[-1] is True


def test_pre_queue_validation_checks_whisper_state(monkeypatch):
    import subtitles.whisper as whisper_mod
    from subtitles.whisper import WhisperUnavailableError, ensure_whisper_available

    monkeypatch.setattr(whisper_mod, "_ensure_provider_hub_registered", lambda: None)
    monkeypatch.setattr(whisper_mod.provider_registry, "names", lambda: [])
    with pytest.raises(WhisperUnavailableError) as exc_info:
        ensure_whisper_available()
    assert exc_info.value.status_code == 503

    monkeypatch.setattr(whisper_mod.provider_registry, "names", lambda: ["whisperai"])
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    whisper_mod.settings.general.enabled_providers = []
    with pytest.raises(WhisperUnavailableError) as exc_info:
        ensure_whisper_available()
    assert exc_info.value.status_code == 409

    whisper_mod.settings.general.enabled_providers = ["whisperai"]
    monkeypatch.setattr(
        whisper_mod, "_runtime_blocked_provider_ids", lambda: {"whisperai"}
    )
    with pytest.raises(WhisperUnavailableError) as exc_info:
        ensure_whisper_available()
    assert exc_info.value.status_code == 503

    monkeypatch.setattr(whisper_mod, "_runtime_blocked_provider_ids", lambda: set())
    monkeypatch.setattr(whisper_mod, "_provider_detached", lambda name: False)
    monkeypatch.setattr(whisper_mod, "provider_is_throttled", lambda name: False)
    monkeypatch.setattr(whisper_mod, "_whisper_hub_installation", lambda: None)
    monkeypatch.setattr(
        whisper_mod, "get_providers_auth", lambda: {"whisperai": {"endpoint": ""}}
    )
    with pytest.raises(WhisperUnavailableError) as exc_info:
        ensure_whisper_available()
    assert exc_info.value.status_code == 409

    monkeypatch.setattr(
        whisper_mod,
        "get_providers_auth",
        lambda: {"whisperai": {"endpoint": "http://127.0.0.1:9000"}},
    )
    ensure_whisper_available()


def _seed_media_db(session, tmp_path):
    ep_file = tmp_path / "show" / "s01e01.mkv"
    ep_file.parent.mkdir(parents=True, exist_ok=True)
    ep_file.write_bytes(b"video")

    mv_file = tmp_path / "movies" / "film.mkv"
    mv_file.parent.mkdir(parents=True, exist_ok=True)
    mv_file.write_bytes(b"video")

    sp_file = tmp_path / "sports" / "match.mkv"
    sp_file.parent.mkdir(parents=True, exist_ok=True)
    sp_file.write_bytes(b"video")

    session.add_all(
        [
            TableArrInstances(
                id=1,
                kind="sportarr",
                stable_key="sportarr-1",
                name="Sportarr 1",
                enabled=1,
                port=4000,
                path_mappings="[]",
            ),
            TableArrInstances(
                id=2,
                kind="sonarr",
                stable_key="sonarr-2",
                name="Sonarr 2",
                enabled=1,
                port=8989,
                path_mappings="[]",
            ),
            TableLanguagesProfiles(
                profileId=1,
                name="En + Fr",
                items='[{"language":"en","hi":"False","forced":"False"},{"language":"fr","hi":"False","forced":"False","translate_from":"en"}]',
                originalFormat=0,
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            TableShows(
                id=1,
                arr_instance_id=1,
                sonarrSeriesId=10,
                title="Show One",
                path=str(ep_file.parent),
                profileId=1,
                whisper_fallback=None,
            ),
            TableShows(
                id=2,
                arr_instance_id=2,
                sonarrSeriesId=10,
                title="Show Two",
                path=str(ep_file.parent),
                profileId=1,
                whisper_fallback=False,
            ),
            TableMovies(
                id=1,
                arr_instance_id=1,
                radarrId=20,
                tmdbId="200",
                title="Film One",
                path=str(mv_file),
                profileId=1,
                audio_language="['English']",
                subtitles="[]",
                missing_subtitles="['en']",
                monitored="True",
            ),
            TableMovies(
                id=2,
                arr_instance_id=2,
                radarrId=20,
                tmdbId="201",
                title="Film Two",
                path=str(mv_file),
                profileId=1,
                audio_language="['English']",
                subtitles="[]",
                missing_subtitles="['en']",
                monitored="True",
            ),
            TableSportsLeagues(
                id=1,
                arr_instance_id=1,
                sportarrLeagueId=30,
                title="League One",
                profileId=1,
                monitored="True",
                tags="[]",
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            TableEpisodes(
                id=1,
                arr_instance_id=1,
                series_id=1,
                sonarrSeriesId=10,
                sonarrEpisodeId=101,
                title="Pilot",
                path=str(ep_file),
                season=1,
                episode=1,
                audio_language="['English']",
                subtitles="[]",
                missing_subtitles="['en']",
                monitored="True",
            ),
            TableEpisodes(
                id=2,
                arr_instance_id=2,
                series_id=2,
                sonarrSeriesId=10,
                sonarrEpisodeId=101,
                title="Pilot Two",
                path=str(ep_file),
                season=1,
                episode=1,
                audio_language="['English']",
                subtitles="[]",
                missing_subtitles="['en']",
                monitored="True",
            ),
            TableSportsEvents(
                id=1,
                arr_instance_id=1,
                league_id=1,
                sportarrEventId=40,
                file_id=400,
                path=str(sp_file),
                title="Match One",
                monitored="True",
                audio_language="['English']",
                subtitles="[]",
                missing_subtitles="['en']",
            ),
        ]
    )
    session.commit()
    return ep_file, mv_file, sp_file


def _bind_db(monkeypatch, session):
    import app.database as app_db
    import arr_instances.resolution as arr_res
    import radarr.history as radarr_hist
    import sonarr.history as sonarr_hist
    import sportarr.history as sport_hist
    import sportarr.profile_hooks as sport_hooks
    import sportarr.subtitles as sport_subs
    import subtitles.mismatch as mismatch_mod
    import subtitles.processing as proc_mod
    import subtitles.whisper as whisper_mod
    from api.episodes import episodes as ep_api
    from api.movies import movies as mv_api
    from api.series import series as sr_api
    from api.sports import events as sp_events_api

    for mod in (
        app_db,
        arr_res,
        radarr_hist,
        sonarr_hist,
        sport_hist,
        sport_hooks,
        sport_subs,
        mismatch_mod,
        proc_mod,
        whisper_mod,
        ep_api,
        mv_api,
        sr_api,
        sp_events_api,
    ):
        if hasattr(mod, "database"):
            monkeypatch.setattr(mod, "database", session)
        if hasattr(mod, "event_stream"):
            monkeypatch.setattr(mod, "event_stream", lambda **kw: None)
    app_db.region.invalidate()


class _FakeWhisperSubtitle:
    def __init__(
        self, lang_alpha3="eng", content=b"1\n00:00:00,000 --> 00:00:02,000\nHello\n"
    ):
        self.provider_name = "whisperai"
        self.id = "whisperai-abc123"
        self.language = Language(lang_alpha3)
        self.content = content
        self.format = "srt"
        self.score = 80
        self.matches = {"title"}
        self.uploader = None
        self.release_info = "transcribe english audio -> english SRT"
        self.mods = None
        self.storage_path = None
        self.hearing_impaired = False
        self.ai_translated = False
        self.encoding = "utf-8"

    def is_valid(self):
        return bool(self.content)


@pytest.mark.parametrize("translate", [False, True])
def test_transcribe_episode_persists_before_processing_and_terminates_pool(
    schema_session, monkeypatch, tmp_path, translate
):
    import subtitles.whisper as whisper_mod
    import subtitles.processing as proc_mod

    ep_file, _, _ = _seed_media_db(schema_session, tmp_path)
    _bind_db(monkeypatch, schema_session)
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    monkeypatch.setattr(proc_mod, "settings", _make_settings())
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(
        proc_mod.path_mappings, "path_replace_reverse_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(whisper_mod, "store_subtitles", lambda *a, **kw: None)
    monkeypatch.setattr(whisper_mod, "send_notifications", lambda *a, **kw: None)
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **kw: None)
    monkeypatch.setattr(proc_mod, "event_stream", lambda **kw: None)
    monkeypatch.setattr(proc_mod, "notify_sonarr", lambda *a, **kw: None)
    monkeypatch.setattr(proc_mod, "call_external_webhook", lambda **kw: None)
    monkeypatch.setattr(proc_mod, "_trigger_combine", lambda *a, **kw: None)
    monkeypatch.setattr(proc_mod, "_defaul_sync_checker", lambda sub: False)
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda arr_id: None)
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *a, **kw: SimpleNamespace(original_path=path, name=path),
    )

    events = []
    pool_calls = []

    class FakePool:
        providers = ["whisperai"]

        def list_subtitles_prioritized(self, video, langs, **kwargs):
            pool_calls.append(("list", kwargs.get("provider_order")))
            return [_FakeWhisperSubtitle()]

        def download_fallback_subtitles(self, listed, video, langs, **kwargs):
            pool_calls.append(("download", len(listed)))
            return listed

        def terminate(self):
            pool_calls.append(("terminate",))

    def fake_init_pool(media_type, profile_id=None, providers=None, context=None):
        pool_calls.append(("init", providers))
        return FakePool()

    monkeypatch.setattr(whisper_mod, "_init_pool", fake_init_pool)

    def fake_save_subtitles(video_path, subs, **kwargs):
        sub = subs[0]
        dest = str(ep_file.with_suffix(".en.srt"))
        kwargs["write_subtitle"](dest, sub.content)
        sub.storage_path = dest
        events.append(("saved", dest, ep_file.with_suffix(".en.srt").exists()))
        return [sub]

    monkeypatch.setattr(whisper_mod, "save_subtitles", fake_save_subtitles)

    orig_process = proc_mod.process_subtitle

    def spy_process_subtitle(**kwargs):
        events.append(
            ("process", kwargs.get("auto_translate"), kwargs["subtitle"].storage_path)
        )
        return orig_process(**kwargs)

    monkeypatch.setattr(whisper_mod, "process_subtitle", spy_process_subtitle)

    auto_translate_calls = []
    monkeypatch.setattr(
        proc_mod,
        "_trigger_auto_translation",
        lambda *a, **kw: auto_translate_calls.append((a, kw)),
    )

    result = whisper_mod.transcribe_item_with_whisper(
        "episode",
        language="en",
        translate=translate,
        arr_instance_id=1,
        series_id=10,
        episode_id=101,
    )

    assert pool_calls == [
        ("init", ["whisperai"]),
        ("list", ["whisperai"]),
        ("download", 1),
        ("terminate",),
    ]
    assert events[0][0] == "saved" and events[0][2] is True
    assert events[1][0] == "process" and events[1][1] is translate
    assert bool(auto_translate_calls) is translate
    assert result.provider == "whisperai"

    rows = schema_session.execute(select(TableHistory)).scalars().all()
    assert len(rows) == 1
    assert rows[0].provider == "whisperai"
    assert "transcribed on demand with WhisperAI" in rows[0].description


@pytest.mark.parametrize("translate", [False, True])
def test_transcribe_movie_persists_before_processing_and_records_history(
    schema_session, monkeypatch, tmp_path, translate
):
    import subtitles.processing as proc_mod
    import subtitles.whisper as whisper_mod

    _, mv_file, _ = _seed_media_db(schema_session, tmp_path)
    _bind_db(monkeypatch, schema_session)
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    monkeypatch.setattr(proc_mod, "settings", _make_settings())
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(
        proc_mod.path_mappings, "path_replace_reverse_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(whisper_mod, "store_subtitles_movie", lambda *a, **kw: None)
    monkeypatch.setattr(whisper_mod, "send_notifications_movie", lambda *a, **kw: None)
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **kw: None)
    monkeypatch.setattr(proc_mod, "event_stream", lambda **kw: None)
    monkeypatch.setattr(proc_mod, "notify_radarr", lambda *a, **kw: None)
    monkeypatch.setattr(proc_mod, "call_external_webhook", lambda **kw: None)
    monkeypatch.setattr(proc_mod, "_trigger_combine", lambda *a, **kw: None)
    monkeypatch.setattr(proc_mod, "_defaul_sync_checker", lambda sub: False)
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda arr_id: None)
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *a, **kw: SimpleNamespace(original_path=path, name=path),
    )

    class FakePool:
        providers = ["whisperai"]

        def list_subtitles_prioritized(self, video, langs, **kwargs):
            return [_FakeWhisperSubtitle()]

        def download_fallback_subtitles(self, listed, video, langs, **kwargs):
            return listed

        def terminate(self):
            pass

    monkeypatch.setattr(whisper_mod, "_init_pool", lambda *a, **kw: FakePool())

    def fake_save_subtitles(video_path, subs, **kwargs):
        sub = subs[0]
        dest = str(mv_file.with_suffix(".en.srt"))
        kwargs["write_subtitle"](dest, sub.content)
        sub.storage_path = dest
        return [sub]

    monkeypatch.setattr(whisper_mod, "save_subtitles", fake_save_subtitles)
    auto_translate_calls = []
    monkeypatch.setattr(
        proc_mod,
        "_trigger_auto_translation",
        lambda *a, **kw: auto_translate_calls.append((a, kw)),
    )

    result = whisper_mod.transcribe_item_with_whisper(
        "movie",
        language="en",
        translate=translate,
        arr_instance_id=1,
        radarr_id=20,
    )

    assert bool(auto_translate_calls) is translate
    assert result.provider == "whisperai"

    rows = schema_session.execute(select(TableHistoryMovie)).scalars().all()
    assert len(rows) == 1
    assert rows[0].provider == "whisperai"
    assert "transcribed on demand with WhisperAI" in rows[0].description


def test_transcribe_pool_terminated_on_error(schema_session, monkeypatch, tmp_path):
    import subtitles.whisper as whisper_mod

    _seed_media_db(schema_session, tmp_path)
    monkeypatch.setattr(whisper_mod, "database", schema_session)
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *a, **kw: SimpleNamespace(original_path=path, name=path),
    )

    terminated = []

    class BrokenPool:
        providers = ["whisperai"]

        def list_subtitles_prioritized(self, *a, **kw):
            raise RuntimeError("boom")

        def terminate(self):
            terminated.append(True)

    monkeypatch.setattr(whisper_mod, "_init_pool", lambda *a, **kw: BrokenPool())
    with pytest.raises(RuntimeError, match="boom"):
        whisper_mod.transcribe_item_with_whisper(
            "movie", language="en", arr_instance_id=1, radarr_id=20
        )
    assert terminated == [True]


@pytest.mark.parametrize("translate", [False, True])
def test_transcribe_sports_uses_publication_guard_and_history(
    schema_session, monkeypatch, tmp_path, translate
):
    import sportarr.subtitles as sport_subs
    import sportarr.profile_hooks as sport_hooks
    import subtitles.processing as proc_mod
    import subtitles.whisper as whisper_mod

    _, _, sp_file = _seed_media_db(schema_session, tmp_path)
    _bind_db(monkeypatch, schema_session)
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    monkeypatch.setattr(proc_mod, "settings", _make_settings())
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(whisper_mod, "store_subtitles_sports", lambda *a, **kw: None)
    monkeypatch.setattr(whisper_mod, "send_notifications_sports", lambda *a, **kw: None)
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **kw: None)
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda arr_id: None)
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *a, **kw: SimpleNamespace(original_path=path, name=path),
    )
    monkeypatch.setattr(proc_mod, "_defaul_sync_checker", lambda sub: False)
    monkeypatch.setattr(proc_mod, "call_external_webhook", lambda **kw: None)

    class FakePool:
        providers = ["whisperai"]

        def list_subtitles_prioritized(self, video, langs, **kwargs):
            assert kwargs.get("provider_order") == ["whisperai"]
            return [_FakeWhisperSubtitle()]

        def download_fallback_subtitles(self, listed, video, langs, **kwargs):
            return listed

        def terminate(self):
            pass

    monkeypatch.setattr(whisper_mod, "_init_pool", lambda *a, **kw: FakePool())

    guard_events = []

    @contextmanager
    def fake_manual_op(event_id, arr_instance_id, cancel=None):
        guard_events.append(("enter_manual_op", event_id, arr_instance_id))
        ctx = sport_subs.resolve_event_in_session(
            schema_session, event_id, arr_instance_id
        )

        @contextmanager
        def pub_guard(*, output_path=None):
            guard_events.append(("pub_guard", output_path))
            yield schema_session, (lambda: None)

        yield (
            ctx,
            (lambda: SimpleNamespace(path_mappings="[]")),
            pub_guard,
            str(sp_file),
        )
        guard_events.append(("exit_manual_op",))

    monkeypatch.setattr(sport_subs, "sports_manual_operation", fake_manual_op)
    monkeypatch.setattr(sport_subs, "candidate_signature", lambda ctx: ("sig",))
    monkeypatch.setattr("sportarr.output.validate_output_path", lambda ctx, dest: None)
    monkeypatch.setattr(
        "sportarr.artifacts.capture_artifact",
        lambda ctx, path, sig, cancel=None: '{"v":1}',
    )
    monkeypatch.setattr(
        "sportarr.artifacts.validate_artifact_stat", lambda artifact, path: None
    )
    monkeypatch.setattr(
        sport_hooks,
        "capture_profile_operation",
        lambda *a, **kw: SimpleNamespace(context=a[0]),
    )

    @contextmanager
    def fake_publish_after_release(*a, **kw):
        yield []

    monkeypatch.setattr(
        sport_subs, "_publish_after_release", fake_publish_after_release
    )

    def fake_save_subtitles(video_path, subs, **kwargs):
        sub = subs[0]
        dest = str(sp_file.with_suffix(".en.srt"))
        kwargs["write_subtitle"](dest, sub.content)
        sub.storage_path = dest
        return [sub]

    monkeypatch.setattr(whisper_mod, "save_subtitles", fake_save_subtitles)
    auto_translate_calls = []
    monkeypatch.setattr(
        whisper_mod,
        "_trigger_auto_translation",
        lambda *a, **kw: auto_translate_calls.append((a, kw)),
    )
    monkeypatch.setattr(whisper_mod, "_trigger_combine", lambda *a, **kw: None)

    result = whisper_mod.transcribe_item_with_whisper(
        "sports",
        language="en",
        translate=translate,
        arr_instance_id=1,
        event_id=1,
    )

    assert guard_events[0] == ("enter_manual_op", 1, 1)
    assert guard_events[-1] == ("exit_manual_op",)
    assert any(item[0] == "pub_guard" for item in guard_events)
    assert bool(auto_translate_calls) is translate
    assert result.provider == "whisperai"

    rows = schema_session.execute(select(TableHistorySports)).scalars().all()
    assert len(rows) == 1
    assert rows[0].provider == "whisperai"
    assert "transcribed on demand with WhisperAI" in rows[0].description


def test_whisper_api_endpoints_read_write_and_queue(
    schema_session, monkeypatch, tmp_path
):
    from api import api_bp
    from api.episodes import episodes as ep_api
    from api.movies import movies as mv_api
    from api.series import series as sr_api
    from api.sports import events as sp_events_api, subtitles as sp_subs_api
    from app.config import settings as app_settings
    import subtitles.whisper as whisper_mod

    _seed_media_db(schema_session, tmp_path)
    _bind_db(monkeypatch, schema_session)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="synthetic-bazarr-key")
    monkeypatch.setitem(app_settings.general, "use_whisper_fallback", False)
    monkeypatch.setitem(app_settings.general, "use_whisper_fallback_series", False)

    for mod in (ep_api, sr_api, mv_api, sp_events_api):
        monkeypatch.setattr(mod, "event_stream", lambda **kw: None)
    monkeypatch.setattr(
        sr_api, "queue_missing_subtitles_recalculation", lambda **kw: None
    )
    monkeypatch.setattr(
        mv_api, "queue_missing_subtitles_recalculation", lambda **kw: None
    )
    monkeypatch.setattr(
        sp_subs_api, "requested_search_language", lambda lang, hi, forced: None
    )

    app = Flask(__name__)
    app.register_blueprint(api_bp)
    client = app.test_client()

    # Series GET/POST
    res = client.get("/api/series?id[]=1&id[]=2", headers=HEADERS)
    assert res.status_code == 200
    by_id = {row["id"]: row for row in res.json["data"]}
    assert by_id[1]["whisper_fallback"] is None
    assert by_id[1]["effective_whisper_fallback"] is False
    assert by_id[2]["whisper_fallback"] is False
    assert by_id[2]["effective_whisper_fallback"] is False

    assert (
        client.post(
            "/api/series", json={"id": 1, "whisper_fallback": True}, headers=HEADERS
        ).status_code
        == 204
    )
    res = client.get("/api/series?id[]=1", headers=HEADERS)
    assert res.json["data"][0]["whisper_fallback"] is True
    assert res.json["data"][0]["effective_whisper_fallback"] is True

    # Episodes GET/PATCH (including inheritance from series 1 -> True and multi-instance disambiguation)
    ep_res = client.get("/api/episodes?id[]=1&id[]=2", headers=HEADERS)
    ep_by_id = {row["id"]: row for row in ep_res.json["data"]}
    assert ep_by_id[1]["whisper_fallback"] is None
    assert ep_by_id[1]["effective_whisper_fallback"] is True
    assert ep_by_id[2]["effective_whisper_fallback"] is False

    # Ambiguous episodeid without arr_instance_id -> 409
    assert (
        client.patch(
            "/api/episodes",
            json={"seriesid": 10, "episodeid": 101, "whisper_fallback": False},
            headers=HEADERS,
        ).status_code
        == 409
    )
    assert (
        client.patch(
            "/api/episodes",
            json={
                "seriesid": 10,
                "episodeid": 101,
                "arr_instance_id": 1,
                "whisper_fallback": False,
            },
            headers=HEADERS,
        ).status_code
        == 204
    )
    assert (
        client.get("/api/episodes?id[]=1", headers=HEADERS).json["data"][0][
            "effective_whisper_fallback"
        ]
        is False
    )
    assert (
        client.patch(
            "/api/episodes", json={"id": 1, "whisper_fallback": None}, headers=HEADERS
        ).status_code
        == 204
    )
    assert (
        client.get("/api/episodes?id[]=1", headers=HEADERS).json["data"][0][
            "effective_whisper_fallback"
        ]
        is True
    )

    # Movies GET/POST
    assert (
        client.post(
            "/api/movies",
            json={"radarrid": 20, "whisper_fallback": True},
            headers=HEADERS,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/movies", json={"id": 1, "whisper_fallback": True}, headers=HEADERS
        ).status_code
        == 204
    )
    mv_res = client.get("/api/movies?id[]=1&id[]=2", headers=HEADERS)
    mv_by_id = {row["id"]: row for row in mv_res.json["data"]}
    assert (
        mv_by_id[1]["whisper_fallback"] is True
        and mv_by_id[1]["effective_whisper_fallback"] is True
    )
    assert (
        mv_by_id[2]["whisper_fallback"] is None
        and mv_by_id[2]["effective_whisper_fallback"] is False
    )

    # Sports event GET/PATCH
    sp_res = client.get("/api/sports/events/1", headers=HEADERS)
    assert sp_res.status_code == 200
    assert sp_res.json["whisper_fallback"] is None
    assert sp_res.json["effective_whisper_fallback"] is False
    assert (
        client.patch(
            "/api/sports/events/1",
            json={"arr_instance_id": 1, "whisper_fallback": True},
            headers=HEADERS,
        ).status_code
        == 204
    )
    sp_res = client.get("/api/sports/events/1", headers=HEADERS)
    assert sp_res.json["whisper_fallback"] is True
    assert sp_res.json["effective_whisper_fallback"] is True

    # Pre-queue 503 when whisperai unavailable
    monkeypatch.setattr(
        whisper_mod,
        "ensure_whisper_available",
        lambda: (_ for _ in ()).throw(
            whisper_mod.WhisperUnavailableError("not installed", 503)
        ),
    )
    assert (
        client.post(
            "/api/episodes/whisper",
            json={
                "seriesid": 10,
                "episodeid": 101,
                "arr_instance_id": 1,
                "language": "en",
            },
            headers=HEADERS,
        ).status_code
        == 503
    )
    assert (
        client.post(
            "/api/movies/whisper",
            json={"radarrid": 20, "arr_instance_id": 1, "language": "en"},
            headers=HEADERS,
        ).status_code
        == 503
    )
    assert (
        client.post(
            "/api/sports/events/1/whisper",
            json={"arr_instance_id": 1, "language": "en"},
            headers=HEADERS,
        ).status_code
        == 503
    )

    # Pre-queue 409 when whisperai unconfigured
    monkeypatch.setattr(
        whisper_mod,
        "ensure_whisper_available",
        lambda: (_ for _ in ()).throw(
            whisper_mod.WhisperUnavailableError("not configured", 409)
        ),
    )
    assert (
        client.post(
            "/api/episodes/whisper",
            json={
                "seriesid": 10,
                "episodeid": 101,
                "arr_instance_id": 1,
                "language": "en",
            },
            headers=HEADERS,
        ).status_code
        == 409
    )

    # Queued 202 responses when ready
    queued = []
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "feed_jobs_pending_queue",
        lambda **kw: queued.append(kw) or 42,
    )
    monkeypatch.setattr("sportarr.workflows.require_sports_enabled", lambda: None)

    r1 = client.post(
        "/api/episodes/whisper",
        json={
            "seriesid": 10,
            "episodeid": 101,
            "arr_instance_id": 1,
            "language": "en",
            "hi": False,
            "forced": False,
            "translate": False,
        },
        headers=HEADERS,
    )
    r2 = client.post(
        "/api/movies/whisper",
        json={
            "radarrid": 20,
            "arr_instance_id": 1,
            "language": "en",
            "translate": True,
        },
        headers=HEADERS,
    )
    r3 = client.post(
        "/api/sports/events/1/whisper",
        json={"language": "en", "translate": False},
        headers=HEADERS,
    )

    assert r1.status_code == 202 and r1.json["job_id"] == 42
    assert r2.status_code == 202 and r2.json["job_id"] == 42
    assert r3.status_code == 202 and r3.json["job_id"] == 42
    assert [q["kwargs"]["translate"] for q in queued] == [False, True, False]
    assert queued[2]["kwargs"]["arr_instance_id"] == 1


def test_transcribe_via_plugin_preserves_job_id_on_cancel(monkeypatch):
    from app.jobs_queue import JobCancelled
    import subtitles.whisper as whisper_mod
    from subtitles import whisper_runtime

    video = SimpleNamespace(original_path="/media/demo.mkv", audio_languages=["eng"])

    # Direct WhisperRuntimeError(code="cancelled") preserves cancel.job_id
    monkeypatch.setattr(
        whisper_runtime,
        "transcribe_video",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            whisper_runtime.WhisperRuntimeError(
                "cancelled", code="cancelled", status_code=499
            )
        ),
    )
    with pytest.raises(JobCancelled) as exc_info:
        whisper_mod.transcribe_via_plugin(
            video,
            Language("eng"),
            cancel=SimpleNamespace(job_id=77, is_set=lambda: False),
        )
    assert exc_info.value.job_id == 77

    # _JobStop raising JobCancelled(job_id=88) during cancel_check propagates exact job_id
    def _fake_transcribe(*_a, cancel_check=None, **_kw):
        assert cancel_check is not None
        if cancel_check():
            raise whisper_runtime.WhisperRuntimeError(
                "cancelled", code="cancelled", status_code=499
            )
        return {}

    monkeypatch.setattr(whisper_runtime, "transcribe_video", _fake_transcribe)

    class _FakeStop:
        job_id = 88

        def is_set(self):
            raise JobCancelled("stopped", job_id=88)

    with pytest.raises(JobCancelled) as exc_stop:
        whisper_mod.transcribe_via_plugin(video, Language("eng"), cancel=_FakeStop())
    assert exc_stop.value.job_id == 88


def test_manual_whisper_run_passes_db_audio_languages(
    schema_session, monkeypatch, tmp_path
):
    import subtitles.whisper as whisper_mod
    from subtitles import whisper_runtime

    ep_file, _, _ = _seed_media_db(schema_session, tmp_path)
    _bind_db(monkeypatch, schema_session)
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *a, **kw: SimpleNamespace(original_path=path, name=path),
    )
    monkeypatch.setattr(whisper_runtime, "whisper_plugin_installed", lambda: True)

    seen_audio = []

    def _capture_transcribe(video, target_lang, *, audio_languages=None, cancel=None):
        del video, target_lang, cancel
        seen_audio.append(audio_languages)
        return []

    monkeypatch.setattr(whisper_mod, "transcribe_via_plugin", _capture_transcribe)

    with pytest.raises(whisper_mod.JobFailed):
        whisper_mod.transcribe_item_with_whisper(
            "episode",
            language="en",
            arr_instance_id=1,
            series_id=10,
            episode_id=101,
        )
    assert seen_audio and seen_audio[0]
    assert any(item.get("name") == "English" for item in seen_audio[0])


def test_download_whisper_fallback_converts_audio_lang_passes_cancel_and_runs_without_providers(
    monkeypatch, tmp_path
):
    import subtitles.download as dl_mod
    import subtitles.whisper as whisper_mod
    from subtitles import whisper_runtime

    video_file = tmp_path / "film.mkv"
    video_file.write_bytes(b"video")

    monkeypatch.setattr(dl_mod, "settings", _make_settings(use_whisper=True))
    monkeypatch.setattr(
        dl_mod,
        "_get_pool",
        lambda *_a, **_kw: SimpleNamespace(providers=[], discarded_providers=[]),
    )
    monkeypatch.setattr(
        dl_mod,
        "get_profiles_list",
        lambda profile_id=None: {"originalFormat": False, "items": []},
    )

    class _FakeVideo:
        def __init__(self, path):
            self.original_path = path
            self.name = path

    monkeypatch.setattr(
        dl_mod,
        "get_video",
        lambda path, *a, **kw: _FakeVideo(path),
    )
    monkeypatch.setattr(
        whisper_runtime,
        "whisper_availability",
        lambda: {"available": True},
    )
    monkeypatch.setattr(dl_mod.subliminal.region.backend, "sync", lambda: None)

    captured = []

    def _fake_fallback(video, lang, *, audio_languages=None, cancel=None, **_kw):
        captured.append((lang, audio_languages, cancel))
        return []

    monkeypatch.setattr(whisper_mod, "whisper_fallback_subtitle", _fake_fallback)

    list(
        dl_mod.generate_subtitles(
            str(video_file),
            [("en", "False", "False")],
            "English",
            "film.scene",
            "Film",
            "movie",
            1,
            job_id=55,
            fallback_allowed=True,
        )
        or []
    )

    assert len(captured) == 1
    assert captured[0][1] == ["eng"]
    assert getattr(captured[0][2], "job_id", None) == 55


def test_forced_search_holds_on_transient_whisper_error_vs_finishes_on_empty_speech(
    monkeypatch, tmp_path
):
    import subtitles.wanted.forced as forced_mod
    import subtitles.whisper as whisper_mod
    from app.jobs_queue import JobFailed

    ep_file = tmp_path / "ep.mkv"
    ep_file.write_bytes(b"video")

    episode = SimpleNamespace(
        path=str(ep_file),
        sonarrEpisodeId=101,
        sonarrSeriesId=10,
        arr_instance_id=1,
        audio_language="['English']",
        sceneName="ep.scene",
        failedAttempts="[]",
        title="Show",
        profileId=1,
        subtitles="[]",
        missing_subtitles="['en']",
    )

    monkeypatch.setattr(
        forced_mod,
        "settings",
        _make_settings(use_whisper=True, use_whisper_series=True),
    )
    monkeypatch.setattr(
        forced_mod,
        "forced_search_languages",
        lambda _ep: [("en", ("en", "False", "False"))],
    )
    monkeypatch.setattr(forced_mod, "external_cutoff_met", lambda _ep: False)
    monkeypatch.setattr(forced_mod, "get_providers", lambda: ["opensubtitles"])
    monkeypatch.setattr(
        forced_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(
        forced_mod,
        "_get_pool",
        lambda *_a, **_kw: SimpleNamespace(
            providers=["opensubtitles"], discarded_providers=[]
        ),
    )

    class _FakeVideo:
        def __init__(self, path):
            self.original_path = path
            self.name = path

    monkeypatch.setattr(
        forced_mod,
        "get_video",
        lambda path, *a, **kw: _FakeVideo(path),
    )
    monkeypatch.setattr(
        forced_mod,
        "get_profiles_list",
        lambda profile_id=None: {"originalFormat": False, "items": []},
    )
    monkeypatch.setattr(forced_mod, "_throttled_at_start", lambda: set())
    monkeypatch.setattr(
        forced_mod, "list_all_subtitles", lambda videos, *_a, **_kw: {videos[0]: []}
    )
    monkeypatch.setattr(forced_mod, "_download_language", lambda *_a, **_kw: [])
    monkeypatch.setattr(forced_mod, "_sync_cache", lambda: None)

    class _CleanRun:
        def __init__(self, *_a, **_kw):
            pass

        def collect(self, *_a, **_kw):
            pass

        def listing_verdict(self, _lang):
            return (True, [], ["opensubtitles"])

        def download_holds(self, _cands):
            return []

    monkeypatch.setattr(forced_mod, "_Run", _CleanRun)
    not_found_writes = []
    monkeypatch.setattr(
        forced_mod,
        "_write_not_found",
        lambda _ep, attempts: not_found_writes.append(attempts),
    )

    # 1. Transient Whisper error -> OPEN with hold, does NOT burn failedAttempts
    monkeypatch.setattr(
        whisper_mod,
        "whisper_fallback_subtitle",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            JobFailed("GPU container unavailable")
        ),
    )
    res_err = forced_mod._run(
        episode,
        profile_id=1,
        media_type="series",
        job_id=1,
        cancel=None,
        fallback_allowed=True,
    )
    assert len(res_err.languages) == 1
    assert res_err.languages[0].status == forced_mod.OPEN
    assert "whisper_error" in (res_err.languages[0].reason or "")
    assert not_found_writes == []

    # 2. Empty speech ([]) -> FINISHED and records failedAttempts
    monkeypatch.setattr(whisper_mod, "whisper_fallback_subtitle", lambda *_a, **_kw: [])
    res_empty = forced_mod._run(
        episode,
        profile_id=1,
        media_type="series",
        job_id=1,
        cancel=None,
        fallback_allowed=True,
    )
    assert len(res_empty.languages) == 1
    assert res_empty.languages[0].status == forced_mod.FINISHED
    assert len(not_found_writes) == 1


def test_wanted_search_missing_subtitles_series_preserves_global_whisper_fallback(
    schema_session, monkeypatch, tmp_path
):
    """Scheduled series search keeps global use_whisper_fallback even when use_whisper_fallback_series is False."""
    import app.database as app_db
    import subtitles.wanted.series as wanted_series

    monkeypatch.setattr(app_db, "database", schema_session)
    monkeypatch.setattr(wanted_series, "database", schema_session)
    app_db.region.invalidate()

    ep1_path = tmp_path / "ep1.mkv"
    ep2_path = tmp_path / "ep2.mkv"
    ep1_path.write_bytes(b"video")
    ep2_path.write_bytes(b"video")

    schema_session.execute(
        insert(TableLanguagesProfiles).values(
            profileId=1,
            name="En",
            items='[{"language":"en","hi":"False","forced":"False"}]',
        )
    )
    schema_session.execute(
        insert(TableShows).values(
            id=1,
            arr_instance_id=1,
            sonarrSeriesId=10,
            title="Show",
            path=str(tmp_path),
            profileId=1,
            tags="[]",
            seriesType="standard",
            whisper_fallback=None,
        )
    )
    schema_session.execute(
        insert(TableEpisodes).values(
            id=1,
            arr_instance_id=1,
            series_id=1,
            sonarrSeriesId=10,
            sonarrEpisodeId=101,
            title="Opted Out Ep",
            path=str(ep1_path),
            season=1,
            episode=1,
            missing_subtitles="['en']",
            subtitles="[]",
            monitored="True",
            whisper_fallback=False,
        )
    )
    schema_session.execute(
        insert(TableEpisodes).values(
            id=2,
            arr_instance_id=1,
            series_id=1,
            sonarrSeriesId=10,
            sonarrEpisodeId=102,
            title="Inherited Global Ep",
            path=str(ep2_path),
            season=1,
            episode=2,
            missing_subtitles="['en']",
            subtitles="[]",
            monitored="True",
            whisper_fallback=None,
        )
    )
    schema_session.commit()

    monkeypatch.setattr(wanted_series, "get_exclusion_clause", lambda kind: [])
    monkeypatch.setattr(wanted_series, "get_providers", lambda: [])
    monkeypatch.setattr(
        wanted_series,
        "settings",
        _make_settings(use_whisper=True, use_whisper_series=False),
    )
    monkeypatch.setattr(wanted_series, "evaluate_translation_gate", lambda: False)
    monkeypatch.setattr(
        "subtitles.whisper_runtime.whisper_availability",
        lambda: {"available": True},
    )
    monkeypatch.setattr(
        wanted_series.jobs_queue, "update_job_progress", lambda **kw: None
    )
    monkeypatch.setattr(wanted_series.jobs_queue, "update_job_name", lambda **kw: None)

    searched_episodes = []
    monkeypatch.setattr(
        wanted_series,
        "wanted_download_subtitles",
        lambda ep_id, **kw: searched_episodes.append(ep_id),
    )

    wanted_series.wanted_search_missing_subtitles_series(job_id=99)

    # Episode 101 is explicitly opted out (whisper_fallback=False), so the loop skips it,
    # looks ahead to episode 102 (whisper_fallback=None -> inherits use_whisper_fallback=True),
    # does NOT abort as throttled, and runs wanted_download_subtitles for episode 102 only.
    assert searched_episodes == [102]


def test_transcribe_movie_passes_cancel_to_write_locks_and_aborts_before_save(
    schema_session, monkeypatch, tmp_path
):
    from app.jobs_queue import JobCancelled
    import subtitles.whisper as whisper_mod

    _seed_media_db(schema_session, tmp_path)
    _bind_db(monkeypatch, schema_session)
    monkeypatch.setattr(whisper_mod, "settings", _make_settings())
    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda arr_id: None)
    monkeypatch.setattr(
        whisper_mod.jobs_queue, "update_job_progress", lambda **kw: None
    )
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *a, **kw: SimpleNamespace(original_path=path, name=path),
    )
    monkeypatch.setattr(
        whisper_mod, "_run_whisper_pool", lambda *a, **kw: [_FakeWhisperSubtitle()]
    )

    seen_cancel = []
    saved = []

    @contextmanager
    def fake_locks(*paths, cancel=None):
        seen_cancel.append(cancel)
        raise JobCancelled("Cancelled while waiting for lock", job_id=77)
        yield  # pragma: no cover

    monkeypatch.setattr(whisper_mod, "subtitle_write_locks", fake_locks)
    monkeypatch.setattr(
        whisper_mod, "_save_to_disk", lambda *a, **kw: saved.append(True)
    )

    with pytest.raises(JobCancelled):
        whisper_mod.transcribe_item_with_whisper(
            "movie",
            language="en",
            arr_instance_id=1,
            radarr_id=20,
            job_id=77,
        )

    assert len(seen_cancel) == 1
    assert seen_cancel[0] is not None
    assert saved == []
