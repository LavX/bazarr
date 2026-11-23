"""The legacy handoff against a scripted sidecar and a private database."""
import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import requests
from sqlalchemy.orm import scoped_session, sessionmaker

from app.database import TableTranslatorLegacyMigration
from media_source_helpers import backend as db_backend  # noqa: F401
from media_source_helpers import make_engine
from subtitles.tools.translate.runtime import gate

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def sidecar(monkeypatch):
    fake = SimpleNamespace(
        jobs={}, calls=[], available=True, status=200, on_list=lambda: None, token=None,
        url="http://sidecar.invalid", on_get=lambda _job_id: None, redirect=None,
    )

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **_kwargs):
            path = urlsplit(request.url)
            assert path.hostname == "sidecar.invalid"
            assert request.headers.get("X-Auth-Token") == fake.token
            query = parse_qs(path.query)
            job_id = path.path.rsplit("/", 1)[-1]
            fake.calls.append((request.method, job_id, query))
            if not fake.available:
                raise requests.ConnectionError("never-log-this-response")
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.status_code = fake.status
            if fake.redirect:
                response.headers["Location"] = fake.redirect
            if fake.status != 200:
                payload = {"secret": "never-log-this-response"}
            elif request.method == "DELETE":
                row = fake.jobs[job_id]
                if row["status"] == "queued" or (row["status"] == "processing" and not row.get("stubborn")
                                                  and not query.get("onlyQueued")):
                    row["status"] = "cancelled"
                elif row["status"] not in ("queued", "processing") and not query.get("onlyQueued"):
                    del fake.jobs[job_id]
                payload = {"jobId": job_id, "status": row["status"]}
            elif job_id != "jobs":
                fake.on_get(job_id)
                payload = fake.jobs.get(job_id, {})
            else:
                fake.on_list()
                rows = list(fake.jobs.values())
                status = query.get("status", [None])[0]
                matching = [row for row in rows if status in (None, row["status"])]
                payload = {"jobs": matching[:int(query["limit"][0])], "total": len(rows),
                           "queued": sum(row["status"] == "queued" for row in rows),
                           "processing": sum(row["status"] == "processing" for row in rows)}
            response.raw = BytesIO(json.dumps(payload).encode())
            response.raw.release_conn = lambda: None
            return response

        def close(self):
            pass

    # Keep the real request preparation, auth and redirect handling, with no sockets.
    monkeypatch.setattr("provider_hub.endpoints._tracking_adapter", lambda _tracker: Adapter())
    return fake


def add_job(fake, status, seconds=-1, *, stubborn=False):
    job_id = str(uuid4())
    fake.jobs[job_id] = {"jobId": job_id, "status": status, "stubborn": stubborn,
                         "createdAt": (START + timedelta(seconds=seconds)).isoformat()}
    return job_id


@pytest.fixture
def drain_db(db_backend, tmp_path):  # noqa: F811
    engine, cleanup = make_engine(db_backend, tmp_path)
    TableTranslatorLegacyMigration.__table__.create(engine)
    session = scoped_session(sessionmaker(bind=engine, autoflush=False, expire_on_commit=False))
    try:
        yield session
    finally:
        session.remove()
        cleanup()


@pytest.mark.parametrize("kind", ["openrouter", "gemini", "google_translate", "lingarr", "", "unknown"])
def test_initial_unreachability_by_legacy_type(drain_db, sidecar, kind):
    from subtitles.tools.translate.runtime.legacy_drain import LegacyDrain

    holds = gate.GateHolds()
    sidecar.available = False
    section = SimpleNamespace(translator_type=kind, openrouter_url=sidecar.url, openrouter_encryption_key="")
    controller = LegacyDrain(drain_db, section, holds=holds, clock=lambda: START)
    controller.begin()
    assert holds.paused(99, "ai_translator")
    assert controller.check() is None
    assert holds.paused(99, "ai_translator") == (kind == "openrouter")
    assert holds.paused(99, "google_translate") is False


def make_drain(session, sidecar, kind="openrouter", *, holds=None, clock=lambda: START,
               monotonic=lambda: 0, enabled=lambda: True, encryption=""):
    from subtitles.tools.translate.runtime.legacy_drain import LegacyDrain

    holds = holds or gate.GateHolds()
    section = SimpleNamespace(translator_type=kind, openrouter_url=sidecar.url, openrouter_encryption_key=encryption)
    controller = LegacyDrain(session, section, holds=holds, clock=clock, monotonic=monotonic, enabled=enabled)
    controller.begin()
    return controller, holds


def deletes(sidecar):
    return {job: params for method, job, params in sidecar.calls if method == "DELETE"}


def test_only_active_jobs_strictly_before_durable_cutoff_are_cancelled(drain_db, sidecar):
    running = add_job(sidecar, "processing")
    queued = add_job(sidecar, "queued")
    finished = add_job(sidecar, "processing")
    add_job(sidecar, "cancelled")
    same_time = add_job(sidecar, "queued", 0)
    newer = add_job(sidecar, "processing", 1)
    no_time = add_job(sidecar, "queued")
    sidecar.jobs[no_time]["createdAt"] = "invalid"
    sidecar.on_get = lambda job: sidecar.jobs[finished].update(status="completed") if job == finished else None

    drain, holds = make_drain(drain_db, sidecar)
    assert drain.check() == 5
    assert deletes(sidecar) == {queued: {"onlyQueued": ["true"]}, running: {}}
    assert holds.paused(100, "ai_translator")
    assert drain.notice()
    drain_db.remove()
    rebooted, holds = make_drain(drain_db, sidecar, clock=lambda: START + timedelta(hours=3))
    assert rebooted.check() == 5
    assert deletes(sidecar) == {queued: {"onlyQueued": ["true"]}, running: {}}
    assert holds.paused(100, "ai_translator")
    for item in (same_time, newer, no_time):
        sidecar.jobs[item]["status"] = "completed"
    assert rebooted.check() is None
    assert rebooted.notice() is None
    assert not holds.paused(100, "ai_translator")


def test_non_sidecar_user_watches_after_idle_and_after_prior_running(drain_db, sidecar):
    drain, holds = make_drain(drain_db, sidecar, "gemini")
    assert drain.check() is None
    assert not holds.paused(51, "ai_translator")
    job = add_job(sidecar, "processing", stubborn=True)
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
    job = add_job(sidecar, "processing", stubborn=True)
    now = 0
    drain, holds = make_drain(drain_db, sidecar, monotonic=lambda: now)
    assert drain.check() == 5
    for now in range(5, 595, 5):
        assert drain.check() == 5
        assert holds.paused(55, "ai_translator")
    now = 595
    assert drain.check() is None
    assert holds.paused(55, "ai_translator")
    assert sum(method == "DELETE" for method, *_ in sidecar.calls) == 1
    now += 300
    sidecar.jobs[job]["status"] = "completed"
    assert drain.check() is None
    assert not holds.paused(55, "ai_translator")


def test_confirmation_survives_off_boot_and_on_boot_until_sidecar_returns(drain_db, sidecar):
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
    add_job(sidecar, "processing", stubborn=True)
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

    sidecar.on_list = interrupt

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


def test_requests_use_legacy_auth_and_refuse_redirect_without_logging_credentials(drain_db, sidecar, caplog):
    from subtitles.tools.translate.services.auth import get_translator_auth_headers

    encryption = uuid4().hex + uuid4().hex
    sidecar.token = get_translator_auth_headers(encryption)["X-Auth-Token"]
    sidecar.status, sidecar.redirect = 302, "https://must-never-be-contacted.invalid/secret"
    drain, holds = make_drain(drain_db, sidecar, encryption=encryption)
    with caplog.at_level("DEBUG"):
        drain.check()
    assert len(sidecar.calls) == 1
    assert holds.paused(5, "ai_translator")
    assert encryption not in caplog.text
    assert sidecar.token not in caplog.text
    assert "never-log-this-response" not in caplog.text
    assert "must-never-be-contacted" not in caplog.text


def test_boot_and_watch_are_scheduled_on_the_existing_scheduler(drain_db, sidecar, monkeypatch):
    from app import config, database
    from subtitles.tools.translate.runtime import legacy_drain

    monkeypatch.setattr(database, "database", drain_db)
    monkeypatch.setattr(config.settings, "translator", SimpleNamespace(
        runtime_v2=True, translator_type="openrouter", openrouter_url=sidecar.url, openrouter_encryption_key=""))
    monkeypatch.setattr(legacy_drain, "_controller", None)
    holds = gate.HOLDS
    scheduler = SimpleNamespace()
    scheduled, changed = {}, {}
    scheduler.add_job = lambda fn, trigger, **kwargs: scheduled.update(fn=fn, trigger=trigger, **kwargs)
    scheduler.modify_job = lambda job_id, **kwargs: changed.update(id=job_id, **kwargs)
    try:
        legacy_drain.start_watching(scheduler)
        assert scheduled["trigger"] == "interval" and scheduled["seconds"] == 300
        assert scheduled["max_instances"] == 1 and scheduled["coalesce"]
        assert scheduled["next_run_time"] <= datetime.now(UTC)
        assert holds.paused(12, "ai_translator")
        add_job(sidecar, "processing", stubborn=True)
        scheduled["fn"]()
        assert changed["id"] == scheduled["id"]
        assert 0 < (changed["next_run_time"] - datetime.now(UTC)).total_seconds() <= 5
        assert holds.paused(12, "ai_translator")
        assert legacy_drain.announcement()["action_token"]
    finally:
        holds.resume_plugin_after_drain("ai_translator")


def test_selected_pinned_and_dispatch_races_use_the_same_hold(drain_db, sidecar, monkeypatch):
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
    connection = st.add_connection(ai.id, "openrouter", model="test-model")
    other = st.ensure_instance("google_translate")
    translator.engine = str(ai.id)
    info = dispatch.PluginInfo("ai_translator", "AI translator", "1", "digest", manifest())
    worker = Worker()
    runner = dispatch.Dispatcher(drain_db, store=st, workers=worker, plugins=lambda _name: info, holds=holds)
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
            enqueue.decide("/tmp/picked.srt", "fr", pinned_connection_id=connection.id, session=drain_db)
        assert enqueue.decide("/tmp/google.srt", "fr", session=drain_db).action == enqueue.QUEUE

        translator.engine, translator.fallback_engine = str(ai.id), ""
        assert drain.confirm(drain.notice())
        original_plan = runner._plan

        def plan_then_recheck(spec):
            plan = original_plan(spec)
            sidecar.available = True
            add_job(sidecar, "processing", stubborn=True)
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


def test_notice_action_requires_auth_and_current_generation(drain_db, sidecar, monkeypatch):
    from flask import Blueprint, Flask
    from flask_restx import Api

    from api.system.announcements import api_ns_system_announcements
    from app.config import settings
    from subtitles.tools.translate.runtime import legacy_drain

    sidecar.available = False
    drain, holds = make_drain(drain_db, sidecar)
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
    assert client.post(endpoint, json={"notice": notice}).status_code == 401
    headers = {"X-API-KEY": key}
    assert client.post(endpoint, json={"notice": uuid4().hex}, headers=headers).status_code == 409
    assert holds.paused(1, "ai_translator")
    assert client.post(endpoint, json={"notice": notice}, headers=headers).status_code == 204
    assert legacy_drain.announcement() is None
    assert not holds.paused(1, "ai_translator")
    monkeypatch.setattr(settings.translator, "runtime_v2", False)
    assert client.post(endpoint, json={"notice": notice}, headers=headers).status_code == 404
