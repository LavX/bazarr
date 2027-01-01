# coding=utf-8
"""Tests for provisional AI subtitle tracking, pinning, human-only upgrades, and migration."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for p in (os.path.join(ROOT, "bazarr"), os.path.join(ROOT, "custom_libs")):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture
def provisional_session(tmp_path):
    from app.database import Base

    db_file = tmp_path / "provisional.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_provisional_record_respects_profile_opt_in_and_global_flag(
    provisional_session,
):
    from app.database import TableProvisionalSubtitles
    from subtitles import provisional

    with (
        patch.object(provisional.settings.general, "provisional_ai_enabled", False),
        patch.object(
            provisional,
            "get_profiles_list",
            side_effect=lambda profile_id=None: {
                "profileId": profile_id,
                "provisional_ai_upgrade": profile_id == 2,
            },
        ),
    ):
        # Opted-out profile -> not recorded.
        assert (
            provisional.record_provisional_subtitle(
                media_type="episode",
                media_id=10,
                arr_instance_id=None,
                language="en",
                subtitle_path="/tv/Show/S01E01.en.srt",
                source_provider="ai_translator",
                profile_id=1,
                session=provisional_session,
            )
            is False
        )
        assert (
            provisional_session.execute(select(TableProvisionalSubtitles)).all() == []
        )

        # Opted-in profile -> recorded and active.
        assert (
            provisional.record_provisional_subtitle(
                media_type="episode",
                media_id=10,
                arr_instance_id=None,
                language="en",
                subtitle_path="/tv/Show/S01E01.en.srt",
                source_provider="ai_translator",
                profile_id=2,
                session=provisional_session,
            )
            is True
        )
        rows = provisional.list_active_provisional_rows(
            "episode", session=provisional_session
        )
        assert len(rows) == 1
        assert rows[0].media_id == 10
        assert rows[0].arr_instance_id == 0
        assert rows[0].language == "en"
        assert rows[0].pinned_at is None

    # Global flag overrides per-profile False.
    with (
        patch.object(provisional.settings.general, "provisional_ai_enabled", True),
        patch.object(
            provisional,
            "get_profiles_list",
            return_value={"profileId": 1, "provisional_ai_upgrade": False},
        ),
    ):
        assert (
            provisional.record_provisional_subtitle(
                media_type="movie",
                media_id=20,
                arr_instance_id=3,
                language="hu",
                subtitle_path="/movies/Film/Film.hu.srt",
                source_provider="ai_translator",
                profile_id=1,
                session=provisional_session,
            )
            is True
        )
        movie_rows = provisional.list_active_provisional_rows(
            "movie", session=provisional_session
        )
        assert len(movie_rows) == 1
        assert movie_rows[0].arr_instance_id == 3


def test_provisional_pin_and_expiry_exclude_from_active_and_annotations(
    provisional_session,
):
    from subtitles import provisional

    base_now = datetime(2027, 1, 1, 12, 0, 0)
    with patch.object(provisional.settings.general, "provisional_ai_max_age_days", 14):
        assert (
            provisional.record_provisional_subtitle(
                media_type="movie",
                media_id=5,
                arr_instance_id=None,
                language="en",
                subtitle_path="/movies/A/A.en.srt",
                force=True,
                now=base_now,
                session=provisional_session,
            )
            is True
        )
        assert (
            provisional.record_provisional_subtitle(
                media_type="movie",
                media_id=6,
                arr_instance_id=None,
                language="en",
                subtitle_path="/movies/B/B.en.srt",
                force=True,
                now=base_now - timedelta(days=20),
                session=provisional_session,
            )
            is True
        )

    # Movie 5 is active; movie 6 expired after 14 days.
    active = provisional.list_active_provisional_rows(
        "movie", now=base_now + timedelta(days=1), session=provisional_session
    )
    assert [r.media_id for r in active] == [5]

    # Batch annotation sets provisional_ai=True only on active external sidecar (not embedded).
    items = [
        {
            "id": 5,
            "arr_instance_id": None,
            "subtitles": [
                {
                    "code2": "en",
                    "hi": False,
                    "forced": False,
                    "path": "/movies/A/A.en.srt",
                },
                {"code2": "en", "hi": False, "forced": False, "path": None},
            ],
        },
        {
            "id": 6,
            "arr_instance_id": None,
            "subtitles": [
                {
                    "code2": "en",
                    "hi": False,
                    "forced": False,
                    "path": "/movies/B/B.en.srt",
                },
            ],
        },
    ]
    with patch.object(
        provisional, "utcnow_naive", return_value=base_now + timedelta(days=1)
    ):
        provisional.annotate_provisional_subtitles(
            items, "movie", session=provisional_session
        )
    assert items[0]["subtitles"][0].get("provisional_ai") is True
    assert items[0]["subtitles"][1].get("provisional_ai") is None
    assert items[1]["subtitles"][0].get("provisional_ai") is None

    # Pinning movie 5 removes it from active upgrade rows without touching disk.
    assert (
        provisional.pin_provisional_subtitle(
            media_type="movie",
            media_id=5,
            arr_instance_id=None,
            language="en",
            now=base_now + timedelta(days=2),
            session=provisional_session,
        )
        is True
    )
    assert (
        provisional.list_active_provisional_rows(
            "movie", now=base_now + timedelta(days=2), session=provisional_session
        )
        == []
    )

    # Pinning non-existent row returns False.
    assert (
        provisional.pin_provisional_subtitle(
            media_type="movie",
            media_id=999,
            language="en",
            session=provisional_session,
        )
        is False
    )


def test_provisional_human_only_guard_blocks_generated_and_mt_prevents_loops():
    from subzero.language import Language
    from subliminal.video import Episode
    from subliminal_patch.core import SZProviderPool
    from subliminal_patch.subtitle import Subtitle
    from subtitles.provisional import provisional_human_only_candidate_guard

    # Direct unit assertions on every forbidden origin.
    assert (
        provisional_human_only_candidate_guard(
            SimpleNamespace(provider_name="autotranslate")
        )
        == "provisional_generated_provider_rejected"
    )
    assert (
        provisional_human_only_candidate_guard(
            SimpleNamespace(provider_name="whisperai")
        )
        == "provisional_generated_provider_rejected"
    )
    assert (
        provisional_human_only_candidate_guard(
            SimpleNamespace(
                provider_name="opensubtitlescom",
                machine_translated=True,
                ai_translated=False,
            )
        )
        == "provisional_mt_rejected"
    )
    assert (
        provisional_human_only_candidate_guard(
            SimpleNamespace(
                provider_name="opensubtitlescom",
                machine_translated=False,
                ai_translated=True,
            )
        )
        == "provisional_ai_rejected"
    )
    assert (
        provisional_human_only_candidate_guard(
            SimpleNamespace(
                provider_name="opensubtitlescom",
                machine_translated=False,
                ai_translated=False,
            )
        )
        is None
    )

    # End-to-end inside SZProviderPool.download_best_subtitles:
    # MT/AI/generated candidates are skipped and the human candidate wins.
    video = Episode(
        name="/tv/Show/Show.S01E01.mkv",
        series="Show",
        season=1,
        episodes=1,
    )
    video.subtitle_languages = set()

    class _FakeSub(Subtitle):
        hash_verifiable = False

        def __init__(self, sub_id, provider_name, *, mt=False, ai=False):
            super().__init__(Language("eng"), sub_id)
            self.provider_name = provider_name
            self.machine_translated = mt
            self.ai_translated = ai
            self.release_info = "Show.S01E01.1080p.WEB"

        def get_matches(self, video):
            return {"series", "season", "episode"}

    mt_sub = _FakeSub("mt-1", "opensubtitlescom", mt=True)
    ai_sub = _FakeSub("ai-1", "opensubtitlescom", ai=True)
    auto_sub = _FakeSub("auto-1", "autotranslate")
    human_sub = _FakeSub("human-1", "opensubtitlescom")

    pool = SZProviderPool(providers=["opensubtitlescom", "autotranslate"])
    pool.block_machine_translated = staticmethod(lambda: False)

    def fake_download(sub):
        sub.content = b"1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
        return sub.is_valid()

    pool.download_subtitle = fake_download

    sink: list[dict] = []
    downloaded = pool.download_best_subtitles(
        [mt_sub, ai_sub, auto_sub, human_sub],
        video,
        {Language("eng")},
        min_score=0,
        candidate_sink=sink,
        candidate_guard=provisional_human_only_candidate_guard,
    )
    assert [s.id for s in downloaded] == ["human-1"]

    # If ONLY MT/AI/generated candidates exist, nothing is downloaded (zero loop).
    downloaded_only_mt = pool.download_best_subtitles(
        [mt_sub, ai_sub, auto_sub],
        video,
        {Language("eng")},
        min_score=0,
        candidate_guard=provisional_human_only_candidate_guard,
    )
    assert downloaded_only_mt == []


def test_provisional_upgrade_discovers_past_standard_window_and_clears_on_human_replace(
    provisional_session,
):
    from app.database import (
        TableEpisodes,
        TableLanguagesProfiles,
        TableProvisionalSubtitles,
        TableShows,
    )
    from subtitles import provisional, upgrade

    profile = TableLanguagesProfiles(
        profileId=7,
        name="Anime",
        items="[]",
        provisional_ai_upgrade=True,
    )
    provisional_session.add(profile)
    provisional_session.flush()

    show = TableShows(
        sonarrSeriesId=101,
        title="New Anime",
        path="/tv/New Anime",
        profileId=7,
        tvdbId=55555,
    )
    provisional_session.add(show)
    provisional_session.flush()
    ep = TableEpisodes(
        sonarrSeriesId=101,
        sonarrEpisodeId=202,
        series_id=show.id,
        title="Pilot",
        path="/tv/New Anime/S01E01.mkv",
        season=1,
        episode=1,
        subtitles="[['en', '/tv/New Anime/S01E01.en.srt', 120]]",
        audio_language="[]",
        sceneName="New.Anime.S01E01",
    )
    provisional_session.add(ep)
    provisional_session.flush()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Created 15 days ago (past default 7-day upgrade window), still within 30-day provisional window.
    provisional.record_provisional_subtitle(
        media_type="episode",
        media_id=ep.id,
        arr_instance_id=None,
        language="en",
        subtitle_path="/tv/New Anime/S01E01.en.srt",
        source_provider="ai_translator",
        force=True,
        now=now - timedelta(days=15),
        session=provisional_session,
    )

    candidates: list[dict] = []
    with (
        patch.object(upgrade, "database", provisional_session),
        patch.object(provisional, "database", provisional_session),
        patch.object(upgrade, "_language_still_desired", return_value=True),
        patch.object(upgrade.settings.general, "upgrade_subs", True),
        patch.object(upgrade, "get_exclusion_clause", return_value=[]),
    ):
        upgrade._merge_provisional_episode_candidates(candidates)

    assert len(candidates) == 1
    assert candidates[0]["provisional"] is True
    assert candidates[0]["provisional_media_id"] == ep.id
    assert candidates[0]["language"] == "en"
    assert candidates[0]["subtitles_path"] == "/tv/New Anime/S01E01.en.srt"

    # Master switch off (upgrade_subs=False) must skip provisional merging.
    disabled_candidates: list[dict] = []
    with (
        patch.object(upgrade, "database", provisional_session),
        patch.object(provisional, "database", provisional_session),
        patch.object(upgrade, "_language_still_desired", return_value=True),
        patch.object(upgrade.settings.general, "upgrade_subs", False),
        patch.object(upgrade, "get_exclusion_clause", return_value=[]),
    ):
        upgrade._merge_provisional_episode_candidates(disabled_candidates)
    assert disabled_candidates == []

    # Exclusion clauses (e.g. unmonitored show/episode) must exclude provisional rows too.
    excluded_candidates: list[dict] = []
    with (
        patch.object(upgrade, "database", provisional_session),
        patch.object(provisional, "database", provisional_session),
        patch.object(upgrade, "_language_still_desired", return_value=True),
        patch.object(upgrade.settings.general, "upgrade_subs", True),
        patch.object(
            upgrade,
            "get_exclusion_clause",
            return_value=[TableEpisodes.sonarrEpisodeId == -1],
        ),
    ):
        upgrade._merge_provisional_episode_candidates(excluded_candidates)
    assert excluded_candidates == []

    # Pinning excludes the subtitle from normal upgrade candidates too.
    assert (
        provisional.pin_provisional_subtitle(
            media_type="episode",
            media_id=ep.id,
            arr_instance_id=None,
            language="en",
            session=provisional_session,
        )
        is True
    )
    normal_candidates = [
        {
            "sonarrEpisodeId": 202,
            "arr_instance_id": None,
            "language": "en",
            "subtitles_path": "/tv/New Anime/S01E01.en.srt",
        }
    ]
    with (
        patch.object(upgrade, "database", provisional_session),
        patch.object(provisional, "database", provisional_session),
    ):
        upgrade._filter_pinned_provisional_candidates(normal_candidates, "episode")
    assert normal_candidates == []

    # Clearing after human replacement deletes the provisional row.
    cleared = provisional.clear_provisional_subtitle(
        media_type="episode",
        media_id=ep.id,
        arr_instance_id=None,
        language="en",
        subtitle_path="/tv/New Anime/S01E01.en.srt",
        session=provisional_session,
    )
    assert cleared == 1
    assert provisional_session.execute(select(TableProvisionalSubtitles)).all() == []


def test_provisional_pin_endpoint_validation_and_success():
    from flask import Flask
    from flask_restx import Api
    from api.subtitles import provisional as provisional_api

    app = Flask(__name__)
    api = Api(app, prefix="/api")
    api.add_namespace(provisional_api.api_ns_subtitle_provisional, path="/")

    with (
        patch.object(provisional_api, "event_stream") as mock_event,
        patch.object(
            provisional_api,
            "pin_provisional_subtitle",
            side_effect=lambda **kw: kw["media_id"] == 42,
        ) as mock_pin,
        patch(
            "api.utils._resolve_principal_from_key",
            side_effect=lambda k: (
                SimpleNamespace(user_id=1) if k == "test-key" else None
            ),
        ),
        patch("api.utils._bind_principal"),
    ):
        client = app.test_client()
        headers = {"X-API-KEY": "test-key"}

        # Unauthenticated -> 401
        resp_unauth = client.post(
            "/api/subtitles/provisional/pin",
            json={"media_type": "movie", "media_id": 42, "language": "en"},
        )
        assert resp_unauth.status_code == 401

        # Invalid media_type -> 400
        resp_bad = client.post(
            "/api/subtitles/provisional/pin",
            json={"media_type": "invalid", "media_id": 42, "language": "en"},
            headers=headers,
        )
        assert resp_bad.status_code == 400

        # Missing language and path -> 400
        resp_missing = client.post(
            "/api/subtitles/provisional/pin",
            json={"media_type": "movie", "media_id": 42},
            headers=headers,
        )
        assert resp_missing.status_code == 400

        # Not found -> 404
        resp_404 = client.post(
            "/api/subtitles/provisional/pin",
            json={"media_type": "movie", "media_id": 99, "language": "en"},
            headers=headers,
        )
        assert resp_404.status_code == 404

        # Valid pin -> 200 and emits movie refresh event
        resp_ok = client.post(
            "/api/subtitles/provisional/pin",
            json={"media_type": "movie", "media_id": 42, "language": "en"},
            headers=headers,
        )
        assert resp_ok.status_code == 200
        assert resp_ok.get_json() == {"pinned": True}
        mock_pin.assert_called()
        mock_event.assert_called_once_with(type="movie", payload=42)


def test_provisional_alembic_migration_roundtrip(tmp_path):
    """Verify d4f9a2c7e815 upgrades cleanly, downgrades cleanly, and re-upgrades."""
    import uuid
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from migrations.versions import d4f9a2c7e815_provisional_ai_subtitles as mig

    pg_url = os.environ.get("BAZARR_PG_TEST_URL")
    db_url = pg_url or f"sqlite:///{tmp_path / 'mig.db'}"
    engine = create_engine(db_url)
    pg_schema = f"test_prov_{uuid.uuid4().hex[:8]}" if pg_url else None
    try:
        with engine.begin() as conn:
            if pg_schema:
                conn.execute(sa.text(f'CREATE SCHEMA "{pg_schema}"'))
                conn.execute(sa.text(f'SET search_path TO "{pg_schema}"'))
            insp = sa.inspect(conn)
            if "table_languages_profiles" not in insp.get_table_names(schema=pg_schema):
                conn.execute(
                    sa.text(
                        "CREATE TABLE table_languages_profiles ("
                        '"profileId" INTEGER PRIMARY KEY, name TEXT NOT NULL, items TEXT NOT NULL)'
                    )
                )

            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()
                insp = sa.inspect(conn)
                assert "table_provisional_subtitles" in insp.get_table_names(
                    schema=pg_schema
                )
                cols = {
                    c["name"]
                    for c in insp.get_columns(
                        "table_languages_profiles", schema=pg_schema
                    )
                }
                assert "provisional_ai_upgrade" in cols
                idxs = {
                    i["name"]
                    for i in insp.get_indexes(
                        "table_provisional_subtitles", schema=pg_schema
                    )
                }
                assert "ux_provisional_subtitles_item" in idxs
                assert "ix_provisional_subtitles_active" in idxs

                # Idempotent second upgrade call
                mig.upgrade()

                # Clean downgrade
                mig.downgrade()
                insp2 = sa.inspect(conn)
                assert "table_provisional_subtitles" not in insp2.get_table_names(
                    schema=pg_schema
                )
                cols2 = {
                    c["name"]
                    for c in insp2.get_columns(
                        "table_languages_profiles", schema=pg_schema
                    )
                }
                assert "provisional_ai_upgrade" not in cols2

                # Re-upgrade cleanly
                mig.upgrade()
                insp3 = sa.inspect(conn)
                assert "table_provisional_subtitles" in insp3.get_table_names(
                    schema=pg_schema
                )
    finally:
        if pg_schema:
            with engine.begin() as conn:
                conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE'))
        engine.dispose()
    assert AlembicConfig is not None and alembic_command is not None


def test_record_provisional_tracking_stores_subs_path_not_video_path(
    provisional_session,
):
    from types import SimpleNamespace

    from app.database import (
        TableEpisodes,
        TableLanguagesProfiles,
        TableProvisionalSubtitles,
        TableShows,
    )
    from subtitles import provisional
    from subtitles.processing import ProcessSubtitlesResult
    from subtitles.tools.translate.runtime import service as translate_service

    profile = TableLanguagesProfiles(
        profileId=9,
        name="Default",
        items="[]",
        provisional_ai_upgrade=True,
    )
    provisional_session.add(profile)
    provisional_session.flush()
    show = TableShows(
        sonarrSeriesId=301,
        title="Path Show",
        path="/tv/Path Show",
        profileId=9,
        tvdbId=77777,
    )
    provisional_session.add(show)
    provisional_session.flush()
    ep = TableEpisodes(
        sonarrSeriesId=301,
        sonarrEpisodeId=402,
        series_id=show.id,
        title="Episode 1",
        path="/tv/Path Show/S01E01.mkv",
        season=1,
        episode=1,
        subtitles="[]",
        audio_language="[]",
    )
    provisional_session.add(ep)
    provisional_session.flush()

    result = ProcessSubtitlesResult(
        message="French subtitles translated.",
        reversed_path="/tv/Path Show/S01E01.mkv",
        downloaded_language_code2="fr",
        downloaded_provider="ai_translator",
        score=None,
        forced=False,
        subtitle_id=None,
        reversed_subtitles_path="/tv/Path Show/S01E01.fr.srt",
        hearing_impaired=False,
    )

    job_stub = SimpleNamespace(
        orig_to_lang="fr",
        hi=False,
        forced=False,
        source=None,
        sports_operation=None,
        media_type="episode",
        sonarr_episode_id=402,
        radarr_id=None,
        arr_instance_id=None,
        dest_srt_file="/local/Path Show/S01E01.fr.srt",
    )
    outcome_stub = SimpleNamespace(engine_name="ai_translator")

    import app.database as app_db

    with (
        patch.object(app_db, "database", provisional_session),
        patch.object(provisional, "database", provisional_session),
        patch.object(
            provisional,
            "get_profiles_list",
            return_value={"profileId": 9, "provisional_ai_upgrade": True},
        ),
    ):
        translate_service.RuntimeTranslatorService._record_provisional_tracking(
            job_stub,  # type: ignore[arg-type]
            outcome_stub,
            result,
        )

    row = provisional_session.execute(
        select(TableProvisionalSubtitles)
    ).scalar_one_or_none()
    assert row is not None
    assert row.subtitle_path == result.subs_path
    assert row.subtitle_path != result.path

    # Deleting by the reversed subtitle path clears the row cleanly.
    cleared = provisional.clear_provisional_subtitle(
        media_type="episode",
        subtitle_path=result.subs_path,
        session=provisional_session,
    )
    assert cleared == 1


def test_manual_human_download_clears_provisional_including_cross_extension(
    provisional_session, tmp_path
):
    from types import SimpleNamespace

    from app.database import (
        TableMovies,
        TableProvisionalSubtitles,
    )
    from subtitles import manual, provisional
    from subtitles.processing import ProcessSubtitlesResult

    video_path = str(tmp_path / "Feature.2026.mkv")
    (tmp_path / "Feature.2026.mkv").write_bytes(b"video")
    movie = TableMovies(
        radarrId=501,
        title="Feature",
        path=video_path,
        tmdbId="50100",
        subtitles="[]",
        audio_language="[]",
    )
    provisional_session.add(movie)
    provisional_session.flush()

    provisional.record_provisional_subtitle(
        media_type="movie",
        media_id=movie.id,
        arr_instance_id=None,
        language="en",
        subtitle_path=str(tmp_path / "Feature.2026.en.srt"),
        source_provider="ai_translator",
        force=True,
        session=provisional_session,
    )

    # Generated/MT saves must not clear the provisional row.
    assert (
        provisional.clear_provisional_on_human_save(
            media_type="movie",
            video_path=video_path,
            subtitle_path=str(tmp_path / "Feature.2026.en.srt"),
            language="en",
            provider="autotranslate",
            session=provisional_session,
        )
        == 0
    )
    assert (
        provisional.clear_provisional_on_human_save(
            media_type="movie",
            video_path=video_path,
            subtitle_path=str(tmp_path / "Feature.2026.en.srt"),
            language="en",
            provider="opensubtitlescom",
            machine_translated=True,
            session=provisional_session,
        )
        == 0
    )
    assert (
        provisional_session.execute(select(TableProvisionalSubtitles)).scalar_one()
        is not None
    )

    # Manual human download saving a .ass over the provisional .srt clears it.
    fake_sub = SimpleNamespace(
        provider_name="opensubtitlescom",
        storage_path=str(tmp_path / "Feature.2026.en.ass"),
        language=SimpleNamespace(alpha3="eng", hi=False, forced=False),
        encoding="utf-8",
        mods=None,
        use_original_format=True,
        content=b"[Script Info]\n",
        is_valid=lambda: True,
    )
    processed = ProcessSubtitlesResult(
        message="English subtitles manually downloaded.",
        reversed_path=video_path,
        downloaded_language_code2="en",
        downloaded_provider="opensubtitlescom",
        score=95.0,
        forced=False,
        subtitle_id="sub-99",
        reversed_subtitles_path=str(tmp_path / "Feature.2026.en.ass"),
        hearing_impaired=False,
    )

    with (
        patch.object(provisional, "database", provisional_session),
        patch.object(manual, "subtitle_cache") as mock_cache,
        patch.object(
            manual, "get_video", return_value=SimpleNamespace(name=video_path)
        ),
        patch.object(manual, "download_subtitles"),
        patch.object(manual, "_get_pool", return_value=object()),
        patch.object(manual, "_save_downloaded_subtitles", return_value=[fake_sub]),
        patch.object(manual, "clear_mismatch_after_manual_save"),
        patch.object(manual, "process_subtitle", return_value=processed),
        patch.object(manual, "publication_callback", return_value=lambda _p: None),
        patch.object(manual, "subtitle_write_locks") as mock_locks,
    ):
        mock_cache.get.return_value = fake_sub
        mock_locks.return_value.__enter__.return_value = None
        mock_locks.return_value.__exit__.return_value = False
        res = manual.manual_download_subtitle(
            video_path,
            "English",
            "False",
            "False",
            "cached-sub-key",
            "opensubtitlescom",
            "Feature.2026",
            "Feature",
            "movie",
            True,
            1,
        )
    assert res is processed
    assert (
        provisional_session.execute(
            select(TableProvisionalSubtitles)
        ).scalar_one_or_none()
        is None
    )


def test_provisional_max_age_days_validator_rejects_bool():
    from app import config as app_config

    matching = [
        v
        for v in app_config.validators
        if "general.provisional_ai_max_age_days" in v.names
    ]
    assert len(matching) == 1
    assert matching[0].condition is app_config.is_not_bool
    assert app_config.is_not_bool(True) is False
    assert app_config.is_not_bool(30) is True


def test_source_provisional_upgrade_discovery_and_pin_exclusion(
    provisional_session, tmp_path
):
    from app.database import (
        TableLanguagesProfiles,
        TableMediaSourceLibraries,
        TableMediaSources,
        TableSourceItems,
    )
    from media_sources import history as source_history
    from subtitles import provisional, upgrade

    video_file = tmp_path / "SourceFilm.2026.mkv"
    video_file.write_bytes(b"video")
    sub_file = tmp_path / "SourceFilm.2026.en.srt"
    sub_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    profile = TableLanguagesProfiles(
        profileId=11,
        name="SourceProfile",
        items="[]",
        provisional_ai_upgrade=True,
    )
    provisional_session.add(profile)
    src = TableMediaSources(
        name="Local NAS",
        kind="folder",
        enabled=1,
    )
    provisional_session.add(src)
    provisional_session.flush()
    lib = TableMediaSourceLibraries(
        source_id=src.id,
        name="Movies",
        content_kind="movie",
        locator=str(tmp_path),
        enabled=1,
    )
    provisional_session.add(lib)
    provisional_session.flush()
    item = TableSourceItems(
        source_id=src.id,
        library_id=lib.id,
        kind="movie",
        title="SourceFilm",
        sort_title="sourcefilm",
        path=str(video_file),
        identity_source="filename",
        identity_state="parsed",
        monitored=1,
        arr_shadow=0,
        profile_id=11,
        subtitles=repr([["en", str(sub_file), 100]]),
        audio_language="[]",
    )
    provisional_session.add(item)
    provisional_session.flush()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    provisional.record_provisional_subtitle(
        media_type="source",
        media_id=item.id,
        arr_instance_id=0,
        language="en",
        subtitle_path=str(sub_file),
        source_provider="ai_translator",
        force=True,
        now=now - timedelta(days=15),
        session=provisional_session,
    )

    with (
        patch.object(source_history.settings.general, "upgrade_subs", True),
        patch.object(upgrade, "_language_still_desired", return_value=True),
    ):
        found = source_history.source_upgrade_candidates(
            item_ids=[item.id],
            target=provisional_session,
            check_arr_path=False,
        )
    assert len(found) == 1
    assert getattr(found[0], "provisional", False) is True
    assert found[0].item_id == item.id
    assert found[0].subtitles_path == str(sub_file)

    # Pinning excludes it from source upgrade candidates.
    assert (
        provisional.pin_provisional_subtitle(
            media_type="source",
            media_id=item.id,
            arr_instance_id=0,
            language="en",
            session=provisional_session,
        )
        is True
    )
    with (
        patch.object(source_history.settings.general, "upgrade_subs", True),
        patch.object(upgrade, "_language_still_desired", return_value=True),
    ):
        after_pin = source_history.source_upgrade_candidates(
            item_ids=[item.id],
            target=provisional_session,
            check_arr_path=False,
        )
    assert after_pin == []
