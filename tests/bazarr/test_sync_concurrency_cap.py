# coding=utf-8

import pytest

from app import jobs_queue as jobs_queue_module
from app.jobs_queue import JobsQueue, is_sync_job


@pytest.fixture
def queue(monkeypatch):
    monkeypatch.setattr(jobs_queue_module, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(jobs_queue_module.settings.general, "concurrent_jobs", 3)
    monkeypatch.setattr(jobs_queue_module.settings.subsync, "concurrent_syncs", 1)
    return JobsQueue()


def _add_sync(queue, srt_path, module="subtitles.sync", **extra_kwargs):
    kwargs = {"srt_path": srt_path}
    kwargs.update(extra_kwargs)
    return queue.feed_jobs_pending_queue(
        job_name=f"Syncing {srt_path}",
        module=module,
        func="sync_subtitles",
        kwargs=kwargs,
        is_progress=True,
    )


def _add_other(queue, name):
    return queue.feed_jobs_pending_queue(
        job_name=name,
        module="sonarr.sync.series",
        func="update_series",
        kwargs={"name": name},
    )


def _run_threads_inline(monkeypatch):
    class InlineThread:
        def __init__(self, target, daemon=None):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(jobs_queue_module, "Thread", InlineThread)


def test_is_sync_job_matches_both_module_forms(queue):
    _add_sync(queue, "a.srt", module="subtitles.sync")
    _add_sync(queue, "b.srt", module="bazarr.subtitles.sync")
    _add_other(queue, "series")

    sync_local, sync_pkg, other = queue.jobs_pending_queue
    assert is_sync_job(sync_local) is True
    assert sync_local.is_sync is True
    assert is_sync_job(sync_pkg) is True
    assert sync_pkg.is_sync is True
    assert is_sync_job(other) is False
    assert other.is_sync is False


def test_reserve_respects_concurrent_syncs_and_allows_non_sync_jobs(queue):
    first_sync = _add_sync(queue, "a.srt")
    second_sync = _add_sync(queue, "b.srt")
    other = _add_other(queue, "series")

    reserved = [queue._reserve_next_job() for _ in range(3)]

    # Second sync waits on concurrent_syncs=1 while the non-sync job behind it runs.
    assert [job.job_id if job else None for job in reserved] == [
        first_sync,
        other,
        None,
    ]
    assert [job.job_id for job in queue.jobs_pending_queue] == [second_sync]


def test_reserve_starts_next_sync_when_slot_frees(queue, monkeypatch):
    monkeypatch.setattr(jobs_queue_module.settings.subsync, "concurrent_syncs", 2)
    first_sync = _add_sync(queue, "a.srt")
    second_sync = _add_sync(queue, "b.srt")
    third_sync = _add_sync(queue, "c.srt")

    first = queue._reserve_next_job()
    second = queue._reserve_next_job()
    assert first.job_id == first_sync
    assert second.job_id == second_sync
    assert queue._reserve_next_job() is None

    queue.jobs_running_queue.remove(first)
    third = queue._reserve_next_job()
    assert third.job_id == third_sync


def test_sync_still_counts_against_general_concurrent_jobs(queue, monkeypatch):
    monkeypatch.setattr(jobs_queue_module.settings.general, "concurrent_jobs", 1)
    monkeypatch.setattr(jobs_queue_module.settings.subsync, "concurrent_syncs", 3)
    first_sync = _add_sync(queue, "a.srt")
    _add_sync(queue, "b.srt")
    _add_other(queue, "series")

    assert queue._reserve_next_job().job_id == first_sync
    assert queue._reserve_next_job() is None
    assert len(queue.jobs_running_queue) == 1


def test_cancel_running_job_sets_cancel_event_and_get_job_finds_it(queue):
    job_id = _add_sync(queue, "a.srt")
    job = queue._reserve_next_job()

    assert queue.get_job(job_id) is job
    assert job.cancel_event.is_set() is False

    assert queue.cancel_running_job(job_id) is True
    assert job.cancelled is True
    assert job.cancel_event.is_set() is True


def test_removing_pending_job_runs_its_callback(queue, monkeypatch):
    _run_threads_inline(monkeypatch)
    calls = []
    job_id = _add_sync(queue, "a.srt", callback=lambda: calls.append("a.srt"))
    _add_sync(queue, "b.srt", callback=lambda: calls.append("b.srt"))

    assert queue.remove_job_from_pending_queue(job_id) is True
    assert calls == ["a.srt"]
    assert len(queue.jobs_pending_queue) == 1


def test_emptying_pending_queue_runs_callbacks_and_isolates_failures(
    queue, monkeypatch
):
    _run_threads_inline(monkeypatch)
    calls = []
    _add_sync(queue, "a.srt", callback=lambda: calls.append("a.srt"))
    _add_other(queue, "series")

    def failing_callback():
        raise RuntimeError("boom")

    _add_sync(queue, "c.srt", callback=failing_callback)
    _add_sync(queue, "b.srt", callback=lambda: calls.append("b.srt"))

    assert queue.empty_jobs_queue("pending") is True
    assert calls == ["a.srt", "b.srt"]
    assert list(queue.jobs_pending_queue) == []


def test_emptying_completed_or_failed_queue_does_not_run_callbacks(queue, monkeypatch):
    _run_threads_inline(monkeypatch)
    calls = []
    _add_sync(queue, "a.srt", callback=lambda: calls.append("a.srt"))
    job = queue._reserve_next_job()
    queue.jobs_running_queue.remove(job)
    queue.jobs_completed_queue.append(job)

    assert queue.empty_jobs_queue("completed") is True
    assert calls == []


def test_subsync_concurrent_syncs_setting_defaults_to_one():
    from app.config import settings

    assert isinstance(settings.subsync.concurrent_syncs, int)
    assert settings.subsync.concurrent_syncs >= 1


def test_inline_sync_slots_enforce_cap_and_block_queued_sync_admission(monkeypatch):
    import threading
    from app.config import settings
    from app.jobs_queue import JobCancelled, JobsQueue

    monkeypatch.setattr(settings.general, "concurrent_jobs", 4)
    monkeypatch.setattr(settings.subsync, "concurrent_syncs", 1)

    queue = JobsQueue()
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    active = []
    max_active = [0]
    lock = threading.Lock()

    def _run_inline(marker, entered_evt, wait_evt=None):
        with queue.sync_execution_slot(job_id=None, owns_sync_job=False):
            with lock:
                active.append(marker)
                max_active[0] = max(max_active[0], len(active))
            entered_evt.set()
            if wait_evt is not None:
                wait_evt.wait(5)
            with lock:
                active.remove(marker)

    t1 = threading.Thread(
        target=_run_inline, args=("inline1", first_entered, release_first)
    )
    t1.start()
    assert first_entered.wait(5)

    # While an inline sync holds the sole slot, a queued sync job must NOT be admitted.
    monkeypatch.setattr(jobs_queue_module, "event_stream", lambda **kwargs: None)
    _add_sync(queue, "queued.srt")
    queued_sync = queue.jobs_pending_queue[0]
    with queue._queue_lock:
        assert queue._sync_lane_has_room() is False
        assert queue._has_capacity_for(queued_sync) is False
        assert queue._sync_lane_is_full_only(queued_sync) is True

    # A second inline sync waits until the first releases its slot.
    t2 = threading.Thread(target=_run_inline, args=("inline2", second_entered, None))
    t2.start()
    assert not second_entered.wait(0.2)

    # A third waiting inline sync aborts promptly when cancelled.
    cancelled_flag = threading.Event()
    cancelled_flag.set()
    with pytest.raises(JobCancelled):
        with queue.sync_execution_slot(
            job_id=None, owns_sync_job=False, cancel=cancelled_flag.is_set
        ):
            pass

    release_first.set()
    t1.join(5)
    assert second_entered.wait(5)
    t2.join(5)
    assert max_active[0] == 1
    with queue._queue_lock:
        assert queue._sync_lane_has_room() is True


def test_sync_execution_slot_is_reentrant_and_honors_event_cancel(monkeypatch):
    import threading
    from app.config import settings
    from app.jobs_queue import JobCancelled, JobsQueue
    from subtitles import sync as sync_module

    monkeypatch.setattr(settings.general, "concurrent_jobs", 4)
    monkeypatch.setattr(settings.subsync, "concurrent_syncs", 1)
    monkeypatch.setattr(settings.subsync, "use_subsync", True)

    queue = JobsQueue()
    monkeypatch.setattr(sync_module, "jobs_queue", queue)

    # Same thread acquiring via auto_sync_slot before subtitle_write_locks and
    # re-entering sync_execution_slot inside sync_subtitles must never deadlock
    # or double-count.
    with sync_module.auto_sync_slot(None, job_id=None):
        with queue._queue_lock:
            assert queue._active_sync_count() == 1
        with queue.sync_execution_slot(job_id=None, owns_sync_job=False):
            with queue._queue_lock:
                assert queue._active_sync_count() == 1
        with queue._queue_lock:
            assert queue._active_sync_count() == 1
    with queue._queue_lock:
        assert queue._active_sync_count() == 0

    # A threading.Event cancel object cancels waiting callers immediately.
    cancel_evt = threading.Event()
    cancel_evt.set()
    with pytest.raises(JobCancelled):
        with sync_module.auto_sync_slot(None, job_id=None, cancel=cancel_evt):
            pass

    # When auto-sync is disabled, auto_sync_slot is a no-op.
    monkeypatch.setattr(settings.subsync, "use_subsync", False)
    with sync_module.auto_sync_slot(None, job_id=None):
        with queue._queue_lock:
            assert queue._active_sync_count() == 0
