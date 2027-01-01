# -*- coding: utf-8 -*-
"""Regression tests for scoped_session cleanup across worker threads and request teardown (LavX/bazarr#927)."""

from collections import deque
from contextlib import contextmanager
import gc
import threading
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import QueuePool


@contextmanager
def _gc_disabled():
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _make_pooled_db(tmp_path, name, *, pool_size=2, max_overflow=0, pool_timeout=0.5):
    engine = sa.create_engine(
        f"sqlite:///{tmp_path / name}",
        poolclass=QueuePool,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        isolation_level="AUTOCOMMIT",
        connect_args={"check_same_thread": False},
    )
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    return engine, session


def _run_in_thread(target, *args):
    errors = []

    def wrapper():
        try:
            target(*args)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=wrapper)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    del thread
    assert not errors, f"Worker thread raised unexpectedly: {errors!r}"


def test_run_job_releases_queue_pool_connections_across_outcomes(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    import app.database as app_db
    from app import jobs_queue as jq_module
    from app.jobs_queue import JobCancelled, JobFailed, JobsQueue

    engine, pooled_session = _make_pooled_db(
        tmp_path, "outcomes.db", pool_size=2, max_overflow=0, pool_timeout=0.5
    )
    monkeypatch.setattr(app_db, "database", pooled_session)

    checkedout_on_update = []
    events = []

    def fake_event_stream(**kwargs):
        events.append(kwargs)
        if kwargs.get("action") == "update" and kwargs.get("payload", {}).get(
            "status"
        ) in {
            "completed",
            "failed",
            "cancelled",
        }:
            checkedout_on_update.append(engine.pool.checkedout())

    monkeypatch.setattr(jq_module, "event_stream", fake_event_stream)
    monkeypatch.setattr(jq_module.activity, "finish", lambda *args, **kwargs: None)

    fake_mod_name = "_test_jq_cleanup_outcomes"
    fake_mod = ModuleType(fake_mod_name)

    def run_outcome(outcome, job_id=None):
        val = app_db.database.execute(sa.text("SELECT 1")).scalar_one()
        assert val == 1
        if outcome == "ok":
            return "done"
        if outcome == "failed":
            raise JobFailed("expected failure", reason="test")
        if outcome == "cancelled":
            raise JobCancelled("cancelled")
        raise RuntimeError("boom")

    fake_mod.run_outcome = run_outcome
    monkeypatch.setitem(sys.modules, fake_mod_name, fake_mod)

    queue = JobsQueue()
    outcomes = [
        "ok",
        "failed",
        "cancelled",
        "crash",
        "ok",
        "failed",
        "cancelled",
        "crash",
    ]
    with _gc_disabled():
        try:
            for idx, outcome in enumerate(outcomes):
                job_id = queue.feed_jobs_pending_queue(
                    job_name=f"Outcome {idx}",
                    module=fake_mod_name,
                    func="run_outcome",
                    args=(outcome,),
                )
                job = queue._reserve_next_job()
                assert job is not None and job.job_id == job_id
                _run_in_thread(queue._run_job, job)

            assert engine.pool.checkedout() == 0
            assert len(checkedout_on_update) == len(outcomes)
            assert all(count == 0 for count in checkedout_on_update)

            statuses = [
                queue.list_jobs_from_queue(job_id=i)[0]["status"]
                for i in range(1, len(outcomes) + 1)
            ]
            assert statuses == ["completed", "failed", "cancelled", "failed"] * 2
        finally:
            pooled_session.remove()
            engine.dispose()


def test_run_job_concurrent_burst_exhausts_nothing(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    import app.database as app_db
    from app import jobs_queue as jq_module
    from app.jobs_queue import JobCancelled, JobFailed, JobsQueue

    engine, pooled_session = _make_pooled_db(
        tmp_path, "burst.db", pool_size=2, max_overflow=2, pool_timeout=0.5
    )
    monkeypatch.setattr(app_db, "database", pooled_session)
    monkeypatch.setattr(jq_module, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(jq_module.activity, "finish", lambda *args, **kwargs: None)

    fake_mod_name = "_test_jq_cleanup_burst"
    fake_mod = ModuleType(fake_mod_name)

    def burst_worker(outcome, barrier, job_id=None):
        assert app_db.database.execute(sa.text("SELECT 1")).scalar_one() == 1
        barrier.wait(timeout=3)
        if outcome == "ok":
            return "ok"
        if outcome == "failed":
            raise JobFailed("failed", reason="burst")
        if outcome == "cancelled":
            raise JobCancelled("cancelled")
        raise RuntimeError("unexpected")

    fake_mod.burst_worker = burst_worker
    monkeypatch.setitem(sys.modules, fake_mod_name, fake_mod)

    queue = JobsQueue()
    with _gc_disabled():
        try:
            for wave in range(3):
                barrier = threading.Barrier(4)
                threads = []
                errors = []
                for outcome in ("ok", "failed", "cancelled", "crash"):
                    queue.feed_jobs_pending_queue(
                        job_name=f"Wave {wave} {outcome}",
                        module=fake_mod_name,
                        func="burst_worker",
                        args=(outcome, barrier),
                    )
                    job = queue._reserve_next_job()
                    assert job is not None

                    def target(j=job):
                        try:
                            queue._run_job(j)
                        except BaseException as exc:
                            errors.append(exc)

                    t = threading.Thread(target=target)
                    threads.append(t)

                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5)
                    assert not t.is_alive()
                threads.clear()
                assert not errors
                assert engine.pool.checkedout() == 0
        finally:
            pooled_session.remove()
            engine.dispose()


def test_run_job_swallows_database_remove_errors(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    import app.database as app_db
    from app import jobs_queue as jq_module
    from app.jobs_queue import JobsQueue

    events = []
    monkeypatch.setattr(
        jq_module, "event_stream", lambda **kwargs: events.append(kwargs)
    )
    monkeypatch.setattr(jq_module.activity, "finish", lambda *args, **kwargs: None)

    removed = []

    def broken_remove():
        removed.append(True)
        raise RuntimeError("remove boom")

    broken_db = SimpleNamespace(remove=broken_remove)
    monkeypatch.setattr(app_db, "database", broken_db)

    fake_mod_name = "_test_jq_cleanup_remove_error"
    fake_mod = ModuleType(fake_mod_name)
    fake_mod.noop = lambda job_id=None: "ok"
    monkeypatch.setitem(sys.modules, fake_mod_name, fake_mod)

    queue = JobsQueue()
    job_id = queue.feed_jobs_pending_queue("Remove Error", fake_mod_name, "noop")
    job = queue._reserve_next_job()
    _run_in_thread(queue._run_job, job)
    assert removed == [True]
    assert queue.list_jobs_from_queue(job_id=job_id)[0]["status"] == "completed"
    assert any(
        e.get("action") == "update" and e["payload"].get("status") == "completed"
        for e in events
    )


def test_run_job_skips_remove_for_plain_session_and_main_thread(monkeypatch, caplog):
    import logging
    import sys
    from types import ModuleType

    import app.database as app_db
    from app import jobs_queue as jq_module
    from app.jobs_queue import JobsQueue

    monkeypatch.setattr(jq_module, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(jq_module.activity, "finish", lambda *args, **kwargs: None)

    fake_mod_name = "_test_jq_cleanup_plain_session"
    fake_mod = ModuleType(fake_mod_name)
    fake_mod.noop = lambda job_id=None: "ok"
    monkeypatch.setitem(sys.modules, fake_mod_name, fake_mod)

    queue = JobsQueue()

    # Plain Session without .remove() on a worker thread must not raise or log ERROR.
    monkeypatch.setattr(app_db, "database", SimpleNamespace())
    job_id = queue.feed_jobs_pending_queue("Plain Session", fake_mod_name, "noop")
    job = queue._reserve_next_job()
    with caplog.at_level(logging.ERROR):
        _run_in_thread(queue._run_job, job)
    assert queue.list_jobs_from_queue(job_id=job_id)[0]["status"] == "completed"
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    # Direct synchronous call on the main test thread preserves caller's scoped_session.
    removed = []
    monkeypatch.setattr(
        app_db, "database", SimpleNamespace(remove=lambda: removed.append(True))
    )
    main_job_id = queue.feed_jobs_pending_queue("Main Thread", fake_mod_name, "noop")
    main_job = queue._reserve_next_job()
    assert queue._run_job(main_job) is True
    assert queue.list_jobs_from_queue(job_id=main_job_id)[0]["status"] == "completed"
    assert removed == []


def test_signalr_consume_queue_and_start_release_database_session(
    tmp_path, monkeypatch
):
    from app import signalr_client

    engine, pooled_session = _make_pooled_db(
        tmp_path, "signalr.db", pool_size=1, max_overflow=0, pool_timeout=0.5
    )
    monkeypatch.setattr(signalr_client, "database", pooled_session)
    monkeypatch.setattr(signalr_client, "sleep", lambda _secs: None)
    monkeypatch.setattr(signalr_client.time, "sleep", lambda _secs: None)
    monkeypatch.setattr(signalr_client, "event_stream", lambda **kwargs: None)

    with _gc_disabled():
        try:
            # 1. consume_queue releases database session after each dispatched item
            dispatched = []

            def fake_dispatcher(data):
                assert pooled_session.execute(sa.text("SELECT 1")).scalar_one() == 1
                dispatched.append(data)

            class StoppingQueue:
                def __init__(self, items):
                    self._items = deque(items)

                def popleft(self):
                    if not self._items:
                        raise SystemExit
                    return self._items.popleft()

            monkeypatch.setattr(signalr_client, "dispatcher", fake_dispatcher)
            _run_in_thread(
                signalr_client.consume_queue,
                StoppingQueue([{"event": 1}, {"event": 2}]),
            )
            assert dispatched == [{"event": 1}, {"event": 2}]
            assert engine.pool.checkedout() == 0

            # 2. SonarrSignalrClient.start releases session both in retry loop and on exit
            probe_calls = []

            def fake_support_state(instance_id):
                assert pooled_session.execute(sa.text("SELECT 1")).scalar_one() == 1
                probe_calls.append(instance_id)
                if len(probe_calls) < 2:
                    return None, "unknown"
                return False, "3.0.0"

            monkeypatch.setattr(
                signalr_client,
                "_instance_sonarr_signalr_core_support_state",
                fake_support_state,
            )
            monkeypatch.setattr(
                signalr_client, "client_for_instance", lambda db, instance_id: object()
            )

            sonarr_client = signalr_client.SonarrSignalrClient(arr_instance_id=1)
            _run_in_thread(sonarr_client.start)
            assert probe_calls == [1, 1]
            assert engine.pool.checkedout() == 0

            # 3. RadarrSignalrClient.start releases session on exit
            def fake_client_for_instance(db, instance_id):
                assert db.execute(sa.text("SELECT 1")).scalar_one() == 1
                return None

            monkeypatch.setattr(
                signalr_client, "client_for_instance", fake_client_for_instance
            )
            radarr_client = signalr_client.RadarrSignalrClient(arr_instance_id=2)
            _run_in_thread(radarr_client.start)
            assert engine.pool.checkedout() == 0
        finally:
            pooled_session.remove()
            engine.dispose()


def test_media_server_dispatcher_releases_database_session(tmp_path, monkeypatch):
    import app.database as app_db
    from media_servers import resolution
    from media_servers.dispatcher import NativeConfiguration, RefreshDispatcher
    from media_servers.events import SubtitleMutation
    from media_servers.instances import ConnectionSnapshot

    engine, pooled_session = _make_pooled_db(
        tmp_path, "dispatcher.db", pool_size=1, max_overflow=0, pool_timeout=0.5
    )
    monkeypatch.setattr(app_db, "database", pooled_session)

    snapshot = ConnectionSnapshot(
        id="srv-1",
        kind="jellyfin",
        name="JF",
        instance_enabled=True,
        master_enabled=True,
        url="http://127.0.0.1:8096",
        apikey="token",
        verify_ssl=False,
        path_mappings=(),
        revision=1,
        sendable=True,
    )
    fake_settings = SimpleNamespace(
        general=SimpleNamespace(
            use_jellyfin=True, use_emby=False, use_silo=False, use_plex=False
        )
    )
    config = NativeConfiguration(fake_settings, snapshots=[snapshot])

    class FakeClient:
        REFRESH_STEPS = (resolution.PATH,)

        def __init__(self, _kind, _snapshot):
            pass

        def refresh_path(self, _path, *, ensure_current=None):
            assert pooled_session.execute(sa.text("SELECT 1")).scalar_one() == 1
            return {"status": "confirmed"}

    dispatcher = RefreshDispatcher(
        config,
        client_factory=FakeClient,
        metadata_factory=lambda _event: {
            "path": "/media/movie.mkv",
            "media_type": "movie",
        },
    )
    with _gc_disabled():
        try:
            for i in range(3):
                dispatcher.notify(
                    SubtitleMutation(
                        operation="download",
                        media_type="movie",
                        video_path="/media/movie.mkv",
                        subtitle_path=f"/media/movie.{i}.srt",
                    )
                )
                assert dispatcher.wait_idle(5, server="srv-1") is True
                assert engine.pool.checkedout() == 0
        finally:
            pooled_session.remove()
            engine.dispose()


def test_app_teardown_calls_database_remove(tmp_path, monkeypatch):
    from app import app as app_module

    engine, pooled_session = _make_pooled_db(
        tmp_path, "teardown.db", pool_size=1, max_overflow=0, pool_timeout=0.5
    )
    monkeypatch.setattr(app_module, "database", pooled_session)
    monkeypatch.setattr(app_module.socketio, "init_app", lambda *args, **kwargs: None)
    monkeypatch.setattr(app_module.args, "no_tasks", True)

    flask_app = app_module.create_app()

    from app import authz

    monkeypatch.setitem(authz.ENDPOINT_RULES, "_test_route", {"GET": authz.PUBLIC})

    @flask_app.route("/_test_db_checkout")
    def _test_route():
        val = pooled_session.execute(sa.text("SELECT 1")).scalar_one()
        return str(val)

    with _gc_disabled():
        try:
            client = flask_app.test_client()
            for _ in range(4):
                resp = client.get("/_test_db_checkout")
                assert resp.status_code == 200
                assert resp.data == b"1"
                assert engine.pool.checkedout() == 0
                assert not pooled_session.registry.has()

            # Ensure teardown swallows database.remove errors without crashing
            monkeypatch.setattr(
                app_module,
                "database",
                SimpleNamespace(
                    begin=lambda: None,
                    remove=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                ),
            )
            resp = client.get("/_test_db_checkout")
            assert resp.status_code == 200
        finally:
            pooled_session.remove()
            engine.dispose()
