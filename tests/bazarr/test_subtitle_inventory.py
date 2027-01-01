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
    from app.database import Base, TableSubtitleInventory
    from auth_test_helpers import seed_bootstrap_admin
    from flask import Flask
    from subtitles import inventory, inventory_bulk

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'api_inv.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        monkeypatch.setattr(inventory, "database", session)
        monkeypatch.setattr(inventory_bulk, "database", session)
        from languages import get_languages

        monkeypatch.setattr(
            get_languages,
            "languages_dict",
            [{"name": "English", "code2": "en", "code3": "eng"}],
            raising=False,
        )
        seed_bootstrap_admin(session, monkeypatch, api_key="test-key")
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

        # AI sample scan with <= 50 rows returns 409 honestly while no AI backend RPC is wired.
        first_row = (
            session.execute(
                sa.select(TableSubtitleInventory).order_by(
                    TableSubtitleInventory.id.asc()
                )
            )
            .scalars()
            .first()
        )
        assert first_row is not None
        r_ai_unavail = client.post(
            "/api/subtitles/inventory/scan",
            json={"mode": "ai_sample", "ids": [first_row.id]},
            headers=headers,
        )
        assert r_ai_unavail.status_code == 409
        assert body["capabilities"]["ai_check_available"] is False

        # Trust POST/DELETE require ids or filter; POST honors trusted=False.
        assert (
            client.post(
                "/api/subtitles/inventory/trust", json={}, headers=headers
            ).status_code
            == 400
        )
        assert (
            client.delete(
                "/api/subtitles/inventory/trust", json={}, headers=headers
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/subtitles/inventory/trust",
                json={"ids": [first_row.id], "trusted": "yes"},
                headers=headers,
            ).status_code
            == 400
        )

        r_trust = client.post(
            "/api/subtitles/inventory/trust",
            json={"ids": [first_row.id], "trusted": True, "note": "Verified"},
            headers=headers,
        )
        assert r_trust.status_code == 200
        assert r_trust.get_json() == {"trusted": 1}

        r_untrust_post = client.post(
            "/api/subtitles/inventory/trust",
            json={"ids": [first_row.id], "trusted": False},
            headers=headers,
        )
        assert r_untrust_post.status_code == 200
        assert r_untrust_post.get_json() == {"untrusted": 1}
        assert (
            inventory.query_subtitle_inventory({"trusted": "true"}, session=session)[
                "total"
            ]
            == 0
        )
    finally:
        session.remove()
        engine.dispose()


def test_trusted_subtitles_excluded_from_scan_flagged_filter_and_quick_counts(tmp_path):
    from app.database import (
        Base,
        TableSubtitleInventory,
        TableSubtitleScanCache,
    )
    from subtitles import inventory

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'trust_flag.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        now = datetime(2026, 2, 1, 12, 0, 0)
        row = TableSubtitleInventory(
            media_type="movie",
            media_id=10,
            owner_scope_key="arr:1",
            media_title="Flagged Movie",
            subtitles_path="/m/flagged.en.srt",
            filename="flagged.en.srt",
            language="en",
            language_raw="en",
            is_embedded=False,
            origin="unattributed",
            updated_at=now,
        )
        session.add(row)
        session.add(
            TableSubtitleScanCache(
                media_type="movie",
                media_id=10,
                owner_scope_key="arr:1",
                subtitles_path="/m/flagged.en.srt",
                file_mtime_ns=1,
                file_size=100,
                tier="heuristic",
                verdict="flagged",
                confidence=0.95,
                signals_json='["watermark:subtitlecat"]',
                sample_lines_json='["Translated by Google"]',
                scanned_at=now,
            )
        )
        session.commit()

        before = inventory.query_subtitle_inventory(
            {"scan_status": "flagged"}, session=session
        )
        assert before["total"] == 1
        assert before["facets"]["quick_counts"]["scan_flagged"] == 1

        # Marking trusted excludes it from scan_status=flagged and decrements quick_counts.
        assert inventory.set_subtitle_trust([row], trusted=True, session=session) == 1
        session.commit()

        after_trust = inventory.query_subtitle_inventory(
            {"scan_status": "flagged"}, session=session
        )
        assert after_trust["total"] == 0
        assert after_trust["facets"]["quick_counts"]["scan_flagged"] == 0

        # Still discoverable when explicitly asking for trusted=true.
        trusted_view = inventory.query_subtitle_inventory(
            {"trusted": "true"}, session=session
        )
        assert trusted_view["total"] == 1
        assert trusted_view["data"][0]["trusted"] is True

        # Untrusting restores it to scan_status=flagged and quick_counts.
        assert inventory.set_subtitle_trust([row], trusted=False, session=session) == 1
        session.commit()

        after_untrust = inventory.query_subtitle_inventory(
            {"scan_status": "flagged"}, session=session
        )
        assert after_untrust["total"] == 1
        assert after_untrust["facets"]["quick_counts"]["scan_flagged"] == 1
    finally:
        session.remove()
        engine.dispose()


def test_default_ai_sample_evaluator_refuses_heuristic_fallback():
    from subtitles.inventory_scan import _default_ai_sample_evaluator

    with pytest.raises(RuntimeError, match="AI sample quality check"):
        _default_ai_sample_evaluator(["Translated by Google via SubtitleCat.com"], "en")


def test_sports_bulk_delete_enforces_live_ownership_containment_and_revalidate(
    monkeypatch, tmp_path
):
    from contextlib import contextmanager

    from app.database import (
        Base,
        TableArrInstances,
        TableSportsEvents,
        TableSportsLeagues,
        TableSubtitleInventory,
    )
    from subtitles import inventory_bulk
    import subtitles.tools.delete as delete_mod
    from utilities import path_mappings as pm_mod
    from sportarr import subtitles as sportarr_subs

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'sports_bulk.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        video = tmp_path / "Match.mkv"
        video.write_bytes(b"v")
        indexed_sub = tmp_path / "Match.en.srt"
        indexed_sub.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8"
        )
        unindexed_sub = tmp_path / "Other.en.srt"
        unindexed_sub.write_text("secret", encoding="utf-8")
        outside_dir = tmp_path.parent / f"outside_{uuid4().hex}"
        outside_dir.mkdir()
        outside_sub = outside_dir / "Escape.en.srt"
        outside_sub.write_text("escape", encoding="utf-8")

        session.add(
            TableArrInstances(
                id=1,
                kind="sportarr",
                stable_key="sportarr-1",
                name="Sportarr",
                ip="127.0.0.1",
                port=8989,
                enabled=1,
            )
        )
        session.flush()
        session.add(
            TableSportsLeagues(
                id=7,
                arr_instance_id=1,
                sportarrLeagueId=70,
                title="Premier League",
            )
        )
        session.flush()
        session.add(
            TableSportsEvents(
                id=42,
                arr_instance_id=1,
                league_id=7,
                sportarrEventId=420,
                file_id=1,
                partNumber=0,
                title="Final Match",
                path=str(video),
                subtitles=str([["en", str(indexed_sub), 30]]),
            )
        )
        session.commit()

        sentinel_revalidate = object()
        fake_ctx = SimpleNamespace(
            event_id=42,
            arr_instance_id=1,
            mapped_path=str(video),
        )

        @contextmanager
        def _fake_manual_op(event_id, owner):
            assert event_id == 42 and owner == 1
            yield (fake_ctx, sentinel_revalidate, None, None)

        monkeypatch.setattr(sportarr_subs, "sports_manual_operation", _fake_manual_op)
        monkeypatch.setattr(
            pm_mod,
            "path_mappings",
            SimpleNamespace(path_replace_instance=lambda p, *a, **kw: p),
        )
        monkeypatch.setattr(inventory_bulk, "sync_item_inventory", lambda *a, **kw: 0)

        delete_calls = []

        def _fake_delete_subtitles(**kwargs):
            delete_calls.append(kwargs)
            return True

        monkeypatch.setattr(delete_mod, "delete_subtitles", _fake_delete_subtitles)

        def _make_row(path_str: str) -> TableSubtitleInventory:
            return TableSubtitleInventory(
                media_type="sports",
                media_id=42,
                arr_instance_id=1,
                owner_scope_key="arr:1",
                media_title="Final Match",
                subtitles_path=path_str,
                filename=os.path.basename(path_str),
                language="en",
                language_raw="en",
                hi=False,
                forced=False,
                is_embedded=False,
                origin="unattributed",
                updated_at=datetime.now(),
            )

        # Outside-area path is refused with ownership:403 and never deleted.
        ok, _bl, err = inventory_bulk._delete_one_row(
            session, _make_row(str(outside_sub)), do_blacklist=False
        )
        assert ok is False
        assert err == "ownership:403"
        assert delete_calls == []

        # Same-directory but unindexed sibling path is refused with ownership:403.
        ok, _bl, err = inventory_bulk._delete_one_row(
            session, _make_row(str(unindexed_sub)), do_blacklist=False
        )
        assert ok is False
        assert err == "ownership:403"
        assert delete_calls == []

        # Indexed sports subtitle passes containment + index check and forwards revalidate.
        ok, _bl, err = inventory_bulk._delete_one_row(
            session, _make_row(str(indexed_sub)), do_blacklist=False
        )
        assert ok is True
        assert err is None
        assert len(delete_calls) == 1
        assert delete_calls[0]["revalidate"] is sentinel_revalidate
        assert delete_calls[0]["subtitles_path"] == str(indexed_sub)
    finally:
        outside_sub.unlink(missing_ok=True)
        outside_dir.rmdir()
        session.remove()
        engine.dispose()


def test_run_inventory_scan_job_has_no_extra_locals_before_enqueue(monkeypatch):
    import inspect

    from subtitles import inventory_bulk

    captured = {}

    def _fake_add_job(name, is_progress=False):
        frame = inspect.currentframe().f_back
        sig = inspect.signature(inventory_bulk.run_inventory_scan_job)
        # Replicate jobs_queue.add_job_from_function binding f_locals to signature!
        bound = sig.bind(**frame.f_locals)
        captured["name"] = name
        captured["is_progress"] = is_progress
        captured["args"] = bound.arguments
        return 77

    monkeypatch.setattr(
        inventory_bulk.jobs_queue, "add_job_from_function", _fake_add_job
    )
    job_id = inventory_bulk.run_inventory_scan_job(
        mode="heuristic", ids=[1, 2], filter_params=None
    )
    assert job_id == 77
    assert captured["is_progress"] is True
    assert captured["args"]["mode"] == "heuristic"


def test_inventory_preserves_ids_in_place_prevents_sqlite_reuse_and_supports_connection(
    tmp_path,
):
    from app.database import (
        Base,
        TableArrInstances,
        TableEpisodes,
        TableMediaSourceLibraries,
        TableMediaSources,
        TableMovies,
        TableShows,
        TableSourceItems,
        TableSubtitleInventory,
    )
    from subtitles import inventory

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'stable_ids.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        session.add(
            TableArrInstances(
                id=2,
                kind="sonarr",
                stable_key="sonarr-2",
                name="Sonarr 2",
                ip="127.0.0.1",
                port=8989,
                enabled=1,
            )
        )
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
        # Show whose local TableShows.id (500) differs from sonarrSeriesId (9).
        session.add(
            TableShows(
                id=500,
                arr_instance_id=2,
                sonarrSeriesId=9,
                tvdbId=900,
                title="Multi-Sonarr Show",
                path="/tv/show",
                monitored="True",
            )
        )
        session.flush()
        session.add(
            TableEpisodes(
                id=501,
                series_id=500,
                arr_instance_id=2,
                sonarrSeriesId=9,
                sonarrEpisodeId=99,
                season=1,
                episode=2,
                title="Pilot",
                path="/tv/show/S01E02.mkv",
                monitored="True",
                subtitles=str([["en", "/tv/show/S01E02.en.srt", 100]]),
            )
        )
        session.add(
            TableMovies(
                id=10,
                arr_instance_id=1,
                radarrId=100,
                tmdbId="100",
                title="Film",
                path="/m/Film.mkv",
                monitored="True",
                subtitles=str(
                    [
                        ["en", "/m/Film.en.srt", 100],
                        ["fr", "/m/Film.fr.srt", 100],
                    ]
                ),
            )
        )
        session.add(
            TableMediaSources(
                id=3,
                kind="folder",
                name="Local",
                enabled=1,
            )
        )
        session.flush()
        session.add(
            TableMediaSourceLibraries(
                id=31,
                source_id=3,
                content_kind="movie",
                locator="/src",
                name="Movies",
                enabled=1,
            )
        )
        session.flush()
        session.add(
            TableSourceItems(
                id=30,
                source_id=3,
                library_id=31,
                kind="movie",
                title="Source Film",
                sort_title="source film",
                identity_source="filename",
                identity_state="parsed",
                path="/src/Film.mkv",
                subtitles=str([["en", "/src/Film.en.srt", 50]]),
            )
        )
        session.commit()

        inventory.rebuild_subtitle_inventory(session=session)
        session.commit()

        en_id = session.execute(
            sa.select(TableSubtitleInventory.id).where(
                TableSubtitleInventory.subtitles_path == "/m/Film.en.srt"
            )
        ).scalar_one()
        fr_id = session.execute(
            sa.select(TableSubtitleInventory.id).where(
                TableSubtitleInventory.subtitles_path == "/m/Film.fr.srt"
            )
        ).scalar_one()
        ep_row = session.execute(
            sa.select(TableSubtitleInventory).where(
                TableSubtitleInventory.media_type == "episode"
            )
        ).scalar_one()
        # Finding 8: episode series_id MUST be local TableShows.id (500), NOT sonarrSeriesId (9).
        assert ep_row.series_id == 500

        # Full rebuild preserves existing numeric IDs in place!
        inventory.rebuild_subtitle_inventory(session=session)
        session.commit()
        assert (
            session.execute(
                sa.select(TableSubtitleInventory.id).where(
                    TableSubtitleInventory.subtitles_path == "/m/Film.en.srt"
                )
            ).scalar_one()
            == en_id
        )

        # Removing fr and adding de keeps en_id AND never reuses fr_id (AUTOINCREMENT).
        movie = session.get(TableMovies, 10)
        assert movie is not None
        movie.subtitles = str([["en", "/m/Film.en.srt", 100]])
        session.commit()
        inventory.sync_item_inventory("movie", 10, session=session)
        session.commit()

        movie.subtitles = str(
            [
                ["en", "/m/Film.en.srt", 100],
                ["de", "/m/Film.de.srt", 100],
            ]
        )
        session.commit()
        inventory.sync_item_inventory("movie", 10, session=session)
        session.commit()

        de_id = session.execute(
            sa.select(TableSubtitleInventory.id).where(
                TableSubtitleInventory.subtitles_path == "/m/Film.de.srt"
            )
        ).scalar_one()
        assert (
            session.execute(
                sa.select(TableSubtitleInventory.id).where(
                    TableSubtitleInventory.subtitles_path == "/m/Film.en.srt"
                )
            ).scalar_one()
            == en_id
        )
        assert de_id > max(en_id, fr_id)

        # Finding 3: passing a raw SQLAlchemy Connection (like source_transaction) works cleanly!
        with engine.begin() as conn:
            synced = inventory.sync_item_inventory("source", 30, session=conn)
            assert synced == 1
        src_rows = (
            session.execute(
                sa.select(TableSubtitleInventory).where(
                    TableSubtitleInventory.media_type == "source"
                )
            )
            .scalars()
            .all()
        )
        assert len(src_rows) == 1
        assert src_rows[0].subtitles_path == "/src/Film.en.srt"
    finally:
        session.remove()
        engine.dispose()


def test_source_bulk_delete_passes_blacklist_3tuple(monkeypatch, tmp_path):
    from app.database import (
        Base,
        TableMediaSourceLibraries,
        TableMediaSources,
        TableSourceHistory,
        TableSourceItems,
        TableSubtitleInventory,
    )
    from media_sources import context as ms_ctx
    from subtitles import inventory_bulk
    import subtitles.tools.delete as delete_mod

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'src_bulk.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        session.add(TableMediaSources(id=1, kind="folder", name="Local", enabled=1))
        session.flush()
        session.add(
            TableMediaSourceLibraries(
                id=12,
                source_id=1,
                content_kind="movie",
                locator="/src",
                name="Movies",
                enabled=1,
            )
        )
        session.flush()
        session.add(
            TableSourceItems(
                id=11,
                source_id=1,
                library_id=12,
                kind="movie",
                title="Src Film",
                sort_title="src film",
                identity_source="filename",
                identity_state="parsed",
                path="/src/Film.mkv",
            )
        )
        session.flush()
        hist = TableSourceHistory(
            id=777,
            source_id=1,
            item_id=11,
            item_kind="movie",
            action=1,
            description="Downloaded",
            provider="subtitlecat",
            subs_id="sc-777",
            language="en",
            subtitles_path="/src/Film.en.srt",
            timestamp=datetime(2026, 2, 1, 12, 0, 0),
        )
        session.add(hist)
        session.commit()

        fake_ctx = SimpleNamespace(item_id=11, path="/src/Film.mkv", kind="movie")
        monkeypatch.setattr(ms_ctx, "resolve_item", lambda item_id: fake_ctx)
        monkeypatch.setattr(inventory_bulk, "sync_item_inventory", lambda *a, **kw: 0)

        calls = []
        monkeypatch.setattr(
            delete_mod,
            "delete_subtitles",
            lambda **kw: calls.append(kw) or True,
        )

        row = TableSubtitleInventory(
            media_type="source",
            media_id=11,
            source_id=1,
            owner_scope_key="source:1",
            media_title="Src Film",
            subtitles_path="/src/Film.en.srt",
            filename="Film.en.srt",
            language="en",
            language_raw="en",
            hi=False,
            forced=False,
            is_embedded=False,
            provider="subtitlecat",
            subs_id="sc-777",
            history_action=1,
            origin="third_party_mt",
            updated_at=datetime.now(),
        )
        ok, bl, err = inventory_bulk._delete_one_row(session, row, do_blacklist=True)
        assert ok is True
        assert bl is True
        assert err is None
        assert calls[0]["blacklist"] == (777, "subtitlecat", "sc-777")
    finally:
        session.remove()
        engine.dispose()


def test_heuristic_scanner_does_not_false_flag_valid_urls_in_human_credits():
    from subtitles.inventory_scan import analyze_subtitle_heuristic

    human_de = (
        "1\n00:00:01,000 --> 00:00:03,000\n"
        "Synced and corrected by www.example.com\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\n"
        "Visit https://www.opensubtitles.org for more subtitles.\n"
    )
    res = analyze_subtitle_heuristic(human_de, language="de")
    assert res["verdict"] == "clean"
    assert "structural:broken_url_or_entity" not in res["signals"]


def test_history_log_movie_refreshes_inventory_provenance_after_indexing(
    monkeypatch, tmp_path
):
    from app.database import (
        Base,
        TableArrInstances,
        TableMovies,
        TableSubtitleInventory,
    )
    from radarr import history as radarr_history
    from subtitles import inventory

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'hist_hook.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        monkeypatch.setattr(radarr_history, "database", session)
        monkeypatch.setattr(inventory, "database", session)
        monkeypatch.setattr(radarr_history, "event_stream", lambda **kw: None)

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
                id=20,
                arr_instance_id=1,
                radarrId=200,
                tmdbId="200",
                title="Hook Film",
                path="/m/Hook.mkv",
                monitored="True",
                subtitles=str([["en", "/m/Hook.en.srt", 100]]),
            )
        )
        session.commit()

        # Indexing runs first (before history_log_movie) -> initially unattributed.
        inventory.sync_item_inventory("movie", 20, session=session)
        session.commit()
        before = session.execute(sa.select(TableSubtitleInventory)).scalar_one()
        assert before.origin == inventory.ORIGIN_UNATTRIBUTED

        # Now history_log_movie writes provider/MT provenance and triggers sync!
        result = SimpleNamespace(
            message="Downloaded",
            path="/m/Hook.mkv",
            language_code="en",
            provider="subtitlecat",
            score=90,
            subs_id="sc-200",
            subs_path="/m/Hook.en.srt",
            matched=[],
            not_matched=[],
            ai_translated=False,
            machine_translated=True,
        )
        radarr_history.history_log_movie(1, 200, result, arr_instance_id=1)
        session.commit()

        after = session.execute(sa.select(TableSubtitleInventory)).scalar_one()
        assert after.id == before.id
        assert after.origin == inventory.ORIGIN_THIRD_PARTY_MT
        assert after.provider == "subtitlecat"
        assert after.subs_id == "sc-200"
    finally:
        session.remove()
        engine.dispose()


def test_content_put_respects_explicit_subtitles_path_and_history_api_filters_server_side(
    monkeypatch, tmp_path
):
    from api import api_bp
    from api.movies import history as movies_hist_api
    from api.subtitles import content as content_api
    from app.database import Base, TableArrInstances, TableHistoryMovie, TableMovies
    from auth_test_helpers import seed_bootstrap_admin
    from flask import Flask

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'put_hist.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        video = tmp_path / "Dual.mkv"
        video.write_bytes(b"v")
        srt_file = tmp_path / "Dual.en.srt"
        srt_file.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nOLD SRT\n", encoding="utf-8"
        )
        ass_file = tmp_path / "Dual.en.ass"
        ass_file.write_text("[Script Info]\nTitle: OLD ASS\n", encoding="utf-8")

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
                id=55,
                arr_instance_id=1,
                radarrId=550,
                tmdbId="550",
                title="Dual Film",
                path=str(video),
                monitored="True",
                subtitles=str([["en", str(srt_file), 30], ["en", str(ass_file), 30]]),
            )
        )
        session.flush()
        session.add_all(
            [
                TableHistoryMovie(
                    movie_id=55,
                    arr_instance_id=1,
                    radarrId=550,
                    action=1,
                    description="mt",
                    video_path=str(video),
                    language="en",
                    provider="subtitlecat",
                    subs_id="sc-1",
                    machine_translated=True,
                    ai_translated=False,
                    subtitles_path=str(srt_file),
                    timestamp=datetime(2026, 2, 1, 10, 0, 0),
                ),
                TableHistoryMovie(
                    movie_id=55,
                    arr_instance_id=1,
                    radarrId=550,
                    action=1,
                    description="human",
                    video_path=str(video),
                    language="en",
                    provider="opensubtitlescom",
                    subs_id="os-1",
                    machine_translated=False,
                    ai_translated=False,
                    subtitles_path=str(ass_file),
                    timestamp=datetime(2026, 2, 1, 11, 0, 0),
                ),
            ]
        )
        session.commit()

        monkeypatch.setattr(content_api, "database", session)
        monkeypatch.setattr(movies_hist_api, "database", session)
        monkeypatch.setattr(
            content_api,
            "path_mappings",
            SimpleNamespace(path_replace_instance=lambda p, *a, **kw: p),
        )
        monkeypatch.setattr(
            content_api, "_refresh_media_subtitles", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            content_api, "publication_callback", lambda *a, **kw: lambda _p: None
        )
        from languages import get_languages

        monkeypatch.setattr(
            get_languages,
            "languages_dict",
            [{"name": "English", "code2": "en", "code3": "eng"}],
            raising=False,
        )
        seed_bootstrap_admin(session, monkeypatch, api_key="test-key")

        app = Flask(__name__)
        app.register_blueprint(api_bp, url_prefix="/api")
        client = app.test_client()
        headers = {"X-API-KEY": "test-key"}

        # Finding 10: PUT with explicit subtitles_path edits .ass and leaves .srt untouched!
        r_put = client.put(
            f"/api/movies/550/subtitles/en/content?arr_instance_id=1&subtitles_path={ass_file}",
            json={"content": "[Script Info]\nTitle: NEW ASS\n", "encoding": "utf-8"},
            headers=headers,
        )
        assert r_put.status_code == 204
        assert "NEW ASS" in ass_file.read_text(encoding="utf-8")
        assert "OLD SRT" in srt_file.read_text(encoding="utf-8")

        # Finding 11: server-side provider & origin filtering on movies/history updates total!
        r_mt = client.get(
            "/api/movies/history?origin=third_party_mt&include_upgradable=false",
            headers=headers,
        )
        assert r_mt.status_code == 200
        mt_body = r_mt.get_json()
        assert mt_body["total"] == 1
        assert len(mt_body["data"]) == 1
        assert mt_body["data"][0]["provider"] == "subtitlecat"

        r_prov = client.get(
            "/api/movies/history?provider=opensubtitlescom&include_upgradable=false",
            headers=headers,
        )
        assert r_prov.status_code == 200
        prov_body = r_prov.get_json()
        assert prov_body["total"] == 1
        assert prov_body["data"][0]["provider"] == "opensubtitlescom"
    finally:
        session.remove()
        engine.dispose()


def test_episode_bulk_delete_and_blacklist_use_upstream_sonarr_series_id(
    monkeypatch, tmp_path
):
    from app.database import (
        Base,
        TableArrInstances,
        TableEpisodes,
        TableShows,
        TableSubtitleInventory,
    )
    from sonarr import blacklist as sonarr_bl
    from subtitles import inventory_bulk
    import subtitles.tools.delete as delete_mod
    import subtitles.tools.delete_ownership as ownership_mod

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'multi_sonarr_bulk.db'}")
    Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    try:
        session.add(
            TableArrInstances(
                id=2,
                kind="sonarr",
                stable_key="sonarr-2",
                name="Sonarr 2",
                ip="127.0.0.1",
                port=8989,
                enabled=1,
            )
        )
        session.flush()
        # Local TableShows.id (500) != upstream TableEpisodes.sonarrSeriesId (9).
        session.add(
            TableShows(
                id=500,
                arr_instance_id=2,
                sonarrSeriesId=9,
                tvdbId=900,
                title="Multi-Sonarr Show",
                path="/tv/show",
                monitored="True",
            )
        )
        session.flush()
        session.add(
            TableEpisodes(
                id=501,
                series_id=500,
                arr_instance_id=2,
                sonarrSeriesId=9,
                sonarrEpisodeId=99,
                season=1,
                episode=2,
                title="Pilot",
                path="/tv/show/S01E02.mkv",
                monitored="True",
                subtitles=str([["en", "/tv/show/S01E02.en.srt", 100]]),
            )
        )
        session.commit()

        row = TableSubtitleInventory(
            media_type="episode",
            media_id=501,
            upstream_id=99,
            series_id=500,  # canonical local TableShows.id for UI links
            arr_instance_id=2,
            owner_scope_key="arr:2",
            media_title="Multi-Sonarr Show",
            secondary_title="S01E02 Pilot",
            subtitles_path="/tv/show/S01E02.en.srt",
            filename="S01E02.en.srt",
            language="en",
            language_raw="en",
            hi=False,
            forced=False,
            is_embedded=False,
            provider="subtitlecat",
            subs_id="sc-99",
            history_action=1,
            origin="third_party_mt",
            updated_at=datetime.now(),
        )

        monkeypatch.setattr(
            ownership_mod,
            "resolve_subtitle_for_deletion",
            lambda *a, **kw: SimpleNamespace(
                media_path="/tv/show/S01E02.mkv",
                stored_path="/tv/show/S01E02.en.srt",
                revalidate=None,
            ),
        )
        delete_calls = []
        monkeypatch.setattr(
            delete_mod,
            "delete_subtitles",
            lambda **kw: delete_calls.append(kw) or True,
        )
        bl_calls = []
        monkeypatch.setattr(
            sonarr_bl,
            "blacklist_log",
            lambda **kw: bl_calls.append(kw),
        )
        monkeypatch.setattr(inventory_bulk, "sync_item_inventory", lambda *a, **kw: 0)

        ok, bl, err = inventory_bulk._delete_one_row(session, row, do_blacklist=True)
        assert ok is True
        assert bl is True
        assert err is None
        assert len(delete_calls) == 1
        assert delete_calls[0]["sonarr_series_id"] == 9
        assert delete_calls[0]["sonarr_episode_id"] == 99
        assert len(bl_calls) == 1
        assert bl_calls[0]["sonarr_series_id"] == 9
        assert bl_calls[0]["sonarr_episode_id"] == 99
    finally:
        session.remove()
        engine.dispose()
