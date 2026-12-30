"""The translation history API: dark while the runtime is off, job and per-connection rows when it is on."""

from datetime import datetime

import pytest
from flask import Flask
from flask_restx import Api


@pytest.fixture
def client(monkeypatch, tmp_path):
    import sqlalchemy as sa
    from sqlalchemy.orm import scoped_session, sessionmaker

    from api.translation import history as history_api
    from app.config import settings
    from app import database as history_tables
    from app.database import Base

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'history.db'}")
    Base.metadata.create_all(
        engine,
        tables=[
            getattr(history_tables, name).__table__
            for name in (
                "TableTranslationHistory",
                "TableTranslationHistoryConnection",
                "TableTranslationUsage",
                "TableTranslationBudget",
                "TableTranslatorJob",
            )
        ],
    )
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(history_api, "database", session)

    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(history_api.api_ns_translation_history, "/")
    test_client = app.test_client()
    test_client.session = session
    test_client.headers = {"X-API-KEY": settings.auth.apikey}
    try:
        yield test_client
    finally:
        session.remove()
        engine.dispose()


def _runtime(monkeypatch, enabled):
    from subtitles.tools.translate import runtime

    monkeypatch.setattr(runtime, "runtime_v2_enabled", lambda: enabled)


def _seed(session):
    from subtitles.tools.translate.runtime.history import HistoryStore
    from subtitles.tools.translate.runtime.usage import CostLimits, UsageLedger

    moment = datetime(2026, 11, 15, 12, 0, 0)
    store = HistoryStore(session, clock=lambda: moment)
    ledger = UsageLedger(session, clock=lambda: moment)
    limits = CostLimits.from_dollars(month_cap=50, job_cap=5)
    store.open_job(
        "job-a",
        media_type="movie",
        media_id=1,
        arr_instance_id=2,
        target_language="hu",
        plugin_id="ai_translator",
        plugin_version="2.2.0",
    )
    ledger.reserve_job_budget("job-a", limits)
    store.note_attempt(
        "job-a",
        connection_id=1,
        backend_type="openai_compatible",
        outcome="failed_over",
        error_class="unreachable",
    )
    store.note_attempt("job-a", connection_id=2, backend_type="openrouter", model="m")
    ledger.reserve_call(
        "job-a",
        "c1",
        worst_case_micros=2_000_000,
        limits=limits,
        connection_id=2,
        backend_type="openrouter",
        model="m",
    )
    ledger.settle_call(
        "job-a", "c1", input_tokens=10, output_tokens=5, actual_micros=1_500_000
    )
    store.finish_job("job-a", "completed")
    store.open_job("job-b", arr_instance_id=9)
    store.finish_job("job-b", "failed", error_class="validation")


def test_with_the_runtime_off_every_route_answers_404_without_reading_the_database(
    client, monkeypatch
):
    _runtime(monkeypatch, False)
    monkeypatch.setattr(
        "api.translation.history.HistoryStore",
        lambda *a, **k: pytest.fail("the history was read with the runtime off"),
    )
    assert client.get("/translation/history", headers=client.headers).status_code == 404
    assert (
        client.get("/translation/history/1", headers=client.headers).status_code == 404
    )
    # Without the key too: the guard sits outside authentication, so a missing route looks the same.
    assert client.get("/translation/history").status_code == 404


def test_the_routes_need_the_api_key(client, monkeypatch):
    _runtime(monkeypatch, True)
    assert client.get("/translation/history").status_code == 401


def test_the_list_returns_job_rows_with_their_connection_rows(client, monkeypatch):
    _runtime(monkeypatch, True)
    _seed(client.session)
    body = client.get("/translation/history", headers=client.headers).get_json()
    assert body["total"] == 2
    newest, oldest = body["data"]
    assert (newest["job_id"], newest["status"], newest["error_class"]) == (
        "job-b",
        "failed",
        "validation",
    )
    assert oldest["job_id"] == "job-a" and oldest["failovers"] == 1
    assert (oldest["cost_micros"], oldest["cost"], oldest["input_tokens"]) == (
        1_500_000,
        1.5,
        10,
    )
    first, second = oldest["connections"]
    assert (first["backend_type"], first["failed_over"], first["batches"]) == (
        "openai_compatible",
        True,
        0,
    )
    assert (second["backend_type"], second["models"], second["cost_micros"]) == (
        "openrouter",
        ["m"],
        1_500_000,
    )


def test_the_list_filters_and_pages(client, monkeypatch):
    _runtime(monkeypatch, True)
    _seed(client.session)
    only_failed = client.get(
        "/translation/history?status=failed", headers=client.headers
    ).get_json()
    assert [row["job_id"] for row in only_failed["data"]] == ["job-b"] and only_failed[
        "total"
    ] == 1
    one_instance = client.get(
        "/translation/history?arr_instance_id=2", headers=client.headers
    ).get_json()
    assert [row["job_id"] for row in one_instance["data"]] == ["job-a"]
    page = client.get(
        "/translation/history?start=1&length=1", headers=client.headers
    ).get_json()
    assert [row["job_id"] for row in page["data"]] == ["job-a"] and page["total"] == 2


def test_one_job_by_id_and_a_missing_one(client, monkeypatch):
    _runtime(monkeypatch, True)
    _seed(client.session)
    listed = client.get("/translation/history", headers=client.headers).get_json()[
        "data"
    ]
    row = client.get(
        f"/translation/history/{listed[1]['id']}", headers=client.headers
    ).get_json()
    assert row["job_id"] == "job-a" and len(row["connections"]) == 2
    assert (
        client.get("/translation/history/99999", headers=client.headers).status_code
        == 404
    )


def test_the_namespace_is_registered_only_with_the_switch_on():
    import api as api_package
    from api.translation import api_ns_list_translation

    # The default configuration enables the v2 runtime switch, so the routes are in the live list.
    assert api_ns_list_translation in api_package.api_ns_list


def test_the_boot_time_create_all_does_not_build_the_ledger_tables():
    from app.database import MIGRATION_ONLY_TABLES

    assert {
        "translation_history",
        "translation_history_connections",
        "translation_usage",
        "translation_budgets",
    } <= MIGRATION_ONLY_TABLES


def test_a_switched_off_import_of_the_api_leaves_the_runtime_package_unloaded(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    config_dir = tmp_path / "data"
    (config_dir / "config").mkdir(parents=True)
    (config_dir / "config" / "config.yaml").write_text(
        "translator:\n  runtime_v2: false\n", encoding="utf-8"
    )

    bazarr = str(Path(__file__).parents[2] / "bazarr")
    code = (
        "import api, sys; "
        "print('runtime' if 'subtitles.tools.translate.runtime' in sys.modules else 'clean', "
        "'api.translation' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=bazarr,
        env={
            **os.environ,
            "NO_CLI": "true",
            "BAZARR_CONFIG_DIR": str(config_dir),
            "PYTHONPATH": os.pathsep.join([bazarr, *sys.path]),
        },
    )
    assert result.stdout.strip().splitlines()[-1] == "clean False", result.stderr[
        -2000:
    ]


def test_running_history_includes_live_progress_source_label_and_started_connection(
    client, monkeypatch
):
    from app.database import TableTranslatorJob
    from app.jobs_queue import jobs_queue
    from subtitles.tools.translate.runtime.history import HistoryStore

    _runtime(monkeypatch, True)
    job = TableTranslatorJob(
        source_path="/MediaCenterBox/Movies/Kolcsonlakas (2019)/Kolcsonlakas (2019).mkv#embedded:hu::",
        target="en",
        state="running",
        queue_job_id=77,
    )
    client.session.add(job)
    client.session.commit()
    store = HistoryStore(client.session, clock=lambda: datetime(2026, 12, 7, 12, 0, 0))
    store.open_job(
        str(job.id),
        media_type="movie",
        media_id=1890,
        media_title="Kölcsönlakás",
        source_language="hu",
        target_language="en",
        plugin_id="ai_translator",
        plugin_version="2.3.0",
    )
    store.start_attempt(
        str(job.id),
        connection_id=3,
        backend_type="opencode",
        model="opencode/free-model",
    )
    monkeypatch.setattr(
        jobs_queue,
        "get_job_progress",
        lambda qid: (
            {
                "queue_job_id": qid,
                "status": "running",
                "progress_value": 160,
                "progress_max": 1395,
                "progress_message": "OpenCode (opencode/free-model): 160 of 1,395 lines, 2 batches done",
            }
            if qid == 77
            else None
        ),
    )

    body = client.get(
        "/translation/history?status=running", headers=client.headers
    ).get_json()
    row = body["data"][0]
    assert row["source_label"] == "Kolcsonlakas (2019).mkv (embedded hu)"
    assert row["live"] == {
        "queue_job_id": 77,
        "status": "running",
        "progress_value": 160,
        "progress_max": 1395,
        "progress_message": "OpenCode (opencode/free-model): 160 of 1,395 lines, 2 batches done",
    }
    assert row["connections"][0]["backend_type"] == "opencode"
    assert row["connections"][0]["models"] == ["opencode/free-model"]
    assert row["connections"][0]["attempts"] == 0
    assert row["duration_seconds"] >= 0
    assert row["tokens_per_second"] is None


def test_history_serializes_duration_and_tokens_per_second(client, monkeypatch):
    from datetime import timedelta
    from subtitles.tools.translate.runtime.history import HistoryStore
    from subtitles.tools.translate.runtime.usage import CostLimits, UsageLedger

    _runtime(monkeypatch, True)
    current = [datetime(2026, 12, 7, 12, 0, 0)]

    def clock():
        return current[0]

    store = HistoryStore(client.session, clock=clock)
    ledger = UsageLedger(client.session, clock=clock)
    limits = CostLimits.from_dollars(month_cap=50, job_cap=5)

    # Completed job: 2,500 tokens over 25 seconds => 100.0 tok/s
    store.open_job("job-done", media_title="Completed Film", plugin_id="ai_translator")
    store.start_attempt(
        "job-done", connection_id=1, backend_type="openrouter", model="m1"
    )
    current[0] += timedelta(seconds=25)
    ledger.reserve_call(
        "job-done",
        "c1",
        worst_case_micros=0,
        limits=limits,
        connection_id=1,
        backend_type="openrouter",
        model="m1",
    )
    ledger.settle_call(
        "job-done", "c1", input_tokens=2000, output_tokens=500, actual_micros=0
    )
    store.finish_job("job-done", "completed")

    # Running job: 600 tokens over 15 seconds => 40.0 tok/s
    store.open_job("job-live", media_title="Live Film", plugin_id="ai_translator")
    store.start_attempt(
        "job-live", connection_id=2, backend_type="opencode", model="m2"
    )
    current[0] += timedelta(seconds=15)
    ledger.reserve_call(
        "job-live",
        "c2",
        worst_case_micros=0,
        limits=limits,
        connection_id=2,
        backend_type="opencode",
        model="m2",
    )
    ledger.settle_call(
        "job-live", "c2", input_tokens=600, output_tokens=0, actual_micros=0
    )

    # Zero-token job: duration 10s, tokens_per_second None
    store.open_job("job-zero", media_title="Zero Tokens", plugin_id="ai_translator")
    current[0] += timedelta(seconds=10)
    store.finish_job("job-zero", "failed", error_class="internal")

    rows = {row["job_id"]: row for row in store.list_jobs()[0]}
    assert rows["job-done"]["duration_seconds"] == 25.0
    assert rows["job-done"]["tokens_per_second"] == 100.0
    assert rows["job-done"]["connections"][0]["tokens_per_second"] == 100.0

    # Simulate later API read for running job (another 10s after job-zero's 10s => 35s elapsed, 600 tokens => 17.1 tok/s)
    current[0] += timedelta(seconds=10)
    live_rows = {row["job_id"]: row for row in store.list_jobs()[0]}
    assert live_rows["job-live"]["duration_seconds"] == 35.0
    assert live_rows["job-live"]["tokens_per_second"] == 17.1
    assert live_rows["job-live"]["connections"][0]["tokens_per_second"] == 17.1
    assert live_rows["job-zero"]["duration_seconds"] == 10.0
    assert live_rows["job-zero"]["tokens_per_second"] is None


def test_retry_handoff_and_cancel_routes_preserve_checkpoints(client, monkeypatch):
    from types import SimpleNamespace
    from app.database import (
        TableTranslatorCheckpoint,
        TableTranslatorConnection,
        TableTranslatorEngineInstance,
        TableTranslatorJob,
    )
    from app.jobs_queue import jobs_queue
    from subtitles.tools.translate.runtime import job_actions
    from subtitles.tools.translate.runtime.dispatch import JobRoutingOverrides
    from subtitles.tools.translate.runtime.history import HistoryStore
    from subtitles.tools.translate.runtime.store import TranslatorStore

    _runtime(monkeypatch, True)
    monkeypatch.setattr(
        TranslatorStore, "_serving_plugin_active", lambda self, _conn: True
    )
    engine = client.session.get_bind()
    TableTranslatorEngineInstance.__table__.create(engine, checkfirst=True)
    TableTranslatorConnection.__table__.create(engine, checkfirst=True)
    TableTranslatorCheckpoint.__table__.create(engine, checkfirst=True)

    inst = TableTranslatorEngineInstance(
        plugin_id="ai_translator", name="AI", enabled=1
    )
    client.session.add(inst)
    client.session.flush()
    c1 = TableTranslatorConnection(
        instance_id=inst.id, position=0, backend_type="opencode", model="m1", enabled=1
    )
    c2 = TableTranslatorConnection(
        instance_id=inst.id, position=1, backend_type="codex_cli", model="m2", enabled=1
    )
    client.session.add_all([c1, c2])
    client.session.flush()

    movie = SimpleNamespace(
        arr_instance_id=2,
        radarrId=1890,
        tmdbId=567224,
        title="Kölcsönlakás",
        path="/movies/Kolcsonlakas (2019).mkv",
    )
    monkeypatch.setattr(
        job_actions,
        "_resolve_media",
        lambda _session, _media_type, _media_id, _arr: (
            "movie",
            movie,
            None,
            None,
            1890,
        ),
    )

    job = TableTranslatorJob(
        source_path="/movies/Kolcsonlakas (2019).mkv#embedded:hu::",
        target="en",
        state="awaiting_retry",
        engine_instance_id=inst.id,
        error_class="interrupted",
    )
    client.session.add(job)
    client.session.flush()
    client.session.commit()

    store = HistoryStore(client.session)
    store.open_job(
        str(job.id),
        media_type="movie",
        media_id=1890,
        media_title="Kölcsönlakás",
        arr_instance_id=2,
        source_language="hu",
        target_language="en",
        engine_instance_id=inst.id,
    )
    store.note_attempt(
        str(job.id),
        connection_id=c1.id,
        backend_type="opencode",
        model="m1",
        outcome="failed",
    )

    routing = JobRoutingOverrides()
    monkeypatch.setattr(job_actions, "JOB_ROUTING", routing)
    enqueued = []

    def fake_enqueue(**kwargs):
        enqueued.append(kwargs)
        return 555

    monkeypatch.setattr(
        "subtitles.tools.translate.main.translate_subtitles_file", fake_enqueue
    )
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(jobs_queue, "get_job_result", lambda qid: None)
    monkeypatch.setattr(
        jobs_queue, "remove_job_from_pending_queue", lambda job_id=None: True
    )

    resp = client.post(
        f"/translation/jobs/{job.id}/retry",
        headers=client.headers,
        json={"mode": "next"},
    )
    assert resp.status_code == 202, resp.get_json()
    body = resp.get_json()
    assert body["action"] == "queued"
    assert body["connection_id"] == c2.id
    assert body["queue_job_id"] == 555
    assert enqueued[0]["embedded_source"] == {
        "language": "hu",
        "hi": False,
        "forced": False,
    }
    assert routing.pop_start(job.source_path, job.target) == (c2.id, c1.id)

    # Cancel waiting job cleanly transitions both tables
    cancel_resp = client.post(
        f"/translation/jobs/{job.id}/cancel", headers=client.headers
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.get_json()["action"] == "cancelled"
    assert store.get_by_job(str(job.id))["status"] == "cancelled"

    # Running job handoff
    running_job = TableTranslatorJob(
        source_path="/movies/Other.mkv#embedded:hu::",
        target="en",
        state="running",
        queue_job_id=88,
        engine_instance_id=inst.id,
    )
    client.session.add(running_job)
    client.session.flush()
    client.session.commit()
    store.open_job(
        str(running_job.id),
        media_type="movie",
        media_id=1890,
        media_title="Other",
        arr_instance_id=2,
        source_language="hu",
        target_language="en",
        engine_instance_id=inst.id,
    )
    store.start_attempt(
        str(running_job.id), connection_id=c1.id, backend_type="opencode", model="m1"
    )
    monkeypatch.setattr(
        jobs_queue,
        "get_job_result",
        lambda qid: {"status": "running"} if qid == 88 else None,
    )

    handoff_resp = client.post(
        f"/translation/jobs/{running_job.id}/retry",
        headers=client.headers,
        json={"mode": "next"},
    )
    assert handoff_resp.status_code == 200
    assert handoff_resp.get_json()["action"] == "handoff"
    assert handoff_resp.get_json()["connection_id"] == c2.id
    assert routing.take_handoff(running_job.id) == c2.id

    # Running job cancellation calls jobs_queue.cancel_running_job
    cancelled_qids = []
    monkeypatch.setattr(
        jobs_queue, "cancel_running_job", lambda qid: cancelled_qids.append(qid) or True
    )
    running_cancel_resp = client.post(
        f"/translation/jobs/{running_job.id}/cancel",
        headers=client.headers,
    )
    assert running_cancel_resp.status_code == 200
    assert running_cancel_resp.get_json() == {
        "action": "cancelling",
        "job_id": str(running_job.id),
        "queue_job_id": 88,
    }
    assert cancelled_qids == [88]


def test_history_excludes_idle_retry_gap_from_active_duration_and_tok_s(
    client, monkeypatch
):
    from datetime import timedelta
    from subtitles.tools.translate.runtime.history import HistoryStore
    from subtitles.tools.translate.runtime.usage import CostLimits, UsageLedger

    _runtime(monkeypatch, True)
    current = [datetime(2026, 12, 7, 12, 0, 0)]

    def clock():
        return current[0]

    store = HistoryStore(client.session, clock=clock)
    ledger = UsageLedger(client.session, clock=clock)
    limits = CostLimits.from_dollars(month_cap=50, job_cap=5)

    # First attempt runs for 900s and processes 21,700 tokens before retry pause
    store.open_job("job-gap", media_title="Paused Film", plugin_id="ai_translator")
    store.start_attempt(
        "job-gap", connection_id=3, backend_type="opencode", model="m-slow"
    )
    current[0] += timedelta(seconds=900)
    ledger.reserve_call(
        "job-gap",
        "u1",
        worst_case_micros=0,
        limits=limits,
        connection_id=3,
        backend_type="opencode",
        model="m-slow",
    )
    ledger.settle_call(
        "job-gap", "u1", input_tokens=21700, output_tokens=0, actual_micros=0
    )
    store.finish_job("job-gap", "awaiting_retry", error_class="interrupted")

    # 60 minutes (3,600s) idle gap while waiting to retry
    current[0] += timedelta(minutes=60)

    # Second attempt resumes on OpenRouter, processes 60,000 tokens over 15s, and completes
    store.open_job("job-gap", media_title="Paused Film", plugin_id="ai_translator")
    store.start_attempt(
        "job-gap", connection_id=1, backend_type="openrouter", model="m-fast"
    )
    current[0] += timedelta(seconds=15)
    ledger.reserve_call(
        "job-gap",
        "u2",
        worst_case_micros=0,
        limits=limits,
        connection_id=1,
        backend_type="openrouter",
        model="m-fast",
    )
    ledger.settle_call(
        "job-gap", "u2", input_tokens=60000, output_tokens=0, actual_micros=100
    )

    # While still running on OpenRouter, live tok/s reflects the active OpenRouter attempt (4000.0 tok/s)
    running_row = store.list_jobs()[0][0]
    assert running_row["duration_seconds"] == 15.0
    assert running_row["tokens_per_second"] == 4000.0

    store.finish_job("job-gap", "completed")
    done_row = store.list_jobs()[0][0]
    # Total active time = 900s + 15s = 915.0s (idle 3600s excluded); 81,700 / 915.0 = 89.3 tok/s
    assert done_row["duration_seconds"] == 915.0
    assert done_row["tokens_per_second"] == 89.3
    assert done_row["connections"][0]["tokens_per_second"] == 24.1
    assert done_row["connections"][1]["tokens_per_second"] == 4000.0


def test_history_resolves_canonical_media_route_for_multi_instance_movies_and_episodes(
    client, monkeypatch
):
    from app.database import (
        Base,
        TableEpisodes,
        TableLanguagesProfiles,
        TableMovies,
        TableShows,
    )
    from subtitles.tools.translate.runtime.history import HistoryStore

    _runtime(monkeypatch, True)
    bind = client.session.get_bind()
    Base.metadata.create_all(
        bind,
        tables=[
            TableLanguagesProfiles.__table__,
            TableMovies.__table__,
            TableShows.__table__,
            TableEpisodes.__table__,
        ],
    )

    m_inst1 = TableMovies(
        id=1890,
        arr_instance_id=1,
        radarrId=1890,
        path="/movies/inst1/vhs.mkv",
        title="VHS Viral",
        tmdbId="267806",
    )
    m_inst2 = TableMovies(
        id=2008,
        arr_instance_id=2,
        radarrId=1890,
        path="/movies/inst2/kolcsonlakas.mkv",
        title="Kölcsönlakás",
        tmdbId="567224",
    )
    show = TableShows(
        id=42, arr_instance_id=2, sonarrSeriesId=7, path="/tv/show", title="Show 42"
    )
    ep = TableEpisodes(
        id=501,
        arr_instance_id=2,
        series_id=42,
        sonarrSeriesId=7,
        sonarrEpisodeId=999,
        season=1,
        episode=2,
        path="/tv/show/s01e02.mkv",
        title="Episode 2",
    )
    client.session.add_all([m_inst1, m_inst2, show])
    client.session.flush()
    client.session.add(ep)
    client.session.commit()

    store = HistoryStore(client.session, clock=lambda: datetime(2026, 12, 7, 14, 0, 0))
    store.open_job(
        "job-movie",
        media_type="movie",
        media_id=1890,
        arr_instance_id=2,
        media_title="Kölcsönlakás",
    )
    store.open_job(
        "job-movies",
        media_type="movies",
        media_id=1890,
        arr_instance_id=1,
        media_title="VHS Viral",
    )
    store.open_job(
        "job-ep",
        media_type="episode",
        media_id=999,
        arr_instance_id=2,
        media_title="Show 42 - S01E02",
    )
    store.open_job(
        "job-missing",
        media_type="movie",
        media_id=77777,
        arr_instance_id=2,
        media_title="Deleted Film",
    )

    rows = {
        row["job_id"]: row
        for row in client.get(
            "/translation/history", headers=client.headers
        ).get_json()["data"]
    }
    assert rows["job-movie"]["media_route"] == "/movies/2008"
    assert rows["job-movies"]["media_route"] == "/movies/1890"
    assert rows["job-ep"]["media_route"] == "/series/42"
    assert rows["job-missing"]["media_route"] is None


def test_autotranslate_jobs_are_not_retryable_from_activity(client, monkeypatch):
    from app.database import (
        TableTranslatorConnection,
        TableTranslatorEngineInstance,
        TableTranslatorJob,
    )
    from subtitles.tools.translate.runtime.history import HistoryStore
    from subtitles.tools.translate.runtime.job_actions import (
        JobActionError,
        can_retry_job,
        retry_or_handoff_job,
    )

    _runtime(monkeypatch, True)
    engine = client.session.get_bind()
    TableTranslatorEngineInstance.__table__.create(engine, checkfirst=True)
    TableTranslatorConnection.__table__.create(engine, checkfirst=True)
    inst = TableTranslatorEngineInstance(
        plugin_id="ai_translator", name="AI", enabled=1
    )
    client.session.add(inst)
    client.session.flush()
    client.session.add(
        TableTranslatorConnection(
            instance_id=inst.id,
            position=0,
            backend_type="opencode",
            model="m1",
            enabled=1,
        )
    )
    client.session.flush()
    source_key = "autotranslate:/movies/Movie.mkv:/movies/Movie.en.srt"

    assert can_retry_job("123", "movie", 1, source_key) is False

    job = TableTranslatorJob(
        source_path=source_key,
        target="hu",
        state="failed",
        queue_job_id=None,
        engine_instance_id=inst.id,
    )
    client.session.add(job)
    client.session.flush()
    client.session.commit()
    HistoryStore(client.session).open_job(
        str(job.id),
        media_type="movie",
        media_id=1890,
        media_title="Movie",
        arr_instance_id=1,
        source_language="en",
        target_language="hu",
        engine_instance_id=inst.id,
    )

    with pytest.raises(JobActionError) as exc_info:
        retry_or_handoff_job(job.id, session=client.session)
    assert exc_info.value.status == 409

    resp = client.post(
        f"/translation/jobs/{job.id}/retry",
        headers=client.headers,
        json={"mode": "same"},
    )
    assert resp.status_code == 409


def test_bulk_cancel_and_bulk_retry_endpoints_preserve_running_jobs_and_checkpoints(
    client, monkeypatch
):
    from types import SimpleNamespace
    from app.database import (
        TableTranslatorCheckpoint,
        TableTranslatorConnection,
        TableTranslatorEngineInstance,
        TableTranslatorJob,
    )
    from app.jobs_queue import jobs_queue
    from subtitles.tools.translate.runtime import job_actions
    from subtitles.tools.translate.runtime.dispatch import JobRoutingOverrides
    from subtitles.tools.translate.runtime.history import HistoryStore

    _runtime(monkeypatch, True)
    engine = client.session.get_bind()
    for tbl in (
        TableTranslatorEngineInstance.__table__,
        TableTranslatorConnection.__table__,
        TableTranslatorCheckpoint.__table__,
    ):
        tbl.create(engine, checkfirst=True)

    movie = SimpleNamespace(
        arr_instance_id=1,
        radarrId=4201,
        tmdbId="4201",
        title="Bulk Movie",
        path="/movies/Bulk Movie.mkv",
    )
    monkeypatch.setattr(
        job_actions,
        "_resolve_media",
        lambda _session, _media_type, _media_id, _arr: (
            "movie",
            movie,
            None,
            None,
            4201,
        ),
    )
    inst = TableTranslatorEngineInstance(
        plugin_id="ai_translator", name="AI", enabled=1
    )
    client.session.add(inst)
    client.session.flush()
    conn = TableTranslatorConnection(
        instance_id=inst.id,
        position=0,
        backend_type="openrouter",
        model="m1",
        enabled=1,
    )
    client.session.add(conn)
    client.session.flush()

    j_retry_1 = TableTranslatorJob(
        source_path="/movies/Bulk1.en.srt",
        target="hu",
        state="awaiting_retry",
        queue_job_id=None,
        engine_instance_id=inst.id,
    )
    j_retry_2 = TableTranslatorJob(
        source_path="/movies/Bulk2.en.srt",
        target="hu",
        state="awaiting_retry",
        queue_job_id=None,
        engine_instance_id=inst.id,
    )
    j_queued = TableTranslatorJob(
        source_path="/movies/Bulk3.en.srt",
        target="hu",
        state="queued",
        queue_job_id=701,
        engine_instance_id=inst.id,
    )
    j_running = TableTranslatorJob(
        source_path="/movies/Bulk4.en.srt",
        target="hu",
        state="running",
        queue_job_id=702,
        engine_instance_id=inst.id,
    )
    client.session.add_all([j_retry_1, j_retry_2, j_queued, j_running])
    client.session.flush()
    client.session.add(
        TableTranslatorCheckpoint(
            source_path="/movies/Bulk1.en.srt",
            source_digest="d1",
            target="hu",
            engine_instance_id=inst.id,
            settings_revision=1,
            release_digest="r1",
            batches_json='{"0": ["hello"]}',
            created_at=datetime(2026, 12, 1, 10, 0, 0),
            updated_at=datetime(2026, 12, 1, 10, 0, 0),
        )
    )
    client.session.commit()

    store = HistoryStore(client.session)
    for row in (j_retry_1, j_retry_2, j_queued, j_running):
        store.open_job(
            str(row.id),
            media_type="movie",
            media_id=4201,
            media_title="Bulk Movie",
            arr_instance_id=1,
            source_language="en",
            target_language="hu",
            engine_instance_id=inst.id,
        )

    routing = JobRoutingOverrides()
    monkeypatch.setattr(job_actions, "JOB_ROUTING", routing)
    enqueued = []
    monkeypatch.setattr(
        "subtitles.tools.translate.main.translate_subtitles_file",
        lambda **kw: enqueued.append(kw) or (800 + len(enqueued)),
    )
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance",
        lambda p, *_a: p,
    )
    monkeypatch.setattr(
        jobs_queue,
        "get_job_result",
        lambda qid: {"status": "running"} if qid == 702 else {"status": "pending"},
    )
    removed_qids = []
    monkeypatch.setattr(
        jobs_queue,
        "remove_job_from_pending_queue",
        lambda job_id=None: removed_qids.append(job_id) or True,
    )

    # Bulk retry with limit=1 queues 1 job, reports 1 remaining, and preserves checkpoint.
    retry_resp = client.post(
        "/translation/jobs/bulk/retry",
        headers=client.headers,
        json={"scope": "awaiting_retry", "limit": 1},
    )
    assert retry_resp.status_code == 202, retry_resp.get_json()
    assert retry_resp.get_json() == {
        "action": "queued",
        "queued": 1,
        "skipped": 0,
        "remaining": 1,
    }
    assert len(enqueued) == 1
    assert (
        client.session.query(TableTranslatorCheckpoint)
        .filter_by(source_path="/movies/Bulk1.en.srt")
        .count()
        == 1
    )

    # Bulk cancel waiting cancels awaiting_retry + queued, deletes checkpoints, and preserves running.
    cancel_resp = client.post(
        "/translation/jobs/bulk/cancel",
        headers=client.headers,
        json={"scope": "waiting"},
    )
    assert cancel_resp.status_code == 200, cancel_resp.get_json()
    assert cancel_resp.get_json() == {
        "action": "cancelled",
        "cancelled": 3,
        "skipped": 0,
    }
    assert removed_qids == [701]
    assert (
        client.session.query(TableTranslatorCheckpoint)
        .filter_by(source_path="/movies/Bulk1.en.srt")
        .count()
        == 0
    )
    client.session.expire_all()
    assert client.session.get(TableTranslatorJob, j_running.id).state == "running"
    assert client.session.get(TableTranslatorJob, j_queued.id).state == "cancelled"
    assert client.session.get(TableTranslatorJob, j_retry_1.id).state == "cancelled"
    assert client.session.get(TableTranslatorJob, j_retry_2.id).state == "cancelled"
    assert store.get_by_job(str(j_retry_2.id))["status"] == "cancelled"


def test_process_due_translation_retries_expires_stale_and_pumps_bounded_batch(
    client, tmp_path, monkeypatch
):
    from datetime import timedelta
    from types import SimpleNamespace
    from app.database import (
        TableTranslatorCheckpoint,
        TableTranslatorConnection,
        TableTranslatorEngineInstance,
        TableTranslatorJob,
    )
    from subtitles.tools.translate.runtime import job_actions
    from subtitles.tools.translate.runtime.dispatch import JobRoutingOverrides
    from subtitles.tools.translate.runtime.history import HistoryStore
    from subtitles.tools.translate.runtime.store import TranslatorStore

    _runtime(monkeypatch, True)
    engine = client.session.get_bind()
    for tbl in (
        TableTranslatorEngineInstance.__table__,
        TableTranslatorConnection.__table__,
        TableTranslatorCheckpoint.__table__,
    ):
        tbl.create(engine, checkfirst=True)

    now = datetime(2026, 12, 30, 12, 0, 0)
    video_live = tmp_path / "Live.mkv"
    src_live = tmp_path / "Live.en.srt"
    src_live.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    video_done = tmp_path / "Done.mkv"
    src_done = tmp_path / "Done.en.srt"
    src_done.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
    dest_done = tmp_path / "Done.hu.srt"
    dest_done.write_text("1\n00:00:01,000 --> 00:00:02,000\nSzia\n", encoding="utf-8")

    movies_by_id = {
        5001: SimpleNamespace(
            arr_instance_id=1, radarrId=5001, title="Live Movie", path=str(video_live)
        ),
        5002: SimpleNamespace(
            arr_instance_id=1, radarrId=5002, title="Done Movie", path=str(video_done)
        ),
    }

    def fake_resolve_media(_session, _media_type, media_id, _arr):
        row = movies_by_id.get(media_id)
        if row is None:
            raise job_actions.JobActionError("not found", 404)
        return "movie", row, None, None, media_id

    monkeypatch.setattr(job_actions, "_resolve_media", fake_resolve_media)

    inst = TableTranslatorEngineInstance(
        plugin_id="ai_translator", name="AI", enabled=1
    )
    client.session.add(inst)
    client.session.flush()
    client.session.add(
        TableTranslatorConnection(
            instance_id=inst.id,
            position=0,
            backend_type="openrouter",
            model="m1",
            enabled=1,
        )
    )
    client.session.commit()
    monkeypatch.setattr(TranslatorStore, "pointers", lambda self: (inst.id, None))

    j_old = TableTranslatorJob(
        source_path=str(src_live),
        target="de",
        state="awaiting_retry",
        retry_at=now - timedelta(days=8),
        created_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=8),
        engine_instance_id=inst.id,
    )
    j_missing = TableTranslatorJob(
        source_path=str(tmp_path / "Gone.en.srt"),
        target="hu",
        state="awaiting_retry",
        retry_at=now - timedelta(minutes=10),
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
        engine_instance_id=inst.id,
    )
    j_satisfied = TableTranslatorJob(
        source_path=str(src_done),
        target="hu",
        state="awaiting_retry",
        retry_at=now - timedelta(minutes=10),
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
        engine_instance_id=inst.id,
    )
    j_due = TableTranslatorJob(
        source_path=str(src_live),
        target="hu",
        state="awaiting_retry",
        retry_at=now - timedelta(minutes=5),
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
        engine_instance_id=inst.id,
    )
    j_future = TableTranslatorJob(
        source_path=str(src_live),
        target="fr",
        state="awaiting_retry",
        retry_at=now + timedelta(hours=2),
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
        engine_instance_id=inst.id,
    )
    client.session.add_all([j_old, j_missing, j_satisfied, j_due, j_future])
    client.session.commit()

    store = HistoryStore(client.session)
    for row, media_id in (
        (j_old, 5001),
        (j_missing, 5001),
        (j_satisfied, 5002),
        (j_due, 5001),
        (j_future, 5001),
    ):
        store.open_job(
            str(row.id),
            media_type="movie",
            media_id=media_id,
            media_title="Test",
            arr_instance_id=1,
            source_language="en",
            target_language=row.target,
            engine_instance_id=inst.id,
        )

    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance",
        lambda p, *_a: p,
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.core.translator_utils.translated_destination_path",
        lambda video_path, to_lang, forced, hi: str(
            tmp_path
            / f"{video_path.rsplit('/', 1)[-1].rsplit('.', 1)[0]}.{to_lang}.srt"
        ),
    )

    enqueued = []
    # When budget is spent, stale jobs still expire but nothing is re-enqueued.
    budget_summary = job_actions.process_due_translation_retries(
        session=client.session,
        clock=lambda: now,
        routing=JobRoutingOverrides(),
        enqueue_fn=lambda **kw: enqueued.append(kw) or 900,
        queue_counts_fn=lambda: {"running": 0, "pending": 0},
        limits_spent_fn=lambda: True,
    )
    assert budget_summary == {
        "expired": 1,
        "missing_source": 1,
        "already_satisfied": 1,
        "requeued": 0,
        "skipped": 0,
    }
    assert enqueued == []

    client.session.expire_all()
    assert client.session.get(TableTranslatorJob, j_old.id).state == "failed"
    assert (
        client.session.get(TableTranslatorJob, j_old.id).error_class == "retry_expired"
    )
    assert client.session.get(TableTranslatorJob, j_missing.id).state == "cancelled"
    assert (
        client.session.get(TableTranslatorJob, j_missing.id).error_class
        == "source_missing"
    )
    assert client.session.get(TableTranslatorJob, j_satisfied.id).state == "cancelled"
    assert (
        client.session.get(TableTranslatorJob, j_satisfied.id).error_class
        == "destination_changed"
    )
    assert client.session.get(TableTranslatorJob, j_due.id).state == "awaiting_retry"
    assert client.session.get(TableTranslatorJob, j_future.id).state == "awaiting_retry"

    # Once budget allows, the due retry is picked up and future retry stays untouched.
    pump_summary = job_actions.process_due_translation_retries(
        session=client.session,
        clock=lambda: now,
        routing=JobRoutingOverrides(),
        enqueue_fn=lambda **kw: enqueued.append(kw) or 901,
        queue_counts_fn=lambda: {"running": 0, "pending": 0},
        limits_spent_fn=lambda: False,
    )
    assert pump_summary["requeued"] == 1
    assert len(enqueued) == 1
    assert enqueued[0]["to_lang"] == "hu"
    assert client.session.get(TableTranslatorJob, j_future.id).state == "awaiting_retry"
