"""Tests for canonical translation origin classification, protocol/scoring isolation, and host MT gate."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.orm import scoped_session, sessionmaker
from subliminal.video import Movie
from subzero.language import Language


def _fake_subtitle(
    provider_name: str = "subtitlecat",
    *,
    ai_translated: bool = False,
    machine_translated: bool = False,
    lang: str = "eng",
):
    from provider_hub.protocol import HubWorkerSubtitle

    sub = HubWorkerSubtitle(
        provider_name=provider_name,
        source_provider=provider_name,
        worker_id=f"{provider_name}-1",
        language=Language(lang),
        provider_payload={"id": "1"},
    )
    sub.ai_translated = ai_translated
    sub.machine_translated = machine_translated
    sub.matches = {"title", "year", "source", "resolution", "release_group"}
    return sub


# ------------------------------------------------------------------ canonical origin


def test_translation_origin_separates_user_owned_from_third_party():
    from subtitles import translation_origin as origin

    assert origin.is_user_owned_translation(action=6, provider=None) is True
    assert origin.is_user_owned_translation(action=1, provider="autotranslate") is True
    assert origin.is_user_owned_translation(action=1, provider="whisperai") is True
    assert origin.is_user_owned_translation(action=1, provider="subtitlecat") is False

    # User-owned providers are never classified as third-party MT or AI.
    auto_sub = _fake_subtitle(
        "autotranslate", ai_translated=True, machine_translated=True
    )
    assert origin.is_user_owned_subtitle(auto_sub) is True
    assert origin.is_third_party_machine_translated(auto_sub) is False
    assert origin.is_third_party_ai_translated(auto_sub) is False
    assert origin.classify_subtitle_origin(auto_sub) == origin.ORIGIN_USER_TRANSLATED

    whisper_sub = _fake_subtitle(
        "whisperai", ai_translated=True, machine_translated=True
    )
    assert origin.is_user_owned_subtitle(whisper_sub) is True
    assert origin.is_third_party_machine_translated(whisper_sub) is False
    assert origin.classify_subtitle_origin(whisper_sub) == origin.ORIGIN_USER_GENERATED

    # Third-party MT beats AI when both flags are set.
    mt_sub = _fake_subtitle("subtitlecat", ai_translated=True, machine_translated=True)
    assert origin.is_third_party_machine_translated(mt_sub) is True
    assert origin.is_third_party_ai_translated(mt_sub) is False
    assert origin.classify_subtitle_origin(mt_sub) == origin.ORIGIN_THIRD_PARTY_MT

    ai_sub = _fake_subtitle(
        "opensubtitlescom", ai_translated=True, machine_translated=False
    )
    assert origin.is_third_party_machine_translated(ai_sub) is False
    assert origin.is_third_party_ai_translated(ai_sub) is True
    assert origin.classify_subtitle_origin(ai_sub) == origin.ORIGIN_THIRD_PARTY_AI

    human_sub = _fake_subtitle("opensubtitlescom")
    assert origin.classify_subtitle_origin(human_sub) == origin.ORIGIN_PROVIDER_HUMAN

    # History row classification mirrors subtitle classification.
    assert (
        origin.classify_history_origin(
            action=6, provider="subtitlecat", machine_translated=True
        )
        == origin.ORIGIN_USER_TRANSLATED
    )
    assert (
        origin.is_third_party_machine_translated_row(
            action=6, provider="subtitlecat", machine_translated=True
        )
        is False
    )
    assert (
        origin.is_third_party_machine_translated_row(
            action=1, provider="subtitlecat", machine_translated=1
        )
        is True
    )


# ------------------------------------------------------------------ scoring isolation


def test_compute_score_exempts_user_owned_and_penalizes_third_party_mt(monkeypatch):
    from subliminal_patch.core import SZProviderPool
    from subliminal_patch.score import ComputeScore
    from subtitles import translation_origin as origin

    assert ComputeScore.generated_providers == origin.GENERATED_SUBTITLE_PROVIDERS
    assert SZProviderPool.generated_providers == origin.GENERATED_SUBTITLE_PROVIDERS

    scorer = ComputeScore()
    monkeypatch.setattr(ComputeScore, "modifier", staticmethod(lambda _p: 0))
    monkeypatch.setattr(ComputeScore, "ai_translated_penalty", staticmethod(lambda: 20))

    video = Movie(
        name="/media/Example.2024.1080p.WEB-DL.mkv", title="Example", year=2024
    )
    matches = {"title", "year"}

    human_score, _ = scorer(set(matches), _fake_subtitle("opensubtitlescom"), video)
    auto_score, _ = scorer(
        set(matches),
        _fake_subtitle("autotranslate", ai_translated=True, machine_translated=True),
        video,
    )
    whisper_score, _ = scorer(
        set(matches),
        _fake_subtitle("whisperai", ai_translated=True, machine_translated=True),
        video,
    )
    mt_score, _ = scorer(
        set(matches),
        _fake_subtitle("subtitlecat", machine_translated=True),
        video,
    )
    ai_score, _ = scorer(
        set(matches),
        _fake_subtitle("opensubtitlescom", ai_translated=True),
        video,
    )

    assert auto_score == human_score
    assert whisper_score == human_score
    assert mt_score < human_score
    assert ai_score == mt_score


# ------------------------------------------------------------------ Provider Hub protocol


def test_protocol_parses_top_level_and_legacy_display_machine_translated():
    from provider_hub import protocol

    base = {
        "id": "sub-1",
        "provider": "subtitlecat",
        "language": {"alpha3": "eng"},
        "provider_payload": {"id": "sub-1"},
    }

    # Default is False.
    sub_default = protocol.candidate_from_worker("subtitlecat", dict(base))
    assert sub_default.machine_translated is False

    # Top-level machine_translated=True is honored.
    sub_top = protocol.candidate_from_worker(
        "subtitlecat", {**base, "machine_translated": True}
    )
    assert sub_top.machine_translated is True

    # Legacy display fallback works only when top-level is absent.
    sub_legacy = protocol.candidate_from_worker(
        "subtitlecat", {**base, "display": {"machine_translated": True}}
    )
    assert sub_legacy.machine_translated is True

    # Explicit top-level False wins over display True (reserved attr cannot overwrite).
    sub_override = protocol.candidate_from_worker(
        "subtitlecat",
        {**base, "machine_translated": False, "display": {"machine_translated": True}},
    )
    assert sub_override.machine_translated is False
    assert "machine_translated" in protocol._RESERVED_DISPLAY_ATTRS


# ------------------------------------------------------------------ SZProviderPool gate


def test_pool_auto_search_blocks_third_party_mt_but_keeps_manual_and_user_owned(
    monkeypatch,
):
    from subliminal_patch.core import SZProviderPool

    video = Movie(
        name="/media/Example.2024.1080p.WEB-DL.mkv", title="Example", year=2024
    )
    languages = {Language("eng")}

    mt_sub = _fake_subtitle("subtitlecat", machine_translated=True)
    human_sub = _fake_subtitle("opensubtitlescom", machine_translated=False)
    auto_sub = _fake_subtitle("autotranslate", machine_translated=True)

    pool = SZProviderPool(
        providers=["subtitlecat", "opensubtitlescom", "autotranslate"],
        provider_configs={},
    )
    monkeypatch.setattr(
        SZProviderPool, "block_machine_translated", staticmethod(lambda: True)
    )
    monkeypatch.setattr(
        SZProviderPool,
        "list_subtitles_provider",
        lambda self, name, v, langs, discard_on_failure=False: {
            "subtitlecat": [mt_sub],
            "opensubtitlescom": [human_sub],
            "autotranslate": [auto_sub],
        }[name],
    )

    # Automatic search (exhaustive=False) drops third-party MT and continues to human provider.
    auto_results = pool.list_subtitles_prioritized(
        video,
        languages,
        min_score=0,
        provider_order=["subtitlecat", "opensubtitlescom"],
        exhaustive=False,
    )
    assert mt_sub not in auto_results
    assert human_sub in auto_results

    # User-owned autotranslate is never dropped even if flagged.
    auto_owned = pool.list_subtitles_prioritized(
        video,
        languages,
        min_score=0,
        provider_order=["autotranslate"],
        exhaustive=False,
    )
    assert auto_sub in auto_owned

    # Manual search (exhaustive=True) keeps third-party MT so the UI can badge it.
    manual_results = pool.list_subtitles_prioritized(
        video,
        languages,
        min_score=0,
        provider_order=["subtitlecat", "opensubtitlescom"],
        exhaustive=True,
    )
    assert mt_sub in manual_results
    assert human_sub in manual_results

    # download_best_subtitles enforces the host gate even if MT candidates are passed directly.
    downloaded = []
    monkeypatch.setattr(
        pool, "download_subtitle", lambda sub: downloaded.append(sub) or True
    )
    picked = pool.download_best_subtitles([mt_sub], video, languages, min_score=0)
    assert picked == [] and downloaded == []

    # When blocking is turned off, download_best_subtitles allows third-party MT.
    monkeypatch.setattr(
        SZProviderPool, "block_machine_translated", staticmethod(lambda: False)
    )
    picked_allowed = pool.download_best_subtitles(
        [mt_sub], video, languages, min_score=0
    )
    assert picked_allowed == [mt_sub]


# ------------------------------------------------------------------ config migration default


def test_block_provider_machine_translated_config_default_migration():
    from app.config import migrate_block_provider_machine_translated_default

    class _FakeConfig(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    # Fresh install: no override (validator defaults True).
    fresh = _FakeConfig({"opensubtitlescom.include_machine_translated": True})
    assert (
        migrate_block_provider_machine_translated_default(fresh, existing_config=False)
        is False
    )
    assert "general.block_provider_machine_translated" not in fresh

    # Existing install without OS.com MT: no override (validator defaults True).
    existing_off = _FakeConfig({"opensubtitlescom.include_machine_translated": False})
    assert (
        migrate_block_provider_machine_translated_default(
            existing_off, existing_config=True
        )
        is False
    )
    assert "general.block_provider_machine_translated" not in existing_off

    # Existing install with OS.com MT explicitly enabled: preserves False.
    existing_on = _FakeConfig({"opensubtitlescom.include_machine_translated": True})
    assert (
        migrate_block_provider_machine_translated_default(
            existing_on, existing_config=True
        )
        is True
    )
    assert existing_on["general.block_provider_machine_translated"] is False

    # Existing install where user already set block_provider_machine_translated=True: never overwritten.
    explicit = _FakeConfig(
        {
            "opensubtitlescom.include_machine_translated": True,
            "general.block_provider_machine_translated": True,
        }
    )
    assert (
        migrate_block_provider_machine_translated_default(
            explicit, existing_config=True
        )
        is False
    )
    assert explicit["general.block_provider_machine_translated"] is True


# ------------------------------------------------------------------ history writers & seed guard


def test_history_writers_record_machine_translated_only_for_third_party_provider_actions(
    monkeypatch,
):
    from radarr import history as movies
    from sonarr import history as series
    from sportarr import subtitles as sports
    from subliminal_patch.score import MAX_SCORES
    from subtitles.processing import ProcessSubtitlesResult

    def _res(provider, *, mt, ai=False, score=0):
        return ProcessSubtitlesResult(
            message="downloaded",
            reversed_path="/media/movie.mkv",
            downloaded_language_code2="en",
            downloaded_provider=provider,
            score=score,
            forced=False,
            subtitle_id="sub-1",
            reversed_subtitles_path="/media/movie.en.srt",
            hearing_impaired=False,
            ai_translated=ai,
            machine_translated=mt,
        )

    captured = []
    writer = SimpleNamespace(
        execute=lambda stmt: captured.append(stmt.compile().params),
        commit=lambda: None,
    )
    monkeypatch.setattr(series, "database", writer)
    monkeypatch.setattr(movies, "database", writer)
    monkeypatch.setattr(series, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(movies, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(sports, "validate_context", lambda context, session: None)

    # Third-party MT on provider action writes True and preserves score_out_of when score==0.
    series.history_log(
        1, None, None, _res("subtitlecat", mt=True, score=0), arr_instance_id=1
    )
    movies.history_log_movie(
        2, None, _res("subtitlecat", mt=True, score=0), arr_instance_id=1
    )
    assert captured[0]["machine_translated"] is True
    assert captured[0]["score_out_of"] == MAX_SCORES["episode"]
    assert captured[1]["machine_translated"] is True
    assert captured[1]["score_out_of"] == MAX_SCORES["movie"]

    # action=6 writes None even if result has mt=True.
    series.history_log(
        6, None, None, _res("subtitlecat", mt=True, score=50), arr_instance_id=1
    )
    assert captured[2]["machine_translated"] is None

    # User-owned autotranslate writes False (never third-party MT).
    series.history_log(
        1, None, None, _res("autotranslate", mt=True, score=50), arr_instance_id=1
    )
    assert captured[3]["machine_translated"] is False

    # Sports history writes machine_translated on action=2 and None on action=6.
    rows = []
    sports.sports_history(
        SimpleNamespace(add=rows.append),
        SimpleNamespace(event_id=1, league_id=1, arr_instance_id=1),
        _res("subtitlecat", mt=True, score=100),
        action=2,
    )
    sports.sports_history(
        SimpleNamespace(add=rows.append),
        SimpleNamespace(event_id=1, league_id=1, arr_instance_id=1),
        _res("subtitlecat", mt=True, score=100),
        action=6,
    )
    assert rows[0].machine_translated is True
    assert rows[1].machine_translated is None


def test_auto_translate_seed_guard_skips_third_party_mt(monkeypatch, tmp_path):
    from subtitles import processing

    triggered = []
    monkeypatch.setattr(
        processing, "_trigger_auto_translation", lambda **kw: triggered.append(kw)
    )
    monkeypatch.setattr(processing, "_trigger_combine", lambda **kw: None)
    monkeypatch.setattr(processing, "call_external_webhook", lambda **kw: None)
    monkeypatch.setattr(processing, "notify_radarr", lambda *a, **kw: None)
    monkeypatch.setattr(processing, "event_stream", lambda **kw: None)
    monkeypatch.setattr(processing, "client_for_instance", lambda *a, **kw: None)
    monkeypatch.setattr(
        processing, "_postprocessing_config", lambda *a: (False, "", False, 0)
    )
    monkeypatch.setattr(processing, "_defaul_sync_checker", lambda _sub: False)
    monkeypatch.setattr(processing, "language_from_alpha3", lambda code: "English")
    monkeypatch.setattr(processing, "alpha2_from_alpha3", lambda code: "en")
    monkeypatch.setattr(processing, "alpha2_from_language", lambda lang: "en")
    monkeypatch.setattr(processing, "alpha3_from_language", lambda lang: "eng")
    monkeypatch.setattr(processing, "_get_not_matched", lambda *a, **kw: [])
    monkeypatch.setattr(
        processing,
        "path_mappings",
        SimpleNamespace(path_replace_reverse_instance=lambda p, *a, **kw: p),
    )

    video = tmp_path / "film.mkv"
    video.write_bytes(b"v")
    sub_path = tmp_path / "film.en.srt"
    sub_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    monkeypatch.setattr(
        processing.database,
        "execute",
        lambda stmt: SimpleNamespace(
            first=lambda: SimpleNamespace(
                radarrId=1,
                imdbId="tt1234567",
                tmdbId="123",
                arr_instance_id=1,
                path=str(video),
                title="Film",
            )
        ),
    )

    mt_sub = _fake_subtitle("subtitlecat", machine_translated=True)
    mt_sub.storage_path = str(sub_path)
    mt_sub.score = 100
    mt_sub.uploader = None
    mt_sub.release_info = None
    processing.process_subtitle(
        mt_sub,
        "movie",
        Language("eng"),
        str(video),
        120,
        arr_instance_id=1,
        run_post_download_hooks=False,
    )
    assert triggered == []

    human_sub = _fake_subtitle("opensubtitlescom", machine_translated=False)
    human_sub.storage_path = str(sub_path)
    human_sub.score = 100
    human_sub.uploader = None
    human_sub.release_info = None
    processing.process_subtitle(
        human_sub,
        "movie",
        Language("eng"),
        str(video),
        120,
        arr_instance_id=1,
        run_post_download_hooks=False,
    )
    assert len(triggered) == 1


# ------------------------------------------------------------------ compat local MT exclusion


def test_compat_local_subs_excludes_third_party_mt_sidecar(monkeypatch, tmp_path):
    from app.database import Base, TableHistoryMovie, TableHistorySports, TableMovies
    from compat import local_subs, sports as compat_sports

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'compat.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        video = tmp_path / "Film.mkv"
        video.write_bytes(b"v")
        mt_srt = tmp_path / "Film.en.srt"
        mt_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nMT\n", encoding="utf-8")
        human_srt = tmp_path / "Film.fr.srt"
        human_srt.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nHumain\n", encoding="utf-8"
        )
        user_translated_srt = tmp_path / "Film.de.srt"
        user_translated_srt.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nBazarr\n", encoding="utf-8"
        )
        deleted_then_replaced_srt = tmp_path / "Film.es.srt"
        deleted_then_replaced_srt.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nHola\n", encoding="utf-8"
        )

        session.add(
            TableMovies(
                radarrId=7, tmdbId="7", title="Film", path=str(video), monitored="True"
            )
        )
        session.flush()
        session.add_all(
            [
                TableHistoryMovie(
                    radarrId=7,
                    action=1,
                    description="mt",
                    video_path=str(video),
                    language="en",
                    provider="subtitlecat",
                    machine_translated=True,
                    subtitles_path=str(mt_srt),
                    timestamp=datetime(2026, 1, 1, 12, 0, 0),
                ),
                TableHistoryMovie(
                    radarrId=7,
                    action=1,
                    description="human",
                    video_path=str(video),
                    language="fr",
                    provider="opensubtitlescom",
                    machine_translated=False,
                    subtitles_path=str(human_srt),
                    timestamp=datetime(2026, 1, 1, 12, 0, 0),
                ),
                TableHistoryMovie(
                    radarrId=7,
                    action=6,
                    description="translated",
                    video_path=str(video),
                    language="de",
                    provider=None,
                    machine_translated=None,
                    subtitles_path=str(user_translated_srt),
                    timestamp=datetime(2026, 1, 1, 12, 0, 0),
                ),
                # Prior MT download, then deleted (action=0): no longer considered MT.
                TableHistoryMovie(
                    radarrId=7,
                    action=1,
                    description="mt old",
                    video_path=str(video),
                    language="es",
                    provider="subtitlecat",
                    machine_translated=True,
                    subtitles_path=str(deleted_then_replaced_srt),
                    timestamp=datetime(2026, 1, 1, 12, 0, 0),
                ),
                TableHistoryMovie(
                    radarrId=7,
                    action=0,
                    description="deleted",
                    video_path=str(video),
                    language="es",
                    provider=None,
                    machine_translated=None,
                    subtitles_path=str(deleted_then_replaced_srt),
                    timestamp=datetime(2026, 1, 1, 12, 5, 0),
                ),
            ]
        )
        session.commit()
        monkeypatch.setattr(local_subs, "database", session)

        mt_paths = local_subs._local_mt_paths("movie", 7, lambda p: p)
        assert str(mt_srt.resolve()) in mt_paths
        assert str(human_srt.resolve()) not in mt_paths
        assert str(user_translated_srt.resolve()) not in mt_paths
        assert str(deleted_then_replaced_srt.resolve()) not in mt_paths

        # Sports local MT exclusion also checks latest file-replacing row.
        from app.database import (
            TableArrInstances,
            TableSportsEvents,
            TableSportsLeagues,
        )

        sports_mt = tmp_path / "Match.en.srt"
        sports_mt.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nGoal\n", encoding="utf-8"
        )
        session.add(
            TableArrInstances(
                id=1,
                kind="sportarr",
                stable_key="sportarr-1",
                name="Sports",
                ip="127.0.0.1",
                port=8989,
                enabled=1,
            )
        )
        session.flush()
        session.add(
            TableSportsLeagues(
                id=2, arr_instance_id=1, sportarrLeagueId=2, title="League"
            )
        )
        session.flush()
        session.add(
            TableSportsEvents(
                id=9,
                arr_instance_id=1,
                league_id=2,
                sportarrEventId=9,
                file_id=1,
                partNumber=0,
                title="Match",
                path=str(video),
            )
        )
        session.flush()
        session.add(
            TableHistorySports(
                event_id=9,
                league_id=2,
                arr_instance_id=1,
                action=1,
                description="mt sports",
                video_path=str(video),
                language="en",
                provider="subtitlecat",
                machine_translated=True,
                subtitles_path=str(sports_mt),
                timestamp=datetime(2026, 1, 1, 12, 0, 0),
            )
        )
        session.commit()
        import app.database as app_db

        monkeypatch.setattr(app_db, "database", session)
        sports_paths = compat_sports._sports_mt_paths(
            SimpleNamespace(event_id=9, arr_instance_id=1, path_mappings=None)
        )
        assert str(sports_mt.resolve()) in sports_paths
    finally:
        session.remove()
        engine.dispose()


# ------------------------------------------------------------------ discover & compat response propagation


def test_discover_and_compat_response_mapper_propagate_origin_flags():
    from compat.response_mapper import subtitle_to_os_entry
    from discover.search import _result
    from subtitles.search_result import marshal_search_results

    video = Movie(
        name="/media/Example.2024.1080p.WEB-DL.mkv", title="Example", year=2024
    )
    ctx = {"mode": "release", "type": "movie", "title": "Example"}
    mt_sub = _fake_subtitle("subtitlecat", ai_translated=True, machine_translated=True)
    ai_sub = _fake_subtitle(
        "opensubtitlescom", ai_translated=True, machine_translated=False
    )
    auto_sub = _fake_subtitle(
        "autotranslate", ai_translated=True, machine_translated=True
    )

    mt_disc = _result(mt_sub, video, ctx, "s1", "2026-01-01T00:00:00Z", 60)
    ai_disc = _result(ai_sub, video, ctx, "s1", "2026-01-01T00:00:00Z", 60)
    auto_disc = _result(auto_sub, video, ctx, "s1", "2026-01-01T00:00:00Z", 60)
    assert mt_disc["machine_translated"] is True and mt_disc["ai_translated"] is False
    assert ai_disc["machine_translated"] is False and ai_disc["ai_translated"] is True
    assert (
        auto_disc["machine_translated"] is False and auto_disc["ai_translated"] is False
    )

    mt_os = subtitle_to_os_entry(mt_sub, 1, "movie", "tt1234567", video=video)[
        "attributes"
    ]
    ai_os = subtitle_to_os_entry(ai_sub, 2, "movie", "tt1234567", video=video)[
        "attributes"
    ]
    auto_os = subtitle_to_os_entry(auto_sub, 3, "movie", "tt1234567", video=video)[
        "attributes"
    ]
    # OS.com compat wire contract passes through both provider flags independently
    # while still clearing both for user-owned autotranslate/whisperai subtitles.
    assert mt_os["machine_translated"] is True and mt_os["ai_translated"] is True
    assert ai_os["machine_translated"] is False and ai_os["ai_translated"] is True
    assert auto_os["machine_translated"] is False and auto_os["ai_translated"] is False

    marshalled = marshal_search_results(
        [
            {
                "provider": "subtitlecat",
                "ai_translated": False,
                "machine_translated": True,
            },
            {
                "provider": "opensubtitlescom",
                "ai_translated": True,
                "machine_translated": False,
            },
        ]
    )
    assert marshalled[0]["machine_translated"] is True
    assert marshalled[0]["ai_translated"] is False
    assert marshalled[1]["ai_translated"] is True
    assert marshalled[1]["machine_translated"] is False


# ------------------------------------------------------------------ sports profile hook seed guard


def test_sportarr_profile_hook_skips_auto_translate_but_keeps_combine(monkeypatch):
    from sportarr import profile_hooks
    from subtitles import processing

    auto_calls = []
    combine_calls = []
    monkeypatch.setattr(
        processing, "_trigger_auto_translation", lambda *a, **kw: auto_calls.append(kw)
    )
    monkeypatch.setattr(
        processing, "_trigger_combine", lambda *a, **kw: combine_calls.append(kw)
    )
    op = SimpleNamespace(context=SimpleNamespace(mapped_path="/sports/match.mkv"))
    profile_hooks.trigger_saved(
        op, "/sports/match.en.srt", "en", 80, False, allow_auto_translate=False
    )
    assert auto_calls == []
    assert len(combine_calls) == 1

    profile_hooks.trigger_saved(
        op, "/sports/match.en.srt", "en", 80, False, allow_auto_translate=True
    )
    assert len(auto_calls) == 1
    assert len(combine_calls) == 2


# ------------------------------------------------------------------ upgrade candidacy isolation


def test_upgrade_queries_include_third_party_mt_and_exempt_user_owned(
    monkeypatch, tmp_path
):
    from app.database import (
        Base,
        TableArrInstances,
        TableHistoryMovie,
        TableLanguagesProfiles,
        TableMovies,
    )
    from subtitles import upgrade

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'upgrade.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        session.add(
            TableArrInstances(
                id=1,
                kind="radarr",
                stable_key="radarr-1",
                name="Radarr",
                ip="127.0.0.1",
                port=7878,
                enabled=1,
            )
        )
        session.add(TableLanguagesProfiles(profileId=1, name="Default", items="[]"))
        session.flush()
        session.add_all(
            [
                TableMovies(
                    arr_instance_id=1,
                    radarrId=1,
                    tmdbId="1",
                    title="M1",
                    path="/m/1.mkv",
                    monitored="True",
                    profileId=1,
                ),
                TableMovies(
                    arr_instance_id=1,
                    radarrId=2,
                    tmdbId="2",
                    title="M2",
                    path="/m/2.mkv",
                    monitored="True",
                    profileId=1,
                ),
                TableMovies(
                    arr_instance_id=1,
                    radarrId=3,
                    tmdbId="3",
                    title="M3",
                    path="/m/3.mkv",
                    monitored="True",
                    profileId=1,
                ),
            ]
        )
        session.flush()
        now = datetime.now()
        # High-score third-party MT: MUST be an upgrade candidate when penalty > 0.
        h_mt = TableHistoryMovie(
            arr_instance_id=1,
            radarrId=1,
            action=1,
            description="mt",
            video_path="/m/1.mkv",
            language="en",
            provider="subtitlecat",
            machine_translated=True,
            ai_translated=False,
            score=120,
            score_out_of=120,
            subtitles_path="/m/1.en.srt",
            timestamp=now,
        )
        # High-score user-owned autotranslate: MUST NOT be pulled in by third-party AI/MT clause.
        h_auto = TableHistoryMovie(
            arr_instance_id=1,
            radarrId=2,
            action=1,
            description="auto",
            video_path="/m/2.mkv",
            language="en",
            provider="autotranslate",
            machine_translated=True,
            ai_translated=True,
            score=120,
            score_out_of=120,
            subtitles_path="/m/2.en.srt",
            timestamp=now,
        )
        # High-score action=6 user translation: MUST NOT be pulled in by third-party AI/MT clause.
        h_user = TableHistoryMovie(
            arr_instance_id=1,
            radarrId=3,
            action=6,
            description="translated",
            video_path="/m/3.mkv",
            language="en",
            provider="subtitlecat",
            machine_translated=True,
            ai_translated=True,
            score=120,
            score_out_of=120,
            subtitles_path="/m/3.en.srt",
            timestamp=now,
        )
        session.add_all([h_mt, h_auto, h_user])
        session.commit()

        monkeypatch.setattr(upgrade, "database", session)
        monkeypatch.setattr(upgrade.settings.general, "upgrade_subs", True)
        monkeypatch.setattr(
            upgrade, "_ai_translated_subtitles_are_upgrade_candidates", lambda: True
        )
        monkeypatch.setattr(upgrade, "get_exclusion_clause", lambda _t: [])
        monkeypatch.setattr(
            upgrade,
            "get_queries_condition_parameters",
            lambda: (datetime(2020, 1, 1), [1, 2, 3, 6]),
        )

        upgradable = upgrade.get_upgradable_movies_subtitles()
        assert set(upgradable.keys()) == {h_mt.id}
    finally:
        session.remove()
        engine.dispose()
