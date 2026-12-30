"""Tests for unified subtitle inventory projection, bulk 4-domain executor, MT scanner, and preview disambiguation."""

from __future__ import annotations

import importlib.util
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import scoped_session, sessionmaker


def _inventory_migration():
    path = (
        Path(__file__).parents[2]
        / "migrations/versions/e2a6c9d4b317_subtitle_inventory_tables.py"
    )
    spec = importlib.util.spec_from_file_location("subtitle_inventory_mig", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------ migration (SQLite & PostgreSQL)


def _exercise_inventory_migration(connection):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig = _inventory_migration()
    ctx = MigrationContext.configure(connection)
    with Operations.context(ctx):
        mig.upgrade()
        # Idempotent second upgrade.
        mig.upgrade()

    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())
    assert "table_subtitle_inventory" in tables
    assert "table_subtitle_trust" in tables
    assert "table_subtitle_scan_cache" in tables

    now = datetime(2026, 1, 1, 12, 0, 0)
    connection.execute(
        sa.text(
            "INSERT INTO table_subtitle_inventory "
            "(media_type, media_id, owner_scope_key, media_title, subtitles_path, filename, "
            "language, language_raw, origin, updated_at) "
            "VALUES ('movie', 1, 'arr:1', 'Film', '/m/film.en.srt', 'film.en.srt', 'en', 'en', 'provider_human', :ts)"
        ),
        {"ts": now},
    )
    # Identical (media_type, media_id, owner_scope_key, subtitles_path) must conflict on both SQLite & PG.
    with pytest.raises(IntegrityError):
        with connection.begin_nested():
            connection.execute(
                sa.text(
                    "INSERT INTO table_subtitle_inventory "
                    "(media_type, media_id, owner_scope_key, media_title, subtitles_path, filename, "
                    "language, language_raw, origin, updated_at) "
                    "VALUES ('movie', 1, 'arr:1', 'Film', '/m/film.en.srt', 'film.en.srt', 'en', 'en', 'provider_human', :ts)"
                ),
                {"ts": now},
            )

    # Distinct owner_scope_key is allowed cleanly.
    connection.execute(
        sa.text(
            "INSERT INTO table_subtitle_inventory "
            "(media_type, media_id, owner_scope_key, media_title, subtitles_path, filename, "
            "language, language_raw, origin, updated_at) "
            "VALUES ('movie', 1, 'arr:default', 'Film', '/m/film.en.srt', 'film.en.srt', 'en', 'en', 'provider_human', :ts)"
        ),
        {"ts": now},
    )

    with Operations.context(ctx):
        mig.downgrade()
    after = set(sa.inspect(connection).get_table_names())
    assert "table_subtitle_inventory" not in after
    assert "table_subtitle_trust" not in after
    assert "table_subtitle_scan_cache" not in after


def test_inventory_migration_sqlite(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'inv_mig.db'}")
    try:
        with engine.begin() as conn:
            _exercise_inventory_migration(conn)
    finally:
        engine.dispose()


def test_inventory_migration_postgresql():
    url = os.environ.get("BAZARR_PG_TEST_URL")
    if not url:
        pytest.skip("BAZARR_PG_TEST_URL is required for the PostgreSQL lane")
    engine = sa.create_engine(url)
    schema = "subtitle_inv_" + uuid4().hex
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
            conn.execute(sa.text(f"SET search_path TO {schema}"))
            _exercise_inventory_migration(conn)
            conn.execute(sa.text("SET search_path TO public"))
            conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()


# ------------------------------------------------------------------ projection, zero disk I/O, action=0 reset


def test_rebuild_zero_disk_io_action0_reset_and_durable_trust(monkeypatch, tmp_path):
    from app.database import (
        Base,
        TableArrInstances,
        TableHistoryMovie,
        TableMovies,
        TableSubtitleInventory,
    )
    from subtitles import inventory

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'inv.db'}")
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
        session.flush()
        session.add(
            TableMovies(
                id=10,
                arr_instance_id=1,
                radarrId=100,
                tmdbId="100",
                title="Example Movie",
                path="/nonexistent/Example.mkv",
                monitored="True",
                subtitles=str(
                    [
                        ["en", "/nonexistent/Example.en.srt", 1234],
                        ["fr", "/nonexistent/Example.fr.srt", 2345],
                        ["de", "/nonexistent/Example.de.srt", 3456],
                        ["hu", "/nonexistent/Example.hu.srt", 4567],
                        ["es", None, None, "subrip", None, 0],
                    ]
                ),
            )
        )
        session.flush()
        session.add_all(
            [
                # en: explicit third-party MT
                TableHistoryMovie(
                    arr_instance_id=1,
                    radarrId=100,
                    action=1,
                    description="mt",
                    video_path="/nonexistent/Example.mkv",
                    language="en",
                    provider="subtitlecat",
                    subs_id="sc-1",
                    machine_translated=True,
                    subtitles_path="/nonexistent/Example.en.srt",
                    score=80,
                    score_out_of=120,
                    timestamp=datetime(2026, 2, 1, 10, 0, 0),
                ),
                # fr: pre-v2.9.0 legacy SubtitleCat (machine_translated=None)
                TableHistoryMovie(
                    arr_instance_id=1,
                    radarrId=100,
                    action=1,
                    description="legacy sc",
                    video_path="/nonexistent/Example.mkv",
                    language="fr",
                    provider="subtitlecat",
                    subs_id="sc-2",
                    machine_translated=None,
                    subtitles_path="/nonexistent/Example.fr.srt",
                    score=90,
                    score_out_of=120,
                    timestamp=datetime(2026, 2, 1, 10, 0, 0),
                ),
                # de: was MT, then deleted (action=0) -> breaks stale provenance -> unattributed!
                TableHistoryMovie(
                    arr_instance_id=1,
                    radarrId=100,
                    action=1,
                    description="old mt",
                    video_path="/nonexistent/Example.mkv",
                    language="de",
                    provider="subtitlecat",
                    subs_id="sc-3",
                    machine_translated=True,
                    subtitles_path="/nonexistent/Example.de.srt",
                    timestamp=datetime(2026, 2, 1, 10, 0, 0),
                ),
                TableHistoryMovie(
                    arr_instance_id=1,
                    radarrId=100,
                    action=0,
                    description="deleted",
                    video_path="/nonexistent/Example.mkv",
                    language="de",
                    provider=None,
                    subtitles_path="/nonexistent/Example.de.srt",
                    timestamp=datetime(2026, 2, 1, 11, 0, 0),
                ),
                # hu: user-owned Bazarr+ translation (action=6)
                TableHistoryMovie(
                    arr_instance_id=1,
                    radarrId=100,
                    action=6,
                    description="translated",
                    video_path="/nonexistent/Example.mkv",
                    language="hu",
                    provider=None,
                    subtitles_path="/nonexistent/Example.hu.srt",
                    timestamp=datetime(2026, 2, 1, 12, 0, 0),
                ),
            ]
        )
        session.commit()

        # Assert zero os.stat() calls during rebuild!
        def _forbid_stat(*args, **kwargs):
            raise AssertionError("rebuild_subtitle_inventory must not call os.stat")

        monkeypatch.setattr(os, "stat", _forbid_stat)
        rebuilt = inventory.rebuild_subtitle_inventory(session=session)
        assert rebuilt == 5

        # Query external rows (default hides embedded).
        res = inventory.query_subtitle_inventory({}, session=session)
        assert res["total"] == 4
        by_lang = {r["language"]: r for r in res["data"]}
        assert by_lang["en"]["origin"] == inventory.ORIGIN_THIRD_PARTY_MT
        assert by_lang["fr"]["origin"] == inventory.ORIGIN_LEGACY_SUBTITLECAT
        assert by_lang["de"]["origin"] == inventory.ORIGIN_UNATTRIBUTED
        assert by_lang["de"]["provider"] is None
        assert by_lang["hu"]["origin"] == inventory.ORIGIN_USER_TRANSLATED

        # Quick counts combine third_party_mt + legacy_subtitlecat.
        qc = res["facets"]["quick_counts"]
        assert qc["all"] == 4
        assert qc["subtitlecat"] == 2
        assert qc["third_party_mt"] == 2
        assert qc["unattributed"] == 1
        assert qc["user_translated"] == 1

        # Durable trust survives a full rebuild.
        en_row = session.execute(
            sa.select(TableSubtitleInventory).where(
                TableSubtitleInventory.language == "en"
            )
        ).scalar_one()
        assert (
            inventory.set_subtitle_trust(
                [en_row], trusted=True, note="Checked", session=session
            )
            == 1
        )
        session.commit()

        inventory.rebuild_subtitle_inventory(session=session)
        res_after = inventory.query_subtitle_inventory(
            {"trusted": "true"}, session=session
        )
        assert res_after["total"] == 1
        assert res_after["data"][0]["language"] == "en"
        assert res_after["data"][0]["trusted"] is True

        # include_embedded=true surfaces the embedded row.
        res_emb = inventory.query_subtitle_inventory(
            {"include_embedded": "true"}, session=session
        )
        assert res_emb["total"] == 5
    finally:
        session.remove()
        engine.dispose()


# ------------------------------------------------------------------ Tier 2 heuristic & Tier 3 AI sample scanner


def test_heuristic_mt_scanner_watermarks_structural_and_non_false_positives():
    from subtitles.inventory_scan import analyze_subtitle_heuristic

    # Tier 2A watermark -> flagged
    wm = "1\n00:00:01,000 --> 00:00:03,000\nTranslated by Google via SubtitleCat.com\n"
    res_wm = analyze_subtitle_heuristic(wm, language="hu")
    assert res_wm["verdict"] == "flagged"
    assert res_wm["confidence"] >= 0.9

    # Tier 2B structural (>= 2 signals: mangled HTML tags + broken URL/entity) -> suspected
    struct = (
        "1\n00:00:01,000 --> 00:00:02,000\n< i >Hello< / i > world\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\nVisit http : // example.com & amp ; enjoy\n"
    )
    res_struct = analyze_subtitle_heuristic(struct, language="de")
    assert res_struct["verdict"] == "suspected"
    assert len(res_struct["signals"]) >= 2

    # Single structural signal alone -> clean
    single = "1\n00:00:01,000 --> 00:00:02,000\n< i >One< / i > line only\n"
    assert analyze_subtitle_heuristic(single, language="de")["verdict"] == "clean"

    # French typography (spaces before : ; ! ?) -> clean (no false positive!)
    french = "\n\n".join(
        f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\nBonjour ! Comment allez-vous ? C'est vrai : oui ; merci !"
        for i in range(1, 20)
    )
    assert analyze_subtitle_heuristic(french, language="fr")["verdict"] == "clean"

    # Non-Latin script (Japanese) -> never triggers Latin space-before-comma/period
    japanese = "\n\n".join(
        f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\nこんにちは , 世界 . 元気ですか"
        for i in range(1, 20)
    )
    assert analyze_subtitle_heuristic(japanese, language="ja")["verdict"] == "clean"


def test_ai_sample_scanner_enforces_50_file_batch_cap_and_never_deletes(tmp_path):
    from app.database import Base, TableSubtitleInventory, TableSubtitleScanCache
    from subtitles.inventory_scan import MAX_AI_SAMPLE_BATCH, scan_inventory_ai_sample

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'scan.db'}")
    Base.metadata.create_all(
        engine,
        tables=[TableSubtitleInventory.__table__, TableSubtitleScanCache.__table__],
    )
    session = scoped_session(sessionmaker(bind=engine))
    try:
        # Exceeding 50 files raises ValueError before touching anything.
        too_many = [SimpleNamespace(id=i) for i in range(MAX_AI_SAMPLE_BATCH + 1)]
        with pytest.raises(ValueError, match="50"):
            scan_inventory_ai_sample(too_many, session=session)

        # Valid small batch writes verdict & 20 sample lines and keeps the file on disk.
        sub_file = tmp_path / "film.hu.srt"
        sub_file.write_text(
            "\n\n".join(
                f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\nDialogue line {i}"
                for i in range(1, 45)
            ),
            encoding="utf-8",
        )
        inv_row = TableSubtitleInventory(
            media_type="source",
            media_id=1,
            owner_scope_key="source:1",
            media_title="Film",
            subtitles_path=str(sub_file),
            filename="film.hu.srt",
            language="hu",
            language_raw="hu",
            is_embedded=False,
            origin="unattributed",
            updated_at=datetime.now(),
        )
        session.add(inv_row)
        session.commit()

        seen_counts = []

        def fake_eval(lines, lang):
            seen_counts.append((len(lines), lang))
            return {
                "verdict": "flagged",
                "confidence": 0.88,
                "signals": ["ai:awkward_literal_calque"],
                "engine_label": "Test LLM",
            }

        summary = scan_inventory_ai_sample(
            [inv_row], evaluator=fake_eval, session=session
        )
        assert summary["scanned"] == 1
        assert summary["flagged"] == 1
        assert seen_counts == [(20, "hu")]
        assert sub_file.exists()  # Never auto-deletes!
    finally:
        session.remove()
        engine.dispose()


# ------------------------------------------------------------------ bulk executor & blacklist skipping


def test_bulk_executor_skips_non_blacklistable_and_refreshes_pool(
    monkeypatch, tmp_path
):
    from app.database import Base, TableSubtitleInventory
    from subtitles import inventory_bulk

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'bulk.db'}")
    Base.metadata.create_all(engine, tables=[TableSubtitleInventory.__table__])
    session = scoped_session(sessionmaker(bind=engine))
    try:
        rows = [
            # Blacklistable third-party MT
            TableSubtitleInventory(
                media_type="movie",
                media_id=1,
                upstream_id=10,
                arr_instance_id=1,
                owner_scope_key="arr:1",
                media_title="M1",
                subtitles_path="/m/1.en.srt",
                filename="1.en.srt",
                language="en",
                language_raw="en",
                is_embedded=False,
                provider="subtitlecat",
                subs_id="sc-99",
                history_action=1,
                origin="third_party_mt",
                updated_at=datetime.now(),
            ),
            # User-owned Bazarr+ translation (action=6): MUST skip blacklist!
            TableSubtitleInventory(
                media_type="movie",
                media_id=2,
                upstream_id=20,
                arr_instance_id=1,
                owner_scope_key="arr:1",
                media_title="M2",
                subtitles_path="/m/2.hu.srt",
                filename="2.hu.srt",
                language="hu",
                language_raw="hu",
                is_embedded=False,
                provider=None,
                subs_id=None,
                history_action=6,
                origin="user_translated",
                updated_at=datetime.now(),
            ),
            # Embedded track: MUST be skipped by bulk file delete!
            TableSubtitleInventory(
                media_type="movie",
                media_id=3,
                upstream_id=30,
                arr_instance_id=1,
                owner_scope_key="arr:1",
                media_title="M3",
                subtitles_path="embedded:en:0",
                filename="Embedded (SRT)",
                language="en",
                language_raw="en",
                is_embedded=True,
                origin="embedded",
                updated_at=datetime.now(),
            ),
        ]
        session.add_all(rows)
        session.commit()

        assert inventory_bulk.is_row_blacklistable(rows[0]) is True
        assert inventory_bulk.is_row_blacklistable(rows[1]) is False
        assert inventory_bulk.is_row_blacklistable(rows[2]) is False

        events = []
        monkeypatch.setattr(
            inventory_bulk,
            "_enable_global_mt_block",
            lambda: events.append("block_mt"),
        )
        monkeypatch.setattr(
            inventory_bulk,
            "_refresh_provider_pool",
            lambda: events.append("refresh_pool"),
        )
        monkeypatch.setattr(
            inventory_bulk,
            "_queue_research_for_items",
            lambda items: events.append(("research", len(items))) or len(items),
        )
        monkeypatch.setattr(
            inventory_bulk,
            "_delete_one_row",
            lambda sess, row, *, do_blacklist: (
                True,
                do_blacklist and inventory_bulk.is_row_blacklistable(row),
                None,
            ),
        )

        summary = inventory_bulk.execute_inventory_bulk(
            action="delete_exclude_research",
            ids=[r.id for r in rows],
            also_block_provider_mt=True,
            session=session,
        )
        assert summary["deleted"] == 2
        assert summary["blacklisted"] == 1
        assert summary["skipped_blacklist"] == 1
        assert summary["skipped_embedded"] == 1
        assert summary["researched"] == 2
        assert events == ["block_mt", "refresh_pool", ("research", 2)]
    finally:
        session.remove()
        engine.dispose()


# ------------------------------------------------------------------ exact-file preview disambiguation


def test_content_resolve_subtitle_path_disambiguates_and_enforces_containment(
    monkeypatch, tmp_path
):
    from api.subtitles import content
    from app.database import Base, TableMovies

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'preview.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        video = tmp_path / "Film.mkv"
        video.write_bytes(b"v")
        srt_file = tmp_path / "Film.en.srt"
        srt_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nSRT\n", encoding="utf-8")
        ass_file = tmp_path / "Film.en.ass"
        ass_file.write_text("[Script Info]\nTitle: ASS\n", encoding="utf-8")
        outside_file = tmp_path / "Other.en.srt"
        outside_file.write_text("secret", encoding="utf-8")

        session.add(
            TableMovies(
                radarrId=55,
                tmdbId="55",
                title="Film",
                path=str(video),
                monitored="True",
                subtitles=str([["en", str(srt_file), 30], ["en", str(ass_file), 30]]),
            )
        )
        session.commit()

        monkeypatch.setattr(content, "database", session)
        monkeypatch.setattr(
            content,
            "path_mappings",
            SimpleNamespace(path_replace_instance=lambda p, *a, **kw: p),
        )

        # Selecting explicit .ass path opens .ass instead of .srt!
        resolved_ass, _meta = content.resolve_subtitle_path(
            "movie", 55, "en", subtitles_path=str(ass_file)
        )
        assert os.path.realpath(resolved_ass) == os.path.realpath(str(ass_file))

        # Selecting explicit .srt path opens .srt!
        resolved_srt, _meta = content.resolve_subtitle_path(
            "movie", 55, "en", subtitles_path=str(srt_file)
        )
        assert os.path.realpath(resolved_srt) == os.path.realpath(str(srt_file))

        # Arbitrary / unindexed path is strictly rejected with 403!
        msg, status = content.resolve_subtitle_path(
            "movie", 55, "en", subtitles_path=str(outside_file)
        )
        assert status == 403
        assert "not indexed" in msg.lower()
    finally:
        session.remove()
        engine.dispose()


def test_inventory_api_endpoints_and_validation(monkeypatch, tmp_path):
    from api import api_bp
    from api.subtitles import inventory as inv_api
    from app.config import settings as app_settings
    from app.database import Base, TableSubtitleInventory
    from flask import Flask
    from subtitles import inventory, inventory_bulk

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'api_inv.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        monkeypatch.setattr(inventory, "database", session)
        monkeypatch.setattr(inventory_bulk, "database", session)
        monkeypatch.setattr(app_settings.auth, "apikey", "test-key", raising=False)
        monkeypatch.setattr(
            inv_api, "run_inventory_bulk_job", lambda **kw: "job-bulk-1"
        )
        monkeypatch.setattr(
            inv_api, "run_inventory_scan_job", lambda **kw: "job-scan-1"
        )

        app = Flask(__name__)
        app.register_blueprint(api_bp, url_prefix="/api")
        client = app.test_client()
        headers = {"X-API-KEY": "test-key"}

        r_get = client.get("/api/subtitles/inventory", headers=headers)
        assert r_get.status_code == 200
        body = r_get.get_json()
        assert body["total"] == 0
        assert "facets" in body and "capabilities" in body

        r_rebuild = client.post("/api/subtitles/inventory/rebuild", headers=headers)
        assert r_rebuild.status_code == 200
        assert r_rebuild.get_json()["rebuilt"] == 0

        r_bad_bulk = client.post(
            "/api/subtitles/inventory/bulk",
            json={"action": "nope", "ids": [1]},
            headers=headers,
        )
        assert r_bad_bulk.status_code == 400

        r_ok_bulk = client.post(
            "/api/subtitles/inventory/bulk",
            json={
                "action": "delete_exclude",
                "ids": [1],
                "also_block_provider_mt": True,
            },
            headers=headers,
        )
        assert r_ok_bulk.status_code == 202

        # AI sample scan rejects > 50 rows with 400.
        now = datetime.now()
        session.add_all(
            [
                TableSubtitleInventory(
                    media_type="movie",
                    media_id=i,
                    owner_scope_key="arr:1",
                    media_title=f"M{i}",
                    subtitles_path=f"/m/{i}.en.srt",
                    filename=f"{i}.en.srt",
                    language="en",
                    language_raw="en",
                    is_embedded=False,
                    origin="unattributed",
                    updated_at=now,
                )
                for i in range(55)
            ]
        )
        session.commit()

        r_over = client.post(
            "/api/subtitles/inventory/scan",
            json={"mode": "ai_sample", "filter": {}},
            headers=headers,
        )
        assert r_over.status_code == 400
        assert "50" in r_over.get_json()["message"]

        r_heur = client.post(
            "/api/subtitles/inventory/scan",
            json={"mode": "heuristic", "filter": {}},
            headers=headers,
        )
        assert r_heur.status_code == 202
    finally:
        session.remove()
        engine.dispose()
