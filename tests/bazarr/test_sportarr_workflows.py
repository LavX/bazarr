"""Real provider and filesystem acceptance for owned sports workflows."""

# ruff: noqa: F811
import importlib.util
import json
from threading import Event

import pytest
import sqlalchemy as sa
from test_sportarr_kind_migration import migration_engine  # noqa: F401
from test_sportarr_indexer import indexed_library, sports  # noqa: F401
from test_sportarr_manual import manual_library  # noqa: F401


def private_queue(monkeypatch):
    import app.jobs_queue as module
    from app.jobs_queue import JobsQueue
    from collections import deque
    from threading import RLock

    monkeypatch.setattr(module, "event_stream", lambda **kwargs: None)
    queue = JobsQueue.__new__(JobsQueue)
    for name in ("pending", "running", "completed", "failed"):
        setattr(queue, f"jobs_{name}_queue", deque())
    queue.current_job_id = 0
    queue._job_id_lock = RLock()
    queue._queue_lock = RLock()
    queue._import_lock = RLock()
    queue._progress_buffer_lock = RLock()
    queue._progress_buffer = {}
    queue._inline_claims = []
    return queue


def test_automatic_workflow_exists():
    assert importlib.util.find_spec("sportarr.automatic"), (
        "Owned automatic sports search is required"
    )


def test_manual_publication_records_final_artifact_proof(manual_library):
    from app.database import TableHistorySports

    service, session, folder = manual_library
    result = service.manual_search_sports(61, "en", arr_instance_id=1)[0]
    service.manual_download_sports(61, result, 1)
    row = session.execute(sa.select(TableHistorySports)).scalar_one()
    proof = getattr(row, "artifact", None)
    assert proof, "Published sports history requires persisted final-artifact proof"
    import hashlib

    assert (
        json.loads(proof)["sha256"]
        == hashlib.sha256((folder / "1/event.en.srt").read_bytes()).hexdigest()
    )


@pytest.fixture
def workflow_library(manual_library, monkeypatch):
    assert importlib.util.find_spec("sportarr.automatic"), (
        "Owned automatic sports search is required"
    )
    from sportarr import automatic, history, workflows
    from app import database as db
    from app.config import settings

    service, session, folder = manual_library
    # A configured install: queueing sports work refuses while Use Sportarr is off.
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    monkeypatch.setattr(history, "notify", lambda *args: None)
    monkeypatch.setattr(workflows, "jobs_queue", private_queue(monkeypatch))
    for module in (automatic, history, workflows):
        monkeypatch.setattr(module, "database", session)
    for path in folder.glob("*/event.*.srt"):
        path.unlink()
    session.execute(
        sa.insert(db.TableLanguagesProfiles).values(
            profileId=1,
            name="English",
            items=json.dumps(
                [
                    {
                        "id": 1,
                        "language": "en",
                        "forced": "False",
                        "hi": "False",
                        "audio_exclude": "False",
                        "audio_only_include": "False",
                    }
                ]
            ),
            originalFormat=0,
        )
    )
    db.update_profile_id_list.invalidate()
    session.execute(
        sa.update(db.TableSportsLeagues).values(
            profileId=1, monitored="True", tags="[]"
        )
    )
    session.execute(
        sa.update(db.TableSportsEvents).values(
            monitored="True", missing_subtitles="['en']"
        )
    )
    for owner in (1, 2):
        session.execute(
            sa.update(db.TableArrInstances)
            .where(db.TableArrInstances.id == owner)
            .values(options=json.dumps({"sports_settings": {"minimum_score": 50}}))
        )
    yield automatic, history, workflows, service, session, folder


def test_automatic_download_and_blacklist_roundtrip_are_owned(workflow_library):
    from app.database import TableHistorySports, TableBlacklistSports

    automatic, history, workflows, service, session, folder = workflow_library
    result = automatic.search_event(61, 1)
    assert result["status"] == "downloaded"
    assert (folder / "1/event.en.srt").exists()
    assert not (folder / "2/event.en.srt").exists()
    row = session.execute(sa.select(TableHistorySports)).scalar_one()
    assert (row.event_id, row.arr_instance_id, row.action) == (61, 1, 1)
    outcome = history.blacklist_history(row.id, 1)
    assert outcome["file_status"] == "deleted"
    assert outcome["replacement"]["status"] == "no_result"
    assert not (folder / "1/event.en.srt").exists()
    assert automatic.search_event(62, 2)["status"] == "downloaded"
    excluded = session.execute(sa.select(TableBlacklistSports)).scalar_one()
    history.remove_blacklist(session, excluded.id, 1)
    assert automatic.search_event(61, 1)["status"] == "downloaded"


def test_threshold_no_result_is_explicit_and_has_no_publication(workflow_library):
    from app.database import TableArrInstances, TableHistorySports

    automatic, _, _, _, session, folder = workflow_library
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(options=json.dumps({"sports_settings": {"minimum_score": 100}}))
    )
    result = automatic.search_event(61, 1)
    assert result["status"] == "no_result" and "threshold" in result["message"].lower()
    assert not list(folder.glob("*/event.en.srt"))
    assert not session.execute(sa.select(TableHistorySports)).all()


@pytest.mark.parametrize(
    "changed", ["replacement", "video", "legacy", "disabled", "cancelled"]
)
def test_blacklist_old_history_preserves_unproven_files(workflow_library, changed):
    from app.database import TableHistorySports, TableArrInstances

    automatic, history, _, _, session, folder = workflow_library
    automatic.search_event(61, 1)
    row = session.execute(sa.select(TableHistorySports)).scalar_one()
    subtitle = folder / "1/event.en.srt"
    if changed == "replacement":
        subtitle.write_text("replacement bytes")
    elif changed == "video":
        with (folder / "1/event.mkv").open("ab") as stream:
            stream.write(b"new video")
    elif changed == "legacy":
        session.execute(sa.update(TableHistorySports).values(artifact=None))
    elif changed == "disabled":
        session.execute(
            sa.update(TableArrInstances)
            .where(TableArrInstances.id == 1)
            .values(enabled=0)
        )
    before = subtitle.read_bytes()
    cancel = Event()
    if changed == "cancelled":
        cancel.set()
    if changed in ("disabled", "cancelled"):
        with pytest.raises(ValueError):
            history.blacklist_history(row.id, 1, cancel=cancel)
    else:
        result = history.blacklist_history(row.id, 1)
        assert result["file_status"] == "preserved"
    assert subtitle.read_bytes() == before


def test_sports_event_serialization_includes_owner_tags(monkeypatch):
    from types import SimpleNamespace

    from sportarr import library

    event = SimpleNamespace(
        to_dict=lambda: {
            "ffprobe_cache": None,
            "created_at_timestamp": None,
            "updated_at_timestamp": None,
            "missing_subtitles": "['en']",
            "failedAttempts": "[]",
            "audio_language": "[]",
            "subtitles": "[]",
            "monitored": "True",
            "partNumber": 0,
        },
        path="/sports/event.mkv",
    )
    monkeypatch.setattr(library, "read_sports_mappings", lambda _: [])
    monkeypatch.setattr(library, "apply_sports_mapping", lambda path, _: path)

    result = library._serialize_event((event, 1, "[]", "['Playoffs']"))

    assert result["tags"] == ["Playoffs"]


def test_wanted_and_mass_respect_owner_monitoring_and_profiles(workflow_library):
    from app.database import TableArrInstances, TableSportsEvents, TableSportsLeagues

    automatic, _, workflows, _, session, folder = workflow_library
    session.execute(
        sa.update(TableSportsLeagues)
        .where(TableSportsLeagues.id == 51)
        .values(tags="['Playoffs']")
    )
    session.commit()
    wanted = workflows.wanted_rows(session)
    assert {item["id"] for item in wanted} == {61, 62}
    assert {item["id"]: item["tags"] for item in wanted} == {
        61: ["Playoffs"],
        62: [],
    }
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(
            options=json.dumps(
                {"sports_settings": {"minimum_score": 50, "only_monitored": True}}
            )
        )
    )
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id == 61)
        .values(monitored="False")
    )
    assert [item["id"] for item in workflows.wanted_rows(session)] == [62]
    assert automatic.search_event(61, 1)["status"] == "skipped"
    with pytest.raises(ValueError):
        workflows.sports_download_subtitles(51, 2, job_id="test")
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id == 61)
        .values(monitored="True")
    )
    workflows.sports_download_subtitles(51, 1, job_id="test")
    assert (folder / "1/event.en.srt").exists()
    assert not (folder / "2/event.en.srt").exists()


def test_scheduled_wanted_job_is_owner_scoped_and_removed_on_disable(
    workflow_library, monkeypatch
):
    from apscheduler.schedulers.background import BackgroundScheduler
    from sportarr.scheduler import configure_sports_jobs
    from app.database import TableArrInstances
    from app.get_args import args

    _, _, _, _, session, _ = workflow_library
    # configure_sports_jobs is gated on the master toggle, so a job test
    # has to turn it on the way a configured install does.
    from app.config import settings

    monkeypatch.setattr(settings.general, "use_sportarr", True)
    monkeypatch.setattr(args, "no_signalr", True)
    scheduler = BackgroundScheduler()
    configure_sports_jobs(scheduler, session)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert (
        jobs["wanted_search_missing_subtitles_sports_1"].kwargs["arr_instance_id"] == 1
    )
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 1).values(enabled=0)
    )
    configure_sports_jobs(scheduler, session)
    jobs = {job.id for job in scheduler.get_jobs()}
    assert "wanted_search_missing_subtitles_sports_1" not in jobs
    assert "wanted_search_missing_subtitles_sports_2" in jobs


def test_actual_queue_capture_and_execution_has_no_hidden_locals(
    workflow_library, monkeypatch
):
    import app.jobs_queue as queue_module
    from app.jobs_queue import JobsQueue

    _, history, workflows, _, _, folder = workflow_library
    monkeypatch.setattr(queue_module, "event_stream", lambda **kwargs: None)
    queue = JobsQueue.__new__(JobsQueue)
    # Preserve the real capture, deduplication and public execution path without
    # starting the global consumer threads in this deterministic private fixture.
    from collections import deque
    from threading import RLock

    for name in ("pending", "running", "completed", "failed"):
        setattr(queue, f"jobs_{name}_queue", deque())
    queue.current_job_id = 0
    queue._job_id_lock = RLock()
    queue._queue_lock = RLock()
    queue._import_lock = RLock()
    queue._progress_buffer_lock = RLock()
    queue._progress_buffer = {}
    queue._inline_claims = []
    monkeypatch.setattr(workflows, "jobs_queue", queue)
    job_id = workflows.automatic_search_sports(61, 1)
    assert job_id
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job)
    assert not queue.jobs_failed_queue
    assert job.job_returned_value["data"][0]["status"] == "downloaded"
    assert (folder / "1/event.en.srt").exists()
    assert not (folder / "2/event.en.srt").exists()


@pytest.mark.parametrize("change", ["file", "owner", "file_id", "cancel"])
def test_automatic_rejects_file_changes_during_actual_provider_search(
    workflow_library, monkeypatch, change
):
    from app.database import TableArrInstances, TableSportsEvents, TableHistorySports

    automatic, _, _, _, session, folder = workflow_library
    original = automatic._provider_result
    cancel = Event()

    def changed(*args, **kwargs):
        selected = original(*args)
        if change == "file":
            with (folder / "1/event.mkv").open("ab") as stream:
                stream.write(b"changed")
        elif change == "owner":
            session.execute(
                sa.update(TableArrInstances)
                .where(TableArrInstances.id == 1)
                .values(enabled=0)
            )
        elif change == "file_id":
            session.execute(
                sa.update(TableSportsEvents)
                .where(TableSportsEvents.id == 61)
                .values(file_id=10)
            )
        else:
            cancel.set()
        return selected

    monkeypatch.setattr(automatic, "_provider_result", changed)
    with pytest.raises(ValueError):
        automatic.search_event(61, 1, cancel=cancel)
    assert not (folder / "1/event.en.srt").exists()
    assert session.execute(sa.select(TableHistorySports)).all() == []


def test_real_job_cancellation_releases_waiting_provider_without_publication(
    workflow_library, monkeypatch
):
    from app.jobs_queue import Job, JobCancelled
    from threading import Thread
    import time
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, folder = workflow_library
    started, release = Event(), Event()
    original = automatic.download_best_subtitles

    def delayed(**kwargs):
        started.set()
        assert release.wait(60)
        return original(**kwargs)

    monkeypatch.setattr(automatic, "download_best_subtitles", delayed)
    job = Job(
        9876, "Sports test", "sportarr.workflows", "automatic_search_sports", [], {}
    )
    workflows.jobs_queue.jobs_running_queue.append(job)

    cancelled_at = []

    def stop():
        # Reaching the provider call takes as long as the machine is slow; the
        # bound below is on the cancellation latency, not on that wait.
        assert started.wait(60)
        cancelled_at.append(time.monotonic())
        job.cancelled = True

    thread = Thread(target=stop)
    thread.start()
    try:
        with pytest.raises(JobCancelled):
            automatic.search_event(
                61, 1, cancel=workflows.SportsJobSignal(1, job.job_id)
            )
        assert time.monotonic() - cancelled_at[0] < 3
    finally:
        release.set()
        thread.join(5)
        workflows.jobs_queue.jobs_running_queue.remove(job)
    # Allow the isolated provider to finish, then prove its abandoned result never
    # saves. The wait is as generous as the others: finishing needs a loaded
    # machine to schedule the provider thread, and is not what the test times.
    deadline = time.monotonic() + 60
    while automatic._provider_slots._value != 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert automatic._provider_slots._value == 4
    assert not (folder / "1/event.en.srt").exists()
    assert session.execute(sa.select(TableHistorySports)).all() == []


def test_upgrade_targets_keep_colliding_owner_histories_separate(
    workflow_library, monkeypatch
):
    from app.database import TableHistorySports
    from app.config import settings

    automatic, _, workflows, _, session, folder = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    automatic.search_event(61, 1)
    automatic.search_event(62, 2)
    rows = workflows.upgrade_rows(session)
    assert {(item["event_id"], item["arr_instance_id"]) for item in rows} == {
        (61, 1),
        (62, 2),
    }
    first = next(item for item in rows if item["arr_instance_id"] == 1)
    session.execute(
        sa.update(TableHistorySports)
        .where(TableHistorySports.id == first["id"])
        .values(score=1)
    )
    workflows.upgrade_sports_subtitles(job_id="fixture", arr_instance_id=1)
    rows = (
        session.execute(sa.select(TableHistorySports).order_by(TableHistorySports.id))
        .scalars()
        .all()
    )
    assert len(rows) == 3
    assert (
        rows[-1].arr_instance_id,
        rows[-1].event_id,
        rows[-1].action,
        rows[-1].upgradedFromId,
    ) == (1, 61, 3, first["id"])
    assert len([row for row in rows if row.arr_instance_id == 2]) == 1


def test_search_on_sync_control_queues_only_owned_eligible_missing_events(
    workflow_library, monkeypatch
):
    from app.database import TableArrInstances

    _, _, workflows, _, session, _ = workflow_library
    from types import SimpleNamespace

    jobs = []
    monkeypatch.setattr(
        workflows,
        "jobs_queue",
        SimpleNamespace(
            feed_jobs_pending_queue=lambda **job: jobs.append(job) or len(jobs)
        ),
    )
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(options=json.dumps({"sports_settings": {"search_on_sync": False}}))
    )
    assert workflows.search_after_sync(session, [61], 1) == []
    assert jobs == []
    assert workflows.search_after_sync(session, [62], 2) == [1]
    assert jobs[0]["kwargs"] == {"event_id": 62, "arr_instance_id": 2}


def test_public_api_job_results_and_owner_checks(workflow_library, monkeypatch):
    from flask import Flask
    from flask_restx import Api
    from types import ModuleType
    from pathlib import Path
    import sys
    from app.config import settings
    from app.database import TableArrInstances

    _, _, workflows, _, session, folder = workflow_library
    root = Path(__file__).resolve().parents[2] / "bazarr/api"
    for name in ("_sports_workflows_api", "_sports_workflows_api.sports"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, path in [
        ("utils", "utils.py"),
        ("sports.leagues", "sports/leagues.py"),
        ("sports.workflows", "sports/workflows.py"),
    ]:
        spec = importlib.util.spec_from_file_location(
            "_sports_workflows_api." + name, root / path
        )
        routes = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, routes)
        spec.loader.exec_module(routes)
    monkeypatch.setattr(routes, "database", session)
    app = Flask(__name__)
    Api(app).add_namespace(routes.api_ns_sports_workflows, path="/api")
    client = app.test_client()
    headers = {"X-API-KEY": settings.auth.apikey}
    assert (
        client.post(
            "/api/sports/events/61/automatic", json={"arr_instance_id": 1}
        ).status_code
        == 401
    )
    # An event this owner does not have is NOT FOUND, matching the episodes and
    # movies equivalents. It used to be reported as a malformed request,
    # because every sports resolution helper raised a bare ValueError and every
    # handler mapped ValueError onto 400.
    assert (
        client.post(
            "/api/sports/events/61/automatic",
            json={"arr_instance_id": 2},
            headers=headers,
        ).status_code
        == 404
    )
    response = client.post(
        "/api/sports/events/61/automatic", json={"arr_instance_id": 1}, headers=headers
    )
    assert response.status_code == 202
    job_id = response.json["job_id"]
    job = workflows.jobs_queue.jobs_pending_queue.popleft()
    workflows.jobs_queue.jobs_running_queue.append(job)
    assert workflows.jobs_queue._run_job(job)
    assert (folder / "1/event.en.srt").exists()
    result = client.get(f"/api/sports/jobs/{job_id}?arr_instance_id=1", headers=headers)
    assert result.status_code == 200
    assert result.json["status"] == "completed"
    assert result.json["result"]["data"][0]["status"] == "downloaded"
    assert (
        client.get(
            f"/api/sports/jobs/{job_id}?arr_instance_id=2", headers=headers
        ).status_code
        == 404
    )
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 1).values(enabled=0)
    )
    assert (
        client.get(
            f"/api/sports/jobs/{job_id}?arr_instance_id=1", headers=headers
        ).status_code
        == 400
    )


def test_wanted_no_result_records_failed_attempt_without_cross_owner(workflow_library):
    from app.database import TableArrInstances, TableSportsEvents

    _, _, workflows, _, session, _ = workflow_library
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(options=json.dumps({"sports_settings": {"minimum_score": 100}}))
    )
    if session.get_bind().dialect.name == "postgresql":

        @sa.event.listens_for(session.get_bind(), "before_cursor_execute")
        def short_lock_wait(conn, cursor, statement, parameters, context, executemany):
            cursor.execute("SET lock_timeout = '750ms'")

    result = workflows.wanted_search_missing_subtitles_sports(
        job_id="fixture", arr_instance_id=1
    )
    assert result["data"][0]["status"] == "no_result"
    session.expire_all()
    assert session.get(TableSportsEvents, 61).failedAttempts != "[]"
    assert session.get(TableSportsEvents, 62).failedAttempts == "[]"


def test_upgrade_preserves_replacement_installed_during_provider_work(
    workflow_library, monkeypatch
):
    from app.database import TableHistorySports
    from app.config import settings

    automatic, _, workflows, _, session, folder = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    automatic.search_event(61, 1)
    session.execute(sa.update(TableHistorySports).values(score=1))
    original = automatic._provider_result
    path = folder / "1/event.en.srt"

    def replacement(*args, **kwargs):
        selected = original(*args)
        path.write_text("a newer replacement")
        return selected

    monkeypatch.setattr(automatic, "_provider_result", replacement)
    with pytest.raises(ValueError, match="artifact"):
        workflows.upgrade_sports_subtitles(job_id="fixture", arr_instance_id=1)
    assert path.read_text() == "a newer replacement"
    assert len(session.execute(sa.select(TableHistorySports)).all()) == 1


def test_disabling_owner_removes_pending_and_cancels_only_its_running_jobs(
    workflow_library, monkeypatch
):
    from apscheduler.schedulers.background import BackgroundScheduler
    from sportarr.scheduler import configure_sports_jobs
    from app.database import TableArrInstances
    from app.get_args import args

    _, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(args, "no_signalr", True)
    # configure_sports_jobs is gated on the master toggle, so a job test
    # has to turn it on the way a configured install does.
    from app.config import settings

    monkeypatch.setattr(settings.general, "use_sportarr", True)
    queue = workflows.jobs_queue
    pending = workflows.automatic_search_sports(61, 1)
    sibling = workflows.automatic_search_sports(62, 2)
    running_id = workflows.sports_download_subtitles(51, 1)
    running = queue.jobs_pending_queue.pop()
    assert running.job_id == running_id
    running.status = "running"
    queue.jobs_running_queue.append(running)
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 1).values(enabled=0)
    )
    configure_sports_jobs(BackgroundScheduler(), session)
    assert [job.job_id for job in queue.jobs_pending_queue] == [sibling]
    assert running.cancelled
    assert pending != sibling


def test_automatic_job_counts_publication_when_index_refresh_fails(
    workflow_library, monkeypatch, caplog
):
    from subtitles.indexer import sports as indexer
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, folder = workflow_library
    original = indexer.store_subtitles_sports

    def fail_after_publication(*args, **kwargs):
        if (folder / "1/event.en.srt").exists():
            raise OSError("injected post-publication indexing failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(indexer, "store_subtitles_sports", fail_after_publication)
    monkeypatch.setattr(automatic, "store_subtitles_sports", fail_after_publication)
    result = workflows._run_events([{"id": 61, "arr_instance_id": 1}], "test-job")
    assert result["data"][0]["downloads"] == 1
    assert result["data"][0]["status"] == "published_with_warnings"
    assert (
        "published" in result["message"].lower()
        and "refresh failed" in result["message"].lower()
    )
    assert (folder / "1/event.en.srt").read_bytes()
    assert session.execute(sa.select(TableHistorySports)).scalar_one().event_id == 61
    assert "index refresh failed" in caplog.text


@pytest.mark.parametrize(
    "boundary",
    [
        "automatic_progress",
        "upgrade_next_file",
        "batch_failure_then_cancelled_publication",
    ],
)
def test_completed_publication_survives_batch_cancellation(
    workflow_library, monkeypatch, caplog, boundary
):
    from app.config import settings
    from app.database import TableHistorySports, TableSportsEvents
    from subtitles import processing
    from subtitles.indexer import sports as indexer
    import shutil

    automatic, _, workflows, _, session, folder = workflow_library
    queue = workflows.jobs_queue
    paths = {61: folder / "1/event.en.srt", 62: folder / "1/second.en.srt"}
    if boundary != "automatic_progress":
        shutil.copyfile(folder / "1/event.mkv", folder / "1/second.mkv")
        session.execute(
            sa.update(TableSportsEvents)
            .where(TableSportsEvents.id == 62)
            .values(
                arr_instance_id=1,
                league_id=51,
                sportarrEventId=9,
                file_id=10,
                path="/sports/second.mkv",
            )
        )
    if boundary == "upgrade_next_file":
        monkeypatch.setattr(settings.general, "upgrade_subs", True)
        monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
        automatic.search_event(61, 1)
        automatic.search_event(62, 1)
        session.execute(
            sa.update(TableHistorySports).values(
                score=1, provider="older-provider", subs_id="older-release"
            )
        )
        job_id = workflows.upgrade_sports_subtitles(arr_instance_id=1)
    elif boundary == "batch_failure_then_cancelled_publication":
        job_id = workflows.wanted_search_missing_subtitles_sports(arr_instance_id=1)
    else:
        job_id = workflows.automatic_search_sports(61, 1)
    history_before = {
        row.id: row.to_dict()
        for row in session.execute(sa.select(TableHistorySports)).scalars()
    }
    bytes_before = {
        event: path.read_bytes() for event, path in paths.items() if path.exists()
    }
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    calls, provider_calls, publications, published_bytes, final_reports = (
        [],
        [],
        [],
        {},
        [],
    )
    original_search = workflows.search_event
    original_progress = queue.update_job_progress
    original_provider = automatic._provider_result
    original_save = automatic.save_sports_subtitle
    original_index = indexer.store_subtitles_sports

    def search(event_id, owner, **kwargs):
        calls.append(event_id)
        if boundary == "upgrade_next_file" and len(calls) == 2:
            assert len(publications) == 1
            job.cancelled = True
        if boundary == "batch_failure_then_cancelled_publication" and event_id == 61:
            raise OSError("injected prepublication provider failure")
        return original_search(event_id, owner, **kwargs)

    def progress(*args, **kwargs):
        if boundary == "automatic_progress" and kwargs.get("progress_value") == 1:
            assert len(publications) == 1 and len(history_before) == 0
            job.cancelled = True
        if kwargs.get("progress_message") is not None:
            final_reports.append(kwargs)
        return original_progress(*args, **kwargs)

    def provider(*args, **kwargs):
        assert not job.cancelled, "Provider work continued after cancellation"
        provider_calls.append(True)
        return original_provider(*args, **kwargs)

    def save(video, subtitle, candidate, *args, **kwargs):
        result = original_save(video, subtitle, candidate, *args, **kwargs)
        publications.append(result.publication.copy())
        published_bytes[candidate.context.event_id] = paths[
            candidate.context.event_id
        ].read_bytes()
        return result

    def index(*args, **kwargs):
        assert not job.cancelled, "Index work continued after cancellation"
        return original_index(*args, **kwargs)

    monkeypatch.setattr(workflows, "search_event", search)
    monkeypatch.setattr(queue, "update_job_progress", progress)
    monkeypatch.setattr(automatic, "_provider_result", provider)
    monkeypatch.setattr(automatic, "save_sports_subtitle", save)
    monkeypatch.setattr(automatic, "store_subtitles_sports", index)
    monkeypatch.setattr(indexer, "store_subtitles_sports", index)
    if boundary == "batch_failure_then_cancelled_publication":
        original_process = processing.process_subtitle

        def process(*args, **kwargs):
            assert paths[62].read_bytes()
            job.cancelled = True
            return original_process(*args, **kwargs)

        monkeypatch.setattr(processing, "process_subtitle", process)
    assert queue._run_job(job)
    assert job.status == "completed" and job.cancelled
    assert len(queue.jobs_completed_queue) == 1 and not queue.jobs_failed_queue
    result = job.job_returned_value
    assert result is not None and len(result["data"]) == 1
    projection = workflows.sports_job_status(session, job_id, 1)
    assert projection["cancelled"] and projection["status"] == "completed"
    assert projection["result"]["data"] == result["data"]
    assert projection["message"] == projection["result"]["message"] == result["message"]
    assert workflows.sports_job_status(session, job_id, 2) is None
    assert len(provider_calls) == len(publications) == 1
    assert published_bytes and all(published_bytes.values())
    for event, content in (bytes_before | published_bytes).items():
        assert paths[event].read_bytes() == content
    assert set(folder.glob("*/*.en.srt")) == {
        paths[event] for event in bytes_before | published_bytes
    }
    histories = {
        row.id: row.to_dict()
        for row in session.execute(sa.select(TableHistorySports)).scalars()
    }
    assert all(histories[key] == row for key, row in history_before.items())
    outcome = result["data"][0]
    assert outcome["downloads"] == 1
    final = [
        report for report in final_reports if report.get("progress_value") == "max"
    ]
    assert len(final) == 1 and final[0]["allow_cancelled"] is True
    assert final[0]["progress_message"] == result["message"]
    if boundary == "batch_failure_then_cancelled_publication":
        assert calls == [61, 62] and len(histories) == 0
        assert result["failed_events"] == [61]
        assert "1 other sports searches failed" in result["message"]
        assert outcome["publication"] == publications[0]
        assert outcome["cancelled"] is True
        expected = {
            "published": True,
            "status": "published_with_warnings",
            "processing": "cancelled",
            "artifact": "not_started",
            "history": "not_started",
            "index": "cancelled",
            "refresh_attempts": 0,
            "refresh_queued": False,
            "failed_phase": "processing",
            "cancelled": True,
        }
        assert {key: publications[0][key] for key in expected} == expected
        assert "injected prepublication provider failure" in caplog.text
        assert "processing did not complete" in caplog.text
    else:
        assert outcome["status"] == "downloaded" and not outcome.get("cancelled")
        assert publications[0]["status"] == "published"
        assert publications[0]["history"] == "committed"
        assert publications[0]["index"] == "completed"
        assert len(histories) == len(history_before) + 1
        if boundary == "automatic_progress":
            assert calls == [61]
        else:
            assert set(calls) == {61, 62} and len(calls) == 2
            assert "Checked 1 sports upgrades; 1 published" in result["message"]


@pytest.mark.parametrize("flow", ["automatic", "upgrade"])
def test_batch_cancellation_before_publication_has_no_result(
    workflow_library, monkeypatch, flow
):
    from app.config import settings
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, folder = workflow_library
    if flow == "upgrade":
        monkeypatch.setattr(settings.general, "upgrade_subs", True)
        monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
        automatic.search_event(61, 1)
        session.execute(
            sa.update(TableHistorySports).values(
                score=1, provider="older-provider", subs_id="older-release"
            )
        )
        job_id = workflows.upgrade_sports_subtitles(arr_instance_id=1)
    else:
        job_id = workflows.automatic_search_sports(61, 1)
    history_before = [
        row.to_dict()
        for row in session.execute(sa.select(TableHistorySports)).scalars()
    ]
    files_before = {path: path.read_bytes() for path in folder.glob("*/*.en.srt")}
    queue = workflows.jobs_queue
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    original = workflows.search_event
    reached = []

    def cancel_before_search(*args, **kwargs):
        reached.append(True)
        job.cancelled = True
        return original(*args, **kwargs)

    def provider(*args, **kwargs):
        pytest.fail("Cancelled batch started provider work")

    monkeypatch.setattr(workflows, "search_event", cancel_before_search)
    monkeypatch.setattr(automatic, "_provider_result", provider)
    assert not queue._run_job(job)
    assert reached == [True] and job.cancelled and job.status == "cancelled"
    assert job.job_returned_value is None
    assert workflows.sports_job_status(session, job_id, 1)["result"] is None
    assert {
        path: path.read_bytes() for path in folder.glob("*/*.en.srt")
    } == files_before
    assert [
        row.to_dict()
        for row in session.execute(sa.select(TableHistorySports)).scalars()
    ] == history_before


def test_job_projection_retains_safe_publication_state(workflow_library, monkeypatch):
    _, _, workflows, _, session, _ = workflow_library
    publication = {
        "published": True,
        "status": "published_with_warnings",
        "processing": "completed",
        "artifact": "completed",
        "history": "committed",
        "index": "failed",
        "refresh_attempts": 2,
        "refresh_queued": False,
        "failed_phase": "index",
        "cancelled": False,
        "message": "Subtitle published; index refresh failed.",
    }
    monkeypatch.setattr(
        workflows.jobs_queue,
        "list_jobs_from_queue",
        lambda **kwargs: [
            {
                "module": "sportarr.workflows",
                "func": "automatic_search_sports",
                "kwargs": {"arr_instance_id": 1},
                "status": "completed",
                "progress_message": publication["message"],
                "job_returned_value": {
                    "data": [
                        {
                            "status": "published_with_warnings",
                            "downloads": 1,
                            "cancelled": False,
                            "publication": publication | {"private": "must be dropped"},
                        }
                    ]
                },
            }
        ],
    )
    state = workflows.sports_job_status(session, 1, 1)
    assert state["result"]["data"][0]["publication"] == publication
    assert state["result"]["data"][0]["cancelled"] is False


@pytest.mark.parametrize("phase", ["processing", "index"])
@pytest.mark.parametrize("flow", ["automatic", "upgrade", "replacement"])
def test_real_job_signal_cancellation_keeps_committed_publication(
    workflow_library, monkeypatch, phase, flow
):
    from subtitles import processing
    from subtitles.indexer import sports as indexer
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, folder = workflow_library
    history_before = 0
    if flow != "automatic":
        from app.config import settings

        monkeypatch.setattr(settings.general, "upgrade_subs", True)
        monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
        automatic.search_event(61, 1)
        row = session.execute(sa.select(TableHistorySports)).scalar_one()
        session.execute(
            sa.update(TableHistorySports)
            .where(TableHistorySports.id == row.id)
            .values(score=1, provider="older-provider", subs_id="older-release")
        )
        history_before = 1 if flow == "upgrade" else 2
        job_id = (
            workflows.upgrade_sports_subtitles(arr_instance_id=1)
            if flow == "upgrade"
            else workflows.blacklist_sports_subtitle(row.id, 1)
        )
    else:
        job_id = workflows.automatic_search_sports(61, 1)
    queue = workflows.jobs_queue
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    module = processing if phase == "processing" else indexer
    name = "process_subtitle" if phase == "processing" else "store_subtitles_sports"
    original = getattr(module, name)

    def cancel_after_publication(*args, **kwargs):
        if (
            flow == "replacement"
            and phase == "index"
            and not (folder / "1/event.en.srt").exists()
        ):
            return original(*args, **kwargs)
        assert (folder / "1/event.en.srt").read_bytes()
        job.cancelled = True
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, cancel_after_publication)
    assert queue._run_job(job)
    assert job.cancelled and job.status == "completed"
    assert "published" in job.progress_message.lower()
    result = workflows.sports_job_status(session, job_id, 1)["result"]
    outcome = result["replacement"] if flow == "replacement" else result["data"][0]
    assert outcome["downloads"] == 1 and outcome["cancelled"] is True
    assert outcome["publication"]["published"] is True
    assert outcome["publication"]["index"] == "cancelled"
    assert len(
        session.execute(sa.select(TableHistorySports)).all()
    ) == history_before + (phase == "index")
    assert (folder / "1/event.en.srt").read_bytes()


@pytest.mark.parametrize(
    ("module", "func"),
    [
        ("sportarr.sync.leagues", "update_sports_for_instance"),
        ("sportarr.sync.leagues", "sync_sports_for_instance"),
        ("sportarr.sync.events", "sync_one_league"),
    ],
)
def test_sync_jobs_are_reported_by_the_status_endpoint(
    workflow_library, monkeypatch, module, func
):
    """The sports API queues the library syncs from their own modules and
    returns a job_id the client polls through the same endpoint as the workflow
    jobs. A 404 there is retried once a second forever, so the endpoint has to
    recognise the sync modules rather than only sportarr.workflows."""
    _, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(
        workflows.jobs_queue,
        "list_jobs_from_queue",
        lambda **kwargs: [
            {
                "module": module,
                "func": func,
                "kwargs": {"arr_instance_id": 1},
                "status": "running",
                "progress_message": "Working",
                "job_returned_value": None,
            }
        ],
    )
    state = workflows.sports_job_status(session, 7, 1)
    assert state is not None
    assert state["status"] == "running" and state["message"] == "Working"
    assert state["result"] is None


def test_status_endpoint_rejects_a_function_paired_with_the_wrong_module(
    workflow_library, monkeypatch
):
    """A known function name is not enough on its own: the module is part of the
    identity, so a row pairing a sync function with an unrelated module is not a
    sports job and must not be reported as one."""
    _, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(
        workflows.jobs_queue,
        "list_jobs_from_queue",
        lambda **kwargs: [
            {
                "module": "sportarr.sync.events",
                "func": "update_sports_for_instance",
                "kwargs": {"arr_instance_id": 1},
                "status": "running",
                "progress_message": "Working",
                "job_returned_value": None,
            }
        ],
    )
    assert workflows.sports_job_status(session, 7, 1) is None


def test_cancel_disabled_jobs_cancels_a_queued_sync_job(workflow_library, monkeypatch):
    """Turning the master toggle off, or disabling an instance, has to stop a
    queued sync too. The canceller used the same incomplete job set as the
    status endpoint, so a disabled owner's sync kept running."""
    _, _, workflows, _, _, _ = workflow_library
    removed, cancelled = [], []
    monkeypatch.setattr(
        workflows.jobs_queue,
        "list_jobs_from_queue",
        lambda **kwargs: [
            {
                "module": "sportarr.sync.events",
                "func": "sync_one_league",
                "kwargs": {"league_id": 1, "arr_instance_id": 9},
                "status": "pending",
                "job_id": 41,
            },
            {
                "module": "sportarr.sync.leagues",
                "func": "update_sports_for_instance",
                "kwargs": {"arr_instance_id": 9},
                "status": "running",
                "job_id": 42,
            },
        ],
    )
    monkeypatch.setattr(
        workflows.jobs_queue,
        "remove_job_from_pending_queue",
        lambda job_id: removed.append(job_id),
    )
    monkeypatch.setattr(
        workflows.jobs_queue,
        "cancel_running_job",
        lambda job_id: cancelled.append(job_id),
    )
    workflows.cancel_disabled_jobs(set())
    assert removed == [41] and cancelled == [42]


def test_cancel_disabled_jobs_removes_and_stops_manual_downloads(
    workflow_library, monkeypatch
):
    """A manual download publishes like the other sports jobs, but the
    canceller did not know its module, so a download queued before Sportarr
    was switched off still ran and published afterwards."""
    _, _, workflows, _, _, _ = workflow_library
    removed, cancelled = [], []
    manual = {
        "module": "sportarr.manual_jobs",
        "func": "sports_manually_download_subtitle",
    }
    monkeypatch.setattr(
        workflows.jobs_queue,
        "list_jobs_from_queue",
        lambda **kwargs: [
            manual
            | {
                "kwargs": {"event_id": 61, "arr_instance_id": 9},
                "status": "pending",
                "job_id": 41,
            },
            manual
            | {
                "kwargs": {"event_id": 62, "arr_instance_id": 9},
                "status": "running",
                "job_id": 42,
            },
        ],
    )
    monkeypatch.setattr(
        workflows.jobs_queue,
        "remove_job_from_pending_queue",
        lambda job_id: removed.append(job_id),
    )
    monkeypatch.setattr(
        workflows.jobs_queue,
        "cancel_running_job",
        lambda job_id: cancelled.append(job_id),
    )
    workflows.cancel_disabled_jobs(set())
    assert removed == [41] and cancelled == [42]


def _scheduled_sync_queue(workflow_library, monkeypatch):
    """The real capture and run of the scheduled library sync.

    The sync module and the canceller share the fixture's private queue and
    database, so the enqueue, the owner lookups and the stop all meet in one
    place, the way they do in the running app.
    """
    from sportarr.sync import leagues

    _, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(leagues, "jobs_queue", workflows.jobs_queue)
    monkeypatch.setattr(leagues, "database", session)
    return leagues, workflows, workflows.jobs_queue, session


def _instance_goes_away(session, owner, change):
    from app.database import TableArrInstances

    where = TableArrInstances.id == owner
    if change == "disabled":
        session.execute(sa.update(TableArrInstances).where(where).values(enabled=0))
    else:
        session.execute(sa.delete(TableArrInstances).where(where))


def test_scheduled_sports_sync_is_registered_through_the_jobs_queue(
    workflow_library, monkeypatch
):
    """The scheduled sync ran the whole library sync inside the scheduler
    thread, so it never appeared in System > Jobs and could not be stopped.
    It registers the queueing wrapper and waits for the queued run instead, the
    way the Sonarr and Radarr syncs do."""
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.get_args import args
    from sportarr.scheduler import configure_sports_jobs
    from sportarr.sync import leagues

    _, _, _, _, session, _ = workflow_library
    monkeypatch.setattr(args, "no_signalr", True)
    scheduler = BackgroundScheduler()
    configure_sports_jobs(scheduler, session)
    job = scheduler.get_job("update_sports_1")
    assert job.func is leagues.sync_sports_for_instance
    assert job.kwargs == {"arr_instance_id": 1, "wait_for_completion": True}
    assert job.name == "Sync with Sportarr (1)"


def test_scheduled_sports_sync_queues_one_named_job_and_forwards_the_queued_run(
    workflow_library, monkeypatch
):
    """Without a job_id the wrapper queues itself once, named for its instance,
    and syncs nothing in the calling thread. The queued run carries the job_id
    the queue injects and hands it on, which is what gives the sync its per-job
    stop signal."""
    from app.database import TableArrInstances

    leagues, workflows, queue, session = _scheduled_sync_queue(
        workflow_library, monkeypatch
    )
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(name="Main")
    )
    synced = []
    monkeypatch.setattr(
        leagues,
        "update_sports_for_instance",
        lambda owner, **kwargs: synced.append((owner, kwargs)) or [1, 2, 3],
    )

    leagues.sync_sports_for_instance(1)
    # A second tick while the first run is still queued adds nothing.
    leagues.sync_sports_for_instance(1)
    assert synced == []
    rows = queue.list_jobs_from_queue()
    assert len(rows) == 1
    row = rows[0]
    assert (row["module"], row["func"]) == (
        "sportarr.sync.leagues",
        "sync_sports_for_instance",
    )
    assert row["kwargs"]["arr_instance_id"] == 1
    assert row["status"] == "pending"
    assert row["job_name"] == "Syncing sports library with Sportarr (instance 1)"
    assert row["is_progress"] is True
    assert workflows.is_sports_job(row)

    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job)
    assert synced == [(1, {"job_id": job.job_id})]
    assert job.job_name == "Synced sports library with Sportarr (instance 1)"
    assert job.progress_message == "3 leagues synced"

    leagues.sync_sports_for_instance(2, job_id=77)
    assert synced[-1] == (2, {"job_id": 77})
    assert not queue.jobs_pending_queue


def test_the_queued_sync_counts_its_leagues_and_threads_the_job_id_into_the_event_pass(
    workflow_library, monkeypatch
):
    """The queued run reported no progress and its event pass ran without the
    job id, so the System > Jobs card showed neither a ring nor a live line,
    unlike the Sonarr and Radarr syncs. The queued run now counts its leagues
    up front and hands the job id on. The live stream and the webhook call
    update_sports_for_instance directly with no job, so they report nothing."""
    from sportarr import rootfolder
    from sportarr.sync import events as sync_events_module

    leagues, workflows, queue, session = _scheduled_sync_queue(
        workflow_library, monkeypatch
    )
    recorded = []
    monkeypatch.setattr(rootfolder, "sync_rootfolders", lambda owner, **kwargs: None)
    monkeypatch.setattr(leagues, "sync_leagues", lambda owner, **kwargs: [51, 53])
    monkeypatch.setattr(
        sync_events_module,
        "sync_event_leagues",
        lambda ids, owner, **kwargs: recorded.append(kwargs),
    )

    leagues.sync_sports_for_instance(1)
    rows = queue.list_jobs_from_queue()
    assert len(rows) == 1
    assert rows[0]["is_progress"] is True
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job)
    assert job.progress_max == 2
    assert len(recorded) == 1
    assert recorded[0]["job_id"] == job.job_id

    # The direct path carries no job, so it reports no progress and no id.
    progress = []
    monkeypatch.setattr(
        queue, "update_job_progress", lambda job_id, **kwargs: progress.append(kwargs)
    )
    leagues.update_sports_for_instance(1)
    assert recorded[-1].get("job_id") is None
    assert not progress


@pytest.mark.parametrize(
    "synced_ids, summary", [([2, 4], "2 leagues synced"), ([1], "1 league synced")]
)
def test_a_stop_landing_after_the_last_checkpoint_still_records_the_summary(
    workflow_library, monkeypatch, synced_ids, summary
):
    """A Stop that landed after the sync's last checkpoint must not turn a
    committed sync into "Cancelled by user": the summary is the final
    accounting of work that already happened."""
    leagues, _, queue, session = _scheduled_sync_queue(workflow_library, monkeypatch)

    def committed(owner, **kwargs):
        queue.jobs_running_queue[0].cancelled = True
        return synced_ids

    monkeypatch.setattr(leagues, "update_sports_for_instance", committed)
    leagues.sync_sports_for_instance(1)
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job)
    assert job.progress_message == summary
    assert not job.stopped and job.status == "completed"
    assert list(queue.jobs_completed_queue) == [job]


def test_a_queued_scheduled_sync_is_cancelled_when_the_master_toggle_goes_off(
    workflow_library, monkeypatch
):
    """The master toggle can flip off between a tick's check and this queued
    run, after the setting change swept the pending jobs but before this one
    was swept. The queued run rechecks the toggle, so the sync stops as
    cancelled instead of running a whole library sweep the setting just
    turned off."""
    leagues, workflows, queue, session = _scheduled_sync_queue(
        workflow_library, monkeypatch
    )
    synced = []
    monkeypatch.setattr(
        leagues,
        "update_sports_for_instance",
        lambda owner, **kwargs: synced.append((owner, kwargs)),
    )

    leagues.sync_sports_for_instance(1)
    assert queue.list_jobs_from_queue()
    monkeypatch.setattr(leagues.settings.general, "use_sportarr", False, raising=False)

    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job) is False
    assert job.stopped is True
    assert job.progress_message == "Cancelled by user"
    assert synced == []


@pytest.mark.parametrize("change", ["disabled", "deleted"])
def test_a_queued_scheduled_sync_is_removed_when_its_owner_goes_away(
    workflow_library, monkeypatch, change
):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.get_args import args
    from sportarr.scheduler import configure_sports_jobs

    leagues, _, queue, session = _scheduled_sync_queue(workflow_library, monkeypatch)
    monkeypatch.setattr(args, "no_signalr", True)
    leagues.sync_sports_for_instance(1)
    leagues.sync_sports_for_instance(2)
    _instance_goes_away(session, 1, change)
    configure_sports_jobs(BackgroundScheduler(), session)
    assert [job.kwargs["arr_instance_id"] for job in queue.jobs_pending_queue] == [2]


@pytest.mark.parametrize("change", ["disabled", "deleted"])
def test_a_running_scheduled_sync_stops_when_its_owner_goes_away(
    workflow_library, monkeypatch, change
):
    """A scheduled sync kept going for minutes after its instance was deleted,
    then failed with "Enabled Sportarr instance not found". Queued, the refresh
    that follows the instance change cancels it, and its own job signal stops
    it at the next checkpoint instead of after the whole library."""
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.get_args import args
    from sportarr import rootfolder
    from sportarr.connection import check_cancelled
    from sportarr.scheduler import configure_sports_jobs

    leagues, _, queue, session = _scheduled_sync_queue(workflow_library, monkeypatch)
    monkeypatch.setattr(args, "no_signalr", True)
    reached = []

    def owner_changes_mid_sync(owner, *, cancel, **kwargs):
        _instance_goes_away(session, owner, change)
        configure_sports_jobs(BackgroundScheduler(), session)
        check_cancelled(cancel)
        reached.append("after the checkpoint")

    monkeypatch.setattr(rootfolder, "sync_rootfolders", owner_changes_mid_sync)
    monkeypatch.setattr(
        leagues, "sync_leagues", lambda *a, **k: reached.append("leagues")
    )
    leagues.sync_sports_for_instance(1)
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job) is False
    assert job.cancelled and job.stopped
    assert job.status == "cancelled" and job.progress_message == "Cancelled by user"
    assert reached == []
    assert not queue.jobs_failed_queue


@pytest.mark.parametrize("change", ["disabled", "deleted"])
@pytest.mark.parametrize("moment", ["before the run", "during the run"])
def test_a_scheduled_sync_whose_owner_goes_away_before_the_sweep_ends_cancelled(
    workflow_library, monkeypatch, caplog, change, moment
):
    """The instance refresh stops the event streams before it cancels the
    owner's jobs, and that can take several seconds. A sync that meets the
    missing owner in that window has been stopped by it, so it ends cancelled
    rather than as a failed job with an error traceback. During the run the
    owner is checked the way revalidate does, just after a cached stop check
    that still says enabled."""
    import logging

    from sportarr import rootfolder
    from sportarr.connection import revalidate

    leagues, _, queue, session = _scheduled_sync_queue(workflow_library, monkeypatch)
    reached = []

    def owner_changes_mid_sync(owner, *, cancel, expected_connection, **kwargs):
        if moment == "during the run":
            _instance_goes_away(session, owner, change)
        revalidate(session, owner, expected_connection, cancel)
        reached.append("after the checkpoint")

    monkeypatch.setattr(rootfolder, "sync_rootfolders", owner_changes_mid_sync)
    monkeypatch.setattr(
        leagues, "sync_leagues", lambda *a, **k: reached.append("leagues")
    )
    leagues.sync_sports_for_instance(1)
    if moment == "before the run":
        _instance_goes_away(session, 1, change)
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    with caplog.at_level(logging.ERROR):
        assert queue._run_job(job) is False
    assert job.stopped and job.error is None
    assert job.status == "cancelled" and job.progress_message == "Cancelled by user"
    assert reached == []
    assert not queue.jobs_failed_queue
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_an_unrelated_sync_failure_still_fails_the_scheduled_job(
    workflow_library, monkeypatch
):
    """Only the owner's own stop becomes a cancellation. A sync that fails
    while its owner is still enabled is a real failure and is reported."""
    from sportarr import rootfolder

    leagues, _, queue, session = _scheduled_sync_queue(workflow_library, monkeypatch)

    def malformed(owner, **kwargs):
        raise ValueError("Malformed Sportarr league")

    monkeypatch.setattr(rootfolder, "sync_rootfolders", malformed)
    leagues.sync_sports_for_instance(1)
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    assert queue._run_job(job) is False
    assert not job.stopped and job.status == "failed"
    assert list(queue.jobs_failed_queue) == [job]


@pytest.mark.parametrize("change", ["off", "disabled", "deleted"])
def test_a_scheduled_tick_queues_nothing_for_an_owner_it_no_longer_serves(
    workflow_library, monkeypatch, change
):
    """The refresh sweeps the owner's queued syncs before it drops the
    scheduler entry, so a tick that fires in between must not queue a sync the
    sweep has already passed."""
    from app.config import settings

    leagues, _, queue, session = _scheduled_sync_queue(workflow_library, monkeypatch)
    if change == "off":
        monkeypatch.setattr(settings.general, "use_sportarr", False)
    else:
        _instance_goes_away(session, 1, change)
    assert leagues.sync_sports_for_instance(1) is None
    assert not queue.jobs_pending_queue


@pytest.mark.parametrize(
    "queue_work",
    [
        lambda workflows: workflows.automatic_search_sports(61, 1),
        lambda workflows: workflows.wanted_search_missing_subtitles_sports(
            arr_instance_id=1
        ),
        lambda workflows: workflows.sports_download_subtitles(51, 1),
        lambda workflows: workflows.upgrade_sports_subtitles(arr_instance_id=1),
        lambda workflows: workflows.blacklist_sports_subtitle(1, 1),
    ],
    ids=["automatic", "wanted", "league", "upgrade", "blacklist"],
)
def test_no_sports_search_is_queued_while_sportarr_is_switched_off(
    workflow_library, monkeypatch, queue_work
):
    """The instance row stays enabled when Use Sportarr is turned off, so a
    stale Sports tab or a direct POST still queued searches that reached the
    providers and published."""
    from app.config import settings

    _, _, workflows, _, _, _ = workflow_library
    monkeypatch.setattr(settings.general, "use_sportarr", False)
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    with pytest.raises(ValueError, match="Sportarr is turned off"):
        queue_work(workflows)
    assert not workflows.jobs_queue.jobs_pending_queue


def test_a_stop_after_one_language_published_keeps_that_download(
    workflow_library, monkeypatch
):
    """An event missing two languages published the first, then Stop arrived
    before the second. search_event raised before returning, so the job
    reported no result although the subtitle and its history were committed."""
    from app import database as db
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, folder = workflow_library
    items = json.loads(
        session.execute(sa.select(db.TableLanguagesProfiles.items)).scalar_one()
    )
    session.execute(
        sa.update(db.TableLanguagesProfiles).values(
            items=json.dumps(items + [dict(items[0], id=2, language="fr")])
        )
    )
    db.update_profile_id_list.invalidate()
    job_id = workflows.automatic_search_sports(61, 1)
    queue = workflows.jobs_queue
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    original_save = automatic.save_sports_subtitle

    def save_then_stop(*args, **kwargs):
        saved = original_save(*args, **kwargs)
        job.cancelled = True
        return saved

    monkeypatch.setattr(automatic, "save_sports_subtitle", save_then_stop)
    assert queue._run_job(job)
    assert job.status == "completed" and job.cancelled
    [outcome] = workflows.sports_job_status(session, job_id, 1)["result"]["data"]
    assert outcome["downloads"] == 1 and outcome["cancelled"] is True
    assert (folder / "1/event.en.srt").exists()
    assert len(session.execute(sa.select(TableHistorySports)).all()) == 1


def _record_publications(monkeypatch):
    from media_servers import dispatcher

    published = []
    monkeypatch.setattr(
        dispatcher,
        "notify_subtitle_mutation",
        lambda event: published.append(
            (
                event.media_type,
                event.video_path,
                event.operation,
                event.arr_instance_id,
                event.subtitle_path,
            )
        ),
    )
    return published


def test_a_league_download_publishes_each_subtitle_once(workflow_library, monkeypatch):
    automatic, history, workflows, service, session, folder = workflow_library
    published = _record_publications(monkeypatch)
    workflows.sports_download_subtitles(51, 1, job_id="test")
    assert (folder / "1/event.en.srt").exists()
    assert published == [
        (
            "sports",
            str(folder / "1/event.mkv"),
            "download",
            1,
            str(folder / "1/event.en.srt"),
        ),
    ]


def test_a_single_manual_download_publishes_its_subtitle_once(
    manual_library, monkeypatch
):
    service, session, folder = manual_library
    published = _record_publications(monkeypatch)
    result = service.manual_search_sports(61, "en", arr_instance_id=1)[0]
    service.manual_download_sports(61, result, 1)
    assert (folder / "1/event.en.srt").exists()
    assert published == [
        (
            "sports",
            str(folder / "1/event.mkv"),
            "download",
            1,
            str(folder / "1/event.en.srt"),
        ),
    ]


def test_no_subtitle_change_asks_sportarr_to_rescan_its_library():
    """A subtitle write leaves Sportarr's video inventory unchanged.

    POST /api/library/rescan walks every root folder of the instance. It ran in
    a background thread, so a runtime check could pass before it fired; the
    route and its module are therefore checked for directly.
    """
    from pathlib import Path

    assert importlib.util.find_spec("sportarr.notify") is None
    root = Path(__file__).resolve().parents[2] / "bazarr"
    callers = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "library/rescan" in path.read_text(encoding="utf-8")
    ]
    assert callers == []


# --------------------------------------------------------------------------
# The league-scoped history: the league toolbox opens /history/sports with a
# league id, the request carries it through, and list_records narrows the query
# to that league's events.
# --------------------------------------------------------------------------


def _seed_second_league(session):
    from app.database import TableSportsEvents, TableSportsLeagues, TableHistorySports
    from datetime import datetime

    session.execute(
        sa.insert(TableSportsLeagues).values(
            id=53, arr_instance_id=1, sportarrLeagueId=9, title="Second"
        )
    )
    session.execute(
        sa.insert(TableSportsEvents).values(
            id=63,
            arr_instance_id=1,
            league_id=53,
            sportarrEventId=10,
            file_id=11,
            path="/sports/second.mkv",
            title="Second card",
            file_size=0,
            audio_language="[]",
            subtitles="[]",
            missing_subtitles="[]",
            failedAttempts="[]",
        )
    )
    session.execute(
        sa.insert(TableHistorySports),
        [
            dict(
                id=1,
                arr_instance_id=1,
                league_id=51,
                event_id=61,
                language="en",
                provider="p1",
                action=1,
                timestamp=datetime(2026, 1, 1),
            ),
            dict(
                id=2,
                arr_instance_id=1,
                league_id=53,
                event_id=63,
                language="fr",
                provider="p2",
                action=1,
                timestamp=datetime(2026, 1, 2),
            ),
        ],
    )


def test_history_listing_scopes_to_one_league(indexed_library):
    from sportarr.history import list_records

    session, folder = indexed_library
    _seed_second_league(session)
    rows = list_records(session, "history", arr_instance_id=1, league_id=51, length=100)
    assert rows["total"] == 1
    assert [item["event_id"] for item in rows["data"]] == [61]


def test_sports_history_route_accepts_the_league_filter(indexed_library, monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys
    from types import ModuleType
    from flask import Flask
    from flask_restx import Api
    from app.config import settings

    session, folder = indexed_library
    _seed_second_league(session)
    root = Path(__file__).resolve().parents[2] / "bazarr/api"
    for name in ("_sports_workflows_api", "_sports_workflows_api.sports"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, path in [
        ("utils", "utils.py"),
        ("sports.leagues", "sports/leagues.py"),
        ("sports.workflows", "sports/workflows.py"),
    ]:
        spec = importlib.util.spec_from_file_location(
            "_sports_workflows_api." + name, root / path
        )
        routes = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, routes)
        spec.loader.exec_module(routes)
    monkeypatch.setattr(routes, "database", session)
    app = Flask(__name__)
    Api(app).add_namespace(routes.api_ns_sports_workflows, path="/api")
    client = app.test_client()
    headers = {"X-API-KEY": settings.auth.apikey}
    response = client.get(
        "/api/sports/history?arr_instance_id=1&league_id=51", headers=headers
    )
    assert response.status_code == 200
    assert response.json["total"] == 1
    assert [item["event_id"] for item in response.json["data"]] == [61]


@pytest.mark.parametrize(
    "restriction", ["none", "event", "league", "tag", "sport", "profile", "disabled"]
)
def test_wanted_badge_preserves_eligibility_without_per_event_work(
    workflow_library, monkeypatch, restriction
):
    from app.database import TableSportsEvents, TableSportsLeagues, TableArrInstances

    _, _, workflows, _, session, _ = workflow_library
    options = {
        "only_monitored": True,
        "excluded_tags": ["blocked"],
        "excluded_sports": ["excluded"],
    }
    session.execute(
        sa.update(TableArrInstances).values(
            options=json.dumps({"sports_settings": options})
        )
    )
    session.execute(
        sa.update(TableSportsEvents).values(
            missing_subtitles="['en', 'en:hi', 'en:forced']"
        )
    )
    for index in range(100, 150):
        session.add(
            TableSportsEvents(
                id=index,
                arr_instance_id=1,
                league_id=51,
                sportarrEventId=index,
                file_id=index,
                title="Race",
                path=f"/sports/{index}.mkv",
                monitored="True",
                missing_subtitles="['en', 'en:hi']",
            )
        )
    if restriction == "event":
        session.execute(
            sa.update(TableSportsEvents)
            .where(TableSportsEvents.arr_instance_id == 1)
            .values(monitored="False")
        )
    elif restriction == "league":
        session.execute(
            sa.update(TableSportsLeagues)
            .where(TableSportsLeagues.id == 51)
            .values(monitored="False")
        )
    elif restriction == "tag":
        session.execute(
            sa.update(TableSportsLeagues)
            .where(TableSportsLeagues.id == 51)
            .values(tags="['blocked']")
        )
    elif restriction == "sport":
        session.execute(
            sa.update(TableSportsLeagues)
            .where(TableSportsLeagues.id == 51)
            .values(sport="excluded")
        )
    elif restriction == "profile":
        session.execute(
            sa.update(TableSportsLeagues)
            .where(TableSportsLeagues.id == 51)
            .values(profileId=None)
        )
    elif restriction == "disabled":
        session.execute(
            sa.update(TableArrInstances)
            .where(TableArrInstances.id == 1)
            .values(enabled=0)
        )
    session.commit()
    expected = sum(
        len(row["missing_subtitles"]) for row in workflows.wanted_rows(session)
    )
    assert expected == (106 if restriction == "none" else 3)
    queries = []

    def count_query(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    sa.event.listen(session.get_bind(), "before_cursor_execute", count_query)
    try:
        assert workflows.wanted_badge(session) == expected
    finally:
        sa.event.remove(session.get_bind(), "before_cursor_execute", count_query)
    assert len(queries) <= 3, f"Badge needed {len(queries)} queries for 52 events"
    monkeypatch.setattr(
        workflows,
        "_serialize_event",
        lambda row: pytest.fail("Badge serialized an event"),
    )
    assert workflows.wanted_badge(session) == expected


@pytest.mark.parametrize(
    "missing", ["broken", "'en'", "{'en': 1}", "None", "", "('en',)"]
)
def test_wanted_badge_ignores_malformed_or_nonlist_missing_languages(
    workflow_library, missing
):
    from app.database import TableSportsEvents

    _, _, workflows, _, session, _ = workflow_library
    session.execute(sa.update(TableSportsEvents).values(missing_subtitles=missing))
    session.commit()
    assert workflows.wanted_badge(session) == 0


def test_ineligible_event_does_not_load_its_language_profile(
    workflow_library, monkeypatch
):
    from app.database import TableSportsEvents, TableArrInstances
    from sportarr.identity import resolve_event_in_session

    automatic, _, _, _, session, _ = workflow_library
    session.execute(
        sa.update(TableArrInstances).values(
            options=json.dumps({"sports_settings": {"only_monitored": True}})
        )
    )
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id == 61)
        .values(monitored="False")
    )
    session.commit()
    monkeypatch.setattr(
        automatic,
        "get_profiles_list",
        lambda profile: pytest.fail("Excluded event loaded a profile"),
    )
    assert (
        automatic.eligibility(session, resolve_event_in_session(session, 61, 1))
        == "Event or league is not monitored"
    )


def test_selected_upgrade_filters_reach_the_owned_history_query(
    workflow_library, monkeypatch
):
    import shutil
    from app.config import settings
    from app.database import TableSportsEvents, TableSportsLeagues
    from subtitles import mass_operations

    automatic, _, workflows, _, session, folder = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    session.execute(
        sa.insert(TableSportsLeagues).values(
            id=53,
            arr_instance_id=1,
            sportarrLeagueId=8,
            title="Unselected",
            profileId=1,
        )
    )
    original = session.get(TableSportsEvents, 61).to_dict()
    original.update(
        id=63,
        league_id=53,
        sportarrEventId=10,
        file_id=73,
        path="/sports/alternate.mkv",
        title="Alternate",
    )
    session.execute(sa.insert(TableSportsEvents).values(**original))
    shutil.copyfile(folder / "1/event.mkv", folder / "1/alternate.mkv")
    for event_id, owner in [(61, 1), (62, 2), (63, 1)]:
        assert automatic.search_event(event_id, owner)["downloads"] == 1
    assert {row["event_id"] for row in workflows.upgrade_rows(session)} == {61, 62, 63}
    calls = []

    def record(event_id, owner, **kwargs):
        calls.append((event_id, owner))
        return {"downloads": 0, "status": "empty", "message": "No replacement"}

    monkeypatch.setattr(workflows, "search_event", record)
    monkeypatch.setattr(
        mass_operations, "upgrade_sports_subtitles", workflows.upgrade_sports_subtitles
    )
    result = mass_operations._process_media_action(
        [
            {"type": "sportsLeague", "sportsLeagueId": 51, "arr_instance_id": 1},
            {"type": "sports", "sportsEventId": 61, "arr_instance_id": 1},
            {"type": "sports", "sportsEventId": 62, "arr_instance_id": 1},
        ],
        "upgrade",
        job_id="fixture",
    )
    assert result["errors"] == []
    assert calls == [(61, 1)]
    assert workflows.upgrade_rows(session, 1, event_ids=[], league_ids=[]) == []
    assert workflows.upgrade_rows(session, 1, league_ids=[52]) == []


@pytest.fixture
def existing_translation_source(workflow_library):
    from app import database as db
    from subtitles.indexer.sports import store_subtitles_sports

    automatic, history, workflows, service, session, folder = workflow_library
    items = [
        dict(
            id=index,
            language=language,
            forced="False",
            hi="False",
            audio_exclude="False",
            audio_only_include="False",
            translate_from="fr",
        )
        for index, language in enumerate(("en", "de"), 1)
    ]
    session.execute(
        sa.update(db.TableLanguagesProfiles)
        .where(db.TableLanguagesProfiles.profileId == 1)
        .values(items=json.dumps(items))
    )
    db.update_profile_id_list.invalidate()
    (folder / "1/event.fr.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nUn événement sportif.\n"
    )
    store_subtitles_sports(61, 1)
    yield workflow_library


@pytest.mark.parametrize("language, targets", [("en", ["en"]), (None, ["en", "de"])])
def test_wanted_translates_only_requested_missing_targets_from_the_owned_source(
    existing_translation_source, monkeypatch, language, targets
):
    from subtitles.tools.translate import main

    automatic, _, _, _, _, folder = existing_translation_source
    queued = []

    def queue_translation(**kwargs):
        kwargs["sports_operation"].validate(wanted=True)
        queued.append(
            (kwargs["to_lang"], kwargs["arr_instance_id"], kwargs["source_srt_file"])
        )
        return 73

    from types import SimpleNamespace

    monkeypatch.setattr(
        "subtitles.tools.translate.availability.translation_available",
        lambda *a, **k: SimpleNamespace(available=True, reason=""),
    )
    monkeypatch.setattr(main, "translate_subtitles_file", queue_translation)
    monkeypatch.setattr(
        automatic,
        "_init_pool",
        lambda *args, **kwargs: pytest.fail("Wanted translation searched providers"),
    )

    result = automatic.search_event(61, 1, language=language)

    assert result["downloads"] == len(targets)
    assert queued == [
        (language, 1, str(folder / "1/event.fr.srt")) for language in targets
    ]
    assert not list((folder / "2").glob("*.srt"))


@pytest.mark.parametrize("failure", ["error", "cancelled"])
def test_language_specific_translation_failure_preserves_provider_fallback_and_cancellation(
    existing_translation_source, monkeypatch, failure
):
    from app.jobs_queue import JobCancelled
    from app.database import TableHistorySports
    from subtitles.tools.translate import main

    automatic, _, _, _, session, folder = existing_translation_source
    attempted = []

    def queue_translation(**kwargs):
        attempted.append(kwargs["to_lang"])
        if failure == "cancelled":
            raise JobCancelled("Cancelled fixture translation")
        raise RuntimeError("Unavailable fixture translator")

    from types import SimpleNamespace

    monkeypatch.setattr(
        "subtitles.tools.translate.availability.translation_available",
        lambda *a, **k: SimpleNamespace(available=True, reason=""),
    )
    monkeypatch.setattr(main, "translate_subtitles_file", queue_translation)

    if failure == "cancelled":
        with pytest.raises(JobCancelled):
            automatic.search_event(61, 1, language="en")
        assert not (folder / "1/event.en.srt").exists()
        assert session.execute(sa.select(TableHistorySports)).all() == []
    else:
        result = automatic.search_event(61, 1, language="en")
        assert result["downloads"] == 1
        assert (folder / "1/event.en.srt").exists()
        record = session.execute(sa.select(TableHistorySports)).scalar_one()
        assert (record.arr_instance_id, record.event_id, record.action) == (1, 61, 1)
    assert attempted == ["en"]


def test_a_language_specific_wanted_request_rechecks_missing_and_owner(
    existing_translation_source, monkeypatch
):
    from subtitles.tools.translate import main
    from subtitles.indexer.sports import store_subtitles_sports

    automatic, _, _, _, _, folder = existing_translation_source
    monkeypatch.setattr(
        main,
        "translate_subtitles_file",
        lambda **kwargs: pytest.fail("Unexpected translation"),
    )
    monkeypatch.setattr(
        automatic,
        "_init_pool",
        lambda *args, **kwargs: pytest.fail("Unexpected provider search"),
    )
    with pytest.raises(ValueError):
        automatic.search_event(61, 2, language="en")
    assert automatic.search_event(61, 1, language="fr")["downloads"] == 0
    (folder / "1/event.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nAn existing subtitle.\n"
    )
    store_subtitles_sports(61, 1)
    assert automatic.search_event(61, 1, language="en")["downloads"] == 0


@pytest.mark.parametrize("mode", ["upgrade", "replacement"])
def test_provider_upgrades_and_replacements_do_not_translate_existing_sources(
    existing_translation_source, monkeypatch, mode
):
    from app.config import settings
    from app.database import TableHistorySports
    from subtitles.tools.translate import main
    from sportarr import profile_hooks

    automatic, history, workflows, service, session, _ = existing_translation_source
    # Obtain the initial provider artifact through the real manual publication.
    result = service.manual_search_sports(61, "en", arr_instance_id=1)[0]
    service.manual_download_sports(61, result, 1)
    original = session.execute(sa.select(TableHistorySports)).scalar_one()
    session.execute(sa.update(TableHistorySports).values(score=1))
    monkeypatch.setattr(
        main,
        "translate_subtitles_file",
        lambda **kwargs: pytest.fail("Provider operation queued translation"),
    )
    monkeypatch.setattr(
        profile_hooks,
        "translate_from_existing",
        lambda *args, **kwargs: pytest.fail("Provider operation attempted translation"),
    )
    if mode == "upgrade":
        monkeypatch.setattr(settings.general, "upgrade_subs", True)
        monkeypatch.setattr(settings.general, "upgrade_manual", True)
        monkeypatch.setattr(settings.general, "upgrade_translated", False)
        monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
        result = workflows.upgrade_sports_subtitles(job_id="fixture", arr_instance_id=1)
        assert result["data"][0]["downloads"] == 1
    else:
        result = history.blacklist_history(original.id, 1)
        assert result["file_status"] == "deleted"
        assert result["replacement"]["status"] == "no_result"


@pytest.fixture
def batch_api(monkeypatch):
    """Load the real batch endpoint without registering a second global API."""
    from pathlib import Path
    from types import ModuleType
    import sys

    root = Path(__file__).resolve().parents[2] / "bazarr/api"
    for name in ("_sports_batch_api", "_sports_batch_api.subtitles"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, path in [
        ("utils", "utils.py"),
        ("queued_job", "queued_job.py"),
        ("swaggerui", "swaggerui.py"),
        ("subtitles.batch", "subtitles/batch.py"),
    ]:
        spec = importlib.util.spec_from_file_location(
            "_sports_batch_api." + name, root / path
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("manual", [False, True])
def test_translated_null_score_upgrades_use_zero_baseline_and_keep_owned_selection(
    workflow_library, monkeypatch, manual, batch_api
):
    from app.config import settings
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "upgrade_manual", False)
    monkeypatch.setattr(settings.general, "upgrade_translated", manual)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    for event_id, owner in [(61, 1), (62, 2)]:
        automatic.search_event(event_id, owner)
    session.execute(sa.update(TableHistorySports).values(action=6, score=None))
    batch = batch_api
    monkeypatch.setattr(batch, "database", session)
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    markers = batch.get_upgradable_media_ids()
    assert markers["sportsKeys"] == (
        [
            {"sportsLeagueId": 51, "arr_instance_id": 1},
            {"sportsLeagueId": 52, "arr_instance_id": 2},
        ]
        if manual
        else []
    )
    records = session.execute(sa.select(TableHistorySports)).scalars().all()
    first = next(row for row in records if row.arr_instance_id == 1)
    expected = {row.id for row in records} if manual else set()
    assert (
        workflows.upgradable_history_ids(session, [row.id for row in records])
        == expected
    )
    assert {row["id"] for row in workflows.upgrade_rows(session)} == expected
    selected = workflows.upgrade_rows(session, 1, event_ids=[61, 62], league_ids=[52])
    assert [row["id"] for row in selected] == ([first.id] if manual else [])
    assert workflows.upgrade_rows(session, 1, event_ids=[62], league_ids=[52]) == []
    minimum_scores = []
    real_search = workflows.search_event

    def search_with_score(event_id, owner, **kwargs):
        minimum_scores.append(kwargs["minimum_score"])
        return real_search(event_id, owner, **kwargs)

    monkeypatch.setattr(workflows, "search_event", search_with_score)
    result = workflows.upgrade_sports_subtitles(
        job_id="fixture", arr_instance_id=1, event_ids=[61]
    )
    assert minimum_scores == ([1] if manual else [])
    rows = (
        session.execute(sa.select(TableHistorySports).order_by(TableHistorySports.id))
        .scalars()
        .all()
    )
    assert len(rows) == (3 if manual else 2)
    if manual:
        assert result["data"][0]["downloads"] == 1
        assert (rows[-1].action, rows[-1].upgradedFromId, rows[-1].arr_instance_id) == (
            3,
            first.id,
            1,
        )
        assert rows[-1].score > 0
    assert len([row for row in rows if row.arr_instance_id == 2]) == 1


@pytest.mark.parametrize(
    "change", ["null_download", "ceiling", "embedded", "old", "excluded", "disabled"]
)
def test_translated_upgrade_support_keeps_other_upgrade_exclusions(
    workflow_library, monkeypatch, change
):
    from datetime import datetime, timedelta
    from app.config import settings
    from app.database import TableArrInstances, TableHistorySports

    automatic, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "upgrade_manual", False)
    monkeypatch.setattr(settings.general, "upgrade_translated", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    automatic.search_event(61, 1)
    values = dict(action=6, score=None)
    if change == "null_download":
        values["action"] = 1
    elif change == "ceiling":
        values.update(score=177, score_out_of=180)
    elif change == "embedded":
        values["action"] = 7
    elif change == "old":
        values["timestamp"] = datetime.now() - timedelta(days=31)
    elif change == "excluded":
        session.execute(
            sa.update(TableArrInstances)
            .where(TableArrInstances.id == 1)
            .values(
                options=json.dumps({"sports_settings": {"excluded_tags": ["NoSubs"]}})
            )
        )
        from app.database import TableSportsLeagues

        session.execute(
            sa.update(TableSportsLeagues)
            .where(TableSportsLeagues.id == 51)
            .values(tags="['NoSubs']")
        )
    elif change == "disabled":
        session.execute(
            sa.update(TableArrInstances)
            .where(TableArrInstances.id == 1)
            .values(enabled=0)
        )
    session.execute(sa.update(TableHistorySports).values(**values))
    ids = session.execute(sa.select(TableHistorySports.id)).scalars().all()
    assert workflows.upgradable_history_ids(session, ids) == set()
    assert workflows.upgrade_rows(session) == []


def test_wanted_page_bounds_queries_and_serialization(
    workflow_library, monkeypatch, record_property
):
    from app.database import TableSportsEvents

    _, _, workflows, _, session, _ = workflow_library
    session.execute(
        sa.insert(TableSportsEvents),
        [
            dict(
                id=1000 + i,
                arr_instance_id=1,
                league_id=51,
                sportarrEventId=1000 + i,
                file_id=1000 + i,
                partNumber=0,
                path=f"/sports/{i}.mkv",
                title=str(i),
                monitored="True",
                missing_subtitles="['en', 'hu']",
            )
            for i in range(5200)
        ],
    )
    statements, serialized = [], []

    def count(*args):
        statements.append(args[2])

    original = workflows._serialize_event

    def serialize(row):
        serialized.append(row[0].id)
        return original(row)

    monkeypatch.setattr(workflows, "_serialize_event", serialize)
    sa.event.listen(session.get_bind(), "before_cursor_execute", count)
    try:
        result = workflows.list_wanted(session, 1, start=5100, length=25)
    finally:
        sa.event.remove(session.get_bind(), "before_cursor_execute", count)
    assert result["total"] == 5201
    assert len(result["data"]) == 25
    assert serialized == [row["id"] for row in result["data"]]
    record_property("wanted_5201_events_sql_count", len(statements))
    record_property("wanted_5201_events_serialized", len(serialized))
    assert len(statements) <= 10, len(statements)
    assert [row["id"] for row in result["data"]] == list(range(6099, 6124))


def test_zero_owner_score_reaches_the_actual_search_threshold(
    workflow_library, monkeypatch
):
    from app.database import TableArrInstances
    from sportarr.settings import merge_sports_settings

    automatic, _, _, _, session, _ = workflow_library
    row = session.get(TableArrInstances, 1, populate_existing=True)
    row.options = merge_sports_settings(row.options, {"minimum_score": 0})
    session.flush()
    received = []

    def result(video, languages, pool, minimum, *args, **kwargs):
        received.append(minimum)
        return []

    monkeypatch.setattr(automatic, "_provider_result", result)
    automatic.search_event(61, 1)
    assert received == [0]


def test_wanted_many_leagues_and_escaped_tags_keep_bounded_queries(
    workflow_library, monkeypatch
):
    from app.database import TableSportsEvents, TableSportsLeagues, TableArrInstances
    from app.config import settings

    _, _, workflows, _, session, _ = workflow_library
    blocked = "a'quoted\\tag"
    monkeypatch.setattr(settings.sportarr, "excluded_tags", [blocked])
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(options="{}")
    )
    leagues, events = [], []
    for number in range(5200):
        local = 20000 + number
        leagues.append(
            dict(
                id=local,
                arr_instance_id=1,
                sportarrLeagueId=local,
                title=str(local),
                profileId=1,
                monitored="True",
                tags=repr([blocked if number % 2 else str(local)]),
            )
        )
        events.append(
            dict(
                id=local,
                arr_instance_id=1,
                league_id=local,
                sportarrEventId=local,
                file_id=local,
                path=f"/sports/{local}.mkv",
                title=str(local),
                monitored="True",
                missing_subtitles="['en']",
            )
        )
    session.execute(sa.insert(TableSportsLeagues), leagues)
    session.execute(sa.insert(TableSportsEvents), events)
    calls = []

    def count(conn, cursor, statement, parameters, context, many):
        calls.append((statement, len(parameters)))

    sa.event.listen(session.get_bind(), "before_cursor_execute", count)
    try:
        result = workflows.list_wanted(session, 1, 2580, 25)
    finally:
        sa.event.remove(session.get_bind(), "before_cursor_execute", count)
    assert result["total"] == 2601
    assert len(result["data"]) == 21
    assert all(row["id"] % 2 == 0 for row in result["data"])
    assert len(calls) <= 10
    assert max(parameters for _, parameters in calls) < 100


@pytest.mark.parametrize(
    "kind,args", [("sports", (0,)), ("movie", (0,)), ("series", (None, 0))]
)
def test_explicit_zero_score_keeps_native_and_sports_thresholds(kind, args):
    from subtitles.utils import _get_scores

    assert _get_scores(kind, *args)[0] == 0
    assert _get_scores(kind)[0] > 0


@pytest.mark.parametrize("later_action,later_score", [(7, None), (6, 177), (1, None)])
def test_sports_upgrade_marker_uses_the_latest_history_row_including_ties(
    workflow_library, monkeypatch, later_action, later_score, batch_api
):
    from datetime import datetime
    from app.config import settings
    from app.database import TableHistorySports

    batch = batch_api

    _, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(batch, "database", session)
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "upgrade_manual", False)
    monkeypatch.setattr(settings.general, "upgrade_translated", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    now = datetime.now()
    for ident, action, score in [(100, 6, None), (101, later_action, later_score)]:
        session.execute(
            sa.insert(TableHistorySports).values(
                id=ident,
                event_id=61,
                league_id=51,
                arr_instance_id=1,
                action=action,
                score=score,
                language="en",
                timestamp=now,
            )
        )
    assert batch.get_upgradable_media_ids()["sportsKeys"] == []
    assert workflows.upgrade_rows(session, 1) == []


@pytest.mark.parametrize(
    "pin_same_path", [True, False], ids=["same-path", "other-path"]
)
def test_sports_score_pin_blocks_only_its_file_until_a_newer_provider_download(
    workflow_library, monkeypatch, pin_same_path
):
    from datetime import datetime, timedelta

    from app.config import settings
    from app.database import TableHistorySports, TableSportsEvents
    from sportarr.library import get_event, list_events
    from subtitles.score_override import set_score_override
    import subtitles.score_override as score_override

    automatic, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(score_override, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "upgrade_manual", True)
    monkeypatch.setattr(settings.general, "upgrade_translated", False)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    automatic.search_event(61, 1)
    candidate = session.execute(sa.select(TableHistorySports)).scalar_one()
    candidate.score = 1
    candidate.timestamp = datetime.now() - timedelta(hours=1)
    session.get(TableSportsEvents, 61).subtitles = str(
        [
            ["en", "/sports/event.en.srt", 100],
            ["en", "/sports/event.alt.en.srt", 100],
        ]
    )
    session.commit()
    pin_path = "/sports/event.en.srt" if pin_same_path else "/sports/event.alt.en.srt"
    set_score_override(session, "sports", 61, pin_path, 0)
    pin = session.execute(
        sa.select(TableHistorySports).where(TableHistorySports.action == 9)
    ).scalar_one()
    expected = set() if pin_same_path else {candidate.id}

    assert workflows.upgradable_history_ids(session, [candidate.id, pin.id]) == expected
    assert {row["id"] for row in workflows.upgrade_rows(session, 1)} == expected
    searches = []

    def search(event_id, owner, **kwargs):
        searches.append(
            (event_id, owner, kwargs["upgraded_from_id"], kwargs["minimum_score"])
        )
        return {"status": "no_result", "downloads": 0, "message": "No replacement"}

    monkeypatch.setattr(workflows, "search_event", search)
    workflows.upgrade_sports_subtitles(job_id="score-pin", arr_instance_id=1)
    assert searches == ([] if pin_same_path else [(61, 1, candidate.id, 2)])

    if pin_same_path:
        replacement = TableHistorySports(
            arr_instance_id=1,
            league_id=51,
            event_id=61,
            language="en",
            action=1,
            provider=candidate.provider,
            score=1,
            score_out_of=180,
            subtitles_path=candidate.subtitles_path,
            video_path=candidate.video_path,
            artifact=candidate.artifact,
            timestamp=pin.timestamp + timedelta(seconds=1),
        )
        session.add(replacement)
        session.commit()
        assert workflows.upgradable_history_ids(
            session, [candidate.id, pin.id, replacement.id]
        ) == {replacement.id}
        assert [row["id"] for row in workflows.upgrade_rows(session, 1)] == [
            replacement.id
        ]
        assert get_event(session, 61, 1).get("manual_subtitle_scores", {}) == {}
        assert (
            list_events(session, 51, 1)["data"][0].get("manual_subtitle_scores", {})
            == {}
        )


@pytest.mark.parametrize(
    "pin", ["destination", "candidate-during-search", "other-file"]
)
def test_sports_upgrade_protects_pins_at_the_actual_publication_path(
    workflow_library, monkeypatch, pin
):
    from datetime import datetime, timedelta

    from app.config import settings
    from app.database import TableHistorySports, TableSportsEvents
    from sportarr.artifacts import capture_artifact
    from sportarr.identity import resolve_event_in_session
    from sportarr.subtitles import candidate_signature
    from subtitles import score_override

    automatic, _, workflows, _, session, folder = workflow_library
    monkeypatch.setattr(score_override, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    assert automatic.search_event(61, 1)["downloads"] == 1
    candidate = session.execute(sa.select(TableHistorySports)).scalar_one()
    destination = folder / "1/event.en.srt"
    previous = destination.with_suffix(".ass")
    destination.rename(previous)
    previous_bytes = previous.read_bytes()
    pinned = folder / "1/event.alt.en.srt" if pin == "other-file" else destination
    pinned.write_text("1\n00:00:00,000 --> 00:00:01,000\nOriginal sidecar\n")
    original = pinned.read_bytes()
    context = resolve_event_in_session(session, 61, 1)
    candidate.subtitles_path = "/sports/event.en.ass"
    candidate.artifact = capture_artifact(
        context, str(previous), candidate_signature(context, session)
    )
    candidate.score = 1
    candidate.timestamp = datetime.now() - timedelta(hours=1)
    listing = str([["en", f"/sports/{item.name}", 100] for item in (previous, pinned)])
    session.get(TableSportsEvents, 61).subtitles = listing
    session.commit()

    def pin_file(subtitles_path):
        score_override.set_score_override(session, "sports", 61, subtitles_path, 0)

    if pin == "candidate-during-search":
        provider_result = automatic._provider_result

        def pin_during_search(*args, **kwargs):
            session.get(TableSportsEvents, 61).subtitles = listing
            pin_file(candidate.subtitles_path)
            return provider_result(*args, **kwargs)

        monkeypatch.setattr(automatic, "_provider_result", pin_during_search)
    else:
        pin_file(f"/sports/{pinned.name}")

    result = workflows.upgrade_sports_subtitles(
        job_id="score-pin-publication", arr_instance_id=1
    )
    assert pinned.read_bytes() == original
    assert [item["downloads"] for item in result["data"]] == [int(pin == "other-file")]
    if pin == "other-file":
        assert not previous.exists()
    else:
        assert previous.read_bytes() == previous_bytes


def test_postgresql_upgrade_cannot_miss_a_pin_committed_after_its_snapshot(
    workflow_library, monkeypatch
):
    from sqlalchemy.orm import Session

    from app.config import settings
    from app.database import TableHistorySports
    from subtitles import score_override

    automatic, _, workflows, _, session, folder = workflow_library
    engine = session.get_bind()
    if engine.dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL snapshot isolation")
    monkeypatch.setattr(score_override, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    assert automatic.search_event(61, 1)["downloads"] == 1
    session.execute(sa.update(TableHistorySports).values(score=1))
    session.commit()
    destination = folder / "1/event.en.srt"
    original = destination.read_bytes()
    snapshots = []

    def commit_pin_between_snapshot_and_lock(
        connection, cursor, statement, params, context, many
    ):
        if not snapshots and statement.startswith("LOCK TABLE arr_instances,"):
            cursor.execute("SELECT pg_current_snapshot()")
            snapshots.append(cursor.fetchone()[0])
            with Session(engine) as writer:
                score_override.set_score_override(
                    writer, "sports", 61, "/sports/event.en.srt", 0, 1
                )

    sa.event.listen(
        engine, "before_cursor_execute", commit_pin_between_snapshot_and_lock
    )
    try:
        result = workflows.upgrade_sports_subtitles(
            job_id="score-pin-race", arr_instance_id=1
        )
    finally:
        sa.event.remove(
            engine, "before_cursor_execute", commit_pin_between_snapshot_and_lock
        )

    assert len(snapshots) == 1
    assert result["data"][0]["status"] == "skipped"
    assert result["data"][0]["downloads"] == 0
    assert destination.read_bytes() == original
    assert session.execute(
        sa.select(TableHistorySports.action).order_by(TableHistorySports.id)
    ).scalars().all() == [1, 9]


@pytest.mark.parametrize(
    "windows_source", [False, True], ids=["local", "windows-mapping"]
)
def test_a_same_path_file_id_renumber_keeps_the_indexed_sidecar_score_and_upload_origin(
    workflow_library,
    monkeypatch,
    windows_source,
):
    from app.config import settings
    from app.database import (
        TableArrInstances,
        TableHistorySports,
        TableSportsEvents,
        TableSportsFileIndex,
    )
    from sportarr.identity import resolve_event_in_session
    from sportarr.library import get_event
    from sportarr.profile_hooks import _source_score_below_threshold
    from sportarr.sync import events as sync
    from subtitles.indexer.sports import store_subtitles_sports
    from subtitles import score_override
    from test_sportarr_events import event, file, remote

    _, _, _, _, session, folder = workflow_library
    monkeypatch.setattr(score_override, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(settings.translator, "min_source_score", 90)
    path = "/sports/event.en.srt"
    source = folder / "1/event.en.srt"
    video = source.with_name("event.mkv")
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nA surviving subtitle\n")
    if windows_source:
        session.execute(
            sa.update(TableArrInstances)
            .where(TableArrInstances.id == 1)
            .values(
                path_mappings=json.dumps([["D:/Sports", str(source.parent)]]),
            )
        )
        session.execute(
            sa.update(TableSportsEvents)
            .where(TableSportsEvents.id == 61)
            .values(
                path=r"D:\Sports\event.mkv",
            )
        )
        path = "D:/Sports/event.en.srt"
    original = resolve_event_in_session(session, 61, 1)
    recording = file(
        original.file_id, filePath=original.original_path, size=video.stat().st_size
    )
    remote(monkeypatch, sync, [event([recording])])
    assert sync.sync_events(51, 1) == [61]
    stamp = session.get(TableSportsFileIndex, 61, populate_existing=True).stamp
    assert stamp
    store_subtitles_sports(61, 1)
    session.execute(
        sa.insert(TableHistorySports).values(
            event_id=61,
            league_id=51,
            arr_instance_id=1,
            action=4,
            language="en",
            subtitles_path=path,
            video_path=original.original_path.replace("\\", "/"),
        )
    )
    score_override.set_score_override(session, "sports", 61, path, 0, 1)
    history = (
        session.execute(sa.select(TableHistorySports).order_by(TableHistorySports.id))
        .scalars()
        .all()
    )
    before = [row.to_dict() for row in history]

    remote(monkeypatch, sync, [event([recording | {"id": 10}])])
    assert sync.sync_events(51, 1) == [61]

    current = resolve_event_in_session(session, 61, 1)
    assert current.file_id == 10 and current.original_path == original.original_path
    assert session.get(TableSportsFileIndex, 61, populate_existing=True).stamp == stamp
    assert get_event(session, 61, 1)["manual_subtitle_scores"] == {path: 0}
    assert _source_score_below_threshold(current, "en", str(source)) is False
    session.expire_all()
    assert [row.to_dict() for row in history] == before


def test_an_older_history_row_is_not_flagged_upgradable(workflow_library, monkeypatch):
    """The flag has to agree with the run, or it promises an upgrade forever.

    upgrade_rows() walks history newest-first and marks each
    (owner, event, language) seen BEFORE it applies any eligibility filter, so
    an older row is never reached. The page flag evaluated each requested row on
    its own, so a superseded low-score row kept an upgrade indicator that no
    upgrade run would ever act on.
    """
    import datetime

    from app.config import settings
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "upgrade_manual", True)
    monkeypatch.setattr(settings.general, "upgrade_translated", False)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    automatic.search_event(61, 1)
    older = session.execute(sa.select(TableHistorySports)).scalars().one()
    assert workflows.upgradable_history_ids(session, [older.id]) == {older.id}

    # The same subtitle, downloaded again at a better score: this is the row
    # the upgrade run sees, and it is already good enough to leave alone.
    session.execute(
        sa.insert(TableHistorySports).values(
            action=older.action,
            arr_instance_id=older.arr_instance_id,
            league_id=older.league_id,
            event_id=older.event_id,
            language=older.language,
            provider=older.provider,
            score=(older.score_out_of or 180),
            score_out_of=older.score_out_of,
            description=older.description,
            subtitles_path=older.subtitles_path,
            video_path=older.video_path,
            artifact=older.artifact,
            timestamp=(older.timestamp or datetime.datetime.now())
            + datetime.timedelta(hours=1),
        )
    )
    session.commit()
    newer = (
        session.execute(
            sa.select(TableHistorySports).order_by(TableHistorySports.id.desc())
        )
        .scalars()
        .first()
    )

    assert workflows.upgradable_history_ids(session, [older.id, newer.id]) == set()
    assert [row["id"] for row in workflows.upgrade_rows(session)] == []


def test_ai_sports_upgrade_candidates_ignore_score_ceiling_only_for_valid_penalty(
    workflow_library, monkeypatch
):
    from datetime import datetime, timedelta

    from app import database as db
    from app.config import settings
    from app.database import TableHistorySports, TableLanguagesProfiles

    automatic, _, workflows, _, session, _ = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    assert automatic.search_event(61, 1)["downloads"] == 1
    original = session.execute(sa.select(TableHistorySports)).scalar_one()

    languages = ["en", "de", "fr", "pb", "zh", "zt"]
    session.execute(
        sa.update(TableLanguagesProfiles)
        .where(TableLanguagesProfiles.profileId == 1)
        .values(
            items=json.dumps(
                [
                    {
                        "id": index,
                        "language": language,
                        "forced": "False",
                        "hi": "False",
                        "audio_exclude": "False",
                        "audio_only_include": "False",
                    }
                    for index, language in enumerate(languages, 1)
                ]
            )
        )
    )
    db.update_profile_id_list.invalidate()

    cases = [
        ("en", 179, True, datetime.now()),
        ("de", 180, True, datetime.now()),
        ("fr", 222, True, datetime.now()),
        ("pb", 179, False, datetime.now()),
        ("zh", 179, None, datetime.now()),
        ("zt", 176, False, datetime.now()),
        ("en:hi", 176, None, datetime.now()),
        ("fr:hi", 222, True, datetime.now() - timedelta(days=31)),
        ("de:hi", 176, True, datetime.now()),
        ("pb:hi", 177, True, datetime.now()),
    ]
    values = original.to_dict()
    values.pop("id")
    history_rows = []
    for language, score, ai_translated, timestamp in cases:
        row_values = values | {
            "language": language,
            "score": score,
            "score_out_of": 180,
            "ai_translated": ai_translated,
            "timestamp": timestamp,
        }
        if language == original.language:
            session.execute(
                sa.update(TableHistorySports)
                .where(TableHistorySports.id == original.id)
                .values(**row_values)
            )
            history_rows.append(original)
        else:
            history_rows.append(TableHistorySports(**row_values))
    session.add_all([row for row in history_rows if row.id is None])
    session.flush()
    ids = {row.id for row in history_rows}
    expected = {
        row.id
        for row, (_, score, ai_translated, timestamp) in zip(history_rows, cases)
        if timestamp > datetime.now() - timedelta(days=30)
        and (score < 177 or ai_translated is True)
    }
    assert expected == {history_rows[index].id for index in (0, 1, 2, 5, 6, 8, 9)}

    for penalty in (1, 100):
        monkeypatch.setattr(
            settings.general, "ai_translated_score_penalty", penalty, raising=False
        )
        assert workflows.upgradable_history_ids(session, ids) == expected
        assert {row["id"] for row in workflows.upgrade_rows(session)} == expected

    legacy = {history_rows[index].id for index in (5, 6, 8)}
    for penalty in (0, None, True, "10", -1, 101):
        monkeypatch.setattr(
            settings.general, "ai_translated_score_penalty", penalty, raising=False
        )
        assert workflows.upgradable_history_ids(session, ids) == legacy
        assert {row["id"] for row in workflows.upgrade_rows(session)} == legacy

    monkeypatch.delattr(settings.general, "ai_translated_score_penalty", raising=False)
    assert workflows.upgradable_history_ids(session, ids) == legacy
    assert {row["id"] for row in workflows.upgrade_rows(session)} == legacy


@pytest.mark.parametrize("penalty,marked", [(10, True), (0, False)])
def test_sports_upgrade_marker_includes_a_high_score_ai_row_like_the_job(
    workflow_library, monkeypatch, batch_api, penalty, marked
):
    """With a valid AI penalty the upgrade job takes an AI translated provider
    row whatever its score, so the league has to carry the marker too."""
    from app.config import settings
    from app.database import TableHistorySports

    automatic, _, workflows, _, session, _ = workflow_library
    batch = batch_api
    monkeypatch.setattr(batch, "database", session)
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    monkeypatch.setattr(
        settings.general, "ai_translated_score_penalty", penalty, raising=False
    )
    assert automatic.search_event(61, 1)["downloads"] == 1
    session.execute(
        sa.update(TableHistorySports).values(
            score=179, score_out_of=180, ai_translated=True
        )
    )
    session.flush()

    job_rows = [row["id"] for row in workflows.upgrade_rows(session, 1)]
    assert bool(job_rows) is marked
    keys = batch.get_upgradable_media_ids()["sportsKeys"]
    assert keys == ([{"sportsLeagueId": 51, "arr_instance_id": 1}] if marked else [])


def test_sportarr_ai_upgrade_requires_human_result_to_beat_hash_inflated_score(
    workflow_library, monkeypatch
):
    from app.config import settings
    from app.database import TableHistorySports

    automatic, _, workflows, service, session, folder = workflow_library
    monkeypatch.setattr(settings.general, "upgrade_subs", True)
    monkeypatch.setattr(settings.general, "upgrade_manual", True)
    monkeypatch.setattr(settings.general, "upgrade_translated", False)
    monkeypatch.setattr(settings.general, "days_to_upgrade_subs", 30)
    monkeypatch.setattr(
        settings.general, "ai_translated_score_penalty", 1, raising=False
    )

    candidate = service.manual_search_sports(61, "en", arr_instance_id=1)[0]
    service.manual_download_sports(61, candidate, arr_instance_id=1)
    original = session.execute(sa.select(TableHistorySports)).scalar_one()
    hash_inflated_score = 222
    session.execute(
        sa.update(TableHistorySports)
        .where(TableHistorySports.id == original.id)
        .values(score=hash_inflated_score, score_out_of=180, ai_translated=True)
    )
    session.expire_all()
    original = session.get(TableHistorySports, original.id)
    original_file = (folder / "1/event.en.srt").read_bytes()

    real_provider_result = automatic._provider_result
    replacement_score = {"value": hash_inflated_score}

    def provider_result(
        video, languages, pool, minimum, profile, cancel, candidate_sink=None
    ):
        selected = real_provider_result(
            video, languages, pool, 0, profile, cancel, candidate_sink
        )
        if not selected:
            return []
        selected[0].score = replacement_score["value"]
        return selected if replacement_score["value"] >= minimum else []

    monkeypatch.setattr(automatic, "_provider_result", provider_result)

    tied = workflows.upgrade_sports_subtitles(job_id="sportarr-tie", arr_instance_id=1)
    assert tied["data"][0]["downloads"] == 0
    session.expire_all()
    rows = session.execute(sa.select(TableHistorySports)).scalars().all()
    assert len(rows) == 1
    assert rows[0].score == hash_inflated_score
    assert rows[0].ai_translated is True
    assert (folder / "1/event.en.srt").read_bytes() == original_file

    replacement_score["value"] = hash_inflated_score + 1
    beaten = workflows.upgrade_sports_subtitles(
        job_id="sportarr-beat", arr_instance_id=1
    )
    assert beaten["data"][0]["downloads"] == 1
    session.expire_all()
    rows = (
        session.execute(sa.select(TableHistorySports).order_by(TableHistorySports.id))
        .scalars()
        .all()
    )
    assert len(rows) == 2
    assert rows[-1].action == 3
    assert rows[-1].upgradedFromId == rows[0].id
    assert rows[-1].score == hash_inflated_score + 1


@pytest.mark.parametrize("shape", ["three", "four"])
def test_the_cutoff_recheck_reads_every_stored_entry_shape(
    workflow_library, monkeypatch, shape
):
    """The recheck before each language reads the stored column, not the list
    the indexer returned, so whatever another writer stored reaches it."""
    from app.database import TableSportsEvents
    from test_sportarr_indexer import STORED_ENTRIES

    automatic, _, _, _, session, folder = workflow_library
    stored = [entry for entry in STORED_ENTRIES[shape] if entry[1] is None]
    real_index = automatic.store_subtitles_sports

    def index_then_store(event_id, arr_instance_id=None, **kwargs):
        indexed = real_index(event_id, arr_instance_id, **kwargs)
        session.execute(
            sa.update(TableSportsEvents)
            .where(TableSportsEvents.id == event_id)
            .values(subtitles=str(indexed + stored))
        )
        return indexed

    monkeypatch.setattr(automatic, "store_subtitles_sports", index_then_store)

    result = automatic.search_event(61, 1)

    assert result["status"] == "downloaded"
    assert (folder / "1/event.en.srt").exists()


@pytest.fixture(autouse=True)
def _seed_sportarr_bootstrap_admin(monkeypatch):
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch)
