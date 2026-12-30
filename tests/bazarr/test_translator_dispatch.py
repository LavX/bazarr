"""Dispatch: the engine choice, connection failover, decline and fallback, budget, checkpoints, history and
the error classes, against a real worker pool running a scripted fake translator over protocol v2.

Runs on SQLite, and on PostgreSQL when BAZARR_PG_TEST_URL is set.
"""

import errno
import json
import threading
import time
from datetime import datetime, timedelta

import pytest

import translator_dispatch_helpers as helpers
from translator_dispatch_helpers import (
    KEY,
    LINES,
    PLUGIN,
    SECOND_PLUGIN,
    SOURCE,
    TARGET,
    make_spec,
    usd,
)
from subtitles.tools.translate.runtime import failure as fail
from subtitles.tools.translate.runtime.dispatch import (
    DispatchFailed,
    Declined,
    GateClosed,
    LegacyDeclined,
    LegacyResult,
)
from subtitles.tools.translate.runtime.jobs import TranslationJobs
from subtitles.tools.translate.runtime.store import CONNECTION
from subtitles.tools.translate.runtime.usage import CostLimits, UsageLedger


@pytest.fixture(params=["sqlite", "postgres"])
def env(request, tmp_path):
    yield from helpers.build_env(request.param, tmp_path)


def two_connections(env):
    instance = env.engine()
    first = env.connection(instance, model="model-a")
    second = env.connection(instance, model="model-b")
    return instance, first, second


# ------------------------------------------------------------------------------------------------ the happy path


def test_a_job_runs_on_its_connection_and_is_recorded_everywhere(env):
    instance = env.engine()
    connection = env.connection(
        instance, price_input_per_million=1.0, price_output_per_million=2.0
    )
    env.scripts[PLUGIN] = {"*": [{"reserve": 0.001, "cost": 0.0004, "tokens": 40}]}
    outcome = env.dispatcher().run(make_spec())
    outcome.complete()

    assert outcome.kind == "lines" and outcome.partial_error is None
    assert outcome.lines == [f"[fr] {line}" for line in LINES]
    assert (
        outcome.plugin_id == PLUGIN and outcome.engine_name == "AI Subtitle Translator"
    )
    job = env.last_job()
    assert job.state == "completed" and job.engine_instance_id == instance.id
    assert (
        job.release_digest == "digest-a" and job.settings_revision == instance.revision
    )
    assert env.checkpoints() == [], "a finished job keeps no checkpoint"
    row = env.history(job)
    assert (row["status"], row["plugin_id"], row["plugin_version"]) == (
        "completed",
        PLUGIN,
        "2.2.0",
    )
    assert row["media_title"] == "Film" and row["target_language"] == "fr"
    assert [item["connection_id"] for item in row["connections"]] == [connection.id]
    taken = row["connections"][0]
    assert (
        taken["batches"] == 3
        and taken["models"] == ["model-a"]
        and taken["attempts"] == 1
    )
    assert taken["input_tokens"] == 120 and row["cost_micros"] == 3 * usd(0.0004)
    ledger = UsageLedger(env.session, clock=env.clock)
    assert ledger.job_hold(str(job.id)) == 0, (
        "the job's budget is released when it ends"
    )


def test_what_the_worker_is_sent_and_how_secrets_travel(env):
    instance = env.engine(settings={"credit_line": "hi"})
    connection = env.connection(
        instance, backend="openai_compatible", model="m1", price_input_per_million=3.0
    )
    env.store.set_secret(
        (CONNECTION, connection.id),
        "api_key",
        KEY,
        destinations=frozenset({"http://lan.example.test:1234/v1"}),
    )
    env.dispatcher().run(make_spec(target="zt", source_language="en"))

    request = env.requests()[0]
    sent = request["request"]
    assert sent["target"] == {
        "code": "zh-TW",
        "name": "Chinese (Traditional)",
        "script": "Hant",
        "rtl": False,
    }
    assert sent["source"]["code"] == "en"
    assert [line["text"] for line in sent["lines"]] == LINES
    assert sent["media"] == {"type": "movie", "title": "Film", "year": 2020}
    assert sent["config"]["settings"] == {"credit_line": "hi"}
    wire = sent["config"]["connection"]
    assert wire["id"] == str(connection.id) and wire["type"] == "openai_compatible"
    assert (
        wire["settings"]["model"] == "m1"
        and wire["settings"]["price_input_per_million"] == 3.0
    )
    assert sent["checkpoints"] == [] and sent["budget"] is None
    assert KEY not in json.dumps(sent), "a secret is not part of the request"
    assert request["secrets"] == {"api_key": KEY}


def test_a_secret_never_follows_a_new_destination(env):
    instance = env.engine()
    connection = env.connection(instance, backend="openai_compatible")
    other = env.connection(instance, backend="openai_compatible", model="model-b")
    env.store.set_secret(
        (CONNECTION, connection.id),
        "api_key",
        KEY,
        destinations=frozenset({"http://old.example.test/v1"}),
    )
    # The address the connection uses now is not the one the key was entered for: the key is not sent, and
    # the next connection serves the job.
    env.dispatcher().run(make_spec())
    assert env.served() == [str(other.id)]
    assert KEY not in json.dumps(env.requests())
    row = env.history(env.last_job())
    assert {item["connection_id"]: item["failed_over"] for item in row["connections"]}[
        connection.id
    ] is True


def test_languages_reach_the_engine_as_tags_with_a_right_to_left_flag_and_marks_are_added(
    env,
):
    env.ai_engine()
    outcome = env.dispatcher().run(make_spec(target="he"))
    sent = env.requests()[0]["request"]
    assert sent["target"] == {
        "code": "he",
        "name": "Hebrew",
        "script": "Hebr",
        "rtl": True,
    }
    assert outcome.lines[0] == "‫[he] One‬"


# --------------------------------------------------------------------------------------- order and failover


def test_connections_are_tried_in_list_order_and_unusable_ones_are_skipped(env):
    instance, first, second = two_connections(env)
    env.store.update_connection(first.id, schema=helpers_schema(), enabled=False)
    env.dispatcher().run(make_spec())
    assert env.served() == [str(second.id)] * 1


def helpers_schema():
    from subtitles.tools.translate.runtime.destinations import DestinationSchema

    return DestinationSchema()


@pytest.mark.parametrize(
    "code",
    ["rate_limited", "quota_exhausted", "auth_required", "dependency_unavailable"],
)
def test_these_failures_move_to_the_next_connection_and_it_continues_from_the_checkpoints(
    env, code
):
    instance, first, second = two_connections(env)
    env.scripts[PLUGIN] = {
        str(first.id): [{"fail": {"code": code, "message": "no"}, "fail_at_batch": 1}]
    }
    outcome = env.dispatcher().run(make_spec())
    outcome.complete()

    assert env.served() == [str(first.id), str(second.id)]
    # The first connection translated one batch before it failed; the second took it from the checkpoint.
    assert outcome.lines == [
        "ck:[fr] One",
        "ck:[fr] Two",
        "[fr] Three",
        "[fr] Four",
        "[fr] Five",
    ]
    job = env.last_job()
    row = env.history(job)
    assert row["status"] == "completed" and row["failovers"] == 1
    by_connection = {item["connection_id"]: item for item in row["connections"]}
    assert (
        by_connection[first.id]["failed_over"] is True
        and by_connection[first.id]["last_error_class"] == code
    )
    assert (
        by_connection[first.id]["batches"] == 1
        and by_connection[second.id]["batches"] == 2
    )
    assert by_connection[second.id]["failed_over"] is False


def test_a_connection_that_failed_over_before_any_batch_is_on_record(env):
    instance, first, second = two_connections(env)
    env.scripts[PLUGIN] = {
        str(first.id): [{"fail": {"code": "auth_required", "message": "no"}}]
    }
    env.dispatcher().run(make_spec())
    by_connection = {
        item["connection_id"]: item
        for item in env.history(env.last_job())["connections"]
    }
    assert (
        by_connection[first.id]["batches"] == 0
        and by_connection[first.id]["attempts"] == 1
    )
    assert by_connection[first.id]["failed_over"] is True


@pytest.mark.parametrize("code", ["invalid_config", "internal"])
def test_other_failures_never_move_to_the_next_connection(env, code):
    instance, first, second = two_connections(env)
    env.scripts[PLUGIN] = {str(first.id): [{"fail": {"code": code, "message": "bad"}}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.error_class == code
    assert env.served() == [str(first.id)]


def test_a_content_error_ends_the_job_for_good_and_drops_its_checkpoints(env):
    instance, first, _second = two_connections(env)
    env.scripts[PLUGIN] = {
        str(first.id): [
            {"fail": {"code": "invalid_config", "message": "bad"}, "fail_at_batch": 1}
        ]
    }
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.retry_later is False
    job = env.last_job()
    assert (job.state, job.error_class) == ("failed", "invalid_config")
    assert env.checkpoints() == []
    assert env.history(job)["status"] == "failed"


def test_an_exhausted_list_fails_the_job_to_be_retried_later_and_never_declines(env):
    instance, first, second = two_connections(env)
    fallback = env.engine(SECOND_PLUGIN, select=False)
    env.pointers.fallback = fallback.id
    env.scripts[PLUGIN] = {
        "*": [
            {
                "fail": {
                    "code": "rate_limited",
                    "message": "slow down",
                    "retry_after": 120,
                },
                "fail_at_batch": 1,
            }
        ]
    }
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert (
        caught.value.error_class == "rate_limited" and caught.value.retry_later is True
    )
    assert caught.value.retry_at == datetime(2026, 11, 15, 12, 2, 0)
    assert env.served() == [str(first.id), str(second.id)], (
        "the fallback engine was never asked"
    )
    job = env.last_job()
    assert job.state == "awaiting_retry" and job.error_class == "rate_limited"
    assert len(env.checkpoints()) == 1, "the finished batch is kept for the retry"
    row = env.history(job)
    assert row["status"] == "awaiting_retry" and row["declined_by_instance_id"] is None


def test_a_connection_inside_a_reported_retry_time_is_skipped_by_the_next_job(env):
    instance, first, second = two_connections(env)
    env.scripts[PLUGIN] = {
        str(first.id): [
            {"fail": {"code": "rate_limited", "message": "x", "retry_after": 60}},
            {},
        ]
    }
    dispatcher = env.dispatcher()
    dispatcher.run(make_spec())
    assert env.served() == [str(first.id), str(second.id)]
    dispatcher.run(make_spec(source_key="/media/other.en.srt"))
    assert env.served()[2:] == [str(second.id)], (
        "the limited connection is left alone for its retry time"
    )
    env.monotonic.advance(61)
    dispatcher.run(make_spec(source_key="/media/third.en.srt"))
    assert env.served()[3:] == [str(first.id)]


def test_a_refused_connect_is_the_sandbox_and_neither_fails_over_nor_retries(env):
    instance, first, second = two_connections(env)
    env.scripts[PLUGIN] = {str(first.id): [{"blocked": True}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert (
        caught.value.error_class == fail.SANDBOX_BLOCKED
        and caught.value.retry_later is False
    )
    assert "Bazarr+" in caught.value.message and "network rule" in caught.value.message
    assert env.served() == [str(first.id)], "the next connection was not tried"
    job = env.last_job()
    assert (job.state, job.error_class) == ("failed", "sandbox_blocked")


# --------------------------------------------------------------------------------------- decline and fallback


def decline(message="the language is not supported"):
    return {"fail": {"code": "declined", "message": message}}


def test_a_decline_goes_to_the_fallback_engine_once(env):
    env.engine(SECOND_PLUGIN)
    fallback = env.engine(PLUGIN, select=False)
    env.connection(fallback)
    env.pointers.fallback = fallback.id
    env.scripts[SECOND_PLUGIN] = {"*": [decline()]}
    outcome = env.dispatcher().run(make_spec())
    outcome.complete()

    assert outcome.engine_instance_id == fallback.id and outcome.plugin_id == PLUGIN
    job = env.last_job()
    assert job.state == "completed" and job.engine_instance_id == fallback.id
    row = env.history(job)
    assert row["declined_by_instance_id"] == env.pointers.engine
    assert (
        row["taken_over_by_instance_id"] == fallback.id
        and "not supported" in row["declined_reason"]
    )
    assert row["plugin_id"] == PLUGIN, "the row names the engine that served the job"


def test_the_fallback_declining_too_ends_the_job_declined_with_both_reasons(env):
    env.engine(SECOND_PLUGIN)
    fallback = env.ai_engine(select=False)
    env.pointers.fallback = fallback.id
    env.scripts[SECOND_PLUGIN] = {"*": [decline("first no")]}
    env.scripts[PLUGIN] = {"*": [decline("second no")]}
    with pytest.raises(Declined) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.reasons == ["first no", "second no"]
    job = env.last_job()
    assert (job.state, job.error_class) == ("failed", "declined")
    row = env.history(job)
    assert (
        row["status"] == "declined" and row["declined_reason"] == "first no; second no"
    )
    assert len(env.served()) == 2 and env.served()[0] == "-", (
        "each engine was asked once"
    )


def test_a_decline_without_a_fallback_ends_declined(env):
    env.engine(SECOND_PLUGIN)
    env.scripts[SECOND_PLUGIN] = {"*": [decline()]}
    with pytest.raises(Declined):
        env.dispatcher().run(make_spec())
    assert env.history(env.last_job())["taken_over_by_instance_id"] is None


def test_a_terminal_decline_history_fault_leaves_the_job_awaiting_retry(env):
    from sqlalchemy.exc import DBAPIError
    from translator_dispatch_helpers import reject_history_update

    env.engine(SECOND_PLUGIN)
    env.scripts[SECOND_PLUGIN] = {"*": [decline()]}
    with reject_history_update(env.session, "declined"):
        with pytest.raises(DBAPIError, match="fixture history write failed"):
            env.dispatcher().run(make_spec())

    job = env.last_job()
    assert (job.state, job.error_class) == ("awaiting_retry", "internal")
    history = env.history(job)
    assert history["status"] == "awaiting_retry" and history["declined_reason"] is None

    env.ai_engine()
    output = env.dispatcher().run(make_spec())
    output.complete()
    assert (env.last_job().id, env.last_job().state) == (job.id, "completed")
    assert env.history(job)["status"] == "completed"


def test_a_fallback_that_is_not_configured_is_skipped_with_a_notice(env):
    env.engine(SECOND_PLUGIN)
    fallback = env.engine(PLUGIN, select=False)
    env.connection(fallback, enabled=False)
    env.pointers.fallback = fallback.id
    env.scripts[SECOND_PLUGIN] = {"*": [decline()]}
    with pytest.raises(Declined):
        env.dispatcher().run(make_spec())
    assert env.served() == ["-"], "the unconfigured fallback was not asked"


def test_the_notice_for_a_skipped_fallback_names_the_cause(env):
    env.engine(SECOND_PLUGIN)
    fallback = env.engine(PLUGIN, select=False)
    env.pointers.fallback = fallback.id
    env.holds.pause_for_drain(fallback.id)
    outcome = env.dispatcher().run(make_spec())
    assert [notice.code for notice in outcome.notices] == ["fallback_skipped"]
    assert "paused" in outcome.notices[0].message


def test_the_fallback_starts_from_its_own_checkpoints(env):
    env.engine(SECOND_PLUGIN)
    fallback = env.ai_engine(select=False)
    env.pointers.fallback = fallback.id
    env.scripts[SECOND_PLUGIN] = {
        "*": [{"fail": {"code": "declined", "message": "no"}, "fail_at_batch": 1}]
    }
    outcome = env.dispatcher().run(make_spec())
    assert outcome.lines == [f"[fr] {line}" for line in LINES], (
        "nothing the first engine did was reused"
    )


# ---------------------------------------------------------------------------------------------- a pinned job


def test_a_pinned_connection_gives_its_result_or_its_error_and_nothing_else(env):
    instance, first, second = two_connections(env)
    fallback = env.engine(SECOND_PLUGIN, select=False)
    env.pointers.fallback = fallback.id
    env.scripts[PLUGIN] = {
        str(second.id): [{"fail": {"code": "rate_limited", "message": "slow"}}]
    }
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    assert caught.value.error_class == "rate_limited"
    assert env.served() == [str(second.id)], (
        "no failover to the first connection, no fallback engine"
    )
    env.scripts[PLUGIN] = {}


def test_the_pin_a_manual_pick_recorded_on_the_job_is_honoured(env):
    instance, first, second = two_connections(env)
    jobs = TranslationJobs(env.session, clock=env.clock)
    jobs.request(SOURCE, TARGET, manual=True, pinned_connection_id=second.id)
    # The library job's spec names no pin: the record the request made carries it.
    env.dispatcher().run(make_spec(pin_from_job=True))
    assert env.served() == [str(second.id)]


def test_a_pinned_engine_with_no_back_ends_runs_alone_whatever_engine_is_selected(env):
    from subtitles.tools.translate.pick import pin_value

    env.ai_engine()
    pinned = env.engine(SECOND_PLUGIN, select=False)
    outcome = env.dispatcher().run(
        make_spec(pinned_connection_id=pin_value(engine_id=pinned.id))
    )
    outcome.complete()
    assert (
        outcome.engine_instance_id == pinned.id and outcome.plugin_id == SECOND_PLUGIN
    )
    assert env.served() == ["-"], (
        "one attempt, on the picked engine, and the selected one was never asked"
    )


def test_a_pinned_engine_gives_its_result_or_its_error_with_no_fallback(env):
    from subtitles.tools.translate.pick import pin_value

    fallback = env.ai_engine()
    pinned = env.engine(SECOND_PLUGIN, select=False)
    env.pointers.fallback = fallback.id
    env.scripts[SECOND_PLUGIN] = {"*": [decline("not for this pair")]}
    with pytest.raises(Declined) as caught:
        env.dispatcher().run(
            make_spec(pinned_connection_id=pin_value(engine_id=pinned.id))
        )
    assert caught.value.reasons == ["not for this pair"]
    assert env.served() == ["-"], "the fallback engine was not asked"


def test_the_engine_a_manual_pick_recorded_on_the_job_is_honoured(env):
    from subtitles.tools.translate.pick import pin_value

    env.ai_engine()
    pinned = env.engine(SECOND_PLUGIN, select=False)
    jobs = TranslationJobs(env.session, clock=env.clock)
    jobs.request(
        SOURCE, TARGET, manual=True, pinned_connection_id=pin_value(engine_id=pinned.id)
    )
    env.dispatcher().run(make_spec(pin_from_job=True))  # the spec itself names no pin
    assert env.last_job().engine_instance_id == pinned.id


def test_a_pinned_engine_that_has_back_ends_or_is_gone_closes_the_job(env):
    from subtitles.tools.translate.pick import pin_value

    instance = env.ai_engine()
    with pytest.raises(GateClosed) as caught:
        env.dispatcher().run(
            make_spec(pinned_connection_id=pin_value(engine_id=instance.id))
        )
    assert "has back ends" in caught.value.reason
    with pytest.raises(GateClosed) as gone:
        env.dispatcher().run(
            make_spec(
                source_key="/media/other.en.srt",
                pinned_connection_id=pin_value(engine_id=404),
            )
        )
    assert "no longer exists" in gone.value.reason and env.requests() == []


def test_a_pick_respects_the_retry_time_the_back_end_reported(env):
    from subtitles.tools.translate.runtime import failure as fail

    instance, first, second = two_connections(env)
    env.windows.note(
        second.id, fail.AttemptFailure("rate_limited", "slow down", retry_after=600.0)
    )
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    assert (
        caught.value.error_class == "rate_limited" and caught.value.retry_later is True
    )
    assert "asked to be left alone" in caught.value.message
    assert env.requests() == [], "the back end was not asked inside its retry time"
    job = env.last_job()
    assert (job.state, job.error_class) == ("awaiting_retry", "rate_limited")
    # Once the time has passed the pick runs.
    env.monotonic.advance(601)
    env.dispatcher().run(
        make_spec(pinned_connection_id=second.id, source_key="/media/other.en.srt")
    )
    assert env.served() == [str(second.id)]


def _fail_once_on(env, connection, code="rate_limited"):
    env.scripts[PLUGIN] = {
        str(connection.id): [
            {
                "fail": {"code": code, "message": "slow", "retry_after": 30.0},
                "fail_at_batch": 1,
            },
            {},
        ]
    }


def test_a_new_pick_replaces_the_old_one_and_resets_its_checkpoints(env):
    instance, first, second = two_connections(env)
    _fail_once_on(env, first)
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec(pinned_connection_id=first.id))
    before = env.last_job()
    assert before.pinned_connection_id == first.id and len(env.checkpoints()) == 1
    env.monotonic.advance(60)
    env.clock.advance(minutes=5)
    env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    after = env.last_job()
    assert after.id != before.id and after.pinned_connection_id == second.id
    assert env.served()[-1] == str(second.id)
    assert env.history(before)["status"] == "superseded"
    assert jobs_state(env, before.id) == "superseded"


def jobs_state(env, job_id):
    return TranslationJobs(env.session, clock=env.clock).get(job_id).state


def test_a_request_with_no_pick_does_not_inherit_the_pick_of_an_earlier_one(env):
    instance, first, second = two_connections(env)
    _fail_once_on(env, second)
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    row = env.last_job()
    assert row.pinned_connection_id == second.id and row.state == "awaiting_retry"
    env.monotonic.advance(60)
    # The editor makes its record in the dispatcher and names no pick.
    env.dispatcher().run(make_spec())
    served = env.served()
    assert served[-1] == str(first.id), (
        "the automatic request went to the first back end, not the picked one"
    )
    assert env.last_job().pinned_connection_id is None and env.last_job().manual == 0


def test_a_retry_of_the_same_pick_keeps_its_pick(env):
    instance, first, second = two_connections(env)
    _fail_once_on(env, second)
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    env.monotonic.advance(60)
    env.clock.advance(minutes=5)
    job_id = env.last_job().id
    env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    assert env.last_job().id == job_id and env.served()[-1] == str(second.id)


def test_the_editor_asking_again_with_the_same_pick_waits_out_the_time_stored_on_the_job(
    env,
):
    """An engine with no back ends has no in-memory window, so the time on the job is all that holds it."""
    from subtitles.tools.translate.pick import pin_value

    env.ai_engine()
    google = env.engine(SECOND_PLUGIN, select=False)
    pin = pin_value(engine_id=google.id)
    env.scripts[SECOND_PLUGIN] = {
        "*": [
            {"fail": {"code": "rate_limited", "message": "slow", "retry_after": 600.0}},
            {},
        ]
    }
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec(pinned_connection_id=pin))
    asked = len(env.requests())
    row = env.last_job()
    assert row.state == "awaiting_retry" and row.retry_at is not None
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec(pinned_connection_id=pin))
    assert (
        "waits to be retried" in caught.value.message
        and caught.value.retry_later is True
    )
    assert caught.value.error_class == "rate_limited"
    assert len(env.requests()) == asked, (
        "the engine was not asked inside the time it requested"
    )
    assert env.last_job().id == row.id and env.last_job().state == "awaiting_retry"
    # Once the time has come the same pick runs.
    env.clock.advance(minutes=11)
    env.monotonic.advance(700)
    env.dispatcher().run(make_spec(pinned_connection_id=pin))
    assert len(env.requests()) == asked + 1


def test_the_editor_asking_again_after_a_cost_cap_is_not_held(env):
    from subtitles.tools.translate.pick import pin_value

    google = env.engine(SECOND_PLUGIN, select=False)
    pin = pin_value(engine_id=google.id)
    jobs = TranslationJobs(env.session, clock=env.clock)
    row = jobs.request(SOURCE, TARGET, manual=True, pinned_connection_id=pin)
    jobs.start(
        row.job_id, source_digest="d", engine_instance_id=google.id, settings_revision=1
    )
    jobs.await_retry(
        row.job_id, "month_cap", "spent", retry_at=env.clock() + timedelta(days=20)
    )
    env.dispatcher().run(make_spec(pinned_connection_id=pin))
    assert env.served() == ["-"]


def test_a_pinned_connection_that_cannot_be_used_closes_the_job(env):
    instance, first, second = two_connections(env)
    env.store.update_connection(second.id, schema=helpers_schema(), enabled=False)
    with pytest.raises(GateClosed) as caught:
        env.dispatcher().run(make_spec(pinned_connection_id=second.id))
    assert "cannot be used" in caught.value.reason and env.requests() == []


# ------------------------------------------------------------------------------------------------- the gate


def test_a_job_whose_gate_closed_while_it_waited_ends_quietly_and_asks_nobody(env):
    instance = env.engine()
    env.connection(instance)
    env.active.discard(PLUGIN)
    with pytest.raises(GateClosed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.cause == "not_configured" and env.requests() == []
    job = env.last_job()
    assert (job.state, job.error_class) == ("cancelled", "gate_closed")
    assert env.checkpoints() == []
    row = env.history(job)
    assert row["status"] == "declined" and row["error_class"] == "gate_closed"


@pytest.mark.parametrize(
    "hold, cause", [("install", "awaiting_install"), ("drain", "sidecar_drain")]
)
def test_the_two_holds_close_the_gate_for_the_selected_engine(env, hold, cause):
    instance = env.engine()
    env.connection(instance)
    (env.holds.hold_for_install if hold == "install" else env.holds.pause_for_drain)(
        instance.id
    )
    with pytest.raises(GateClosed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.cause == cause


def test_no_engine_selected_closes_the_gate(env):
    with pytest.raises(GateClosed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.cause == "no_engine"


# ------------------------------------------------------------------------------------------------ the budget


def test_the_job_budget_is_reserved_at_dispatch_and_handed_to_the_plugin(env):
    instance = env.engine()
    env.connection(instance)
    env.limits = CostLimits(month_cap=usd(10), job_cap=usd(2), translation_limit=2)
    env.dispatcher().run(make_spec())
    assert env.requests()[0]["request"]["budget"] == 2.0


def test_without_a_job_cap_the_budget_is_an_equal_share_of_the_months_remainder(env):
    instance = env.engine()
    env.connection(instance)
    env.limits = CostLimits(month_cap=usd(10), translation_limit=4)
    env.dispatcher().run(make_spec())
    assert env.requests()[0]["request"]["budget"] == 2.5


def test_with_the_month_spent_a_free_connection_runs_and_a_priced_one_is_skipped(env):
    instance = env.engine()
    priced = env.connection(
        instance,
        model="paid",
        price_input_per_million=1.0,
        price_output_per_million=1.0,
    )
    free = env.connection(instance, model="local")
    env.limits = CostLimits(month_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget("other-job", env.limits)  # takes the whole month
    ledger.reserve_call("other-job", "c", worst_case_micros=usd(1), limits=env.limits)
    ledger.release_job("other-job")
    outcome = env.dispatcher().run(make_spec())
    assert outcome.kind == "lines"
    assert env.served() == [str(free.id)], "the priced connection was not asked"
    sent = env.requests()[0]["request"]
    assert sent["budget"] == 0.0 and priced.id != free.id


def test_with_the_month_spent_and_only_priced_connections_the_job_waits_for_next_month(
    env,
):
    instance = env.engine()
    env.connection(instance, price_input_per_million=1.0, price_output_per_million=1.0)
    env.limits = CostLimits(month_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget("other-job", env.limits)
    ledger.reserve_call("other-job", "c", worst_case_micros=usd(1), limits=env.limits)
    ledger.release_job("other-job")
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.error_class == "month_cap" and caught.value.retry_later is True
    assert caught.value.retry_at == datetime(2026, 12, 1)
    assert env.requests() == [], "no attempt was made"
    job = env.last_job()
    assert (job.state, job.error_class) == ("awaiting_retry", "month_cap")


def test_a_reservation_that_does_not_fit_stops_the_attempt_as_a_budget_failure(env):
    instance = env.engine()
    env.connection(instance, price_input_per_million=1.0, price_output_per_million=1.0)
    env.limits = CostLimits(job_cap=usd(0.01), translation_limit=1)
    env.scripts[PLUGIN] = {"*": [{"reserve": 0.5}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert (
        caught.value.error_class == "budget_exhausted"
        and caught.value.retry_later is True
    )


def test_raising_the_job_cap_lets_an_editor_retry_with_the_same_pick_run_at_once(env):
    """What dispatch really stores for a job stopped on its cap is not held by the stored retry time: the cap is the
    person's to raise."""

    instance = env.engine()
    connection = env.connection(
        instance, price_input_per_million=1.0, price_output_per_million=1.0
    )
    env.limits = CostLimits(job_cap=usd(0.01), translation_limit=1)
    env.scripts[PLUGIN] = {"*": [{"reserve": 0.5}, {}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec(pinned_connection_id=connection.id))
    assert caught.value.error_class == "budget_exhausted"
    row = env.last_job()
    assert row.state == "awaiting_retry" and row.error_class == "budget_exhausted"
    assert row.retry_at is not None and row.retry_at > env.clock(), (
        "the stored time is still in the future"
    )
    asked = len(env.requests())
    # The person raises the cap and asks again with the same pick, at once.
    env.limits = CostLimits(job_cap=usd(5), translation_limit=1)
    env.dispatcher().run(make_spec(pinned_connection_id=connection.id))
    assert len(env.requests()) == asked + 1 and env.last_job().id == row.id


def test_a_worker_killed_between_its_hold_and_its_settlement_leaves_the_worst_case_counted(
    env,
):
    instance = env.engine()
    env.connection(instance, price_input_per_million=1.0, price_output_per_million=1.0)
    env.limits = CostLimits(job_cap=usd(1), translation_limit=1)
    env.scripts[PLUGIN] = {
        "*": [{"reserve": 0.4, "die_after": "reserve"}, {"reserve": 0.4, "cost": 0.1}]
    }
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert (
        caught.value.error_class == "worker_failed" and caught.value.retry_later is True
    )
    job = env.last_job()
    ledger = UsageLedger(env.session, clock=env.clock)
    assert ledger.job_cost(str(job.id)) == usd(0.4), "the hold stays at its worst case"
    # The retry cannot spend past the job cap: what the killed call held still counts.
    time.sleep(0.3)  # the pool restarts a crashed worker after a short backoff
    env.dispatcher().run(make_spec())
    assert ledger.job_cost(str(job.id)) == usd(0.4) + 3 * usd(0.1)


def test_spend_reported_without_a_hold_is_counted(env):
    instance = env.engine()
    env.connection(instance)
    from provider_hub.runtime.errors import HostCallError  # noqa: F401  (the handler's error type)
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = (
        TranslationJobs(env.session, clock=env.clock).request(SOURCE, TARGET).job_id
    )
    context = hc.AttemptContext(
        session=env.session,
        job_id=job_id,
        connection_id=None,
        limits=lambda: CostLimits(),
        clock=env.clock,
    )
    call = type(
        "Call",
        (),
        {
            "context": context,
            "params": {"tokens": 12, "cost": 0.002, "model": "m", "reservations": []},
        },
    )()
    hc.usage(call)
    ledger = UsageLedger(env.session, clock=env.clock)
    assert ledger.job_cost(str(job_id)) == usd(0.002)


# ------------------------------------------------------------------------------------------- cancel and time


def test_a_stop_cancels_the_request_and_ends_the_job_cancelled(env):
    from app.jobs_queue import JobCancelled

    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"wait_cancel": True}]}
    stop = threading.Event()

    def check():
        if stop.is_set():
            raise JobCancelled("stopped")

    threading.Timer(0.8, stop.set).start()
    started = time.monotonic()
    with pytest.raises(JobCancelled):
        env.dispatcher().run(make_spec(check_cancel=check))
    assert time.monotonic() - started < 6
    job = env.last_job()
    assert job.state == "cancelled" and env.checkpoints() == []
    assert env.history(job)["status"] == "cancelled"


def test_a_worker_that_stops_reporting_progress_is_cancelled_and_the_job_is_retried_later(
    env,
):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"wait_cancel": True}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(
            monotonic=time.monotonic, deadlines={"inactivity": 0.6, "grace": 2.0}
        ).run(make_spec())
    assert (
        caught.value.error_class == "inactivity_timeout"
        and caught.value.retry_later is True
    )
    assert env.last_job().state == "awaiting_retry"


def test_a_worker_that_ignores_the_cancel_is_abandoned_after_the_grace_period(env):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"wait_cancel": True, "ignore_cancel": True}]}
    env.session_overrides = {
        "cancel_grace": 30.0
    }  # the session's own kill comes later than the job's grace
    abandoned = []

    class Port:
        def __init__(self, inner):
            self.inner = inner

        def submit(self, *args, **kwargs):
            return self.inner.submit(*args, **kwargs)

        def abandon(self, plugin_id):
            abandoned.append(plugin_id)

    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(
            workers=Port(env.workers),
            monotonic=time.monotonic,
            deadlines={"inactivity": 0.4, "grace": 0.6},
        ).run(make_spec())
    assert caught.value.error_class == "inactivity_timeout"
    assert abandoned == [PLUGIN]


def test_the_overall_deadline_ends_the_job_for_good(env):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"wait_cancel": True}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(
            monotonic=time.monotonic,
            deadlines={"overall": 0.5, "inactivity": 60, "grace": 2.0},
        ).run(make_spec())
    assert (
        caught.value.error_class == "deadline_exceeded"
        and caught.value.retry_later is False
    )
    assert env.last_job().state == "failed"


# ----------------------------------------------------------------------------------- the output of an engine


@pytest.mark.parametrize(
    "corrupt, code",
    [
        ("bad_tag", "disallowed_tag"),
        ("control", "control_character"),
        ("drop", "line_count"),
    ],
)
def test_an_answer_that_fails_the_checks_is_refused_and_never_fails_over(
    env, corrupt, code
):
    instance, first, _second = two_connections(env)
    env.scripts[PLUGIN] = {str(first.id): [{"corrupt": corrupt}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert (
        caught.value.error_class == "output_check_failed"
        and caught.value.retry_later is False
    )
    assert env.served() == [str(first.id)]
    assert env.history(env.last_job())["status"] == "failed"


@pytest.mark.parametrize("stage", ["after-history", "open-history", "engine-plan"])
def test_a_bug_in_the_dispatcher_leaves_the_job_awaiting_a_retry_and_not_running(
    env, monkeypatch, stage
):
    from subtitles.tools.translate.runtime.dispatch import Dispatcher
    from subtitles.tools.translate.runtime.history import HistoryStore

    env.ai_engine()

    def fail_dispatch(*args, **kwargs):
        raise RuntimeError("a bug")

    if stage == "after-history":
        monkeypatch.setattr(Dispatcher, "_compose", fail_dispatch)
    elif stage == "open-history":
        monkeypatch.setattr(HistoryStore, "open_job", fail_dispatch)
    else:
        monkeypatch.setattr(Dispatcher, "_plan", fail_dispatch)
    spec = make_spec(retry_setup_errors=True)
    if stage == "after-history":
        with pytest.raises(RuntimeError, match="a bug"):
            env.dispatcher().run(spec)
    else:
        with pytest.raises(DispatchFailed) as caught:
            env.dispatcher().run(spec)
        assert (caught.value.error_class, caught.value.retry_later) == (
            "internal",
            True,
        )
        assert isinstance(caught.value.__cause__, RuntimeError)
        assert str(caught.value.__cause__) == "a bug"
    job = env.last_job()
    assert (job.state, job.error_class) == ("awaiting_retry", "internal")
    if stage == "after-history":
        assert env.history(job)["status"] == "awaiting_retry"
    else:
        assert env.history(job) is None
    assert UsageLedger(env.session, clock=env.clock).job_hold(str(job.id)) == 0


def test_a_partial_answer_keeps_the_source_text_for_the_lines_it_left_out(env):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"partial": [1, 3]}]}
    outcome = env.dispatcher().run(make_spec())
    outcome.complete()
    assert outcome.lines == ["[fr] One", "Two", "[fr] Three", "Four", "[fr] Five"]
    assert outcome.partial_error == "No translated text was returned for 2 of 5 cues."
    job = env.last_job()
    assert job.state == "completed" and env.history(job)["status"] == "partial"


# ------------------------------------------------------------------------------------------ restart and retry


def test_a_retry_resumes_after_the_last_finished_batch(env):
    instance = env.engine()
    env.connection(instance)
    env.scripts[PLUGIN] = {"*": [{"die_after": "batch:1"}, {}]}
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec())
    job = env.last_job()
    assert job.state == "awaiting_retry" and len(env.checkpoints()) == 1
    time.sleep(0.3)  # the pool restarts a crashed worker after a short backoff
    outcome = env.dispatcher().run(make_spec())
    outcome.complete()
    assert outcome.lines == [
        "ck:[fr] One",
        "ck:[fr] Two",
        "[fr] Three",
        "[fr] Four",
        "[fr] Five",
    ]
    assert env.last_job().id == job.id and env.last_job().state == "completed"
    assert env.checkpoints() == []
    assert len(env.requests()[-1]["request"]["checkpoints"]) == 1


def test_an_edited_source_does_not_resume_from_the_old_batches(env):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"die_after": "batch:1"}, {}]}
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec())
    time.sleep(0.3)  # the pool restarts a crashed worker after a short backoff
    outcome = env.dispatcher().run(make_spec(lines=["Uno", "Dos", "Tres"]))
    assert outcome.lines == ["[fr] Uno", "[fr] Dos", "[fr] Tres"]


def test_recovery_after_a_restart_makes_cut_off_jobs_await_a_retry_and_gives_back_stale_budgets(
    env,
):
    from subtitles.tools.translate.runtime.dispatch import recover_after_restart

    jobs = TranslationJobs(env.session, clock=env.clock)
    job_id = jobs.request(SOURCE, TARGET).job_id
    jobs.start(job_id, source_digest="d", engine_instance_id=1, settings_revision=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    limits = CostLimits(month_cap=usd(10), translation_limit=1)
    ledger.reserve_job_budget("999", limits)  # a budget no live job holds
    ledger.reserve_job_budget(str(job_id), limits)
    counts = recover_after_restart(env.session, clock=env.clock)
    assert counts["recovered"] == 1 and counts["released"] == 1
    assert (
        env.job(job_id).state == "awaiting_retry"
        and env.job(job_id).error_class == "interrupted"
    )


def test_recovery_after_a_restart_reconciles_running_and_already_orphaned_history_rows(
    env,
):
    from subtitles.tools.translate.runtime.dispatch import recover_after_restart
    from subtitles.tools.translate.runtime.history import HistoryStore

    jobs = TranslationJobs(env.session, clock=env.clock)
    history = HistoryStore(env.session, clock=env.clock)

    running_id = jobs.request(SOURCE, TARGET).job_id
    jobs.start(
        running_id, source_digest="d1", engine_instance_id=1, settings_revision=1
    )
    history.open_job(str(running_id), media_title="Running Interrupted")

    orphan_id = jobs.request("/media/other.en.srt", TARGET).job_id
    jobs.start(orphan_id, source_digest="d2", engine_instance_id=1, settings_revision=1)
    history.open_job(str(orphan_id), media_title="Orphaned History")
    jobs.await_retry(orphan_id, "interrupted")

    counts = recover_after_restart(env.session, clock=env.clock)
    assert counts["recovered"] == 1
    assert counts["reconciled"] == 2

    h_running = history.get_by_job(str(running_id))
    h_orphan = history.get_by_job(str(orphan_id))
    assert (
        h_running["status"] == "awaiting_retry"
        and h_running["error_class"] == "interrupted"
    )
    assert (
        h_orphan["status"] == "awaiting_retry"
        and h_orphan["error_class"] == "interrupted"
    )
    assert "interrupted by a restart" in (h_orphan["error_detail"] or "")


def test_the_upkeep_runs_from_the_first_job_and_then_once_an_hour(env, monkeypatch):
    from subtitles.tools.translate.runtime import dispatch

    ran = []
    monkeypatch.setattr(
        dispatch, "maintain", lambda *args, **kwargs: ran.append(1) or {}
    )
    env.ai_engine()
    dispatcher = env.dispatcher()
    dispatcher.run(make_spec())
    dispatcher.run(make_spec(source_key="/media/b.en.srt"))
    assert len(ran) == 1
    env.monotonic.advance(3601)
    dispatcher.run(make_spec(source_key="/media/c.en.srt"))
    assert len(ran) == 2


def test_the_upkeep_gives_back_stale_budgets_moves_running_ones_and_sweeps_expired_checkpoints(
    env,
):
    from subtitles.tools.translate.runtime.dispatch import maintain

    jobs = TranslationJobs(env.session, clock=env.clock)
    job_id = jobs.request(SOURCE, TARGET).job_id
    jobs.start(job_id, source_digest="d", engine_instance_id=1, settings_revision=1)
    jobs.save_batch(job_id, 0, ["x"])
    jobs.await_retry(job_id, "rate_limited", "later")
    ledger = UsageLedger(env.session, clock=env.clock)
    limits = CostLimits(month_cap=usd(10), translation_limit=2)
    ledger.reserve_job_budget(str(job_id), limits)
    ledger.reserve_job_budget("gone", limits)
    env.clock.advance(
        days=8
    )  # past the checkpoint retention, and the budget of the live job is in an old month
    counts = maintain(env.session, clock=env.clock, limits=limits)
    assert counts["released"] == 1 and counts["swept"] == 1
    assert env.checkpoints() == []


def test_a_job_that_is_already_running_elsewhere_is_skipped(env):
    env.ai_engine()
    jobs = TranslationJobs(env.session, clock=env.clock)
    job_id = jobs.request(SOURCE, TARGET).job_id
    jobs.start(job_id, source_digest="d", engine_instance_id=1, settings_revision=1)
    outcome = env.dispatcher().run(make_spec())
    assert outcome.kind == "skipped" and env.requests() == []


# --------------------------------------------------------------------------------------- engines with no worker


def lingarr_instance(env, select=True, settings=None):
    from subtitles.tools.translate.runtime import legacy_engines

    instance = env.store.create_instance(
        legacy_engines.LINGARR_PLUGIN_ID,
        name="Lingarr",
        settings=settings or {legacy_engines.SAVED_FLAG: True},
    )
    if select:
        env.pointers.engine = instance.id
    return instance


@pytest.fixture
def lingarr_url(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(
        settings.translator, "lingarr_url", "http://lingarr.example.test:9876"
    )


def test_lingarr_is_served_by_the_in_core_service_with_no_worker_no_cost_and_its_own_history(
    env, lingarr_url
):
    instance = lingarr_instance(env)
    asked = []

    def legacy(engine, row):
        asked.append((engine.plugin_id, engine.translator_type, row.id))
        return LegacyResult(published="/media/film/film.fr.srt")

    outcome = env.dispatcher().run(make_spec(legacy=legacy))
    assert (
        outcome.kind == "published" and outcome.published == "/media/film/film.fr.srt"
    )
    assert asked == [("lingarr", "lingarr", instance.id)] and env.requests() == []
    job = env.last_job()
    assert job.state == "completed"
    row = env.history(job)
    assert (
        row["plugin_id"],
        row["status"],
        row["connections"],
        row["cost_micros"],
    ) == ("lingarr", "completed", [], 0)


def test_lingarr_with_no_address_is_not_configured(env, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings.translator, "lingarr_url", "")
    lingarr_instance(env, settings={})
    with pytest.raises(GateClosed) as caught:
        env.dispatcher().run(make_spec(legacy=lambda *_: LegacyResult(published="x")))
    assert "no URL" in caught.value.reason


def test_a_lingarr_server_that_is_down_declines_and_the_fallback_engine_takes_the_job(
    env, lingarr_url
):
    lingarr_instance(env)
    fallback = env.ai_engine(select=False)
    env.pointers.fallback = fallback.id

    def legacy(engine, row):
        raise LegacyDeclined("The Lingarr server could not be reached.")

    outcome = env.dispatcher().run(make_spec(legacy=legacy))
    assert outcome.kind == "lines" and outcome.engine_instance_id == fallback.id
    row = env.history(env.last_job())
    assert (
        "could not be reached" in row["declined_reason"]
        and row["taken_over_by_instance_id"] == fallback.id
    )


def test_lingarr_can_be_the_fallback_of_a_worker_engine(env, lingarr_url):
    env.engine(SECOND_PLUGIN)
    env.pointers.fallback = lingarr_instance(env, select=False).id
    env.scripts[SECOND_PLUGIN] = {"*": [decline()]}
    outcome = env.dispatcher().run(
        make_spec(legacy=lambda *_: LegacyResult(lines=[f"L {x}" for x in LINES]))
    )
    assert (
        outcome.kind == "lines"
        and outcome.lines[0] == "L One"
        and outcome.plugin_id == "lingarr"
    )


def test_an_engine_with_no_connections_takes_one_attempt(env):
    env.engine(SECOND_PLUGIN)
    outcome = env.dispatcher().run(make_spec())
    assert outcome.lines == [f"[fr] {line}" for line in LINES]
    assert env.history(env.last_job())["connections"] == []
    assert "connection" not in env.requests()[0]["request"]["config"]


# ------------------------------------------------------------------------------------------ the host calls


def _host_call(env, job_id, params, limits=None, **context_values):
    from subtitles.tools.translate.runtime import host_calls as hc

    context = hc.AttemptContext(
        session=env.session,
        job_id=job_id,
        connection_id=None,
        limits=lambda: limits or CostLimits(),
        clock=env.clock,
        **context_values,
    )
    return context, type("Call", (), {"context": context, "params": params})()


def _running_job(env):
    jobs = TranslationJobs(env.session, clock=env.clock)
    job_id = jobs.request(SOURCE, TARGET).job_id
    assert jobs.start(
        job_id, source_digest="d", engine_instance_id=1, settings_revision=1
    )
    return job_id


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"amount": -1, "model": "m"},
        {"amount": "x"},
        {"amount": float("nan")},
        {"amount": True},
    ],
)
def test_a_hold_with_a_bad_amount_is_refused(env, params):
    from provider_hub.runtime.errors import HostCallError
    from subtitles.tools.translate.runtime import host_calls as hc

    _context, call = _host_call(env, _running_job(env), params)
    with pytest.raises(HostCallError) as caught:
        hc.reserve(call)
    assert caught.value.code == "invalid_request"


def test_a_hold_that_does_not_fit_is_refused_as_cancelled_and_leaves_its_reason(env):
    from provider_hub.runtime.errors import HostCallError
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(0.01), translation_limit=1)
    UsageLedger(env.session, clock=env.clock).reserve_job_budget(str(job_id), limits)
    context, call = _host_call(
        env, job_id, {"amount": 0.5, "model": "m"}, limits=limits
    )
    with pytest.raises(HostCallError) as caught:
        hc.reserve(call)
    assert caught.value.code == "cancelled" and context.refusal == "job_budget"


def test_a_hold_that_fits_is_stored_before_it_is_answered(env):
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    context, call = _host_call(
        env, job_id, {"amount": 0.25, "model": "m"}, limits=limits
    )
    hold = hc.reserve(call)["hold"]
    assert ledger.job_cost(str(job_id)) == usd(0.25)
    settle = type(
        "Call",
        (),
        {
            "context": context,
            "params": {"tokens": 5, "cost": 0.1, "model": "m", "reservations": [hold]},
        },
    )()
    hc.usage(settle)
    assert ledger.job_cost(str(job_id)) == usd(0.1)


def test_settling_a_hold_that_is_not_the_jobs_is_refused(env):
    from provider_hub.runtime.errors import HostCallError
    from subtitles.tools.translate.runtime import host_calls as hc

    _context, call = _host_call(
        env,
        _running_job(env),
        {"tokens": 1, "cost": 0.0, "model": "m", "reservations": ["nope"]},
    )
    with pytest.raises(HostCallError) as caught:
        hc.usage(call)
    assert caught.value.code == "invalid_request"


def test_a_settlement_that_crosses_the_budget_cancels_the_attempt(env):
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(0.1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    stopped = []
    context, call = _host_call(
        env, job_id, {"amount": 0.05, "model": "m"}, limits=limits
    )
    context.cancel = stopped.append
    hold = hc.reserve(call)["hold"]
    over = type(
        "Call",
        (),
        {
            "context": context,
            "params": {"tokens": 5, "cost": 0.3, "model": "m", "reservations": [hold]},
        },
    )()
    hc.usage(over)
    assert context.over_budget is True and stopped == ["budget_exhausted"]


def test_a_checkpoint_of_a_job_that_is_not_running_is_refused(env):
    from provider_hub.runtime.errors import HostCallError
    from subtitles.tools.translate.runtime import host_calls as hc

    jobs = TranslationJobs(env.session, clock=env.clock)
    job_id = jobs.request(SOURCE, TARGET).job_id  # queued, never started
    _context, call = _host_call(env, job_id, {"data": {"lines": {}}})
    with pytest.raises(HostCallError) as caught:
        hc.checkpoint(call)
    assert caught.value.code == "cancelled" and env.checkpoints() == []


def test_a_checkpoint_must_be_plain_json_and_is_kept_as_written(env):
    from provider_hub.runtime.errors import HostCallError
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = _running_job(env)
    context, bad = _host_call(env, job_id, {"data": {"x": float("nan")}})
    with pytest.raises(HostCallError):
        hc.checkpoint(bad)
    context, call = _host_call(
        env, job_id, {"data": {"lines": {"0": "a"}, "model": "m"}}
    )
    hc.checkpoint(call)
    assert TranslationJobs(env.session, clock=env.clock).finished_batches(job_id) == {
        0: ['{"lines": {"0": "a"}, "model": "m"}']
    }


def test_each_host_call_gives_its_threads_database_session_back(env, monkeypatch):
    from subtitles.tools.translate.runtime import host_calls as hc

    released = []
    monkeypatch.setattr(env.session, "remove", lambda: released.append(1))
    job_id = _running_job(env)
    context, call = _host_call(env, job_id, {"amount": 0, "model": "m"})
    hc.reserve(call)
    hc.checkpoint(_host_call(env, job_id, {"data": {"a": 1}})[1])
    hc.usage(
        _host_call(
            env, job_id, {"tokens": 1, "cost": 0, "model": "m", "reservations": []}
        )[1]
    )
    assert len(released) == 3, "a call that failed releases it too"
    with pytest.raises(Exception):
        hc.usage(_host_call(env, job_id, {"tokens": -1, "cost": 0})[1])
    assert len(released) == 4


def test_a_call_that_belongs_to_no_running_translation_is_refused(env):
    from provider_hub.runtime.errors import HostCallError
    from subtitles.tools.translate.runtime import host_calls as hc

    with pytest.raises(HostCallError):
        hc.reserve(
            type("Call", (), {"context": None, "params": {"amount": 0, "model": "m"}})()
        )


def test_two_jobs_at_once_never_hold_the_same_money(env):
    instance = env.engine()
    env.connection(instance)
    env.limits = CostLimits(month_cap=usd(1), translation_limit=2)
    env.scripts[PLUGIN] = {"*": [{"delay": 0.05}]}
    outcomes, errors = [], []

    def run(key):
        try:
            outcomes.append(env.dispatcher().run(make_spec(source_key=key)))
        except Exception as error:  # reported by the assertion below
            errors.append(error)

    threads = [
        threading.Thread(target=run, args=(key,))
        for key in ("/media/a.en.srt", "/media/b.en.srt")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == [] and len(outcomes) == 2
    budgets = sorted(item["request"]["budget"] for item in env.requests())
    assert budgets[-1] <= 0.5 and sum(budgets) <= 1.0, (
        "two jobs were each handed no more than their share"
    )


# ------------------------------------------------------------------- the job ends when the subtitle is written


def test_the_job_is_not_completed_until_the_caller_has_published(env):
    env.ai_engine()
    outcome = env.dispatcher().run(make_spec())
    job = env.last_job()
    assert job.state == "running" and len(env.checkpoints()) == 1, (
        "nothing is deleted before the write"
    )
    assert env.history(job)["status"] == "running"
    outcome.complete()
    assert env.last_job().state == "completed" and env.checkpoints() == []
    assert env.history(env.last_job())["status"] == "completed"


def test_a_publication_that_fails_keeps_the_batches_and_records_the_failure(env):
    env.ai_engine()
    outcome = env.dispatcher().run(make_spec())
    outcome.publication_failed(OSError("disk full"))
    job = env.last_job()
    assert (job.state, job.error_class) == ("awaiting_retry", "publish_failed")
    assert (
        len(env.checkpoints()) == 1
        and len(json.loads(env.checkpoints()[0].batches_json)) == 3
    ), "the retry resumes from the finished batches"
    row = env.history(job)
    assert (row["status"], row["error_class"]) == ("awaiting_retry", "publish_failed")


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EPERM, "Operation not permitted"),
        PermissionError(errno.EACCES, "Permission denied"),
        OSError(errno.EROFS, "Read-only file system"),
        OSError(errno.ENAMETOOLONG, "File name too long"),
        OSError(errno.EISDIR, "Is a directory"),
        OSError(errno.ENOTDIR, "Not a directory"),
    ],
)
def test_a_permanent_publish_error_ends_the_job_without_retrying(env, error):
    env.ai_engine()
    outcome = env.dispatcher().run(make_spec())
    assert outcome.publication_failed(error) == "failed"
    job = env.last_job()
    assert (job.state, job.error_class) == ("failed", "publish_failed")
    assert env.checkpoints() == []
    row = env.history(job)
    assert (row["status"], row["error_class"]) == ("failed", "publish_failed")


def test_repeated_transient_publish_failures_stop_retrying_at_the_limit(env):
    env.ai_engine()
    for attempt in range(1, fail.MAX_PUBLISH_ATTEMPTS):
        outcome = env.dispatcher().run(make_spec())
        assert (
            outcome.publication_failed(OSError(errno.ENOSPC, "No space left on device"))
            == "publish_failed"
        )
        job = env.last_job()
        assert (job.state, job.error_class) == ("awaiting_retry", "publish_failed")
        assert len(env.checkpoints()) == 1
        assert f"(attempt {attempt} of {fail.MAX_PUBLISH_ATTEMPTS})" in (
            job.error_message or ""
        )
    outcome = env.dispatcher().run(make_spec())
    assert (
        outcome.publication_failed(OSError(errno.ENOSPC, "No space left on device"))
        == "failed"
    )
    job = env.last_job()
    assert (job.state, job.error_class) == ("failed", "publish_failed")
    assert env.checkpoints() == []
    row = env.history(job)
    assert (row["status"], row["error_class"]) == ("failed", "publish_failed")


def test_a_write_refused_because_the_source_was_edited_is_retried_later(env):
    from subtitles.tools.subsync_engines import SubtitleSourceChanged

    env.ai_engine()
    outcome = env.dispatcher().run(make_spec())
    assert (
        outcome.publication_failed(SubtitleSourceChanged("edited")) == "source_changed"
    )
    job = env.last_job()
    assert (job.state, job.error_class) == ("awaiting_retry", "source_changed")
    assert len(env.checkpoints()) == 1
    assert env.history(job)["status"] == "awaiting_retry"


def test_a_subtitle_that_arrived_at_the_destination_ends_the_job_and_does_not_retry(
    env,
):
    from subtitles.tools.subsync_engines import SubtitleDestinationChanged

    env.ai_engine()
    outcome = env.dispatcher().run(make_spec())
    assert outcome.publication_failed(SubtitleDestinationChanged("moved")) == "failed"
    job = env.last_job()
    assert (job.state, job.error_class) == (
        "failed",
        "destination_changed",
    ) and env.checkpoints() == []
    assert env.history(job)["status"] == "failed"


def test_a_shorter_retry_time_later_does_not_shorten_a_longer_one(env):
    first = fail.AttemptFailure("rate_limited", "x", retry_after=600.0)
    env.windows.note(1, first)
    env.windows.note(1, fail.AttemptFailure("rate_limited", "x", retry_after=30.0))
    assert env.windows.waiting(1)[0] > 500
    env.windows.note(1, fail.AttemptFailure("quota_exhausted", "x", retry_after=900.0))
    assert env.windows.waiting(1) == (900.0, "quota_exhausted")


def test_a_stop_during_the_write_cancels_the_job(env):
    from app.jobs_queue import JobCancelled

    env.ai_engine()
    outcome = env.dispatcher().run(make_spec())
    outcome.publication_failed(JobCancelled("stopped"))
    assert (
        env.last_job().state == "cancelled"
        and env.history(env.last_job())["status"] == "cancelled"
    )


def test_an_engine_that_published_by_itself_completes_the_job_at_once(env, lingarr_url):
    lingarr_instance(env)
    env.dispatcher().run(
        make_spec(legacy=lambda *_: LegacyResult(published="/media/film/film.fr.srt"))
    )
    assert env.last_job().state == "completed"


# ---------------------------------------------------------------------------------------------- the budget


def test_the_dispatcher_that_lost_the_race_for_a_job_does_not_give_back_the_winners_budget(
    env, monkeypatch
):
    """Both dispatchers saw the job queued. The winner starts it and reserves its budget between the loser's
    look and the loser's start, so the loser goes through the whole of run() and finds the job taken."""
    env.ai_engine()
    ledger = UsageLedger(env.session, clock=env.clock)
    limits = CostLimits(month_cap=usd(10), translation_limit=1)
    env.limits = limits
    job_id = (
        TranslationJobs(env.session, clock=env.clock).request(SOURCE, TARGET).job_id
    )
    real_start = TranslationJobs.start

    def winner_first(self, *args, **kwargs):
        if not getattr(winner_first, "done", False):
            winner_first.done = True
            assert real_start(
                self,
                job_id,
                source_digest="d",
                engine_instance_id=1,
                settings_revision=1,
            )
            ledger.reserve_job_budget(str(job_id), limits)
        return real_start(self, *args, **kwargs)

    monkeypatch.setattr(TranslationJobs, "start", winner_first)
    assert env.dispatcher().run(make_spec()).kind == "skipped"
    assert ledger.job_hold(str(job_id)) == usd(10), "the winner's budget is still held"
    assert env.requests() == []


def test_a_dispatcher_gives_back_a_budget_it_reserved(env):
    env.ai_engine()
    env.limits = CostLimits(month_cap=usd(10), translation_limit=1)
    env.dispatcher().run(make_spec())
    assert (
        UsageLedger(env.session, clock=env.clock).job_hold(str(env.last_job().id)) == 0
    )


def test_two_holds_of_one_call_are_settled_against_the_final_total(env):
    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    first = ledger.reserve_call(
        str(job_id), "a", worst_case_micros=usd(0.4), limits=limits
    )
    second = ledger.reserve_call(
        str(job_id), "b", worst_case_micros=usd(0.4), limits=limits
    )
    assert first.admitted and second.admitted
    settled = ledger.settle_calls(
        str(job_id), [("a", 10, 0, usd(0.7), "m"), ("b", 0, 0, 0, "m")], limits=limits
    )
    assert settled.job_cost == usd(0.7) and settled.over_budget is False, (
        "no half-way sum of 1.1 counts"
    )


def test_a_settlement_of_two_holds_that_really_crosses_the_cap_is_over_budget(env):
    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    ledger.reserve_call(str(job_id), "a", worst_case_micros=usd(0.4), limits=limits)
    ledger.reserve_call(str(job_id), "b", worst_case_micros=usd(0.4), limits=limits)
    assert (
        ledger.settle_calls(
            str(job_id),
            [("a", 1, 0, usd(1.2), "m"), ("b", 0, 0, 0, "m")],
            limits=limits,
        ).over_budget
        is True
    )


def test_a_settlement_naming_a_hold_that_is_not_the_jobs_changes_nothing(env):
    from subtitles.tools.translate.runtime.usage import UsageError

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    ledger.reserve_call(str(job_id), "a", worst_case_micros=usd(0.4), limits=limits)
    with pytest.raises(UsageError):
        ledger.settle_calls(
            str(job_id),
            [("a", 1, 0, usd(0.1), "m"), ("nope", 0, 0, 0, "m")],
            limits=limits,
        )
    assert ledger.job_cost(str(job_id)) == usd(0.4), "the first hold was not settled"


def test_a_call_that_holds_twice_and_reports_once_is_not_cancelled_for_the_sum_half_way(
    env,
):
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    UsageLedger(env.session, clock=env.clock).reserve_job_budget(str(job_id), limits)
    context, reserve_call = _host_call(
        env, job_id, {"amount": 0.4, "model": "m"}, limits=limits
    )
    stopped = []
    context.cancel = stopped.append
    holds = [hc.reserve(reserve_call)["hold"], hc.reserve(reserve_call)["hold"]]
    settle = type(
        "Call",
        (),
        {
            "context": context,
            "params": {"tokens": 5, "cost": 0.7, "model": "m", "reservations": holds},
        },
    )()
    hc.usage(settle)
    assert context.over_budget is False and stopped == []


def test_a_job_whose_budget_is_held_by_others_for_too_long_is_retried_after_the_default_delay(
    env,
):
    env.ai_engine()
    env.limits = CostLimits(month_cap=usd(1), translation_limit=1)
    jobs = TranslationJobs(env.session, clock=env.clock)
    other = jobs.request(
        "/media/other.en.srt", TARGET
    ).job_id  # a live job that holds the month
    jobs.start(other, source_digest="d", engine_instance_id=1, settings_revision=1)
    UsageLedger(env.session, clock=env.clock).reserve_job_budget(str(other), env.limits)
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(budget_wait=0).run(make_spec())
    assert (
        caught.value.error_class == "month_cap"
        and caught.value.retry_at == datetime(2026, 11, 15, 12, 15, 0)
    )


def test_a_later_connection_and_the_fallback_get_what_is_left_and_not_the_original_reservation(
    env,
):
    instance, first, second = two_connections(env)
    fallback = env.engine(SECOND_PLUGIN, select=False)
    env.pointers.fallback = fallback.id
    env.limits = CostLimits(job_cap=usd(1), translation_limit=1)
    env.scripts[PLUGIN] = {
        str(first.id): [
            {
                "reserve": 0.3,
                "cost": 0.3,
                "fail": {"code": "rate_limited", "message": "x"},
                "fail_at_batch": 1,
            }
        ]
    }
    env.dispatcher().run(make_spec())
    budgets = [item["request"]["budget"] for item in env.requests()]
    assert budgets == [1.0, 0.7]


# ------------------------------------------------------------------------------------------ retry windows


def test_the_retry_windows_are_shared_by_every_dispatcher_of_the_process(env):
    from subtitles.tools.translate.runtime import dispatch

    dispatch.RETRY_WINDOWS.clear()
    try:
        instance, first, second = two_connections(env)
        env.scripts[PLUGIN] = {
            str(first.id): [
                {"fail": {"code": "rate_limited", "message": "x", "retry_after": 3600}},
                {},
            ]
        }
        shared = dict(windows=None, monotonic=time.monotonic)
        env.dispatcher(**shared).run(make_spec())
        env.dispatcher(**shared).run(
            make_spec(source_key="/media/other.en.srt")
        )  # a new dispatcher, as a request makes
        assert env.served() == [str(first.id), str(second.id), str(second.id)]
    finally:
        dispatch.RETRY_WINDOWS.clear()


def test_the_retry_time_of_the_only_connection_is_kept_too(env):
    instance = env.engine()
    only = env.connection(instance)
    env.scripts[PLUGIN] = {
        "*": [
            {"fail": {"code": "rate_limited", "message": "x", "retry_after": 600}},
            {},
        ]
    }
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec())
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert (
        caught.value.error_class == "rate_limited" and caught.value.retry_at is not None
    )
    assert env.served() == [str(only.id)], (
        "the second job did not ask a connection that asked to be left alone"
    )


# ---------------------------------------------------------------------------------- stops, deadlines, gate


def test_an_answer_that_arrives_after_the_deadline_is_not_taken(env):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"late_success": True}]}
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(
            monotonic=time.monotonic,
            deadlines={"overall": 0.5, "inactivity": 60, "grace": 20},
        ).run(make_spec())
    assert (
        caught.value.error_class == "deadline_exceeded"
        and caught.value.retry_later is False
    )
    assert env.last_job().state == "failed"


def test_a_cancel_check_that_raises_anything_stops_the_request(env):
    env.ai_engine()
    env.scripts[PLUGIN] = {"*": [{"wait_cancel": True}]}
    cancelled = []

    class Port:
        def __init__(self, inner):
            self.inner = inner

        def submit(self, *args, **kwargs):
            handle = self.inner.submit(*args, **kwargs)
            real = handle.cancel
            handle.cancel = lambda reason="cancelled": (
                cancelled.append(reason),
                real(reason),
            )[1]
            return handle

        def abandon(self, plugin_id):
            pass

    calls = []

    def check():
        calls.append(1)
        if len(calls) > 3:
            raise ValueError("The operation no longer matches")

    with pytest.raises(ValueError):
        env.dispatcher(workers=Port(env.workers)).run(make_spec(check_cancel=check))
    assert cancelled == ["cancelled"], "the request that was left running is cancelled"


def test_a_stop_for_the_budget_starts_the_grace_clock_and_ends_in_a_budget_failure(env):
    instance = env.engine()
    env.connection(instance, price_input_per_million=1.0, price_output_per_million=1.0)
    env.limits = CostLimits(job_cap=usd(0.1), translation_limit=1)
    env.scripts[PLUGIN] = {
        "*": [{"reserve": 0.05, "cost": 0.5, "stubborn_after_usage": True}]
    }
    env.session_overrides = {"cancel_grace": 30.0}
    abandoned = []

    class Port:
        def __init__(self, inner):
            self.inner = inner

        def submit(self, *args, **kwargs):
            return self.inner.submit(*args, **kwargs)

        def abandon(self, plugin_id):
            abandoned.append(plugin_id)

    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(
            workers=Port(env.workers),
            monotonic=time.monotonic,
            deadlines={"overall": 60, "inactivity": 60, "grace": 0.6},
        ).run(make_spec())
    assert caught.value.error_class == "budget_exhausted" and abandoned == [PLUGIN]


def test_the_secrets_of_a_connection_served_by_another_plugin_follow_that_plugins_schema(
    env, monkeypatch
):
    from subtitles.tools.translate.runtime import dispatch

    instance = env.engine()
    connection = env.store.add_connection(
        instance.id, "openai_compatible", plugin_id=SECOND_PLUGIN, model="m"
    )
    env.store.set_secret(
        (CONNECTION, connection.id),
        "api_key",
        KEY,
        destinations=frozenset({"http://lan.example.test:1234/v1"}),
    )
    seen = []
    real_engine = dispatch.schema_for_engine
    real_backend = dispatch.schema_for_backend
    monkeypatch.setattr(
        dispatch,
        "schema_for_engine",
        lambda manifest: (
            seen.append(("engine", manifest["id"])) or real_engine(manifest)
        ),
    )
    monkeypatch.setattr(
        dispatch,
        "schema_for_backend",
        lambda manifest, kind: (
            seen.append(("backend", manifest["id"])) or real_backend(manifest, kind)
        ),
    )
    env.dispatcher().run(make_spec()).complete()
    # Parent engine secrets and schema are withheld from separately served connections.
    assert seen == [("backend", SECOND_PLUGIN)]
    assert env.requests()[0]["secrets"] == {"api_key": KEY}


def test_a_dispatcher_with_no_worker_bound_closes_the_job_without_asking_for_one(env):
    from subtitles.tools.translate.runtime.workers import UnboundWorkers

    env.ai_engine()
    with pytest.raises(GateClosed) as caught:
        env.dispatcher(workers=UnboundWorkers()).run(make_spec())
    assert (
        caught.value.cause == "workers_unbound"
        and "not available yet" in caught.value.reason
    )
    assert env.requests() == []
    assert env.last_job().error_class == "gate_closed"


def test_a_reading_tied_to_a_hold_that_is_already_settled_is_refused_and_settles_nothing(
    env,
):
    from subtitles.tools.translate.runtime.usage import UsageError

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    ledger.reserve_call(str(job_id), "a", worst_case_micros=usd(0.4), limits=limits)
    ledger.reserve_call(str(job_id), "b", worst_case_micros=usd(0.4), limits=limits)
    ledger.settle_calls(str(job_id), [("a", 1, 0, usd(0.1), "m")], limits=limits)
    with pytest.raises(UsageError):
        ledger.settle_calls(
            str(job_id),
            [("a", 1, 0, usd(0.1), "m"), ("b", 0, 0, 0, "m")],
            limits=limits,
        )
    assert ledger.job_cost(str(job_id)) == usd(0.1) + usd(0.4), (
        "the later hold was not settled at nothing"
    )
    again = ledger.settle_calls(
        str(job_id), [("a", 1, 0, usd(0.1), "m")], limits=limits
    )
    assert again.already_settled is True


def test_two_holds_settled_across_a_month_rollover_refund_against_the_final_total(env):
    job_id = _running_job(env)
    limits = CostLimits(month_cap=usd(10), job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    ledger.reserve_call(str(job_id), "a", worst_case_micros=usd(0.4), limits=limits)
    ledger.reserve_call(str(job_id), "b", worst_case_micros=usd(0.4), limits=limits)
    env.clock.advance(
        days=20
    )  # the budget moves into December; the holds were made in November
    ledger.roll_month(limits)
    settled = ledger.settle_calls(
        str(job_id), [("a", 10, 0, usd(0.7), "m"), ("b", 0, 0, 0, "m")], limits=limits
    )
    assert settled.job_cost == usd(0.7) and settled.over_budget is False
    # Judged once against 0.8 before and 0.7 after: the budget keeps the 0.2 it had left, and the 0.1 the call
    # did not use goes back to November. Hold by hold it came to 0.
    assert ledger.job_hold(str(job_id)) == usd(0.2)


def test_an_answer_that_fails_the_checks_is_not_recorded_as_a_good_attempt(env):
    instance, first, _second = two_connections(env)
    env.scripts[PLUGIN] = {str(first.id): [{"corrupt": "bad_tag"}]}
    with pytest.raises(DispatchFailed):
        env.dispatcher().run(make_spec())
    row = {
        item["connection_id"]: item
        for item in env.history(env.last_job())["connections"]
    }[first.id]
    assert row["last_error_class"] == "output_check_failed" and row["attempts"] == 1


def test_when_every_connection_is_waiting_the_soonest_window_decides(env):
    instance, first, second = two_connections(env)
    env.windows.note(
        first.id, fail.AttemptFailure("rate_limited", "x", retry_after=500.0)
    )
    env.windows.note(
        second.id, fail.AttemptFailure("quota_exhausted", "x", retry_after=60.0)
    )
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher().run(make_spec())
    assert caught.value.error_class == "quota_exhausted"
    assert caught.value.retry_at == datetime(2026, 11, 15, 12, 1, 0)
    assert env.requests() == []


def test_a_hold_named_twice_is_refused_and_settles_nothing(env):
    from subtitles.tools.translate.runtime.usage import UsageError

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    ledger.reserve_call(str(job_id), "a", worst_case_micros=usd(0.4), limits=limits)
    with pytest.raises(UsageError):
        ledger.settle_calls(
            str(job_id),
            [("a", 5, 0, usd(0.3), "m"), ("a", 0, 0, 0, "m")],
            limits=limits,
        )
    assert ledger.job_cost(str(job_id)) == usd(0.4), (
        "the hold is still at its worst case"
    )


def test_a_usage_report_that_lists_a_hold_twice_settles_it_once_at_the_reading(env):
    from subtitles.tools.translate.runtime import host_calls as hc

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    context, reserve_call = _host_call(
        env, job_id, {"amount": 0.4, "model": "m"}, limits=limits
    )
    hold = hc.reserve(reserve_call)["hold"]
    settle = type(
        "Call",
        (),
        {
            "context": context,
            "params": {
                "tokens": 5,
                "cost": 0.3,
                "model": "m",
                "reservations": [hold, hold],
            },
        },
    )()
    hc.usage(settle)
    assert ledger.job_cost(str(job_id)) == usd(0.3), (
        "the paid usage was not overwritten with zero"
    )


def test_dispatcher_reports_verbose_connection_progress_failover_and_sets_job_link(
    env, monkeypatch
):
    from app.jobs_queue import jobs_queue

    instance, first, second = two_connections(env)
    links = []
    progress_updates = []
    monkeypatch.setattr(
        jobs_queue, "set_job_link", lambda qid, link: links.append((qid, link)) or True
    )
    env.scripts[PLUGIN] = {
        str(first.id): [{"fail": {"code": "rate_limited", "message": "slow down"}}],
        str(second.id): [{"batch": 1}],
    }

    spec = make_spec(
        queue_job_id=91,
        progress=lambda done, total, msg: progress_updates.append((done, total, msg)),
    )
    outcome = env.dispatcher().run(spec)
    outcome.complete()

    assert any(
        qid == 91 and link["path"].startswith("/translation?tab=activity&job=")
        for qid, link in links
    )
    messages = [msg for _, _, msg in progress_updates]
    assert any(first.model in msg and "starting 5 lines" in msg for msg in messages)
    assert any(
        "rate_limited" in msg and "switching to next back end" in msg
        for msg in messages
    )
    assert any(
        second.model in msg and "of 5 lines" in msg and "translated" in msg
        for msg in messages
    )


def test_format_progress_includes_token_rate_and_usage_accumulates_context_tokens(env):
    from subtitles.tools.translate.runtime.dispatch import _format_progress
    from subtitles.tools.translate.runtime import host_calls as hc

    msg = _format_progress("OpenCode (m)", 160, 1000, 2, tokens_per_second=125.4)
    assert msg == "OpenCode (m): 160 of 1,000 lines, 2 batches done, 125 tok/s"
    assert (
        _format_progress("OpenCode (m)", 10, 100, 1, tokens_per_second=4.26)
        == "OpenCode (m): 10 of 100 lines, 1 batch done, 4.3 tok/s"
    )
    assert (
        _format_progress("OpenCode (m)", 10, 100, 1, tokens_per_second=1460.0)
        == "OpenCode (m): 10 of 100 lines, 1 batch done, 1.5k tok/s"
    )

    job_id = _running_job(env)
    limits = CostLimits(job_cap=usd(1), translation_limit=1)
    ledger = UsageLedger(env.session, clock=env.clock)
    ledger.reserve_job_budget(str(job_id), limits)
    context, _ = _host_call(env, job_id, {"amount": 0.1, "model": "m"}, limits=limits)
    hc.usage(
        type("Call", (), {"context": context, "params": {"tokens": 420, "cost": 0.0}})()
    )
    hc.usage(
        type("Call", (), {"context": context, "params": {"tokens": 180, "cost": 0.0}})()
    )
    assert context.tokens == 600


def test_job_routing_override_starts_on_target_and_keeps_checkpoints(env):
    from subtitles.tools.translate.runtime.dispatch import JobRoutingOverrides
    from subtitles.tools.translate.runtime.history import HistoryStore

    instance, first, second = two_connections(env)
    routing = JobRoutingOverrides()
    # First run: batch 1 checkpoints on `first`, then rate_limited fails on both -> awaiting_retry
    env.scripts[PLUGIN] = {
        str(first.id): [
            {"fail_at_batch": 1, "fail": {"code": "rate_limited", "message": "slow"}},
            {
                "fail": {
                    "code": "internal",
                    "message": "should not run on skipped first",
                }
            },
        ],
        str(second.id): [
            {"fail": {"code": "rate_limited", "message": "also busy"}},
            {},
        ],
    }
    with pytest.raises(DispatchFailed):
        env.dispatcher(routing=routing).run(make_spec())

    jobs = TranslationJobs(env.session, clock=env.clock)
    job = jobs.active_for(SOURCE, TARGET)
    assert job is not None and job.state == "awaiting_retry"
    jobs.make_retry_due(job.id)
    routing.set_start(SOURCE, TARGET, second.id, skip_connection_id=first.id)

    # Clear retry windows to verify routing picks `second` first and resumes checkpoints from batch 1
    env.windows.clear()
    outcome = env.dispatcher(routing=routing).run(make_spec())
    outcome.complete()
    assert outcome.lines == [
        "ck:[fr] One",
        "ck:[fr] Two",
        "[fr] Three",
        "[fr] Four",
        "[fr] Five",
    ]
    hist = HistoryStore(env.session, clock=env.clock).get_by_job(str(job.id))
    assert hist["status"] == "completed"
    assert [c["connection_id"] for c in hist["connections"]] == [first.id, second.id]


def test_live_handoff_cancels_current_attempt_and_resumes_on_target_backend(env):
    from subtitles.tools.translate.runtime.dispatch import JobRoutingOverrides
    from subtitles.tools.translate.runtime.history import HistoryStore

    instance, first, second = two_connections(env)
    routing = JobRoutingOverrides()
    dispatcher = env.dispatcher(routing=routing)

    # Wait on first attempt until a handoff is triggered
    handed_off = [False]

    def trigger_handoff(done, total, msg):
        if not handed_off[0] and "starting" in msg:
            active = TranslationJobs(env.session, clock=env.clock).active_for(
                SOURCE, TARGET
            )
            if active is not None:
                handed_off[0] = True
                routing.request_handoff(active.id, second.id)

    env.scripts[PLUGIN] = {
        str(first.id): [{"wait_cancel": True}],
        str(second.id): [{}],
    }
    outcome = dispatcher.run(make_spec(progress=trigger_handoff))
    outcome.complete()
    assert outcome.lines == [
        "[fr] One",
        "[fr] Two",
        "[fr] Three",
        "[fr] Four",
        "[fr] Five",
    ]
    hist = HistoryStore(env.session, clock=env.clock).get_by_job(str(outcome.job_id))
    assert hist["status"] == "completed"
    first_conn, second_conn = hist["connections"]
    assert first_conn["connection_id"] == first.id
    assert first_conn["failed_over"] is True
    assert first_conn["last_error_class"] == "switched_backend"
    assert second_conn["connection_id"] == second.id


def test_concurrent_jobs_wait_for_a_single_slot_worker_instead_of_failing(env):
    env.session_overrides = {"max_in_flight": 1}
    env.ai_engine()
    # Batch 1 finishes quickly and signals the worker slot is held; batches 2 and 3 keep it busy.
    env.scripts[PLUGIN] = {"*": [{"delay": 0.12}]}

    slot_held = threading.Event()
    second_progress = []
    outcomes = {}
    errors = []

    def first_progress(done, _total, _msg):
        if done > 0:
            slot_held.set()

    def run_first():
        try:
            outcome = env.dispatcher(poll=0.02, sleep=time.sleep).run(
                make_spec(source_key="/media/film/a.en.srt", progress=first_progress)
            )
            outcome.complete()
            outcomes["first"] = outcome
        except BaseException as exc:
            errors.append(exc)
        finally:
            slot_held.set()
            env.session.remove()

    def run_second():
        try:
            if not slot_held.wait(timeout=5.0):
                raise TimeoutError("timed out waiting for slot_held")
            outcome = env.dispatcher(poll=0.02, sleep=time.sleep).run(
                make_spec(
                    source_key="/media/film/b.en.srt",
                    progress=lambda _done, _total, msg: second_progress.append(msg),
                )
            )
            outcome.complete()
            outcomes["second"] = outcome
        except BaseException as exc:
            errors.append(exc)
        finally:
            env.session.remove()

    t1 = threading.Thread(target=run_first)
    t2 = threading.Thread(target=run_second)
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert outcomes["first"].kind == "lines" and outcomes["second"].kind == "lines"
    assert any("waiting for translator slot" in msg for msg in second_progress)
    jobs = TranslationJobs(env.session, clock=env.clock)
    assert jobs.get(outcomes["first"].job_id).state == "completed"
    assert jobs.get(outcomes["second"].job_id).state == "completed"


def test_waiting_for_a_busy_worker_honours_cancel_and_times_out_cleanly(env):
    from app.jobs_queue import JobCancelled
    from provider_hub.runtime.errors import SessionBusy
    from subtitles.tools.translate.runtime.dispatch import JobRoutingOverrides
    from subtitles.tools.translate.runtime.history import HistoryStore

    class _BusyFirstConnectionWorkers:
        def __init__(self, inner, busy_connection_id: int):
            self._inner = inner
            self._busy_connection_id = busy_connection_id

        def submit(
            self, plugin_id, request, secrets, *, context, on_progress, before_send=None
        ):
            conn_id = ((request.get("config") or {}).get("connection") or {}).get("id")
            if conn_id == str(self._busy_connection_id):
                raise SessionBusy("worker has 1 requests in flight")
            return self._inner.submit(
                plugin_id,
                request,
                secrets,
                context=context,
                on_progress=on_progress,
                before_send=before_send,
            )

        def abandon(self, plugin_id):
            return self._inner.abandon(plugin_id)

    instance, first, second = two_connections(env)
    busy_workers = _BusyFirstConnectionWorkers(env.workers, first.id)

    # 1. Cancellation while waiting stops immediately without waiting for timeout.
    cancel_calls = [0]

    def cancel_on_second_check():
        cancel_calls[0] += 1
        if cancel_calls[0] >= 2:
            raise JobCancelled("stopped")

    with pytest.raises(JobCancelled):
        env.dispatcher(workers=busy_workers, worker_wait=60.0, poll=0.01).run(
            make_spec(
                source_key="/media/film/cancel.en.srt",
                check_cancel=cancel_on_second_check,
            )
        )
    cancelled_job = env.last_job()
    assert cancelled_job.state == "cancelled"

    # 2. Exceeding worker_wait fails with WORKER_UNAVAILABLE and retry_later=True.
    with pytest.raises(DispatchFailed) as caught:
        env.dispatcher(
            workers=busy_workers,
            worker_wait=0.02,
            poll=0.01,
            sleep=lambda _s: None,
        ).run(
            make_spec(
                source_key="/media/film/timeout.en.srt", pinned_connection_id=first.id
            )
        )
    assert caught.value.error_class == fail.WORKER_UNAVAILABLE
    assert caught.value.retry_later is True
    assert "busy" in caught.value.message.lower()

    # 3. Live handoff while waiting switches immediately to the target connection.
    routing = JobRoutingOverrides()
    progress_msgs = []

    def handoff_while_waiting(_done, _total, msg):
        progress_msgs.append(msg)
        if "waiting for translator slot" in msg:
            active = TranslationJobs(env.session, clock=env.clock).active_for(
                "/media/film/handoff.en.srt", TARGET
            )
            if active is not None:
                routing.request_handoff(active.id, second.id)

    outcome = env.dispatcher(
        workers=busy_workers, routing=routing, worker_wait=60.0, poll=0.01
    ).run(
        make_spec(
            source_key="/media/film/handoff.en.srt", progress=handoff_while_waiting
        )
    )
    outcome.complete()
    assert outcome.kind == "lines"
    assert any("waiting for translator slot" in msg for msg in progress_msgs)
    hist = HistoryStore(env.session, clock=env.clock).get_by_job(str(outcome.job_id))
    assert [c["connection_id"] for c in hist["connections"]] == [first.id, second.id]
    assert hist["connections"][0]["last_error_class"] == "switched_backend"


def test_tight_budget_allows_free_model_override_on_paid_base_connection(env):
    """When budget is spent, a free model_override on a paid base connection still runs."""
    instance = env.engine()
    paid_conn = env.connection(
        instance,
        model="openai/gpt-4o",
        price_input_per_million=5.0,
        price_output_per_million=15.0,
    )
    env.limits = CostLimits.from_dollars(month_cap=0.0, job_cap=None)
    env.scripts[PLUGIN] = {"*": [{"tokens": 20}]}

    # A free model override on a paid base connection is allowed when pricing resolves to (0, 0).
    def resolve_pricing(_conn, model_name):
        if model_name == "google/gemini-free":
            return (0.0, 0.0)
        return (2.0, 4.0)

    dispatcher = env.dispatcher()
    dispatcher.resolve_model_pricing = resolve_pricing
    outcome = dispatcher.run(
        make_spec(
            source_key="/media/film/override-free.en.srt",
            pinned_connection_id=paid_conn.id,
            model_override="google/gemini-free",
        )
    )
    outcome.complete()
    assert outcome.kind == "lines"
    assert env.requests()[0]["request"]["model_override"] == "google/gemini-free"

    # A paid model override on the same connection is still refused under the exhausted month cap.
    with pytest.raises(DispatchFailed) as caught:
        dispatcher.run(
            make_spec(
                source_key="/media/film/override-paid.en.srt",
                pinned_connection_id=paid_conn.id,
                model_override="openai/gpt-4.1",
            )
        )
    assert caught.value.error_class == fail.MONTH_CAP
