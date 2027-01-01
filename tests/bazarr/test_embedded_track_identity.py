"""Tests for embedded subtitle track stream_index identity, extraction, hiding, and migration."""

from __future__ import annotations

import importlib.util
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import scoped_session, sessionmaker

_TEST_LANGUAGES = [
    {"code2": "en", "code3": "eng", "code3b": "eng", "name": "English"},
    {"code2": "fr", "code3": "fra", "code3b": "fre", "name": "French"},
    {"code2": "de", "code3": "deu", "code3b": "ger", "name": "German"},
]


def _load_migration(filename: str, mod_name: str):
    path = Path(__file__).parents[2] / "migrations/versions" / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stream_index_migration():
    return _load_migration(
        "d1f5a9b3c204_embedded_track_stream_index.py",
        "embedded_track_stream_index_migration",
    )


# ------------------------------------------------------------------ metadata & entry encoding


def test_embedded_subtitles_from_metadata_carries_stream_index_and_keeps_list_equality(
    monkeypatch,
):
    from languages import get_languages
    from utilities import video_analyzer

    monkeypatch.setattr(get_languages, "languages_dict", _TEST_LANGUAGES, raising=False)
    monkeypatch.setattr(video_analyzer, "alpha3_from_alpha2", lambda _c: None)
    data = {
        "ffprobe": {
            "subtitle": [
                {"language": "eng", "format": None, "name": "dvb_subtitle"},
                {"language": "eng", "format": None, "name": ""},
                {"language": "fra", "format": "SubRip", "name": "French Full"},
            ]
        }
    }

    tracks = video_analyzer.embedded_subtitles_from_metadata(data)
    assert len(tracks) == 3
    # Existing list-equality and positional unpacking stay intact.
    assert ["eng", False, False, None, "dvb_subtitle"] in tracks
    assert ["eng", False, False, None] in tracks
    assert ["fra", False, False, "SubRip", "French Full"] in tracks
    assert [t.stream_index for t in tracks] == [0, 1, 2]


def test_embedded_entry_and_api_serialization_preserve_stream_index():
    from subtitles.indexer.entries import (
        embedded_entry,
        entry_codec,
        entry_stream_index,
        entry_title,
    )

    untitled = embedded_entry("en", None, None, stream_index=1)
    assert untitled == ["en", None, None, None, None, 1]
    assert entry_codec(untitled) is None
    assert entry_title(untitled) is None
    assert entry_stream_index(untitled) == 1

    titled = embedded_entry("fr", "SubRip", "French SDH", stream_index=2)
    assert titled == ["fr", None, None, "subrip", "French SDH", 2]
    assert entry_codec(titled) == "subrip"
    assert entry_title(titled) == "French SDH"
    assert entry_stream_index(titled) == 2

    # Without stream_index, legacy 4- and 5-element shapes stay unchanged.
    assert embedded_entry("en", "subrip") == ["en", None, None, "subrip"]
    assert embedded_entry("en", "subrip", "SDH") == ["en", None, None, "subrip", "SDH"]
    assert entry_stream_index(["en", None, None, "subrip"]) is None


# ------------------------------------------------------------------ WebVTT beside DVB extraction


def test_extract_picks_codeless_webvtt_by_stream_index_over_dvb_same_key(
    monkeypatch, tmp_path
):
    """A codec-less WebVTT track beside a DVB track of the same language key
    extracts its own text stream when stream_index is carried, while a row
    without stream_index (or with a stale index) stays on the 2.8.0 DVB rule."""
    from languages import get_languages
    from subtitles.tools import embedded_extract
    from subtitles.tools.translate import batch

    monkeypatch.setattr(get_languages, "languages_dict", _TEST_LANGUAGES, raising=False)

    video = tmp_path / "broadcast.ts"
    video.write_bytes(b"video")

    # Stream 0 is DVB (dvb_subtitle); stream 1 is codec-less WebVTT (text).
    container_tracks = [
        {"language": "eng", "format": None, "name": "dvb_subtitle"},
        {"language": "eng", "format": None, "name": ""},
    ]

    monkeypatch.setattr(
        batch,
        "embedded_subtitle_tracks",
        lambda *a, **kw: container_tracks,
    )
    monkeypatch.setattr(
        batch, "alpha3_from_alpha2", lambda code: "eng" if code == "en" else None
    )

    # Family resolution: stream 1 is text, stream 0 is dvb, missing/stale falls back to dvb.
    assert (
        batch.embedded_track_family(str(video), "en", "movie", stream_index=1) == "text"
    )
    assert (
        batch.embedded_track_family(str(video), "en", "movie", stream_index=0) == "dvb"
    )
    assert batch.embedded_track_family(str(video), "en", "movie") == "dvb"
    assert (
        batch.embedded_track_family(
            str(video), "en", "movie", stream_index=9, strict_stream_index=True
        )
        is None
    )
    assert (
        batch.embedded_track_family(str(video), "en", "movie", stream_index=9) == "dvb"
    )

    extracted_calls = []
    bitmap_calls = []

    def fake_extract_text(*args, **kwargs):
        extracted_calls.append(kwargs)
        srt = tmp_path / "webvtt.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nWebVTT cue\n", encoding="utf-8"
        )
        return str(srt)

    def fake_extract_bitmap(*args, **kwargs):
        bitmap_calls.append(kwargs)
        mks = tmp_path / "track.mks"
        mks.write_bytes(b"mks")
        return [str(mks)]

    monkeypatch.setattr(batch, "extract_embedded_subtitle", fake_extract_text)
    monkeypatch.setattr(batch, "extract_embedded_bitmap", fake_extract_bitmap)

    track = embedded_extract.EmbeddedTrack(
        media_type="movie",
        media_id=1,
        arr_instance_id=1,
        language="en",
        hi=False,
        forced=False,
        video_path=str(video),
        db_path=str(video),
        local_id=1,
        series_id=None,
        title="Broadcast",
    )

    # Row with stream_index=1 (WebVTT): extracts text (.srt), never calls DVB bitmap copy.
    exts_vtt, files_vtt = embedded_extract._extract_files(
        track, None, str(tmp_path), text_only=False, stream_index=1
    )
    assert exts_vtt == (".srt",)
    assert len(files_vtt) == 1
    assert extracted_calls[-1]["stream_index"] == 1
    assert bitmap_calls == []

    # Row with stream_index=0 (DVB): copies DVB bitmap (.mks) with stream_index=0.
    exts_dvb, files_dvb = embedded_extract._extract_files(
        track, None, str(tmp_path), text_only=False, stream_index=0
    )
    assert exts_dvb == (".mks",)
    assert bitmap_calls[-1]["stream_index"] == 0

    # Legacy row with stream_index=None: stays on 2.8.0 rule (DVB wins).
    bitmap_calls.clear()
    exts_legacy, _ = embedded_extract._extract_files(
        track, None, str(tmp_path), text_only=False, stream_index=None
    )
    assert exts_legacy == (".mks",)
    assert "stream_index" not in bitmap_calls[-1]

    # Stale row whose stream_index no longer matches any stream: falls back to 2.8.0 rule.
    bitmap_calls.clear()
    exts_stale, _ = embedded_extract._extract_files(
        track, None, str(tmp_path), text_only=False, stream_index=7
    )
    assert exts_stale == (".mks",)
    assert "stream_index" not in bitmap_calls[-1]


# ------------------------------------------------------------------ per-stream hiding & backfill


def test_per_stream_hide_and_indexer_backfill(monkeypatch, tmp_path):
    """Hiding stream 0 hides only stream 0 while leaving stream 1 (same language key)
    visible, and re-indexing backfills stream_index onto older entries."""
    from app.database import Base, TableEmbeddedTrackHidden
    from languages import get_languages
    from subtitles.embedded_hidden import (
        ANY_STREAM,
        hidden_languages,
        hide_track,
        is_track_hidden,
        unhide_track,
    )
    from subtitles.indexer.entries import entry_stream_index
    from utilities import video_analyzer

    monkeypatch.setattr(get_languages, "languages_dict", _TEST_LANGUAGES, raising=False)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'hidden.db'}")
    Base.metadata.create_all(engine, tables=[TableEmbeddedTrackHidden.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    try:
        assert (
            hide_track(session, "movie", 10, 1, "en", "dvb_subtitle", stream_index=0)
            is True
        )
        # Idempotent for the same stream.
        assert (
            hide_track(session, "movie", 10, 1, "en", "dvb_subtitle", stream_index=0)
            is False
        )
        # Distinct stream_index on the same language can be hidden independently.
        streams = hidden_languages(session, "movie", [10], 1, include_streams=True)
        assert streams == {("en", 0)}
        assert is_track_hidden(streams, "en", 0) is True
        assert is_track_hidden(streams, "en", 1) is False

        # Legacy language-wide hide (stream_index=None -> ANY_STREAM) hides every stream.
        assert hide_track(session, "movie", 10, 1, "fr", None) is True
        streams = hidden_languages(session, "movie", [10], 1, include_streams=True)
        assert ("fr", ANY_STREAM) in streams
        assert is_track_hidden(streams, "fr", 0) is True
        assert is_track_hidden(streams, "fr", 2) is True

        # Unhiding only stream 0 leaves other hides intact.
        assert unhide_track(session, "movie", [10], 1, "en", stream_index=0) == 1
        streams = hidden_languages(session, "movie", [10], 1, include_streams=True)
        assert is_track_hidden(streams, "en", 0) is False
        assert is_track_hidden(streams, "fr", 0) is True
        session.commit()
    finally:
        session.remove()
        engine.dispose()

    # Backfill check: media_sources _embedded_listing writes stream_index and respects per-stream hide.
    from media_sources import indexer as ms_indexer

    monkeypatch.setattr(ms_indexer.settings.general, "use_embedded_subs", True)
    monkeypatch.setattr(
        ms_indexer, "alpha2_from_alpha3", lambda code: "en" if code == "eng" else None
    )
    monkeypatch.setattr(video_analyzer, "alpha3_from_alpha2", lambda _c: None)
    data = {
        "ffprobe": {
            "subtitle": [
                {"language": "eng", "format": None, "name": "dvb_subtitle"},
                {"language": "eng", "format": None, "name": ""},
            ]
        }
    }
    listing_all = ms_indexer._embedded_listing(data, hidden=set())
    assert [entry_stream_index(e) for e in listing_all] == [0, 1]

    listing_filtered = ms_indexer._embedded_listing(data, hidden={("en", 0)})
    assert len(listing_filtered) == 1
    assert entry_stream_index(listing_filtered[0]) == 1


# ------------------------------------------------------------------ migration (SQLite & PostgreSQL)


def _exercise_stream_index_migration(connection):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    base_mig = _load_migration(
        "3c1af7932284_embedded_track_hidden.py", "base_hidden_mig_571"
    )
    src_mig = _load_migration(
        "9b2e4d1f6a80_embedded_track_hidden_source.py", "src_hidden_mig_571"
    )
    mig = _stream_index_migration()

    base_mig.create_embedded_track_hidden(connection)
    ctx = MigrationContext.configure(connection)
    with Operations.context(ctx):
        src_mig.upgrade()

    # Seed a legacy pre-stream_index row before upgrading.
    connection.execute(
        sa.text(
            "INSERT INTO table_embedded_track_hidden "
            "(media_type, media_id, arr_instance_id, language, codec, hidden_at) "
            "VALUES (:mt, :mid, :owner, :lang, :codec, :ts)"
        ),
        {
            "mt": "movie",
            "mid": 42,
            "owner": 1,
            "lang": "en",
            "codec": "pgs",
            "ts": datetime(2026, 1, 1, 12, 0, 0),
        },
    )

    with Operations.context(ctx):
        mig.upgrade()
        # Idempotent second call.
        mig.upgrade()

    # Legacy row defaults to stream_index = -1.
    legacy = connection.execute(
        sa.text(
            "SELECT stream_index FROM table_embedded_track_hidden "
            "WHERE media_type = 'movie' AND media_id = 42 AND language = 'en'"
        )
    ).scalar_one()
    assert legacy == -1

    # Distinct stream_index values on the same language coexist.
    for idx in (0, 1):
        connection.execute(
            sa.text(
                "INSERT INTO table_embedded_track_hidden "
                "(media_type, media_id, arr_instance_id, language, stream_index, codec, hidden_at) "
                "VALUES (:mt, :mid, :owner, :lang, :idx, :codec, :ts)"
            ),
            {
                "mt": "movie",
                "mid": 42,
                "owner": 1,
                "lang": "en",
                "idx": idx,
                "codec": None,
                "ts": datetime(2026, 1, 1, 12, 5, 0),
            },
        )

    # Duplicate stream_index violates unique index.
    with pytest.raises(IntegrityError):
        with connection.begin_nested():
            connection.execute(
                sa.text(
                    "INSERT INTO table_embedded_track_hidden "
                    "(media_type, media_id, arr_instance_id, language, stream_index, codec, hidden_at) "
                    "VALUES ('movie', 42, 1, 'en', 0, NULL, :ts)"
                ),
                {"ts": datetime(2026, 1, 1, 12, 6, 0)},
            )

    # Negative stream_index < -1 violates check constraint.
    with pytest.raises(IntegrityError):
        with connection.begin_nested():
            connection.execute(
                sa.text(
                    "INSERT INTO table_embedded_track_hidden "
                    "(media_type, media_id, arr_instance_id, language, stream_index, codec, hidden_at) "
                    "VALUES ('movie', 42, 1, 'de', -2, NULL, :ts)"
                ),
                {"ts": datetime(2026, 1, 1, 12, 7, 0)},
            )

    # Downgrade collapses duplicate language rows and restores the 4-column unique index.
    with Operations.context(ctx):
        mig.downgrade()
    inspector = sa.inspect(connection)
    cols = {c["name"] for c in inspector.get_columns("table_embedded_track_hidden")}
    assert "stream_index" not in cols
    count = connection.execute(
        sa.text(
            "SELECT COUNT(*) FROM table_embedded_track_hidden "
            "WHERE media_type = 'movie' AND media_id = 42 AND language = 'en'"
        )
    ).scalar_one()
    assert count == 1


def test_stream_index_migration_sqlite(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'stream_mig.db'}")
    try:
        with engine.begin() as connection:
            _exercise_stream_index_migration(connection)
    finally:
        engine.dispose()


def test_stream_index_migration_postgresql():
    url = os.environ.get("BAZARR_PG_TEST_URL")
    if not url:
        pytest.skip("BAZARR_PG_TEST_URL is required for the PostgreSQL lane")
    engine = sa.create_engine(url)
    schema = "embedded_stream_idx_" + uuid4().hex
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(f"CREATE SCHEMA {schema}"))
            connection.execute(sa.text(f"SET search_path TO {schema}"))
            _exercise_stream_index_migration(connection)
            connection.execute(sa.text("SET search_path TO public"))
            connection.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()


def test_media_sources_embedded_listing_respects_ignore_signs_only(monkeypatch):
    from media_sources import indexer as ms_indexer
    from utilities.video_analyzer import EmbeddedSubtitleTrack

    monkeypatch.setattr(ms_indexer.settings.general, "use_embedded_subs", True)
    monkeypatch.setattr(ms_indexer.settings.general, "ignore_pgs_subs", False)
    monkeypatch.setattr(ms_indexer.settings.general, "ignore_vobsub_subs", False)
    monkeypatch.setattr(ms_indexer.settings.general, "ignore_ass_subs", False)
    monkeypatch.setattr(ms_indexer, "alpha2_from_alpha3", lambda lang: "en")
    monkeypatch.setattr(
        ms_indexer,
        "embedded_subtitles_from_metadata",
        lambda _data: [
            EmbeddedSubtitleTrack(
                ["eng", False, False, "ass", "Signs & Songs"], stream_index=0
            ),
            EmbeddedSubtitleTrack(
                ["eng", False, False, "ass", "English Dialogue"], stream_index=1
            ),
        ],
    )

    listing = ms_indexer._embedded_listing({"fake": True}, ignore_signs_only=True)
    assert len(listing) == 1
    assert listing[0][4] == "English Dialogue"
    assert listing[0][5] == 1


def test_extract_files_identified_text_stream_raises_without_bitmap_fallback(
    monkeypatch, tmp_path
):
    from languages import get_languages
    from subtitles.tools import embedded_extract
    from subtitles.tools.translate import batch as translate_batch

    monkeypatch.setattr(
        get_languages,
        "languages_dict",
        [{"name": "English", "code2": "en", "code3": "eng"}],
        raising=False,
    )

    video = tmp_path / "Match.mkv"
    video.write_bytes(b"v")
    track = embedded_extract.EmbeddedTrack(
        media_type="movie",
        media_id=10,
        arr_instance_id=1,
        language="en",
        hi=False,
        forced=False,
        video_path=str(video),
        db_path=str(video),
        series_id=None,
        title="Match",
        local_id=1,
    )

    monkeypatch.setattr(
        translate_batch, "embedded_track_family", lambda *a, **kw: "text"
    )
    monkeypatch.setattr(
        translate_batch, "extract_embedded_subtitle", lambda *a, **kw: None
    )
    bitmap_called = []
    monkeypatch.setattr(
        translate_batch,
        "extract_embedded_bitmap",
        lambda *a, **kw: bitmap_called.append((a, kw)),
    )

    with pytest.raises(embedded_extract.NotExtractable):
        embedded_extract._extract_files(
            track,
            None,
            str(tmp_path),
            text_only=False,
            stream_index=1,
        )
    assert bitmap_called == []


def test_embedded_source_read_refuses_hidden_stream_index_beside_visible_sibling(
    monkeypatch, tmp_path
):
    from api.subtitles import embedded_source
    from app.database import Base, TableMovies
    from sqlalchemy.orm import scoped_session, sessionmaker
    from subtitles.tools.embedded_extract import EmbeddedTrack

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'emb_hidden_read.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        video = tmp_path / "Film.mkv"
        video.write_bytes(b"v")
        # Stream 0 is visible; stream 1 was hidden (omitted from table_movies.subtitles).
        session.add(
            TableMovies(
                id=1,
                radarrId=10,
                tmdbId="10",
                title="Film",
                path=str(video),
                monitored="True",
                subtitles=str([["en", None, None, "subrip", None, 0]]),
            )
        )
        session.commit()

        monkeypatch.setattr(embedded_source, "database", session)
        extract_calls = []
        monkeypatch.setattr(
            embedded_source,
            "extract_embedded_subtitle",
            lambda *a, **kw: extract_calls.append((a, kw)) or str(tmp_path / "x.srt"),
        )

        track = EmbeddedTrack(
            media_type="movie",
            media_id=10,
            arr_instance_id=None,
            language="en",
            hi=False,
            forced=False,
            video_path=str(video),
            db_path=str(video),
            series_id=None,
            title="Film",
            local_id=1,
        )
        result = embedded_source._read(track, "en", codec=None, stream_index=1)
        assert result == ("No embedded track for this language", 404)
        assert extract_calls == []
    finally:
        session.remove()
        engine.dispose()


def test_extract_embedded_subtitle_validates_codec_before_trusting_stream_index(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from languages import get_languages
    from subtitles.tools.translate import batch as translate_batch

    monkeypatch.setattr(
        get_languages,
        "languages_dict",
        [{"name": "English", "code2": "en", "code3": "eng", "code3b": "eng"}],
        raising=False,
    )

    video = tmp_path / "Reordered.mkv"
    video.write_bytes(b"v")

    # Container tracks were reordered: stream 0 is now subrip, stream 1 is ass.
    tracks = [
        {
            "language": "eng",
            "forced": False,
            "hearing_impaired": False,
            "format": "SubRip",
        },
        {
            "language": "eng",
            "forced": False,
            "hearing_impaired": False,
            "format": "ASS",
        },
    ]
    monkeypatch.setattr(
        translate_batch, "embedded_subtitle_tracks", lambda *a, **kw: tracks
    )
    monkeypatch.setattr(translate_batch, "alpha3_from_alpha2", lambda lang: "eng")
    monkeypatch.setattr(translate_batch, "get_binary", lambda name: "/usr/bin/ffmpeg")

    seen_cmds = []

    def _fake_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        out_path = cmd[-1]
        Path(out_path).write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nASS line\n", encoding="utf-8"
        )
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(translate_batch.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        translate_batch, "extracted_subtitles_dir", lambda: str(tmp_path)
    )

    extracted = translate_batch.extract_embedded_subtitle(
        str(video),
        "en",
        "movie",
        hi=False,
        forced=False,
        exact=True,
        codec="ass",
        stream_index=0,
    )
    assert extracted is not None
    assert seen_cmds and "0:s:1" in seen_cmds[0]


def test_extract_files_falls_back_when_replaced_container_changes_codec_family(
    monkeypatch, tmp_path
):
    from subtitles.tools import embedded_extract
    from subtitles.tools.translate import batch as translate_batch

    video = tmp_path / "Replaced.mkv"
    video.write_bytes(b"v")
    track = embedded_extract.EmbeddedTrack(
        media_type="movie",
        media_id=10,
        arr_instance_id=1,
        language="en",
        hi=False,
        forced=False,
        video_path=str(video),
        db_path=str(video),
        series_id=None,
        title="Replaced",
        local_id=1,
    )

    # Row was indexed as codec="ass", stream_index=0; container was replaced so
    # stream 0 is now PGS bitmap while ASS moved to stream 1.
    monkeypatch.setattr(
        translate_batch, "embedded_track_family", lambda *a, **kw: "pgs"
    )
    bitmap_calls = []
    monkeypatch.setattr(
        translate_batch,
        "extract_embedded_bitmap",
        lambda *a, **kw: bitmap_calls.append((a, kw)),
    )
    text_calls = []
    extracted_srt = tmp_path / "extracted.srt"
    extracted_srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nASS fallback\n", encoding="utf-8"
    )

    def _fake_extract_text(*args, **kwargs):
        text_calls.append(kwargs)
        return str(extracted_srt)

    monkeypatch.setattr(
        translate_batch, "extract_embedded_subtitle", _fake_extract_text
    )

    exts, files = embedded_extract._extract_files(
        track,
        "ass",
        str(tmp_path),
        text_only=False,
        stream_index=0,
    )
    assert exts == embedded_extract.TEXT_OUTPUT_EXTENSIONS
    assert files == [str(extracted_srt)]
    assert bitmap_calls == []
    assert len(text_calls) == 1
    assert text_calls[0]["codec"] == "ass"
    assert "stream_index" not in text_calls[0]
