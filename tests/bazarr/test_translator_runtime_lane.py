"""The translation lane under the v2 runtime: passed over when full so other work proceeds."""

import pytest

import app.database  # noqa: F401

TRANSLATION = ("subtitles.tools.translate.main", "translate_subtitles_file")
EDITOR_TRANSLATION = ("subtitles.tools.translate.editor", "translate_editor_lines")
MASS_OPERATION = ("subtitles.mass_operations", "mass_batch_operation")
SEARCH = ("tests.fake", "work")
CHILDREN = 20


@pytest.fixture
def queue(monkeypatch):
    from app.jobs_queue import JobsQueue

    monkeypatch.setattr("app.jobs_queue.event_stream", lambda *args, **kwargs: None)
    return JobsQueue()


@pytest.fixture
def limits(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings.general, "concurrent_jobs", 4)
    monkeypatch.setattr(settings.translator, "openrouter_max_concurrent", 1)


@pytest.fixture
def runtime_ready(monkeypatch):
    monkeypatch.setattr(
        "subtitles.tools.translate.runtime.runtime_v2_enabled", lambda: True
    )


def _feed(queue, name, job, index):
    module, func = job
    return queue.feed_jobs_pending_queue(
        job_name=name, module=module, func=func, kwargs={"index": index}
    )


def _one_parent_behind_twenty_children(queue):
    """One translation already holds the only lane slot, twenty children wait, the parent is queued last."""
    _feed(queue, "Translating running (EN to FR)", TRANSLATION, 0)
    assert queue._reserve_next_job().func == "translate_subtitles_file"
    for index in range(1, CHILDREN + 1):
        _feed(queue, f"Translating child {index} (EN to FR)", TRANSLATION, index)
    _feed(queue, "Mass translate", MASS_OPERATION, 99)


def _running_translations(queue):
    from app.jobs_queue import is_translation_job

    return sum(1 for job in queue.jobs_running_queue if is_translation_job(job))


def test_the_parent_is_not_held_behind_children_waiting_for_the_lane(
    queue, limits, runtime_ready
):
    _one_parent_behind_twenty_children(queue)

    parent = queue._reserve_next_job()

    assert parent is not None and parent.func == "mass_batch_operation", (
        "the parent waited behind its children"
    )
    assert _running_translations(queue) == 1, "the parent took a translation slot"
    assert queue._reserve_next_job() is None, "a child ran past the lane cap"
    assert len(queue.jobs_pending_queue) == CHILDREN


def test_children_still_run_in_order_one_at_a_time(queue, limits, runtime_ready):
    _one_parent_behind_twenty_children(queue)
    queue._reserve_next_job()  # the parent
    started = []
    for _ in range(CHILDREN):
        running = next(
            job
            for job in queue.jobs_running_queue
            if job.func == "translate_subtitles_file"
        )
        queue.jobs_running_queue.remove(running)  # it finished
        child = queue._reserve_next_job()
        assert child is not None and _running_translations(queue) == 1
        started.append(child.kwargs["index"])
        assert queue._reserve_next_job() is None
    assert started == list(range(1, CHILDREN + 1))


def test_a_search_behind_a_full_lane_starts(queue, limits, runtime_ready):
    _feed(queue, "Translating a (EN to FR)", TRANSLATION, 0)
    _feed(queue, "Translating b (EN to FR)", EDITOR_TRANSLATION, 1)
    _feed(queue, "Searching", SEARCH, 2)

    assert queue._reserve_next_job().func == "translate_subtitles_file"
    assert queue._reserve_next_job().func == "work"
    assert queue._reserve_next_job() is None


def test_a_full_general_limit_still_holds_everything(queue, monkeypatch, runtime_ready):
    from app.config import settings

    monkeypatch.setattr(settings.general, "concurrent_jobs", 1)
    monkeypatch.setattr(settings.translator, "openrouter_max_concurrent", 1)
    _feed(queue, "Translating a (EN to FR)", TRANSLATION, 0)
    _feed(queue, "Translating b (EN to FR)", TRANSLATION, 1)
    _feed(queue, "Searching", SEARCH, 2)

    assert queue._reserve_next_job() is not None
    assert queue._reserve_next_job() is None


def test_the_consumer_checks_the_tables_outside_the_lock(queue, limits, monkeypatch):
    from subtitles.tools.translate import runtime

    held = []
    monkeypatch.setattr(
        runtime,
        "runtime_v2_enabled",
        lambda: held.append(queue._queue_lock._is_owned()) or True,
    )
    queue._warm_translation_runtime_check()
    assert held == [False]


def test_the_lane_is_still_the_same_two_functions():
    from app.jobs_queue import TRANSLATION_JOBS

    assert TRANSLATION_JOBS == frozenset({TRANSLATION, EDITOR_TRANSLATION})


def test_the_tables_only_the_migration_makes_are_left_out_of_the_boot_create_all(
    tmp_path,
):
    import sqlalchemy as sa

    from app import database

    assert database.MIGRATION_ONLY_TABLES >= {
        "translator_jobs",
        "translator_checkpoints",
    }
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'boot.db'}")
    try:
        # The boot's create_all with an ordinary table added, to show the filter lets the others through.
        ordinary = "table_settings_languages"
        names = set(database.MIGRATION_ONLY_TABLES) | {ordinary}
        wanted = [
            table for table in database.metadata.sorted_tables if table.name in names
        ]
        assert {table.name for table in wanted} == names
        database.metadata.create_all(
            engine,
            tables=[
                table
                for table in wanted
                if table.name not in database.MIGRATION_ONLY_TABLES
            ],
        )
        assert set(sa.inspect(engine).get_table_names()) == {ordinary}
    finally:
        engine.dispose()
