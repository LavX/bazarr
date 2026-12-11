"""The legacy handoff against synthetic sidecar routes and a private database."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import requests
from flask import Flask, abort, request
from sqlalchemy.orm import scoped_session, sessionmaker
from urllib3.exceptions import MaxRetryError, NewConnectionError

from app.database import TableTranslatorLegacyMigration
from media_source_helpers import backend as db_backend  # noqa: F401
from media_source_helpers import make_engine
from subtitles.tools.translate.runtime import gate

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def sidecar(monkeypatch):
    release_status = Event()
    fake = SimpleNamespace(
        jobs={},
        calls=[],
        available=True,
        status=200,
        error=None,
        token=None,
        url="http://sidecar.invalid",
        on_delete=lambda _job_id: None,
        redirect=None,
        version="2.1.1",
        on_probe=lambda: None,
        status_blocked=False,
        invalid_counts=False,
        only_queued=True,
    )
    app = Flask(__name__)
    app.testing = True

    @app.before_request
    def authenticate():
        if request.path.startswith("/api/v1/") and fake.token is not None:
            if request.headers.get("X-Auth-Token") != fake.token:
                abort(401)
        if fake.status != 200:
            headers = {"Location": fake.redirect} if fake.redirect else {}
            return {"secret": "never-log-this-response"}, fake.status, headers

    def queue_counts(rows):
        return {
            state: sum(row["status"] == state for row in rows)
            for state in ("queued", "processing")
        }

    @app.get("/api/v1/config")
    def config():
        fake.on_probe()
        counts = (
            {"queued": 0} if fake.invalid_counts else queue_counts(fake.jobs.values())
        )
        return {"queueStatus": counts}

    @app.get("/api/v1/status")
    def status():
        if fake.status_blocked:
            # The handler can be waiting on provider model listing while other routes respond.
            release_status.wait()
        return {
            "service": "ai-subtitle-translator",
            "version": fake.version,
            "queue": queue_counts(fake.jobs.values()),
        }

    @app.get("/openapi.json")
    def openapi():
        params = [
            {
                "name": "onlyQueued",
                "in": "query",
                "schema": {"type": "boolean", "default": False},
            }
        ]
        return {
            "info": {"title": "AI Subtitle Translator", "version": fake.version},
            "paths": {
                "/api/v1/jobs/{job_id}": {
                    "delete": {"parameters": params if fake.only_queued else []}
                }
            },
        }

    @app.get("/api/v1/jobs")
    def list_jobs():
        rows = [row for row in fake.jobs.values() if "_ui_owner" not in row]
        matching = [
            row for row in rows if request.args.get("status") in (None, row["status"])
        ]
        matching.sort(key=lambda row: row["createdAt"], reverse=True)
        return {
            "jobs": matching[: int(request.args["limit"])],
            "total": len(rows),
            **queue_counts(rows),
        }

    @app.delete("/api/v1/jobs/<job_id>")
    def cancel_or_delete(job_id):
        fake.on_delete(job_id)
        row = fake.jobs.get(job_id)
        if row is None or "_ui_owner" in row:
            abort(404)
        only_queued = fake.only_queued and request.args.get("onlyQueued") == "true"
        if row["status"] == "queued":
            row["status"] = "cancelled"
        elif not only_queued:
            if row["status"] == "processing":
                if fake.version == "2.1.1":
                    row["cancel_requested"] = True
                    return {"jobId": job_id, "status": "cancelling"}
            else:
                del fake.jobs[job_id]
                return {"jobId": job_id, "status": "deleted"}
        return {"jobId": job_id, "status": row["status"]}

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **_kwargs):
            path = urlsplit(request.url)
            assert path.hostname == "sidecar.invalid"
            fake.calls.append(
                (request.method, path.path.rsplit("/", 1)[-1], parse_qs(path.query))
            )
            if not fake.available:
                reason = NewConnectionError(None, "never-log-this-response")
                raise requests.ConnectionError(MaxRetryError(None, request.url, reason))
            if fake.error:
                raise fake.error
            reply = app.test_client().open(
                path.path,
                method=request.method,
                query_string=path.query,
                headers=dict(request.headers),
            )
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.status_code = reply.status_code
            response.headers.update(reply.headers)
            response.raw = BytesIO(reply.data)
            response.raw.release_conn = lambda: None
            return response

        def close(self):
            pass

    # Keep the real request preparation, auth and redirect handling, with no sockets.
    monkeypatch.setattr(
        "provider_hub.endpoints._tracking_adapter", lambda _tracker: Adapter()
    )
    yield fake
    release_status.set()


def add_job(fake, status, seconds=-1, *, ui=False):
    job_id = str(uuid4())
    fake.jobs[job_id] = {
        "jobId": job_id,
        "status": status,
        "createdAt": (START + timedelta(seconds=seconds)).isoformat(),
    }
    if ui:
        fake.jobs[job_id]["_ui_owner"] = "another-user"
    return job_id


@pytest.fixture
def drain_db(db_backend, tmp_path):  # noqa: F811
    engine, cleanup = make_engine(db_backend, tmp_path)
    TableTranslatorLegacyMigration.__table__.create(engine)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    try:
        yield session
    finally:
        session.remove()
        cleanup()


@pytest.mark.parametrize(
    "kind", ["openrouter", "gemini", "google_translate", "lingarr", "", "unknown"]
)
def test_initial_unreachability_by_legacy_type(drain_db, sidecar, kind):
    from subtitles.tools.translate.runtime.legacy_drain import LegacyDrain

    holds = gate.GateHolds()
    sidecar.available = False
    section = SimpleNamespace(
        translator_type=kind, openrouter_url=sidecar.url, openrouter_encryption_key=""
    )
    controller = LegacyDrain(drain_db, section, holds=holds, clock=lambda: START)
    controller.begin()
    assert holds.paused(99, "ai_translator")
    assert controller.check() is None
    assert holds.paused(99, "ai_translator") == (kind == "openrouter")
    assert holds.paused(99, "google_translate") is False


def make_drain(
    session,
    sidecar,
    kind="openrouter",
    *,
    holds=None,
    clock=lambda: START,
    monotonic=lambda: 0,
    enabled=lambda: True,
    encryption="",
):
    from subtitles.tools.translate.runtime.legacy_drain import LegacyDrain

    holds = holds or gate.GateHolds()
    section = SimpleNamespace(
        translator_type=kind,
        openrouter_url=sidecar.url,
        openrouter_encryption_key=encryption,
    )
    controller = LegacyDrain(
        session, section, holds=holds, clock=clock, monotonic=monotonic, enabled=enabled
    )
    controller.begin()
    return controller, holds


def deletes(sidecar):
    return {job: params for method, job, params in sidecar.calls if method == "DELETE"}


@pytest.mark.parametrize("version", ["2.0.0", "2.1.0", "2.1.1"])
def test_only_queued_api_jobs_strictly_before_durable_cutoff_are_cancelled(
    drain_db, sidecar, version
):
    from subtitles.tools.translate.services.auth import get_translator_auth_headers

    sidecar.version = version
    encryption = uuid4().hex + uuid4().hex
    sidecar.token = get_translator_auth_headers(encryption)["X-Auth-Token"]
    sidecar.status_blocked = version == "2.1.1"

    running = add_job(sidecar, "processing")
    queued = add_job(sidecar, "queued")
    finishing = add_job(sidecar, "queued")
    partially_finished = add_job(sidecar, "queued")
    starting = add_job(sidecar, "queued")
    finished = add_job(sidecar, "completed")
    same_time = add_job(sidecar, "queued", 0)
    newer = add_job(sidecar, "queued", 1)
    no_time = add_job(sidecar, "queued")
    sidecar.jobs[no_time]["createdAt"] = "invalid"
    raced = {
        finishing: "completed",
        partially_finished: "partial",
        starting: "processing",
    }

    def advance_before_delete(job):
        if job in raced:
            sidecar.jobs[job].update(status=raced[job], result="keep this subtitle")

    sidecar.on_delete = advance_before_delete

    drain, holds = make_drain(drain_db, sidecar, encryption=encryption)
    assert drain.check() == 5
    assert deletes(sidecar) == {
        job: {"onlyQueued": ["true"]} for job in (queued, *raced)
    }
    assert sidecar.jobs[queued]["status"] == "cancelled"
    for job, state in raced.items():
        assert sidecar.jobs[job]["status"] == state
        assert sidecar.jobs[job]["result"] == "keep this subtitle"
    assert not sidecar.jobs[starting].get("cancel_requested")
    assert sidecar.jobs[finished]["status"] == "completed"
    assert sidecar.jobs[running]["status"] == "processing"
    assert holds.paused(100, "ai_translator")
    assert drain.notice()
    drain_db.remove()
    rebooted, holds = make_drain(
        drain_db,
        sidecar,
        clock=lambda: START + timedelta(hours=3),
        encryption=encryption,
    )
    assert rebooted.check() == 5
    assert len([call for call in sidecar.calls if call[0] == "DELETE"]) == 4
    assert holds.paused(100, "ai_translator")
    for item in (running, starting, same_time, newer, no_time):
        sidecar.jobs[item]["status"] = "completed"
    assert rebooted.check() is None
    assert rebooted.notice() is None
    assert not holds.paused(100, "ai_translator")


def test_ui_jobs_hold_admission_without_attempting_to_cancel_another_users_work(
    drain_db, sidecar
):
    ui_job = add_job(sidecar, "queued", ui=True)
    api_job = add_job(sidecar, "queued")
    drain, holds = make_drain(drain_db, sidecar)
    assert drain.check() == 5
    assert holds.paused(100, "ai_translator")
    assert deletes(sidecar) == {api_job: {"onlyQueued": ["true"]}}
    assert sidecar.jobs[api_job]["status"] == "cancelled"
    assert sidecar.jobs[ui_job]["status"] == "queued"
    sidecar.jobs[ui_job]["status"] = "processing"
    assert not drain.confirm(drain.notice())
    assert holds.paused(100, "ai_translator")
    sidecar.jobs[ui_job]["status"] = "completed"
    drain.check()
    assert not holds.paused(100, "ai_translator")


@pytest.mark.parametrize(
    ("version", "only_queued"), [("1.2.0", False), ("2.9.9", True), ("2.0.0", False)]
)
def test_unverified_queued_only_cancellation_is_left_alone(
    drain_db, sidecar, version, only_queued
):
    sidecar.version, sidecar.only_queued = version, only_queued
    queued = add_job(sidecar, "queued")
    drain, holds = make_drain(drain_db, sidecar)
    assert drain.check() == 5
    assert deletes(sidecar) == {}
    assert sidecar.jobs[queued]["status"] == "queued"
    assert holds.paused(100, "ai_translator")


def test_non_sidecar_user_watches_after_idle_and_after_prior_running(drain_db, sidecar):
    drain, holds = make_drain(drain_db, sidecar, "gemini")
    assert drain.check() is None
    assert not holds.paused(51, "ai_translator")
    job = add_job(sidecar, "processing")
    assert drain.check() == 5
    assert holds.paused(51, "ai_translator")
    notice = drain.notice()
    sidecar.available = False
    assert drain.check() is None
    assert drain.notice() == notice
    drain_db.remove()
    rebooted, holds = make_drain(drain_db, sidecar, "gemini")
    assert rebooted.check() is None
    assert rebooted.notice() == notice
    assert holds.paused(51, "ai_translator")
    sidecar.available = True
    sidecar.jobs[job]["status"] = "completed"
    rebooted.check()
    assert not holds.paused(51, "ai_translator")


def test_fast_drain_stops_at_ten_minutes_with_a_stubborn_job(drain_db, sidecar):
    job = add_job(sidecar, "processing")
    now = 0
    drain, holds = make_drain(drain_db, sidecar, monotonic=lambda: now)
    assert drain.check() == 5
    for now in range(5, 595, 5):
        assert drain.check() == 5
        assert holds.paused(55, "ai_translator")
    now = 595
    assert drain.check() is None
    assert holds.paused(55, "ai_translator")
    assert deletes(sidecar) == {}
    now += 300
    sidecar.jobs[job]["status"] = "completed"
    assert drain.check() is None
    assert not holds.paused(55, "ai_translator")


def test_confirmation_survives_off_boot_and_on_boot_until_sidecar_returns(
    drain_db, sidecar
):
    sidecar.available = False
    drain, holds = make_drain(drain_db, sidecar)
    drain.check()
    notice = drain.notice()
    assert not drain.confirm("stale")
    assert drain.confirm(notice)
    assert not holds.paused(2, "ai_translator")
    assert not drain.confirm(notice)

    drain_db.remove()
    off, _ = make_drain(drain_db, sidecar, enabled=lambda: False)
    calls = len(sidecar.calls)
    assert off.check() is None
    assert off.notice() is None
    assert not off.confirm(notice)
    assert len(sidecar.calls) == calls

    rebooted, holds = make_drain(drain_db, sidecar)
    assert holds.paused(2, "ai_translator")
    rebooted.check()
    assert not holds.paused(2, "ai_translator")
    sidecar.available = True
    add_job(sidecar, "processing")
    rebooted.check()
    assert holds.paused(2, "ai_translator")
    assert rebooted.notice() and rebooted.notice() != notice
    assert not rebooted.confirm(notice)
    sidecar.available = False
    rebooted.check()
    assert holds.paused(2, "ai_translator")


def test_recheck_holds_before_io_and_cannot_reopen_after_switch_off(drain_db, sidecar):
    entered, release = Event(), Event()
    enabled = True
    drain, holds = make_drain(drain_db, sidecar, enabled=lambda: enabled)
    drain.check()
    assert not holds.paused(7, "ai_translator")

    def interrupt():
        entered.set()
        assert release.wait(3)

    sidecar.on_probe = interrupt

    def check():
        try:
            drain.check()
        finally:
            drain_db.remove()

    thread = Thread(target=check)
    thread.start()
    try:
        assert entered.wait(3)
        assert holds.paused(7, "ai_translator")
        assert not holds.paused(7, "lingarr")
        enabled = False
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert holds.paused(7, "ai_translator")


def test_requests_use_legacy_auth_and_refuse_redirect_without_logging_credentials(
    drain_db, sidecar, caplog
):
    from subtitles.tools.translate.services.auth import get_translator_auth_headers

    encryption = uuid4().hex + uuid4().hex
    sidecar.token = get_translator_auth_headers(encryption)["X-Auth-Token"]
    queued = add_job(sidecar, "queued")
    unauthenticated, holds = make_drain(drain_db, sidecar)
    unauthenticated.check()
    assert sidecar.calls == [("GET", "config", {})]
    assert sidecar.jobs[queued]["status"] == "queued"
    assert holds.paused(5, "ai_translator")
    sidecar.calls.clear()

    sidecar.status, sidecar.redirect = (
        302,
        "https://must-never-be-contacted.invalid/secret",
    )
    drain, holds = make_drain(drain_db, sidecar, encryption=encryption)
    with caplog.at_level("DEBUG"):
        drain.check()
    assert len(sidecar.calls) == 1
    assert holds.paused(5, "ai_translator")
    assert encryption not in caplog.text
    assert sidecar.token not in caplog.text
    assert "never-log-this-response" not in caplog.text
    assert "must-never-be-contacted" not in caplog.text


def test_boot_and_watch_are_scheduled_on_the_existing_scheduler(
    drain_db, sidecar, monkeypatch
):
    from app import config, database
    from subtitles.tools.translate.runtime import legacy_drain

    monkeypatch.setattr(database, "database", drain_db)
    monkeypatch.setattr(
        config.settings,
        "translator",
        SimpleNamespace(
            runtime_v2=True,
            translator_type="openrouter",
            openrouter_url=sidecar.url,
            openrouter_encryption_key="",
        ),
    )
    monkeypatch.setattr(legacy_drain, "_controller", None)
    holds = gate.HOLDS
    scheduler = SimpleNamespace()
    scheduled, changed = {}, {}
    scheduler.add_job = lambda fn, trigger, **kwargs: scheduled.update(
        fn=fn, trigger=trigger, **kwargs
    )
    scheduler.modify_job = lambda job_id, **kwargs: changed.update(id=job_id, **kwargs)
    try:
        legacy_drain.start_watching(scheduler)
        assert scheduled["trigger"] == "interval" and scheduled["seconds"] == 300
        assert scheduled["max_instances"] == 1 and scheduled["coalesce"]
        assert scheduled["next_run_time"] <= datetime.now(UTC)
        assert holds.paused(12, "ai_translator")
        add_job(sidecar, "processing")
        scheduled["fn"]()
        assert changed["id"] == scheduled["id"]
        assert 0 < (changed["next_run_time"] - datetime.now(UTC)).total_seconds() <= 5
        assert holds.paused(12, "ai_translator")
        assert legacy_drain.announcement()["action_token"]
    finally:
        holds.resume_plugin_after_drain("ai_translator")


@pytest.mark.parametrize("no_tasks", [False, True])
def test_scheduler_settings_keep_drain_poll_and_watch_times(
    monkeypatch, scheduler_runtime, no_tasks
):
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.schedulers.base import BaseScheduler

    from app import scheduler
    from subtitles.tools.translate.runtime.legacy_drain import JOB_ID, WATCH_SECONDS

    app_scheduler = scheduler.Scheduler.__new__(scheduler.Scheduler)
    aps = app_scheduler.aps_scheduler = BackgroundScheduler(timezone=UTC)
    app_scheduler.timezone = UTC
    monkeypatch.setattr(scheduler.args, "no_tasks", no_tasks)
    monkeypatch.setattr(app_scheduler, "_Scheduler__media_sources_task", lambda: None)
    BaseScheduler.start(aps, paused=True)
    try:
        aps.add_job(lambda: None, "interval", seconds=WATCH_SECONDS, id=JOB_ID)
        for seconds in (5, WATCH_SECONDS):
            next_run = datetime.now(UTC) + timedelta(seconds=seconds)
            aps.modify_job(JOB_ID, next_run_time=next_run)
            app_scheduler.update_configurable_tasks()
            assert aps.get_job(JOB_ID).next_run_time == next_run
        ordinary = aps.get_job("provider_hub_update_check")
        assert (ordinary.next_run_time is None) == no_tasks
    finally:
        BaseScheduler.shutdown(aps)


def test_selected_pinned_and_dispatch_races_use_the_same_hold(
    drain_db, sidecar, monkeypatch
):
    from app import config
    from translator_dispatch_helpers import make_spec, manifest, tables
    from subtitles.tools.translate.runtime import dispatch, enqueue, jobs, store

    for table in tables():
        table.create(drain_db.get_bind())
    holds = gate.HOLDS
    translator = SimpleNamespace(engine="", fallback_engine="")
    monkeypatch.setattr(config.settings, "translator", translator)
    worker_requests = []

    class Worker:
        def submit(self, *_args, **_kwargs):
            worker_requests.append(True)
            raise AssertionError("a held translator submitted work")

    st = store.TranslatorStore(drain_db, plugin_active=lambda _plugin: True)
    ai = st.ensure_instance("ai_translator")
    connection_id = st.add_connection(ai.id, "openrouter", model="test-model").id
    other = st.ensure_instance("google_translate")
    translator.engine = str(ai.id)
    info = dispatch.PluginInfo(
        "ai_translator", "AI translator", "1", "digest", manifest()
    )
    worker = Worker()
    runner = dispatch.Dispatcher(
        drain_db, store=st, workers=worker, plugins=lambda _name: info, holds=holds
    )
    monkeypatch.setattr(dispatch, "_maintained_at", 0)
    sidecar.available = False
    try:
        drain, _ = make_drain(drain_db, sidecar, holds=holds)
        drain.check()
        with pytest.raises(jobs.TranslationJobError, match="old translator"):
            enqueue.decide("/tmp/closed.srt", "fr", session=drain_db)
        with pytest.raises(dispatch.GateClosed, match="old translator"):
            runner.run(make_spec(source_key="/tmp/direct.srt"))
        translator.engine, translator.fallback_engine = str(other.id), str(ai.id)
        assert gate.evaluate(st, holds, worker).available
        with pytest.raises(jobs.TranslationJobError, match="old translator"):
            enqueue.decide(
                "/tmp/picked.srt",
                "fr",
                pinned_connection_id=connection_id,
                session=drain_db,
            )
        google = enqueue.decide("/tmp/google.srt", "fr", session=drain_db)
        assert google.action == enqueue.QUEUE

        translator.engine, translator.fallback_engine = str(ai.id), ""
        assert drain.confirm(drain.notice())
        queued = enqueue.decide(
            "/tmp/queued.srt",
            "fr",
            pinned_connection_id=connection_id,
            session=drain_db,
        )
        enqueue.attach_for(91, "/tmp/queued.srt", "fr", session=drain_db)
        sidecar.available = True
        busy = add_job(sidecar, "processing")
        drain.check()
        with pytest.raises(dispatch.GateClosed, match="old translator"):
            runner.run(
                make_spec(
                    source_key="/tmp/queued.srt", pin_from_job=True, queue_job_id=91
                )
            )
        drain_db.remove()
        records = jobs.TranslationJobs(drain_db)
        waiting = records.get(queued.translator_job_id)
        assert (waiting.state, waiting.queue_job_id, waiting.pinned_connection_id) == (
            "awaiting_retry",
            None,
            connection_id,
        )
        assert waiting.error_class == "gate_closed"
        assert waiting.error_message == gate.REASONS[gate.SIDECAR_DRAIN]
        assert records.recover_interrupted() == [google.translator_job_id]
        sidecar.jobs[busy]["status"] = "completed"
        drain.check()
        retry = enqueue.decide("/tmp/queued.srt", "fr", session=drain_db)
        assert (retry.action, retry.translator_job_id) == (
            enqueue.QUEUE,
            queued.translator_job_id,
        )
        # The request has just added queue job 92, so it is pending when the retry is attached to it.
        monkeypatch.setattr(
            jobs.JobsQueuePort,
            "status",
            lambda _port, queue_job_id: "pending" if queue_job_id == 92 else None,
        )
        enqueue.attach_for(92, "/tmp/queued.srt", "fr", session=drain_db)
        recovered = records.get(queued.translator_job_id)
        assert (
            recovered.state,
            recovered.queue_job_id,
            recovered.pinned_connection_id,
        ) == ("queued", 92, None)

        original_plan = runner._plan

        def plan_then_recheck(spec):
            plan = original_plan(spec)
            sidecar.available = True
            add_job(sidecar, "processing")
            drain.check()
            return plan

        monkeypatch.setattr(runner, "_plan", plan_then_recheck)
        with pytest.raises(dispatch.GateClosed, match="old translator"):
            runner.run(make_spec(source_key="/tmp/started.srt"))
        waiting = jobs.TranslationJobs(drain_db).active_for("/tmp/started.srt", "fr")
        assert waiting.state == "awaiting_retry"
        assert worker_requests == []
    finally:
        holds.resume_plugin_after_drain("ai_translator")


@pytest.mark.parametrize("path", ["selected", "pinned", "worker_submission"])
def test_drain_holds_ai_serving_plugin_under_another_engine(
    drain_db, sidecar, monkeypatch, path
):
    from flask import Blueprint
    from flask_restx import Api

    from api.translation import translation
    from app.config import settings
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import dispatch, store
    from subtitles.tools.translate.runtime.settings_service import (
        InstalledPlugin,
        TranslatorSettingsService,
    )
    from translator_dispatch_helpers import MemoryPointers, make_spec, manifest, tables

    for table in tables():
        table.create(drain_db.get_bind())
    pointers = MemoryPointers()
    manifests = {pid: manifest(pid) for pid in ("second_engine", "ai_translator")}
    st = store.TranslatorStore(
        drain_db, pointers=pointers, plugin_active=manifests.__contains__
    )
    owner = st.create_instance("second_engine", settings={"credit_line": "unchanged"})
    unrelated = st.create_instance("second_engine")
    pointers.engine = owner.id
    service = TranslatorSettingsService(
        st,
        plugin_lookup=lambda pid: InstalledPlugin(
            pid, pid, "1.0.0", True, manifests[pid]
        ),
    )
    monkeypatch.setattr(translation, "get_service", lambda: service)
    monkeypatch.setattr(runtime, "runtime_v2_enabled", lambda: True)
    key = uuid4().hex
    monkeypatch.setattr(settings.auth, "apikey", key)
    app = Flask(__name__)
    api_bp = Blueprint("translation", __name__, url_prefix="/api")
    Api(api_bp).add_namespace(translation.api_ns_translation, path="/")
    app.register_blueprint(api_bp)
    client = app.test_client()
    endpoint = f"/api/translation/engines/{owner.id}/connections"

    def create_connection(**routing):
        response = client.post(
            endpoint,
            headers={"X-API-KEY": key},
            json={
                "backend_type": "openrouter",
                "values": {"model": "test-model"},
                **routing,
            },
        )
        assert response.status_code == 201, response.json
        return response.json["connection"]

    connection = create_connection(plugin_id="ai_translator")
    assert (
        connection["instance_id"],
        connection["plugin_id"],
        connection["usable"],
    ) == (owner.id, "ai_translator", True)

    submitted = []

    class Worker:
        def submit(self, plugin_id, *_args, **_kwargs):
            submitted.append(plugin_id)
            result = {"lines": [{"position": 0, "text": "Bonjour"}]}
            return SimpleNamespace(wait=lambda _timeout: SimpleNamespace(result=result))

    worker = Worker()
    drain, holds = make_drain(drain_db, sidecar)
    runner = dispatch.Dispatcher(
        drain_db,
        store=st,
        workers=worker,
        holds=holds,
        plugins=lambda pid: dispatch.PluginInfo(pid, pid, "1.0.0", pid, manifests[pid]),
    )
    monkeypatch.setattr(dispatch, "_maintained_at", None)
    job_id = add_job(
        sidecar, "processing" if path != "worker_submission" else "completed"
    )
    drain.check()

    def make_job(**kwargs):
        return make_spec(lines=["Hello"], **kwargs)

    if path == "worker_submission":
        original_secrets = runner._secrets

        def sidecar_becomes_busy(*args):
            sidecar.jobs[job_id]["status"] = "processing"
            drain.check()
            return original_secrets(*args)

        monkeypatch.setattr(runner, "_secrets", sidecar_becomes_busy)
    elif path == "selected":
        assert gate.evaluate(st, holds, worker).cause == gate.SIDECAR_DRAIN
    else:
        create_connection()
        assert gate.evaluate(st, holds, worker).available
        assert (
            gate.pinned_gate(connection["id"], st, holds, worker).cause
            == gate.SIDECAR_DRAIN
        )

    pin = connection["id"] if path == "pinned" else None
    with pytest.raises(dispatch.GateClosed, match="old translator"):
        runner.run(make_job(pinned_connection_id=pin))
    assert submitted == []

    if path != "pinned":
        pointers.engine = unrelated.id
    assert gate.evaluate(st, holds, worker).available
    result = runner.run(make_job(source_key="/tmp/other-engine.en.srt"))
    assert result.lines == ["Bonjour"]
    assert submitted == ["second_engine"]
    assert st.settings_of(st.get_instance(owner.id)) == {"credit_line": "unchanged"}


def test_notice_action_requires_auth_and_current_generation(
    drain_db, sidecar, monkeypatch
):
    from flask import Blueprint
    from flask_restx import Api

    from api.system.announcements import api_ns_system_announcements
    from app.config import settings
    from subtitles.tools.translate.services.auth import get_translator_auth_headers
    from subtitles.tools.translate.runtime import legacy_drain

    encryption = uuid4().hex + uuid4().hex
    sidecar.token = get_translator_auth_headers(encryption)["X-Auth-Token"]
    sidecar.available = False
    drain, holds = make_drain(drain_db, sidecar, encryption=encryption)
    drain.check()
    monkeypatch.setattr(legacy_drain, "_controller", drain)
    monkeypatch.setattr(settings.translator, "runtime_v2", True)
    key = uuid4().hex
    monkeypatch.setattr(settings.auth, "apikey", key)
    app = Flask(__name__)
    api_bp = Blueprint("api", __name__, url_prefix="/api")
    Api(api_bp, validate=True).add_namespace(api_ns_system_announcements, path="/")
    app.register_blueprint(api_bp, url_prefix="/api")
    client = app.test_client()
    endpoint = "/api/system/announcements/legacy-translator-stopped"
    notice = legacy_drain.announcement()["action_token"]
    assert client.post(endpoint, data={"notice": notice}).status_code == 401
    headers = {"X-API-KEY": key}
    assert (
        client.post(endpoint, data={"notice": uuid4().hex}, headers=headers).status_code
        == 409
    )
    assert holds.paused(1, "ai_translator")

    sidecar.available = True
    running = add_job(sidecar, "processing")
    for status, invalid_counts, error in [
        (200, False, None),
        (401, False, None),
        (200, True, None),
        (200, False, requests.ReadTimeout()),
    ]:
        sidecar.status, sidecar.invalid_counts, sidecar.error = (
            status,
            invalid_counts,
            error,
        )
        assert (
            client.post(endpoint, data={"notice": notice}, headers=headers).status_code
            == 409
        )
        assert holds.paused(1, "ai_translator")
        assert legacy_drain.announcement()["action_token"] == notice

    sidecar.error = None
    sidecar.jobs[running]["status"] = "completed"
    assert (
        client.post(endpoint, data={"notice": notice}, headers=headers).status_code
        == 409
    )
    assert holds.paused(1, "ai_translator")
    assert legacy_drain.announcement()["action_token"] == notice
    drain.check()
    assert legacy_drain.announcement() is None
    assert not holds.paused(1, "ai_translator")

    sidecar.jobs[running]["status"] = "processing"
    drain.check()
    next_notice = legacy_drain.announcement()["action_token"]
    assert next_notice != notice
    sidecar.available = False
    assert (
        client.post(endpoint, data={"notice": next_notice}, headers=headers).status_code
        == 204
    )
    assert legacy_drain.announcement() is None
    assert not holds.paused(1, "ai_translator")
    monkeypatch.setattr(settings.translator, "runtime_v2", False)
    assert (
        client.post(endpoint, data={"notice": notice}, headers=headers).status_code
        == 404
    )


def test_clean_install_does_not_arm_legacy_sidecar_pause(tmp_path, monkeypatch):
    from app import config, database, startup
    from provider_hub import startup as hub_startup
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import legacy_drain, legacy_migration
    from subtitles.tools.translate.runtime import startup as seed_startup
    from subtitles.tools.translate.runtime import worker_binding

    engine, cleanup = make_engine("sqlite", tmp_path)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    holds = gate.HOLDS
    try:
        database.Base.metadata.create_all(engine)
        monkeypatch.setattr(database, "database", session)
        monkeypatch.setattr(database, "migrate_db", lambda _app: None)
        monkeypatch.setattr(database, "upgrade_languages_profile_values", lambda: None)
        monkeypatch.setattr(
            database, "fix_languages_profiles_with_duplicate_ids", lambda: None
        )
        monkeypatch.setattr(hub_startup, "start_after_migrations", lambda: True)
        monkeypatch.setattr(
            "provider_hub.service.resume_rollback_activations", lambda: None
        )
        monkeypatch.setattr(seed_startup, "pending_google_seed_release", lambda: None)
        monkeypatch.setattr(seed_startup, "start_google_from_seed", lambda **_kw: False)
        monkeypatch.setattr(
            seed_startup, "start_ai_translator_from_seed", lambda: False
        )
        monkeypatch.setattr(
            legacy_migration, "start_legacy_migration", lambda **_kw: None
        )
        monkeypatch.setattr(runtime, "run_startup_tasks", lambda: None)
        monkeypatch.setattr(worker_binding, "sweep_removed_plugins", lambda: None)
        monkeypatch.setattr(legacy_drain, "_controller", None)
        monkeypatch.setattr(
            config.settings,
            "translator",
            SimpleNamespace(
                runtime_v2=True,
                translator_type="google_translate",
                openrouter_url="http://subtitle-translator:8765",
                openrouter_api_key="",
                openrouter_encryption_key="",
            ),
        )
        scheduled = []
        scheduler = SimpleNamespace(add_job=lambda *a, **kw: scheduled.append((a, kw)))
        holds.resume_plugin_after_drain("ai_translator")
        assert (
            startup.prepare_database_and_plugins(
                object(), legacy_drain_scheduler=scheduler
            )
            is True
        )
        assert not holds.paused(1, "ai_translator")
        assert scheduled == []
    finally:
        holds.resume_plugin_after_drain("ai_translator")
        session.remove()
        cleanup()


def test_check_legacy_translator_clears_stale_unreachable_pause_without_openrouter_or_busy(
    drain_db, sidecar
):
    sidecar.available = True
    sidecar.status = 500
    drain, holds = make_drain(drain_db, sidecar, kind="google_translate")
    drain.check()
    assert holds.paused(1, "ai_translator")
    assert drain.notice() is not None

    sidecar.status = 200
    sidecar.available = False
    assert drain.check() is None
    assert drain.notice() is None
    assert not holds.paused(1, "ai_translator")


def test_connect_timeout_and_empty_url_classify_as_unreachable(drain_db, sidecar):
    from subtitles.tools.translate.runtime.legacy_sidecar import Activity, LegacySidecar

    sidecar.error = requests.ConnectTimeout("timed out")
    section = SimpleNamespace(
        translator_type="google_translate",
        openrouter_url=sidecar.url,
        openrouter_encryption_key="",
    )
    assert LegacySidecar(section).activity(5) is Activity.UNREACHABLE

    empty_section = SimpleNamespace(
        translator_type="google_translate",
        openrouter_url="   ",
        openrouter_encryption_key="",
    )
    assert LegacySidecar(empty_section).activity(5) is Activity.UNREACHABLE
