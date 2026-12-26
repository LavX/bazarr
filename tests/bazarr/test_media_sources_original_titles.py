# coding=utf-8
"""End-to-end tests for Media Sources original_title and alternative_titles ingestion (LavX/bazarr#1057)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import NullPool
from subliminal import Episode, Movie
from subliminal_patch.score import compute_score
from subliminal_patch.subtitle import guess_matches
from subzero.language import Language

from media_source_helpers import (
    Lib,
    add_group,
    add_item,
    add_source,
    stamped_video,
    video,
)


@pytest.fixture
def sqlite_source_db(tmp_path, monkeypatch, languages_loaded):
    from app import database as db
    from discover import metadata
    from media_sources import analysis, indexer

    monkeypatch.setattr(indexer, "get_language_set", lambda: set())
    monkeypatch.setattr(
        analysis.video_analyzer,
        "parse_video_metadata",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        metadata,
        "search_movies",
        lambda query, **kwargs: {"data": {"status": "available", "items": []}},
    )
    monkeypatch.setattr(
        metadata,
        "search_shows",
        lambda query, **kwargs: {"data": {"status": "available", "items": []}},
    )
    engine = sa.create_engine(
        f"sqlite:///{tmp_path / 'bazarr.db'}",
        poolclass=NullPool,
        isolation_level="AUTOCOMMIT",
    )
    db.Base.metadata.create_all(engine)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    monkeypatch.setattr(db, "database", session)
    db.update_profile_id_list.invalidate()
    try:
        yield session
    finally:
        db.update_profile_id_list.invalidate()
        session.remove()
        engine.dispose()


def test_media_server_hints_extracts_original_title():
    from media_sources.kinds.media_server import _hints

    row = {
        "Id": "item-10775",
        "Name": "无间道",
        "OriginalTitle": "  Infernal Affairs  ",
        "ProductionYear": 2002,
        "ProviderIds": {"Tmdb": "10775", "Imdb": "tt0338564"},
    }
    hints = _hints(row)
    assert hints.title == "无间道"
    assert hints.original_title == "Infernal Affairs"
    assert hints.tmdb_id == "10775"
    assert hints.imdb_id == "tt0338564"

    blank_row = {
        "Id": "item-2",
        "Name": "无间道",
        "OriginalTitle": "   ",
        "ProviderIds": {},
    }
    assert _hints(blank_row).original_title is None


def test_tmdb_movie_and_show_details_request_and_prioritize_alternative_titles(
    monkeypatch,
):
    from discover import metadata

    recorded_requests = []

    def fake_request(config, path, params=None, *, fallback=True):
        recorded_requests.append((path, dict(params or {})))
        if path == "/movie/10775":
            # Build 25 titles mixing localized, non-US Latin, and US/GB English titles.
            titles = [
                {"iso_3166_1": "CN", "title": "无间道"},  # duplicate of primary
                {"iso_3166_1": "JP", "title": "インファナル・アフェア"},
                {"iso_3166_1": "KR", "title": "무간도"},
                {"iso_3166_1": "HK", "title": "Mou gaan dou"},
                {"iso_3166_1": "US", "title": "Infernal Affairs"},
                {"iso_3166_1": "GB", "title": "Infernal Affairs"},  # duplicate
                {"iso_3166_1": "FR", "title": "Infernal Affairs - Affaires Internes"},
            ] + [
                {"iso_3166_1": "DE", "title": f"Localized Variant {i}"}
                for i in range(25)
            ]
            return {
                "id": 10775,
                "title": "无间道",
                "original_title": "無間道",
                "release_date": "2002-12-12",
                "imdb_id": "tt0338564",
                "alternative_titles": {"titles": titles},
            }
        if path == "/tv/1396":
            return {
                "id": 1396,
                "name": "绝命毒师",
                "original_name": "Breaking Bad",
                "first_air_date": "2008-01-20",
                "seasons": [],
                "alternative_titles": {
                    "results": [
                        {"iso_3166_1": "CN", "title": "绝命毒师"},
                        {"iso_3166_1": "TW", "title": "絕命毒師"},
                        {"iso_3166_1": "US", "title": "Breaking Bad"},
                        {"iso_3166_1": "DE", "title": "Breaking Bad - Die Serie"},
                    ]
                },
            }
        if path == "/tv/1396/external_ids":
            return {"id": 1396, "imdb_id": "tt0903747", "tvdb_id": 81189}
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(metadata, "_request", fake_request)
    monkeypatch.setattr(
        metadata,
        "configuration",
        lambda: metadata.Configuration("tok" * 11, "zh-CN", "rev-test-alt-titles"),
    )
    metadata._cache.invalidate(hard=True)

    movie_res = metadata.movie_details("10775")["data"]["item"]
    assert movie_res["title"] == "无间道"
    assert movie_res["original_title"] == "無間道"
    alts = movie_res["alternative_titles"]
    assert len(alts) == metadata.MAX_ALTERNATIVE_TITLES == 20
    # US English Latin title comes first, primary title excluded, duplicates removed.
    assert alts[0] == "Infernal Affairs"
    assert "无间道" not in alts
    assert alts.count("Infernal Affairs") == 1
    assert recorded_requests[0] == (
        "/movie/10775",
        {"language": "zh-CN", "append_to_response": "alternative_titles"},
    )

    show_res = metadata.show_details("1396")["data"]["item"]
    assert show_res["title"] == "绝命毒师"
    assert show_res["original_name"] == "Breaking Bad"
    assert show_res["alternative_titles"][:2] == [
        "Breaking Bad",
        "Breaking Bad - Die Serie",
    ]
    assert "絕命毒師" in show_res["alternative_titles"]
    assert "绝命毒师" not in show_res["alternative_titles"]
    assert recorded_requests[1] == (
        "/tv/1396",
        {"language": "zh-CN", "append_to_response": "alternative_titles"},
    )


def test_tmdb_identification_persists_original_and_alternative_titles_for_movie_and_show(
    sqlite_source_db, tmp_path, monkeypatch
):
    from discover import metadata
    from media_sources.context import resolve_item
    from media_sources.refiner import refine_from_source

    movie_lib = Lib(
        sqlite_source_db, tmp_path, name="Movies", folder="Movies", content_kind="movie"
    )
    show_lib = Lib(
        sqlite_source_db, tmp_path, name="Shows", folder="Shows", content_kind="series"
    )
    movie_path = stamped_video(
        movie_lib.root / "Infernal.Affairs.2002.1080p.BluRay.x264-GRP.mkv"
    )
    ep_path = stamped_video(
        show_lib.root / "Breaking Bad (2008)" / "Breaking.Bad.S01E01.1080p.WEB-DL.mkv"
    )

    monkeypatch.setattr(
        metadata,
        "search_movies",
        lambda q, **kw: (
            {
                "data": {
                    "status": "available",
                    "items": [
                        {
                            "id": 10775,
                            "title": "无间道",
                            "original_title": "Infernal Affairs",
                            "year": 2002,
                        }
                    ],
                }
            }
            if q == "Infernal Affairs"
            else {"data": {"status": "available", "items": []}}
        ),
    )
    monkeypatch.setattr(
        metadata,
        "movie_details",
        lambda mid: (
            {
                "data": {
                    "status": "available",
                    "item": {
                        "id": 10775,
                        "title": "无间道",
                        "original_title": "無間道",
                        "alternative_titles": ["Infernal Affairs", "Mou gaan dou"],
                        "year": 2002,
                        "imdb_id": "tt0338564",
                        "poster_url": "https://image.tmdb.org/t/p/w342/ia.jpg",
                    },
                }
            }
            if mid == "10775"
            else {"data": {"status": "available", "item": None}}
        ),
    )
    monkeypatch.setattr(
        metadata,
        "search_shows",
        lambda q, **kw: (
            {
                "data": {
                    "status": "available",
                    "items": [
                        {
                            "id": 1396,
                            "title": "绝命毒师",
                            "original_name": "Breaking Bad",
                            "year": 2008,
                        }
                    ],
                }
            }
            if q == "Breaking Bad"
            else {"data": {"status": "available", "items": []}}
        ),
    )
    monkeypatch.setattr(
        metadata,
        "show_details",
        lambda sid: (
            {
                "data": {
                    "status": "available",
                    "item": {
                        "id": 1396,
                        "title": "绝命毒师",
                        "original_name": "Breaking Bad",
                        "alternative_titles": ["Breaking Bad", "絕命毒師"],
                        "year": 2008,
                        "imdb_id": "tt0903747",
                        "tvdb_id": 81189,
                        "poster_url": "https://image.tmdb.org/t/p/w342/bb.jpg",
                    },
                }
            }
            if sid == "1396"
            else {"data": {"status": "available", "item": None}}
        ),
    )

    assert movie_lib.scan().status == "ok"
    assert show_lib.scan().status == "ok"

    movie_row = movie_lib.items()[str(movie_path)]
    assert movie_row.title == "无间道"
    assert movie_row.original_title == "無間道"
    assert json.loads(movie_row.alternative_titles) == [
        "Infernal Affairs",
        "Mou gaan dou",
    ]

    group_row = show_lib.group("Breaking Bad (2008)")
    assert group_row.title == "绝命毒师"
    assert group_row.original_title == "Breaking Bad"
    assert json.loads(group_row.alternative_titles) == ["Breaking Bad", "絕命毒師"]

    # Resolve SourceItemContext and refine_from_source()
    movie_ctx = resolve_item(movie_row.id, sqlite_source_db)
    assert movie_ctx.original_title == "無間道"
    assert movie_ctx.alternative_titles == ("Infernal Affairs", "Mou gaan dou")

    # Simulate localized filename where GuessIt doesn't yield English title at all
    movie_video = Movie(str(movie_path), "无间道", year=2002)
    refine_from_source(str(movie_path), movie_video, movie_ctx)
    assert movie_video.title == "无间道"
    assert movie_video.alternative_titles == [
        "無間道",
        "Infernal Affairs",
        "Mou gaan dou",
    ]

    # Verify video_to_payload + guess_matches + compute_score work seamlessly
    from provider_hub.protocol import HubWorkerSubtitle, video_to_payload

    payload = video_to_payload(movie_video)
    assert payload["title"] == "无间道"
    assert "Infernal Affairs" in payload["alternative_titles"]

    matches = guess_matches(
        movie_video,
        {"title": "Infernal Affairs", "year": 2002, "type": "movie"},
    )
    assert "title" in matches
    assert "year" in matches

    sub = HubWorkerSubtitle(
        provider_name="example",
        source_provider="example",
        worker_id="sub-1",
        language=Language("zho"),
        provider_payload={"id": "sub-1"},
    )
    sub.release_info = "Infernal.Affairs.2002.1080p.BluRay.x264-GRP"
    sub.matches = set()
    computed_matches = sub.get_matches(movie_video)
    assert "title" in computed_matches
    score, *_ = compute_score(computed_matches, sub, movie_video, "don't prefer")
    assert score > 0

    ep_row = show_lib.items()[str(ep_path)]
    ep_ctx = resolve_item(ep_row.id, sqlite_source_db)
    assert ep_ctx.group_original_title == "Breaking Bad"
    assert ep_ctx.group_alternative_titles == ("Breaking Bad", "絕命毒師")

    ep_video = Episode(str(ep_path), "绝命毒师", 1, 1)
    refine_from_source(str(ep_path), ep_video, ep_ctx)
    assert ep_video.series == "绝命毒师"
    assert ep_video.alternative_series == ["Breaking Bad", "絕命毒師"]


def test_media_server_scan_persists_original_title_and_tmdb_alternatives_across_rescans(
    sqlite_source_db, tmp_path, monkeypatch
):
    from discover import metadata
    from media_sources import scanner
    from media_sources.kinds import IdentityHints
    from media_sources.kinds.folder import FolderKind

    movies = Lib(
        sqlite_source_db, tmp_path, name="Movies", folder="Movies", content_kind="movie"
    )
    shows = Lib(
        sqlite_source_db, tmp_path, name="Shows", folder="Shows", content_kind="series"
    )
    movie_path = stamped_video(movies.root / "无间道.2002.mkv")
    stamped_video(shows.root / "绝命毒师" / "S01E01.mkv")

    real_enum = FolderKind.enumerate

    class MediaServerStubKind(FolderKind):
        def enumerate(self, source, library, cancel=None):
            listing = real_enum(self, source, library, cancel)
            files = listing.files

            def enriched():
                for found in files:
                    if library.content_kind == "movie":
                        hints = IdentityHints(
                            title="无间道",
                            original_title="無間道",
                            year=2002,
                            tmdb_id="10775",
                            imdb_id="tt0338564",
                            external_id="jf-movie-1",
                        )
                    else:
                        hints = IdentityHints(
                            title="Pilot",
                            season=1,
                            episode=1,
                            external_id="jf-ep-1",
                        )
                    yield replace(found, hints=hints)

            listing.files = enriched()
            return listing

        def series_identity(self, source, group_key):
            return IdentityHints(
                title="绝命毒师",
                original_title="Breaking Bad",
                year=2008,
                tmdb_id="1396",
                imdb_id="tt0903747",
                tvdb_id=81189,
                external_id="jf-show-1",
            )

    monkeypatch.setattr(scanner, "get_kind", lambda name: MediaServerStubKind())
    monkeypatch.setattr(
        metadata,
        "movie_details",
        lambda mid: {
            "data": {
                "status": "available",
                "item": {
                    "id": 10775,
                    "title": "无间道",
                    "original_title": "無間道",
                    "alternative_titles": ["Infernal Affairs", "Mou gaan dou"],
                    "poster_url": "https://image.tmdb.org/t/p/w342/ia.jpg",
                },
            }
        },
    )
    monkeypatch.setattr(
        metadata,
        "show_details",
        lambda sid: {
            "data": {
                "status": "available",
                "item": {
                    "id": 1396,
                    "title": "绝命毒师",
                    "original_name": "Breaking Bad",
                    "alternative_titles": ["Breaking Bad", "絕命毒師"],
                    "poster_url": "https://image.tmdb.org/t/p/w342/bb.jpg",
                },
            }
        },
    )

    assert movies.scan().status == "ok"
    assert shows.scan().status == "ok"

    movie_row = movies.items()[str(movie_path)]
    assert movie_row.original_title == "無間道"
    assert json.loads(movie_row.alternative_titles) == [
        "Infernal Affairs",
        "Mou gaan dou",
    ]

    group_row = shows.group("绝命毒师")
    assert group_row.original_title == "Breaking Bad"
    assert json.loads(group_row.alternative_titles) == ["Breaking Bad", "絕命毒師"]

    # Second scan must preserve TMDB-enriched alternative_titles without wiping them.
    assert movies.scan().status == "ok"
    assert shows.scan().status == "ok"
    movie_row_2 = movies.items()[str(movie_path)]
    group_row_2 = shows.group("绝命毒师")
    assert movie_row_2.original_title == "無間道"
    assert json.loads(movie_row_2.alternative_titles) == [
        "Infernal Affairs",
        "Mou gaan dou",
    ]
    assert group_row_2.original_title == "Breaking Bad"
    assert json.loads(group_row_2.alternative_titles) == ["Breaking Bad", "絕命毒師"]


def test_refine_from_source_leaves_sports_event_untouched(sqlite_source_db, tmp_path):
    from media_sources.context import resolve_item
    from media_sources.refiner import refine_from_source

    source_id, library_id, root = add_source(
        sqlite_source_db, tmp_path, content_kind="sports"
    )
    group_id = add_group(
        sqlite_source_db,
        source_id,
        library_id,
        kind="league",
        title="Formula 1",
        original_title="F1",
        alternative_titles=json.dumps(["Formula One"]),
    )
    path = video(root / "Formula 1" / "Formula.1.2024-05-26.Monaco.Grand.Prix.Race.mkv")
    item_id = add_item(
        sqlite_source_db,
        source_id,
        library_id,
        path,
        kind="sports_event",
        group_id=group_id,
        title="Monaco Grand Prix",
        part_name="Race",
        event_date="2024-05-26",
        year="2024",
        original_title="Grand Prix de Monaco",
        alternative_titles=json.dumps(["Monaco GP"]),
    )
    ctx = resolve_item(item_id, sqlite_source_db)
    sports_video = Movie(str(path), "Original Guessed Title", year=2024)
    sports_video.alternative_titles = []
    refine_from_source(str(path), sports_video, ctx)
    assert sports_video.title == "Monaco Grand Prix Race"
    assert sports_video.alternative_titles == []


def test_tmdb_enrichment_preserves_english_primary_title_for_localized_server_item(
    monkeypatch,
):
    from discover import metadata
    from media_sources import identify

    monkeypatch.setattr(
        metadata,
        "movie_details",
        lambda mid: {
            "data": {
                "status": "available",
                "item": {
                    "id": 10775,
                    "title": "Infernal Affairs",
                    "original_title": "無間道",
                    "alternative_titles": ["Mou gaan dou"],
                    "poster_url": "https://image.tmdb.org/t/p/w342/ia.jpg",
                },
            }
        },
    )

    enrichment = identify.tmdb_enrichment("movie", "10775")
    assert enrichment["title"] == "Infernal Affairs"

    # Media server uses localized title "无间道": TMDB English title must be preserved.
    localized_values = {"title": "无间道"}
    identify.merge_tmdb_enrichment(localized_values, enrichment, current_title="无间道")
    assert localized_values["original_title"] == "無間道"
    assert json.loads(localized_values["alternative_titles"]) == [
        "Infernal Affairs",
        "Mou gaan dou",
    ]

    # When the item's own primary title already matches TMDB's title, exclude it.
    english_values = {"title": "Infernal Affairs"}
    identify.merge_tmdb_enrichment(
        english_values, enrichment, current_title="Infernal Affairs"
    )
    assert json.loads(english_values["alternative_titles"]) == ["Mou gaan dou"]


def test_media_server_rescan_preserves_enriched_titles_on_changed_or_moved_movie(
    sqlite_source_db, tmp_path, monkeypatch
):
    from discover import metadata
    from media_sources import scanner
    from media_sources.kinds import IdentityHints
    from media_sources.kinds.folder import FolderKind

    movies = Lib(
        sqlite_source_db,
        tmp_path,
        name="JFMovies",
        folder="JFMovies",
        content_kind="movie",
    )
    movie_path = stamped_video(movies.root / "无间道 (2002).mkv")

    real_enum = FolderKind.enumerate

    class MediaServerMovieKind(FolderKind):
        def enumerate(self, source, library, cancel=None):
            listing = real_enum(self, source, library, cancel)
            files = listing.files

            def enriched():
                for found in files:
                    yield replace(
                        found,
                        hints=IdentityHints(
                            title="无间道",
                            original_title="無間道",
                            year=2002,
                            tmdb_id="10775",
                            imdb_id="tt0338564",
                            external_id="jf-movie-1",
                        ),
                    )

            listing.files = enriched()
            return listing

    monkeypatch.setattr(scanner, "get_kind", lambda name: MediaServerMovieKind())
    monkeypatch.setattr(
        metadata,
        "movie_details",
        lambda mid: {
            "data": {
                "status": "available",
                "item": {
                    "id": 10775,
                    "title": "Infernal Affairs",
                    "original_title": "無間道",
                    "alternative_titles": ["Mou gaan dou"],
                    "poster_url": "https://image.tmdb.org/t/p/w342/ia.jpg",
                },
            }
        },
    )

    assert movies.scan().status == "ok"
    row = movies.items()[str(movie_path)]
    assert row.original_title == "無間道"
    assert json.loads(row.alternative_titles) == ["Infernal Affairs", "Mou gaan dou"]

    # Change file size/mtime (triggers _write_path_only) without changing TMDB ID.
    movie_path.write_bytes(b"updated-media-content-longer-than-before")
    assert movies.scan().status == "ok"
    row_changed = movies.items()[str(movie_path)]
    assert row_changed.original_title == "無間道"
    assert json.loads(row_changed.alternative_titles) == [
        "Infernal Affairs",
        "Mou gaan dou",
    ]

    # Move the file to a new path (triggers _write_repathed) with the same TMDB ID.
    moved_path = movie_path.with_name("无间道.2002.Remux.mkv")
    movie_path.rename(moved_path)
    assert movies.scan().status == "ok"
    row_moved = movies.items()[str(moved_path)]
    assert row_moved.original_title == "無間道"
    assert json.loads(row_moved.alternative_titles) == [
        "Infernal Affairs",
        "Mou gaan dou",
    ]


def test_existing_identified_show_with_poster_still_enriches_missing_titles(
    sqlite_source_db, tmp_path, monkeypatch
):
    from app import database as db
    from discover import metadata

    shows = Lib(
        sqlite_source_db,
        tmp_path,
        name="FolderShows",
        folder="FolderShows",
        content_kind="series",
    )
    stamped_video(shows.root / "绝命毒师" / "绝命毒师.S01E01.mkv")

    # Initial scan creates the group and episode rows with canonical group_key.
    assert shows.scan().status == "ok"
    existing_group = shows.group("绝命毒师")

    # Simulate an already-identified pre-migration show with poster set and null title columns.
    sqlite_source_db.execute(
        sa.update(db.TableSourceGroups)
        .where(db.TableSourceGroups.id == existing_group.id)
        .values(
            tmdb_id="1396",
            imdb_id="tt0903747",
            poster="https://image.tmdb.org/t/p/w342/existing.jpg",
            identity_source="tmdb",
            identity_state="identified",
            identify_pending=0,
            original_title=None,
            alternative_titles=None,
        )
    )

    detail_calls = []

    def fake_show_details(sid):
        detail_calls.append(sid)
        return {
            "data": {
                "status": "available",
                "item": {
                    "id": 1396,
                    "title": "Breaking Bad",
                    "original_name": "Breaking Bad",
                    "alternative_titles": ["絕命毒師"],
                    "poster_url": "https://image.tmdb.org/t/p/w342/existing.jpg",
                },
            }
        }

    monkeypatch.setattr(metadata, "show_details", fake_show_details)

    assert shows.scan().status == "ok"
    row = shows.group("绝命毒师")
    assert row.original_title == "Breaking Bad"
    assert json.loads(row.alternative_titles) == ["Breaking Bad", "絕命毒師"]
    assert detail_calls == ["1396"]

    # Subsequent scan must NOT refetch TMDB once titles are populated.
    assert shows.scan().status == "ok"
    assert detail_calls == ["1396"]
