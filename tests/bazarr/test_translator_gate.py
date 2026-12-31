"""The v2 gate: which engine answers, which causes close it, Lingarr as a legacy engine, and the switch.

Runs on SQLite, and on PostgreSQL when BAZARR_PG_TEST_URL is set.
"""

import pytest
from sqlalchemy.orm import scoped_session, sessionmaker

import translator_dispatch_helpers as helpers
from translator_dispatch_helpers import PLUGIN, MemoryPointers
from subtitles.tools.translate.runtime import gate
from subtitles.tools.translate.runtime.gate import GateHolds
from subtitles.tools.translate.runtime.store import TranslatorStore


class Env:
    def __init__(self, session):
        self.pointers = MemoryPointers()
        self.active = {PLUGIN}
        self.store = TranslatorStore(
            session,
            pointers=self.pointers,
            plugin_active=lambda pid: pid in self.active,
        )
        self.holds = GateHolds()
        self.workers = (
            object()
        )  # a worker port that is bound: anything but the unbound one

    def evaluate(self):
        return gate.evaluate(self.store, self.holds, self.workers)


@pytest.fixture(params=["sqlite", "postgres"])
def env(request, tmp_path):
    import sqlalchemy as sa

    engine, pg = helpers.make_engine(request.param, tmp_path)
    scoped = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    try:
        yield Env(scoped)
    finally:
        scoped.remove()
        engine.dispose()
        if pg:
            admin, schema = pg
            with admin.begin() as connection:
                connection.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
            admin.dispose()


def test_no_engine_selected_is_a_closed_gate_with_its_cause(env):
    result = env.evaluate()
    assert (result.available, result.cause) == (False, gate.NO_ENGINE)
    assert result.reason == "No translator is configured"


def test_a_selected_engine_that_no_longer_exists_closes_the_gate(env):
    env.pointers.engine = 99
    assert env.evaluate().cause == gate.ENGINE_MISSING


def test_the_official_engine_needs_a_usable_connection(env):
    instance = env.store.create_instance(PLUGIN)
    env.pointers.engine = instance.id
    closed = env.evaluate()
    assert (closed.available, closed.cause) == (False, gate.NOT_CONFIGURED)
    assert "back ends" in closed.reason
    env.store.add_connection(instance.id, "openrouter", model="m")
    assert env.evaluate().available is True


def test_the_cause_is_named_for_each_way_an_engine_is_not_configured(env):
    instance = env.store.create_instance(PLUGIN)
    env.store.add_connection(instance.id, "openrouter", model="m")
    env.pointers.engine = instance.id
    env.active.clear()
    assert "plugin is not installed" in env.evaluate().reason
    env.active.add(PLUGIN)
    env.store.set_instance_enabled(instance.id, False)
    env.pointers.engine = (
        instance.id
    )  # turning an engine off lets the pointer go; put it back for the check
    assert env.evaluate().reason == "The selected translator is turned off"


def test_a_migrated_engine_awaiting_install_closes_the_gate_until_it_is_released(env):
    instance = env.store.create_instance(PLUGIN)
    env.store.add_connection(instance.id, "openrouter", model="m")
    env.pointers.engine = instance.id
    env.holds.hold_for_install(instance.id)
    closed = env.evaluate()
    assert (closed.available, closed.cause) == (False, gate.AWAITING_INSTALL)
    env.holds.release_install(instance.id)
    assert env.evaluate().available is True


def test_a_gate_that_cannot_read_the_configuration_is_closed_and_says_why(env):
    class Broken:
        def pointers(self):
            raise RuntimeError("the database is gone")

    result = gate.evaluate(Broken(), env.holds)
    assert (result.available, result.cause) == (
        False,
        gate.UNREADABLE,
    ) and "database is gone" in result.reason


def test_a_plugin_engine_is_not_available_while_no_worker_is_bound_and_says_so(env):
    from subtitles.tools.translate.runtime.workers import UnboundWorkers

    instance = env.store.create_instance(PLUGIN)
    env.store.add_connection(instance.id, "openrouter", model="m")
    env.pointers.engine = instance.id
    closed = gate.evaluate(env.store, env.holds, UnboundWorkers())
    assert (closed.available, closed.cause) == (False, gate.WORKERS_UNBOUND)
    assert "not available yet" in closed.reason and "worker" in closed.reason
    assert gate.evaluate(env.store, env.holds, env.workers).available is True


def test_the_default_is_the_bound_port_and_nothing_is_bound_until_the_worker_is_set_up(
    env,
):
    from subtitles.tools.translate.runtime import workers

    assert workers.is_bound() is False
    instance = env.store.create_instance(PLUGIN)
    env.store.add_connection(instance.id, "openrouter", model="m")
    env.pointers.engine = instance.id
    assert gate.evaluate(env.store, env.holds).cause == gate.WORKERS_UNBOUND
    answer = gate.translation_gate(env.store, env.holds)
    assert tuple(answer)[0] is False and "not available yet" in answer.reason
    workers.bind(env.workers)
    try:
        assert (
            workers.is_bound() is True
            and gate.evaluate(env.store, env.holds).available is True
        )
    finally:
        workers.unbind()


def test_with_the_runtime_on_translation_available_is_the_gates_answer(
    env, monkeypatch
):
    from subtitles.tools.translate import availability

    monkeypatch.setattr(availability, "runtime_active", lambda: True)
    monkeypatch.setattr(
        gate,
        "evaluate",
        lambda store=None, holds=None, workers=None: gate.GateResult(
            False, "closed here", "x"
        ),
    )
    answer = availability.translation_available()
    assert tuple(answer) == (False, "closed here")
    # A named type is ignored: the selected engine answers.
    assert tuple(availability.translation_available("openrouter")) == (
        False,
        "closed here",
    )


def test_with_missing_tables_translation_available_reports_unavailable(monkeypatch):
    from subtitles.tools.translate import availability, runtime

    monkeypatch.setattr(runtime, "runtime_v2_enabled", lambda: False)
    assert availability.runtime_active() is False
    assert tuple(availability.translation_available()) == (
        False,
        availability.RUNTIME_UNAVAILABLE,
    )
