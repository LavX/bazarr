# coding=utf-8
"""Dispatch: one translation job, from the engine choice to the lines that come back.

``Dispatcher.run`` takes everything a translation needs (the source lines, both languages, the media context,
who is asking) and returns the translated lines, or the path a legacy engine published, or raises with the
reason. It owns what happens between the jobs queue and the worker, and nothing that touches a file:

* the gate is asked again, because a job can wait in the queue while the gate closes. A closed gate ends the
  job without an error and the caller runs the normal provider search for it instead;
* the engine is the selected one, then, once, the fallback engine when the first declines. A job a person
  pinned to one back end uses that back end only: its result or its error, no failover and no fallback;
* an engine with back-end connections is tried connection by connection in list order, skipping the unusable
  ones and those inside a retry time a plugin reported. Only rate limited, quota exhausted, auth required and
  dependency unavailable move on to the next connection. A content error, a refused connect (sandbox blocked)
  or a failed output check never does. When every usable connection has failed over the job fails and is
  retried later; it is never a decline, so it does not reach the fallback engine;
* money is reserved before it is spent: the job's budget at dispatch, each paid call's worst case before it is
  sent (``host_calls``), and released when the job ends. With the month spent, a connection that costs nothing
  still runs and a priced one is skipped;
* checkpoints, history rows and the job's own record are kept as the attempts go, so a restart or a retry
  resumes after the last finished batch and every connection that was tried is on record;
* the engine's answer is checked (one line per input line, bounded length, allowed tags only) and right-to-left
  marks are added by Bazarr+ for every engine;
* an engine served by code in Bazarr+ itself (Lingarr) is not sent to a worker: the caller's ``legacy``
  runner runs the in-core service, with no connections, no cost and history under the plugin id ``lingarr``.

The worker is reached through ``WorkerPort`` (see ``workers``), so this module is the same against the fake
worker of the tests and a real plugin.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Sequence

from ..pick import split_pin
from . import failure as fail
from . import gate as gate_module
from . import legacy_engines
from . import wire
from .destinations import effective_destinations, schema_for_backend, schema_for_engine
from .failure import AttemptFailure
from .history import HistoryStore
from .host_calls import AttemptContext, stored_checkpoints
from .jobs import (
    AWAITING_RETRY,
    DEADLINE_EXCEEDED,
    INACTIVITY_TIMEOUT,
    QUEUED,
    RUNNING,
    DeadlineAction,
    DeadlineWatch,
    TranslationJobs,
    line_digest,
    retry_hold,
)
from .output_checks import add_rtl_marks, check_line
from .request import LanguageSpec, UnsupportedLanguage, normalize_request_languages
from .store import CONNECTION, INSTANCE, Notice, TranslatorStore
from .transaction import ledger_transaction, write_transaction
from .usage import JOB_CAP_SPENT, MONTH_SPENT, RESERVED, WAIT, CostLimits, UsageLedger
from .workers import WorkerPort, bound_port

logger = logging.getLogger(__name__)

# How long a job whose month's money is all held by running jobs waits for one to settle before it gives up
# and is retried later.
BUDGET_WAIT_SECONDS = 30 * 60
# How long a job waits for a busy single-slot translator worker to finish its current request before failing over.
WORKER_WAIT_SECONDS = 30 * 60
# When the plugin gave no retry time, a job that failed over everywhere is tried again after this.
DEFAULT_RETRY_SECONDS = 15 * 60
POLL_SECONDS = 0.5

# A job that the old Translator page's engines served with no way to say why now says why.
HISTORY_STATUS_FOR_ERROR = {fail.CANCELLED: "cancelled"}

_PUBLISH_ATTEMPT_RE = re.compile(r"\(attempt (\d+) of \d+\)")


def _previous_publish_attempts(row) -> int:
    """Count prior consecutive publish_failed attempts recorded on this job."""
    if row is None or row.error_class != fail.PUBLISH_FAILED:
        return 0
    match = _PUBLISH_ATTEMPT_RE.search(row.error_message or "")
    if match is not None:
        return int(match.group(1))
    return 1


# ------------------------------------------------------------------------------------------ what comes in


@dataclass
class JobSpec:
    """One translation, as the caller describes it."""

    source_key: str
    target_key: str
    lines: Sequence[str]
    target_language: str
    source_language: str | None = None
    target_name: str | None = None
    source_name: str | None = None
    media: dict = field(default_factory=dict)
    # What the history row says about the media: media_type, media_id, media_title, arr_instance_id.
    history_media: dict = field(default_factory=dict)
    # A manual pick as ``pick.pin_value`` makes it: a connection's id, or an engine's id as its negative.
    pinned_connection_id: int | None = None
    # True for a job the queue runs for a request that already made its record (the library path): a pick that
    # request made is on the record, not in the spec. A request that carries no pick and finds a record that has one
    # (the editor, which makes its record here) clears the pick, because a pick belongs to the request that made it.
    pin_from_job: bool = False
    queue_job_id: int | None = None
    # Raises JobCancelled when the person stopped the job.
    check_cancel: Callable[[], None] = lambda: None
    # progress(done, total, message): shown on the job in the queue.
    progress: Callable[[int, int, str], None] | None = None
    # Runs the in-core service for an engine that has no worker: ``legacy(engine, instance) -> LegacyResult``.
    legacy: Callable[[Any, Any], "LegacyResult"] | None = None
    # Revalidates a library source after the plugin worker has been admitted.
    before_send: Callable[[], None] | None = None
    # A source scan may requeue a recorded retry when setup failed before any engine invocation.
    retry_setup_errors: bool = False
    owns_native_queue_job: bool = False
    transform_mode: bool = False
    system_prompt: str | None = None
    # Optional prompt from an installed context plugin; applied only to AI-transform-capable connections.
    context_system_prompt: str | None = None
    # Lazy resolver invoked only after planning confirms the active chain can use AI transform.
    context_prompt_resolver: Callable[[], str | None] | None = None
    chunk_size: int | None = None
    overlap_context: int | None = None
    model_override: str | None = None


@dataclass
class LegacyResult:
    """What an in-core engine hands back: the file it published, or the lines it translated."""

    published: Any = None
    lines: list[str] | None = None
    partial_error: str | None = None


class LegacyDeclined(Exception):
    """The in-core engine cannot take the job (its server is unreachable). The fallback engine may."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------------------------------- what goes out


@dataclass
class DispatchOutcome:
    kind: str  # "lines", "published" or "skipped"
    job_id: int | None = None
    lines: list[str] = field(default_factory=list)
    partial_error: str | None = None
    published: Any = None
    engine_instance_id: int | None = None
    plugin_id: str = ""
    engine_name: str = ""
    notices: list[Notice] = field(default_factory=list)
    # For lines the caller has still to write: the job is not over until it has. The caller ends it with
    # ``complete()`` once the subtitle is published, or ``publication_failed(error)`` when it could not be.
    complete: Callable[[], None] | None = field(default=None, repr=False)
    publication_failed: Callable[[BaseException], str] | None = field(
        default=None, repr=False
    )

    @property
    def partial(self) -> bool:
        return bool(self.partial_error)


class GateClosed(Exception):
    """The gate closed while the job waited. Nothing ran: the normal provider search takes over."""

    def __init__(self, reason: str, cause: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.cause = cause


class Declined(Exception):
    """Every engine that was asked declined. The provider search result stays in place."""

    def __init__(self, reasons: Sequence[str]):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


class EngineDeclined(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _CheckFailed(Exception):
    """The cancel check itself raised something other than a Stop. The request has been cancelled."""

    def __init__(self, original: BaseException):
        super().__init__(str(original))
        self.original = original


class DispatchFailed(Exception):
    """The job failed. It has been recorded as awaiting a retry or as failed; this says which and why."""

    def __init__(
        self,
        error_class: str,
        message: str,
        *,
        retry_later: bool,
        retry_at: datetime | None = None,
    ):
        super().__init__(message or error_class)
        self.error_class = error_class
        self.message = message or error_class
        self.retry_later = retry_later
        self.retry_at = retry_at


# --------------------------------------------------------------------------------------------- the plugins


@dataclass(frozen=True)
class PluginInfo:
    plugin_id: str
    name: str
    version: str
    digest: str
    manifest: Any


def installed_info(plugin_id: str) -> PluginInfo | None:
    """The plugin's active release from the Provider Hub state. The release digest keys its checkpoints."""
    from .settings_service import installed_plugin

    plugin = installed_plugin(plugin_id)
    if plugin is None or not plugin.active:
        return None
    digest = (
        str(plugin.manifest.get("bundle_sha256") or plugin.version or "")
        if hasattr(plugin.manifest, "get")
        else ""
    )
    return PluginInfo(
        plugin.plugin_id, plugin.name, plugin.version, digest, plugin.manifest
    )


def configured_cost_limits() -> CostLimits:
    """The caps in force: the month and job caps (micro-dollars, none for no cap) and the translation limit.

    It reads through the limits module, under the config lock, so a save in progress is waited for: a caller
    never sees caps that a failed write is about to take back.
    """
    from .limits import current_cost_limits

    return current_cost_limits()


class RetryWindows:
    """Connections that reported a retry time, and until when they are skipped. In memory, shared by all jobs."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic):
        self._monotonic = monotonic
        self._until: dict[int, tuple[float, str]] = {}

    def note(self, connection_id: int, failure: AttemptFailure) -> None:
        if failure.retry_after:
            deadline = self._monotonic() + failure.retry_after
            found = self._until.get(connection_id)
            # A shorter answer later must not shorten a longer wait already asked for.
            if found is None or deadline >= found[0]:
                self._until[connection_id] = (deadline, failure.error_class)

    def waiting(self, connection_id: int) -> tuple[float, str] | None:
        found = self._until.get(connection_id)
        if found is None:
            return None
        remaining = found[0] - self._monotonic()
        if remaining <= 0:
            self._until.pop(connection_id, None)
            return None
        return remaining, found[1]

    def clear(self) -> None:
        self._until.clear()

    def clear_connection(self, connection_id: int) -> None:
        self._until.pop(connection_id, None)


# One store for the whole process: a dispatcher is made for each request, and a connection that asked to be left
# alone has to be left alone by all of them.
RETRY_WINDOWS = RetryWindows()


class JobRoutingOverrides:
    """In-memory per-job back-end start and mid-run handoff overrides for Activity actions."""

    def __init__(self):
        self._lock = threading.Lock()
        self._starts: dict[tuple[str, str], tuple[int, int | None]] = {}
        self._handoffs: dict[int, int] = {}

    def set_start(
        self,
        source_path: str,
        target: str,
        connection_id: int,
        *,
        skip_connection_id: int | None = None,
    ) -> None:
        with self._lock:
            self._starts[(str(source_path), str(target))] = (
                int(connection_id),
                skip_connection_id,
            )

    def pop_start(self, source_path: str, target: str) -> tuple[int, int | None] | None:
        with self._lock:
            return self._starts.pop((str(source_path), str(target)), None)

    def request_handoff(self, job_id: int, target_connection_id: int) -> None:
        with self._lock:
            self._handoffs[int(job_id)] = int(target_connection_id)

    def take_handoff(self, job_id: int) -> int | None:
        with self._lock:
            return self._handoffs.pop(int(job_id), None)

    def clear_handoff(self, job_id: int) -> None:
        with self._lock:
            self._handoffs.pop(int(job_id), None)

    def clear(self) -> None:
        with self._lock:
            self._starts.clear()
            self._handoffs.clear()


JOB_ROUTING = JobRoutingOverrides()


class _HandoffRequested(Exception):
    """Internal signal that a live job should stop its current attempt and switch back ends."""

    def __init__(self, target_connection_id: int):
        super().__init__(f"handoff to {target_connection_id}")
        self.target_connection_id = int(target_connection_id)


# ---------------------------------------------------------------------------------------------- the engine


@dataclass
class _Choice:
    instance: Any
    pinned: Any = None  # the connection a person picked, for a pinned job


@dataclass
class _Run:
    """The state of one ``run``: the job, its clock and its budget."""

    job_id: int
    ledger_id: str
    watch: DeadlineWatch
    queue_job_id: int | None = None
    claimed: bool = False
    budget: Any = None
    # True once this dispatcher reserved the job's budget: only that one gives it back.
    budget_reserved: bool = False
    engine_started: bool = False
    stop_reason: str | None = None
    declines: list[str] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)

    @property
    def owner(self) -> tuple[str, int | None]:
        return (RUNNING if self.claimed else QUEUED, self.queue_job_id)


class Dispatcher:
    def __init__(
        self,
        session=None,
        *,
        store: TranslatorStore | None = None,
        workers: WorkerPort | None = None,
        plugins: Callable[[str], PluginInfo | None] = installed_info,
        limits: Callable[[], CostLimits] = configured_cost_limits,
        clock: Callable[[], datetime] = datetime.now,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        holds: gate_module.GateHolds | None = None,
        windows: RetryWindows | None = None,
        routing: JobRoutingOverrides | None = None,
        poll: float = POLL_SECONDS,
        budget_wait: float = BUDGET_WAIT_SECONDS,
        worker_wait: float = WORKER_WAIT_SECONDS,
        deadlines: dict | None = None,
        resolve_model_pricing: Callable[[Any, str], tuple[float, float] | None]
        | None = None,
    ):
        if session is None:
            from app.database import database

            session = database
        self.session = session
        self.store = store if store is not None else TranslatorStore(session)
        self._workers = workers
        self.plugins = plugins
        self.limits = limits
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.holds = holds or gate_module.HOLDS
        self.windows = windows if windows is not None else RETRY_WINDOWS
        self.routing = routing if routing is not None else JOB_ROUTING
        self.poll = poll
        self.budget_wait = budget_wait
        self.worker_wait = worker_wait
        self.deadlines = dict(deadlines or {})
        self.resolve_model_pricing = resolve_model_pricing

    @property
    def workers(self) -> WorkerPort:
        return self._workers if self._workers is not None else bound_port()

    # ------------------------------------------------------------------------------------------ the entry
    def run(self, spec: JobSpec) -> DispatchOutcome:
        from app.jobs_queue import JobCancelled
        from ..core.translator_utils import SourceTranslationChanged

        jobs = TranslationJobs(self.session, clock=self.clock)
        history = HistoryStore(self.session, clock=self.clock)
        ledger = UsageLedger(self.session, clock=self.clock)
        with self.holds.drain_admission():
            if self.holds.has_drain_pauses():
                pending = (
                    jobs.active_for(spec.source_key, spec.target_key)
                    if spec.pin_from_job
                    else None
                )
                pin = spec.pinned_connection_id
                if pin is None and pending is not None:
                    pin = pending.pinned_connection_id
                if gate_module.drain_blocks(self.store, self.holds, pin):
                    reason = gate_module.REASONS[gate_module.SIDECAR_DRAIN]
                    if (
                        pending is not None
                        and pending.state == QUEUED
                        and pending.queue_job_id in (None, spec.queue_job_id)
                    ):
                        jobs.await_retry(
                            pending.id,
                            fail.GATE_CLOSED,
                            reason,
                            queued_only=True,
                            owner=(QUEUED, spec.queue_job_id),
                        )
                    raise GateClosed(reason, gate_module.SIDECAR_DRAIN)
            row = self._ensure_job(jobs, spec)
        if row is None or row.queue_job_id not in (None, spec.queue_job_id):
            return DispatchOutcome("skipped")
        _maintain_when_due(self.session, self.clock, self.monotonic, self.limits)
        state = _Run(
            row.id,
            str(row.id),
            DeadlineWatch(clock=self.monotonic, **self.deadlines),
            queue_job_id=spec.queue_job_id,
        )
        try:
            try:
                chain, state.notices = self._plan(spec)
                source_digest = line_digest(spec.lines)
                active_spec = spec
                if not spec.transform_mode and (
                    spec.context_system_prompt
                    or spec.context_prompt_resolver is not None
                ):
                    chain_uses_ai = any(
                        self._choice_uses_ai(choice) for choice in chain
                    )
                    if chain_uses_ai:
                        context_prompt = spec.context_system_prompt
                        if (
                            not context_prompt
                            and spec.context_prompt_resolver is not None
                        ):
                            context_prompt = spec.context_prompt_resolver()
                            if context_prompt:
                                from dataclasses import replace

                                active_spec = replace(
                                    spec, context_system_prompt=context_prompt
                                )
                        if context_prompt:
                            import hashlib

                            source_digest = hashlib.sha256(
                                f"{source_digest}\nctx:{context_prompt}".encode("utf-8")
                            ).hexdigest()
                return self._run_chain(
                    active_spec, chain, state, jobs, history, ledger, source_digest
                )
            except GateClosed as closed:
                # Closed before the plan or, for a drain, while the chain was admitting or sending.
                if not self._end_gate_closed(jobs, history, spec, state, closed):
                    return DispatchOutcome("skipped", job_id=state.job_id)
                raise
        except SourceTranslationChanged as changed:
            jobs.cancel(state.job_id, fail.SOURCE_CHANGED, str(changed))
            self._finish_history(
                history, state, "cancelled", fail.SOURCE_CHANGED, str(changed)
            )
            raise
        except JobCancelled:
            if jobs.cancel(state.job_id, owner=state.owner):
                self._finish_history(history, state, "cancelled")
            raise
        except (DispatchFailed, Declined, GateClosed):
            raise  # already recorded
        except Exception as error:
            # A bug or a database fault: the job must not stay "running" for a worker that is no longer on it.
            logger.exception("A translation job failed unexpectedly")
            recorded = self._await_retry(
                jobs, history, state, fail.INTERNAL, type(error).__name__
            )
            if recorded and spec.retry_setup_errors and not state.engine_started:
                raise DispatchFailed(
                    fail.INTERNAL,
                    "The translation failed unexpectedly.",
                    retry_later=True,
                ) from error
            raise
        finally:
            self.routing.clear_handoff(state.job_id)
            if state.budget_reserved:
                try:
                    ledger.release_job(state.ledger_id)
                except Exception:
                    logger.warning(
                        "A translation job could not give back its budget",
                        exc_info=True,
                    )

    # ------------------------------------------------------------------------------------------ the job
    def _ensure_job(self, jobs: TranslationJobs, spec: JobSpec):
        """The job's record, ready to start. None when another job already runs it or it has ended."""
        row = jobs.active_for(spec.source_key, spec.target_key)
        picked = spec.pinned_connection_id
        if row is not None and row.queue_job_id not in (None, spec.queue_job_id):
            # The replacement can start before its enqueue callback attaches it.
            if (
                not spec.owns_native_queue_job
                or not jobs.replace_stale_queue_attachment(row, spec.queue_job_id)
            ):
                return None
            row = jobs.get(row.id)
            if (
                row is None
                or row.state != QUEUED
                or row.queue_job_id != spec.queue_job_id
            ):
                return None
        if (
            row is not None
            and picked is not None
            and row.pinned_connection_id != picked
            and row.state in (QUEUED, AWAITING_RETRY)
        ):
            # A new pick replaces the one the job has: the old job ends superseded and its checkpoints go.
            result = jobs.request(
                spec.source_key,
                spec.target_key,
                manual=True,
                pinned_connection_id=picked,
            )
            if result.job_id is None:
                return None
            if result.replaced_job_id is not None:
                try:
                    HistoryStore(self.session, clock=self.clock).finish_job(
                        str(result.replaced_job_id), "superseded"
                    )
                except Exception:
                    logger.debug(
                        "The superseded translation had no history row to finish"
                    )
            row = jobs.get(result.job_id)
        elif (
            row is not None
            and picked is None
            and row.pinned_connection_id is not None
            and not spec.pin_from_job
            and row.state in (QUEUED, AWAITING_RETRY)
        ):
            # This request carries no pick, and a pick belongs to the request that made it.
            jobs.clear_pin(row.id)
            row = jobs.get(row.id)
        if row is None:
            result = jobs.request(
                spec.source_key,
                spec.target_key,
                manual=spec.pinned_connection_id is not None,
                pinned_connection_id=spec.pinned_connection_id,
            )
            if result.job_id is None:
                return None
            row = jobs.get(result.job_id)
        if row is not None and row.state == AWAITING_RETRY:
            hold = retry_hold(row, spec.pinned_connection_id, self.clock())
            if hold:
                # The editor asks again with the pick it already had, and the engine asked to be left alone.
                raise DispatchFailed(
                    row.error_class or fail.INTERNAL,
                    hold,
                    retry_later=True,
                    retry_at=row.retry_at,
                )
            # The enqueue thread may already have made this retry ready with our queue ID.
            # Keep the retry bound to its worker and check the fresh owner before dispatch.
            jobs.requeue(
                row.id, spec.queue_job_id, retry_snapshot=(row.updated_at, row.retry_at)
            )
            row = jobs.get(row.id)
        if row is None or row.state != QUEUED:
            return None
        if (
            spec.pinned_connection_id is None
            and spec.pin_from_job
            and row.pinned_connection_id is not None
        ):
            # A manual pick recorded its pick on the job when the request was made, and the queue job that request
            # added runs it.
            spec.pinned_connection_id = row.pinned_connection_id
        return row

    def _choice_uses_ai(self, choice: "_Choice") -> bool:
        from provider_hub.capabilities import (
            connection_supports_ai_transform,
            plugin_supports_ai_transform,
        )
        from .settings_service import serving_plugin_id

        def _supports(conn: Any = None) -> bool:
            serving_id = serving_plugin_id(choice.instance, conn)
            return connection_supports_ai_transform(
                choice.instance, conn
            ) and plugin_supports_ai_transform(serving_id)

        if choice.pinned is not None:
            return _supports(choice.pinned)
        inst_id = getattr(choice.instance, "id", None)
        inst_conns = self.store.list_connections(inst_id) if inst_id is not None else []
        if inst_conns:
            return any(
                self.store.connection_usable(conn) and _supports(conn)
                for conn in inst_conns
            )
        return _supports(None)

    def _plan(self, spec: JobSpec) -> tuple[list[_Choice], list[Notice]]:
        """The engines to try, in order. Raises ``GateClosed`` when the job cannot run at all."""
        store = self.store
        notices: list[Notice] = []
        if (
            spec.pinned_connection_id is not None
            and split_pin(spec.pinned_connection_id)[0] == "engine"
        ):
            # An engine picked by hand, one with no back ends: that engine alone, no failover and no fallback.
            instance = store.get_instance(
                split_pin(spec.pinned_connection_id)[1], fresh=True
            )
            if instance is None:
                raise GateClosed(
                    gate_module.PICK_ENGINE_MISSING, gate_module.ENGINE_MISSING
                )
            if spec.transform_mode:
                from provider_hub.capabilities import connection_supports_ai_transform

                if not connection_supports_ai_transform(instance):
                    raise GateClosed(
                        "The selected engine does not support AI transform.",
                        gate_module.NOT_CONFIGURED,
                    )
            if store.list_connections(instance.id):
                raise GateClosed(
                    gate_module.PICK_ENGINE_HAS_BACKENDS, gate_module.NOT_CONFIGURED
                )
            state = gate_module.engine_state(store, instance, self.holds, self.workers)
            if not state.available:
                raise GateClosed(state.reason, state.cause)
            return [_Choice(instance)], notices
        if spec.pinned_connection_id is not None:
            connection = store.get_connection(spec.pinned_connection_id, fresh=True)
            instance = (
                store.get_instance(connection.instance_id, fresh=True)
                if connection is not None
                else None
            )
            if connection is None or instance is None:
                raise GateClosed(
                    "The back end that was picked no longer exists",
                    gate_module.ENGINE_MISSING,
                )
            if spec.transform_mode:
                from provider_hub.capabilities import connection_supports_ai_transform

                if not connection_supports_ai_transform(instance, connection):
                    raise GateClosed(
                        "The selected back end does not support AI transform.",
                        gate_module.NOT_CONFIGURED,
                    )
            state = gate_module.engine_state(
                store, instance, self.holds, self.workers, connection=connection
            )
            if not state.available:
                raise GateClosed(state.reason, state.cause)
            if not store.connection_usable(connection):
                raise GateClosed(
                    "The back end that was picked cannot be used right now",
                    gate_module.NOT_CONFIGURED,
                )
            return [_Choice(instance, connection)], notices
        if spec.transform_mode:
            from provider_hub.capabilities import connection_supports_ai_transform

            engine_id, fallback_id = store.pointers()
            seen: set[int] = set()
            candidates = []
            for iid in (engine_id, fallback_id):
                if iid is None or iid in seen:
                    continue
                seen.add(iid)
                inst = store.get_instance(iid, fresh=True)
                if inst is not None:
                    candidates.append(inst)
            for inst in store.list_instances():
                if inst.id not in seen:
                    seen.add(inst.id)
                    candidates.append(inst)
            ai_chain: list[_Choice] = []
            last_reason: str | None = None
            last_cause = gate_module.NOT_CONFIGURED
            for inst in candidates:
                if not getattr(inst, "enabled", True):
                    continue
                inst_conns = store.list_connections(inst.id)
                if inst_conns:
                    if not any(
                        store.connection_usable(conn)
                        and connection_supports_ai_transform(inst, conn)
                        for conn in inst_conns
                    ):
                        continue
                elif not connection_supports_ai_transform(inst):
                    continue
                state = gate_module.engine_state(store, inst, self.holds, self.workers)
                if state.available:
                    ai_chain.append(_Choice(inst))
                else:
                    last_reason = state.reason
                    last_cause = state.cause or gate_module.NOT_CONFIGURED
            if not ai_chain:
                raise GateClosed(
                    last_reason
                    or "No enabled AI Subtitle Translator connection is configured.",
                    last_cause,
                )
            return ai_chain, notices
        result = gate_module.evaluate(store, self.holds, self.workers)
        if not result.available:
            raise GateClosed(result.reason, result.cause)
        engine_id, fallback_id = store.pointers()
        chain = [_Choice(store.get_instance(engine_id, fresh=True))]
        if fallback_id is not None and fallback_id != engine_id:
            fallback = store.get_instance(fallback_id, fresh=True)
            if fallback is None:
                notices.append(
                    Notice(
                        "fallback_skipped",
                        "The fallback engine no longer exists.",
                        fallback_id,
                    )
                )
            else:
                state = gate_module.engine_state(
                    store, fallback, self.holds, self.workers
                )
                if state.available:
                    chain.append(_Choice(fallback))
                else:
                    notices.append(
                        Notice(
                            "fallback_skipped",
                            f"The fallback engine was skipped: {state.reason.lower()}.",
                            fallback_id,
                        )
                    )
        for notice in notices:
            logger.info("%s", notice.message)
        return chain, notices

    def _run_chain(
        self, spec, chain, state, jobs, history, ledger, digest
    ) -> DispatchOutcome:
        for position, choice in enumerate(chain):
            instance = choice.instance
            legacy = legacy_engines.legacy_engine_for(instance.plugin_id)
            info = None if legacy is not None else self.plugins(instance.plugin_id)
            release = "" if info is None else info.digest
            with self.holds.drain_admission():
                self._check_drain(instance)
                if position == 0:
                    if not jobs.start(
                        state.job_id,
                        source_digest=digest,
                        engine_instance_id=instance.id,
                        settings_revision=instance.revision,
                        release_digest=release,
                        owner=state.owner,
                    ):
                        return DispatchOutcome("skipped", job_id=state.job_id)
                    state.claimed = True
                elif not jobs.switch_engine(
                    state.job_id,
                    engine_instance_id=instance.id,
                    settings_revision=instance.revision,
                    release_digest=release,
                    owner=state.owner,
                ):
                    return DispatchOutcome("skipped", job_id=state.job_id)
            plugin_id = legacy.plugin_id if legacy is not None else instance.plugin_id
            history.open_job(
                state.ledger_id,
                **{
                    key: value
                    for key, value in spec.history_media.items()
                    if value is not None
                },
                source_language=spec.source_language,
                target_language=spec.target_language,
                plugin_id=plugin_id,
                plugin_version=None if info is None else info.version,
                engine_instance_id=instance.id,
            )
            if spec.queue_job_id:
                from app.jobs_queue import jobs_queue

                jobs_queue.set_job_link(
                    spec.queue_job_id,
                    {
                        "path": f"/translation?tab=activity&job={state.ledger_id}",
                        "label": "View translation",
                    },
                )
            try:
                if legacy is not None:
                    output = self._run_legacy(spec, legacy, instance, state)
                else:
                    output = self._run_plugin(
                        spec, choice, info, state, jobs, history, ledger
                    )
            except EngineDeclined as declined:
                state.declines.append(declined.reason)
                taken_over = (
                    chain[position + 1].instance.id
                    if position + 1 < len(chain)
                    else None
                )
                reason = "; ".join(state.declines)
                with ledger_transaction(self.session):
                    if taken_over is None and not jobs.fail(
                        state.job_id, fail.DECLINED, reason, owner=state.owner
                    ):
                        return DispatchOutcome("skipped", job_id=state.job_id)
                    history.note_declined(
                        state.ledger_id,
                        instance_id=chain[0].instance.id,
                        reason=reason,
                        taken_over_by=taken_over,
                    )
                    if taken_over is None:
                        history.finish_job(
                            state.ledger_id,
                            "declined",
                            error_class=fail.DECLINED,
                            error_detail=reason,
                        )
                if taken_over is None:
                    raise Declined(state.declines) from None
                continue
            except AttemptFailure as failure:
                raise self._end_failed(jobs, history, state, failure) from None
            output.complete = lambda: self._complete(jobs, history, state, output)
            output.publication_failed = lambda error: self._publication_failed(
                jobs, history, state, error
            )
            if output.kind == "published":
                output.complete()  # the engine's own service has written the subtitle already
            output.job_id = state.job_id
            output.engine_instance_id = instance.id
            output.notices = list(state.notices)
            return output
        raise Declined(state.declines)  # pragma: no cover - the loop returns or raises

    def _check_drain(self, instance, serving_plugin_id=None) -> None:
        if self.holds.paused(
            instance.id, instance.plugin_id, serving_plugin_id=serving_plugin_id
        ):
            raise GateClosed(
                gate_module.REASONS[gate_module.SIDECAR_DRAIN],
                gate_module.SIDECAR_DRAIN,
            )

    # ------------------------------------------------------------------------------------------ endings
    def _complete(self, jobs, history, state, output) -> None:
        if jobs.complete(state.job_id, owner=state.owner):
            self._finish_history(
                history, state, "partial" if output.partial_error else "completed"
            )

    def _publication_failed(self, jobs, history, state, error: BaseException) -> str:
        """The subtitle could not be written. The job awaits a retry with its batches when the write failed or the
        source was edited while the translation ran. A Stop ends it, and so does a subtitle that arrived at the
        destination meanwhile: once the language is there nothing asks again. Says what was recorded:
        ``"cancelled"``, ``"failed"``, or the error class of the retry."""
        from app.jobs_queue import JobCancelled
        from subtitles.tools.subsync_engines import (
            SubtitleDestinationChanged,
            SubtitleSourceChanged,
        )
        from ..core.translator_utils import EmptySourceTranslation

        if isinstance(error, JobCancelled):
            if jobs.cancel(state.job_id, owner=state.owner):
                self._finish_history(history, state, "cancelled")
            return "cancelled"
        if isinstance(error, EmptySourceTranslation):
            self._end_failed(
                jobs, history, state, AttemptFailure(error.reason, str(error))
            )
            return "failed"
        if isinstance(error, SubtitleDestinationChanged):
            if jobs.fail(
                state.job_id,
                fail.DESTINATION_CHANGED,
                fail.MESSAGES[fail.DESTINATION_CHANGED],
                owner=state.owner,
            ):
                self._finish_history(
                    history,
                    state,
                    "failed",
                    fail.DESTINATION_CHANGED,
                    fail.MESSAGES[fail.DESTINATION_CHANGED],
                )
            return "failed"
        if isinstance(error, SubtitleSourceChanged):
            self._await_retry(
                jobs,
                history,
                state,
                fail.SOURCE_CHANGED,
                fail.MESSAGES[fail.SOURCE_CHANGED],
                retry_at=self.clock() + timedelta(seconds=DEFAULT_RETRY_SECONDS),
                detail=type(error).__name__,
            )
            return fail.SOURCE_CHANGED
        detail = fail.publish_failed_detail(error)
        if isinstance(error, Exception):
            if fail.is_permanent_publish_error(error):
                message = fail.publish_failed_permanent_message(error)
                if jobs.fail(
                    state.job_id, fail.PUBLISH_FAILED, message, owner=state.owner
                ):
                    self._finish_history(
                        history, state, "failed", fail.PUBLISH_FAILED, detail
                    )
                return "failed"
            attempt = _previous_publish_attempts(jobs.get(state.job_id)) + 1
            if attempt >= fail.MAX_PUBLISH_ATTEMPTS:
                message = fail.publish_failed_exhausted_message(
                    fail.MAX_PUBLISH_ATTEMPTS
                )
                if jobs.fail(
                    state.job_id, fail.PUBLISH_FAILED, message, owner=state.owner
                ):
                    self._finish_history(
                        history, state, "failed", fail.PUBLISH_FAILED, detail
                    )
                return "failed"
            message = (
                f"{fail.MESSAGES[fail.PUBLISH_FAILED]} "
                f"(attempt {attempt} of {fail.MAX_PUBLISH_ATTEMPTS})"
            )
        else:
            message = fail.MESSAGES[fail.PUBLISH_FAILED]
        self._await_retry(
            jobs,
            history,
            state,
            fail.PUBLISH_FAILED,
            message,
            retry_at=self.clock() + timedelta(seconds=DEFAULT_RETRY_SECONDS),
            detail=detail,
        )
        return fail.PUBLISH_FAILED

    def _await_retry(
        self, jobs, history, state, error_class, message, *, retry_at=None, detail=None
    ) -> bool:
        # A replacement can cancel the retry as soon as the job state is visible.
        with ledger_transaction(self.session):
            recorded = jobs.await_retry(
                state.job_id, error_class, message, retry_at=retry_at, owner=state.owner
            )
            if recorded:
                try:
                    # History failure must not roll back the job's retry.
                    with write_transaction(self.session):
                        if history.get_by_job(state.ledger_id) is not None:
                            history.finish_job(
                                state.ledger_id,
                                "awaiting_retry",
                                error_class=error_class,
                                error_detail=detail or message,
                            )
                except Exception:
                    logger.warning(
                        "A translation history row could not be finished", exc_info=True
                    )
        return recorded

    def _finish_history(self, history, state, status, error_class=None, detail=None):
        try:
            history.finish_job(
                state.ledger_id, status, error_class=error_class, error_detail=detail
            )
        except Exception:
            logger.warning(
                "A translation history row could not be finished", exc_info=True
            )

    def _end_gate_closed(self, jobs, history, spec, state, closed: GateClosed) -> bool:
        with ledger_transaction(self.session):
            if closed.cause == gate_module.SIDECAR_DRAIN:
                ended = jobs.await_retry(
                    state.job_id, fail.GATE_CLOSED, closed.reason, owner=state.owner
                )
            else:
                ended = jobs.cancel(
                    state.job_id, fail.GATE_CLOSED, closed.reason, owner=state.owner
                )
            if not ended:
                return False
            history.open_job(
                state.ledger_id,
                **{
                    key: value
                    for key, value in spec.history_media.items()
                    if value is not None
                },
                source_language=spec.source_language,
                target_language=spec.target_language,
            )
            history.finish_job(
                state.ledger_id,
                "declined",
                error_class=fail.GATE_CLOSED,
                error_detail=closed.reason,
            )
        return True

    def _end_failed(
        self, jobs, history, state, failure: AttemptFailure
    ) -> DispatchFailed:
        retry_later = failure.retries_later or failure.error_class == INACTIVITY_TIMEOUT
        message = failure.message or fail.MESSAGES.get(
            failure.error_class, failure.error_class
        )
        retry_at = None
        if retry_later:
            retry_at = self._retry_at(failure)
            self._await_retry(
                jobs, history, state, failure.error_class, message, retry_at=retry_at
            )
        elif jobs.fail(state.job_id, failure.error_class, message, owner=state.owner):
            self._finish_history(history, state, "failed", failure.error_class, message)
        return DispatchFailed(
            failure.error_class, message, retry_later=retry_later, retry_at=retry_at
        )

    def _retry_at(self, failure: AttemptFailure) -> datetime:
        now = self.clock()
        if failure.error_class == fail.MONTH_CAP and failure.retry_after is None:
            return (
                now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=32)
            ).replace(day=1)
        return now + timedelta(seconds=failure.retry_after or DEFAULT_RETRY_SECONDS)

    # ------------------------------------------------------------------------------------------- legacy
    def _run_legacy(
        self, spec: JobSpec, legacy, instance, state: _Run
    ) -> DispatchOutcome:
        from ..core.translator_utils import EmptySourceTranslation

        if spec.legacy is None:
            raise AttemptFailure(
                fail.WORKER_UNAVAILABLE,
                "This caller cannot run an engine served by Bazarr+.",
            )
        state.engine_started = True
        try:
            result = spec.legacy(legacy, instance)
        except LegacyDeclined as declined:
            raise EngineDeclined(declined.reason) from None
        except EmptySourceTranslation as error:
            raise AttemptFailure(error.reason, str(error)) from None
        if result.published is not None:
            return DispatchOutcome(
                "published",
                published=result.published,
                partial_error=result.partial_error,
                plugin_id=legacy.plugin_id,
                engine_name=legacy.name,
            )
        return DispatchOutcome(
            "lines",
            lines=list(result.lines or []),
            partial_error=result.partial_error,
            plugin_id=legacy.plugin_id,
            engine_name=legacy.name,
        )

    # -------------------------------------------------------------------------------------------- plugin
    def _languages(self, spec: JobSpec) -> tuple[LanguageSpec, LanguageSpec]:
        try:
            if spec.transform_mode:
                from .request import AUTO_DETECT, normalize_source_language

                raw_target = (spec.target_language or "").strip()
                if not raw_target or raw_target.lower() in (AUTO_DETECT, "und"):
                    source = normalize_source_language(
                        spec.source_language, spec.source_name
                    )
                    target = normalize_source_language(
                        raw_target or AUTO_DETECT, spec.target_name
                    )
                    return source, target
            return normalize_request_languages(
                spec.source_language,
                spec.target_language,
                source_name=spec.source_name,
                target_name=spec.target_name,
            )
        except UnsupportedLanguage as error:
            raise AttemptFailure(
                fail.INVALID_CONFIG, str(error), reason="language"
            ) from None

    def _run_plugin(
        self, spec, choice: _Choice, info, state: _Run, jobs, history, ledger
    ) -> DispatchOutcome:
        instance = choice.instance
        if info is None:
            raise AttemptFailure(
                fail.DEPENDENCY_UNAVAILABLE,
                "The translator plugin is not installed or is turned off.",
            )
        source, target = self._languages(spec)
        override = self.routing.pop_start(spec.source_key, spec.target_key)
        start_id, skip_id = override if override is not None else (None, None)
        candidates = self._candidates(
            choice,
            instance,
            start_connection_id=start_id,
            skip_connection_id=skip_id,
            transform_mode=bool(spec.transform_mode),
        )
        budget = self._job_budget(spec, state, ledger)
        budget_tight = budget.status in (MONTH_SPENT, JOB_CAP_SPENT)
        override_model_norm = (
            spec.model_override.strip() if isinstance(spec.model_override, str) else ""
        )

        def _fits_tight_budget(item) -> bool:
            if not _is_free(item):
                return False
            if (
                not override_model_norm
                or item is None
                or override_model_norm == item.model
            ):
                return True
            if self.resolve_model_pricing is None:
                return False
            prices = self.resolve_model_pricing(item, override_model_norm)
            return (
                prices is not None
                and math.isclose(float(prices[0]), 0.0, abs_tol=1e-12)
                and math.isclose(float(prices[1]), 0.0, abs_tol=1e-12)
            )

        if budget_tight and candidates:
            # Nothing can be reserved. A call whose worst-case charge is 0 still fits, so a free connection runs
            # and a priced one is skipped. A model override that differs from the connection model is not assumed
            # free unless pricing is explicitly resolved as (0, 0).
            free = [item for item in candidates if _fits_tight_budget(item)]
            if not free:
                raise AttemptFailure(
                    fail.MONTH_CAP if budget.status == MONTH_SPENT else fail.JOB_CAP,
                    fail.MESSAGES[
                        fail.MONTH_CAP if budget.status == MONTH_SPENT else fail.JOB_CAP
                    ],
                )
            candidates = free
        last: AttemptFailure | None = None
        remaining = list(candidates)
        while remaining:
            connection = remaining.pop(0)
            more = bool(remaining)
            from .settings_service import serving_plugin_id

            serving_id = serving_plugin_id(info, connection)
            serving_info = (
                info
                if not serving_id or serving_id == info.plugin_id
                else self.plugins(serving_id)
            )
            conn_label = _connection_label(serving_info, connection, info)
            if connection is not None:
                history.start_attempt(
                    state.ledger_id,
                    connection_id=connection.id,
                    backend_type=connection.backend_type,
                    model=connection.model,
                )
            try:
                result = self._attempt(
                    spec,
                    state,
                    jobs,
                    ledger,
                    instance,
                    info,
                    connection,
                    source,
                    target,
                )
                lines, partial_error = self._compose(spec, result, target)
            except _HandoffRequested as handoff:
                if connection is not None:
                    history.note_attempt(
                        state.ledger_id,
                        connection_id=connection.id,
                        backend_type=connection.backend_type,
                        model=connection.model,
                        outcome="failed_over",
                        error_class="switched_backend",
                    )
                next_candidates = self._candidates(
                    choice,
                    instance,
                    start_connection_id=handoff.target_connection_id,
                    skip_connection_id=None if connection is None else connection.id,
                    transform_mode=bool(spec.transform_mode),
                )
                if budget_tight and next_candidates:
                    free = [
                        item for item in next_candidates if _fits_tight_budget(item)
                    ]
                    if not free:
                        raise AttemptFailure(
                            fail.MONTH_CAP
                            if budget.status == MONTH_SPENT
                            else fail.JOB_CAP,
                            fail.MESSAGES[
                                fail.MONTH_CAP
                                if budget.status == MONTH_SPENT
                                else fail.JOB_CAP
                            ],
                        ) from None
                    next_candidates = free
                state.stop_reason = None
                state.watch = DeadlineWatch(clock=self.monotonic, **self.deadlines)
                next_conn = next_candidates[0] if next_candidates else None
                next_serving = (
                    info
                    if next_conn is None
                    or not next_conn.plugin_id
                    or next_conn.plugin_id == info.plugin_id
                    else self.plugins(next_conn.plugin_id)
                )
                next_label = (
                    _connection_label(next_serving, next_conn, info)
                    if next_conn is not None
                    else "next back end"
                )
                if spec.progress is not None:
                    try:
                        spec.progress(
                            0,
                            len(spec.lines),
                            f"{conn_label} handed over, switching to {next_label}",
                        )
                    except Exception:
                        logger.debug(
                            "A translation progress callback failed", exc_info=True
                        )
                logger.info(
                    "A live translation job handed over from connection %s to %s",
                    None if connection is None else connection.id,
                    handoff.target_connection_id,
                )
                remaining = list(next_candidates)
                continue
            except AttemptFailure as failure:
                last = failure
                failing_over = (
                    failure.fails_over
                    and (choice.pinned is None or start_id is not None)
                    and more
                )
                if connection is not None:
                    history.note_attempt(
                        state.ledger_id,
                        connection_id=connection.id,
                        backend_type=connection.backend_type,
                        model=connection.model,
                        outcome="failed_over" if failing_over else "failed",
                        error_class=failure.error_class,
                    )
                if failure.error_class == fail.DECLINED:
                    raise EngineDeclined(
                        failure.message or failure.reason or "declined"
                    ) from None
                if connection is not None and failure.fails_over:
                    # A retry time is kept whether or not another connection is left to try, so the next job
                    # does not start on the one that asked to be left alone.
                    self.windows.note(connection.id, failure)
                if failing_over:
                    if spec.progress is not None:
                        try:
                            spec.progress(
                                0,
                                len(spec.lines),
                                f"{conn_label} failed ({failure.error_class}), switching to next back end",
                            )
                        except Exception:
                            logger.debug(
                                "A translation progress callback failed", exc_info=True
                            )
                    logger.info(
                        "A translation attempt failed over to the next connection (%s)",
                        failure.error_class,
                    )
                    continue
                raise
            if connection is not None:
                # Ok only now: the answer has passed Bazarr+'s checks as well.
                history.note_attempt(
                    state.ledger_id,
                    connection_id=connection.id,
                    backend_type=connection.backend_type,
                    model=result.model or connection.model,
                )
            return DispatchOutcome(
                "lines",
                lines=lines,
                partial_error=partial_error,
                plugin_id=info.plugin_id,
                engine_name=info.name,
            )
        raise (
            last
            if last is not None
            else AttemptFailure(
                fail.NO_USABLE_CONNECTION, fail.MESSAGES[fail.NO_USABLE_CONNECTION]
            )
        )

    def _candidates(
        self,
        choice: _Choice,
        instance,
        *,
        start_connection_id: int | None = None,
        skip_connection_id: int | None = None,
        transform_mode: bool = False,
    ) -> list:
        """The connections to try, in order. A connectionless engine is one attempt with ``None``."""
        store = self.store
        if choice.pinned is not None and start_connection_id is None:
            if transform_mode:
                from provider_hub.capabilities import connection_supports_ai_transform

                if not connection_supports_ai_transform(instance, choice.pinned):
                    raise GateClosed(
                        "The selected back end does not support AI transform.",
                        gate_module.NOT_CONFIGURED,
                    )
            # A pick still respects the retry time the back end reported: it is answered with that reason, and the
            # job waits for it like any other that hit the window.
            waiting = self.windows.waiting(choice.pinned.id)
            if waiting is not None:
                remaining, error_class = waiting
                raise AttemptFailure(
                    error_class,
                    "The back end you picked asked to be left alone for now.",
                    retry_after=remaining,
                )
            return [choice.pinned]
        connections = store.list_connections(instance.id)
        if not connections:
            if transform_mode:
                from provider_hub.capabilities import connection_supports_ai_transform

                if not connection_supports_ai_transform(instance):
                    return []
            return [None]
        if start_connection_id is not None:
            self.windows.clear_connection(start_connection_id)
        usable = [item for item in connections if store.connection_usable(item)]
        if transform_mode:
            from provider_hub.capabilities import connection_supports_ai_transform

            usable = [
                item
                for item in usable
                if connection_supports_ai_transform(instance, item)
            ]
        if not usable:
            raise AttemptFailure(
                fail.NO_USABLE_CONNECTION, fail.MESSAGES[fail.NO_USABLE_CONNECTION]
            )
        usable = [
            item
            for item in usable
            if not self.holds.paused(instance.id, item.plugin_id)
        ]
        if not usable:
            raise GateClosed(
                gate_module.REASONS[gate_module.SIDECAR_DRAIN],
                gate_module.SIDECAR_DRAIN,
            )
        open_ones, soonest = [], None
        for item in usable:
            waiting = self.windows.waiting(item.id)
            if waiting is None or item.id == start_connection_id:
                open_ones.append(item)
            elif soonest is None or waiting[0] < soonest[0]:
                soonest = waiting
        if not open_ones:
            remaining, error_class = soonest
            raise AttemptFailure(
                error_class,
                "Every back end of this engine asked to be left alone for now.",
                retry_after=remaining,
            )
        if start_connection_id is not None:
            idx = next(
                (
                    i
                    for i, item in enumerate(open_ones)
                    if item.id == start_connection_id
                ),
                None,
            )
            if idx is None:
                raise AttemptFailure(
                    fail.NO_USABLE_CONNECTION,
                    "The selected back end is not enabled or usable right now.",
                )
            rotated = open_ones[idx:] + open_ones[:idx]
            if skip_connection_id is not None:
                rotated = [
                    item
                    for item in rotated
                    if item.id == start_connection_id or item.id != skip_connection_id
                ]
            return rotated
        return open_ones

    # ------------------------------------------------------------------------------------------- budget
    def _job_budget(self, spec: JobSpec, state: _Run, ledger: UsageLedger):
        """Reserve the job's budget once, waiting while the month's money is held by running jobs."""
        if state.budget is not None and state.budget.status == RESERVED:
            return state.budget
        waited = 0.0
        while True:
            budget = ledger.reserve_job_budget(state.ledger_id, self.limits())
            if budget.status != WAIT:
                break
            if waited >= self.budget_wait:
                # Money held by other jobs frees as they settle, not at the start of the next month.
                raise AttemptFailure(
                    fail.MONTH_CAP,
                    "The month's translation budget is held by other jobs.",
                    retry_after=DEFAULT_RETRY_SECONDS,
                )
            spec.check_cancel()
            self.sleep(self.poll)
            waited += self.poll
        state.budget = budget
        state.budget_reserved = budget.status == RESERVED
        return budget

    # ------------------------------------------------------------------------------------------- attempt
    def _secrets(self, instance, connection, info, serving) -> dict[str, str]:
        """The stored secrets this attempt may carry, each only to the destinations it was entered for.

        Separately served extension connections (``serving_plugin_id != instance.plugin_id``) receive
        only the connection's own secrets and never inherit parent-engine secrets.
        """
        from .settings_service import serving_plugin_id

        store = self.store
        parent_pid = serving_plugin_id(instance) or serving_plugin_id(info)
        effective_pid = serving_plugin_id(instance, connection) or serving_plugin_id(
            info, connection
        )
        include_engine_secrets = effective_pid == parent_pid
        try:
            granted: dict[str, str] = {}
            if include_engine_secrets:
                engine_schema = schema_for_engine(info.manifest)
                engine_destinations = effective_destinations(
                    engine_schema, store.settings_of(instance)
                )
                self._refuse_stale(
                    (INSTANCE, instance.id),
                    engine_destinations,
                    engine_schema.secret_fields,
                )
                granted.update(
                    store.secrets_for_request(
                        (INSTANCE, instance.id),
                        engine_destinations,
                        fields=engine_schema.secret_fields,
                    )
                )
            if connection is not None:
                schema = schema_for_backend(serving.manifest, connection.backend_type)
                destinations = effective_destinations(
                    schema, store.settings_of(connection)
                )
                self._refuse_stale(
                    (CONNECTION, connection.id), destinations, schema.secret_fields
                )
                granted.update(
                    store.secrets_for_request(
                        (CONNECTION, connection.id),
                        destinations,
                        fields=schema.secret_fields,
                    )
                )
        except AttemptFailure:
            raise
        except Exception:
            logger.warning(
                "The manifest of translator %s could not be read for a request",
                info.plugin_id if include_engine_secrets else effective_pid,
                exc_info=True,
            )
            raise AttemptFailure(
                fail.INVALID_CONFIG, "The translator's manifest could not be read."
            ) from None
        return {
            name: value
            for name, value in granted.items()
            if isinstance(value, str) and value
        }

    @staticmethod
    def _remaining_budget(ledger, state: _Run) -> float | None:
        """What the job may still spend, in dollars: what its budget holds now, which is less than what was reserved
        once earlier attempts and engines have spent some. None when no cap applies."""
        hold = ledger.job_hold(state.ledger_id)
        return None if hold is None else hold / 1_000_000

    def _refuse_stale(self, owner, destinations, fields) -> None:
        """A key entered for other destinations is never sent to these. The owner's own flag normally keeps such
        a connection out of the list; this is the check at the point of sending."""
        if self.store.has_stale_secrets(owner, destinations, fields=fields):
            raise AttemptFailure(
                fail.AUTH_REQUIRED,
                "The address changed after the key was saved, so the saved "
                "key is not sent to the new one. Enter the key again.",
            )

    def _attempt(
        self,
        spec,
        state: _Run,
        jobs,
        ledger,
        instance,
        info,
        connection,
        source,
        target,
    ):
        from app.jobs_queue import JobCancelled
        from .settings_service import serving_plugin_id

        serving_id = serving_plugin_id(info, connection)
        serving = info if serving_id == info.plugin_id else self.plugins(serving_id)
        if serving is None:
            raise AttemptFailure(
                fail.DEPENDENCY_UNAVAILABLE,
                "The plugin that serves this back end is not "
                "installed or is turned off.",
            )
        effective_inst = instance if getattr(instance, "plugin_id", None) else info
        use_context_prompt = False
        if spec.transform_mode:
            from provider_hub.capabilities import connection_supports_ai_transform

            if not connection_supports_ai_transform(effective_inst, connection):
                raise AttemptFailure(
                    fail.DEPENDENCY_UNAVAILABLE,
                    "The selected back end does not support AI transform.",
                )
        elif spec.context_system_prompt:
            from provider_hub.capabilities import (
                connection_supports_ai_transform,
                plugin_supports_ai_transform,
            )

            use_context_prompt = connection_supports_ai_transform(
                effective_inst, connection
            ) and plugin_supports_ai_transform(serving_id)
        stored = jobs.finished_batches(state.job_id)
        context = AttemptContext(
            session=self.session,
            job_id=state.job_id,
            connection_id=None if connection is None else connection.id,
            backend_type="" if connection is None else connection.backend_type,
            model=(
                spec.model_override.strip()
                if isinstance(spec.model_override, str) and spec.model_override.strip()
                else ("" if connection is None else connection.model)
            ),
            limits=self.limits,
            clock=self.clock,
            next_batch=(max(stored) + 1) if stored else 0,
            activity=state.watch.activity,
        )
        connection_payload = None
        if connection is not None:
            connection_payload = wire.connection_wire(
                connection, self.store.settings_of(connection)
            )
            override_model = (
                str(spec.model_override).strip()
                if isinstance(spec.model_override, str)
                else ""
            )
            if override_model and override_model != connection.model:
                resolved_prices = (
                    self.resolve_model_pricing(connection, override_model)
                    if self.resolve_model_pricing is not None
                    else None
                )
                active_limits = self.limits()
                has_cap = (
                    active_limits.month_cap is not None
                    or active_limits.job_cap is not None
                )
                if resolved_prices is None and has_cap:
                    raise AttemptFailure(
                        fail.INVALID_CONFIG,
                        f"Pricing for overridden model '{override_model}' is unknown while a spend cap is active.",
                        reason="unknown_model_pricing",
                    )
                # Leave conn_settings["model"] unchanged so the translator worker sees
                # opened.model != model_override and executes resolve_model_override
                # (output ceiling clamping, pricing override, and fail-closed checks).
                conn_settings = dict(connection_payload["settings"])
                if resolved_prices is not None:
                    conn_settings["price_input_per_million"] = float(resolved_prices[0])
                    conn_settings["price_output_per_million"] = float(
                        resolved_prices[1]
                    )
                connection_payload = {**connection_payload, "settings": conn_settings}
        effective_transform = bool(spec.transform_mode or use_context_prompt)
        effective_prompt = (
            spec.system_prompt
            if spec.transform_mode
            else (spec.context_system_prompt if use_context_prompt else None)
        )
        effective_overlap = (
            spec.overlap_context
            if spec.overlap_context is not None
            else (2 if use_context_prompt else None)
        )
        request = wire.build_request(
            job_id=state.ledger_id,
            source=source,
            target=target,
            lines=list(spec.lines),
            media=spec.media,
            engine_settings=self.store.settings_of(instance),
            connection=connection_payload,
            checkpoints=stored_checkpoints(stored),
            budget=self._remaining_budget(ledger, state),
            task_mode="transform" if effective_transform else None,
            system_prompt=effective_prompt,
            chunk_size=spec.chunk_size,
            overlap_context=effective_overlap,
            model_override=(
                spec.model_override.strip()
                if isinstance(spec.model_override, str) and spec.model_override.strip()
                else None
            ),
        )
        secrets = self._secrets(instance, connection, info, serving)
        conn_label = _connection_label(serving, connection, info)
        total_lines = len(spec.lines)
        attempt_started = [self.monotonic()]
        progress_seen = [False]
        if spec.progress is not None:
            try:
                spec.progress(
                    0,
                    total_lines,
                    _format_progress(conn_label, 0, total_lines, len(stored)),
                )
            except Exception:
                logger.debug("A translation progress callback failed", exc_info=True)
        state.watch.activity()

        def on_progress(message: dict) -> None:
            progress_seen[0] = True
            state.watch.activity()
            if spec.progress is None:
                return
            data = message.get("data") if isinstance(message.get("data"), dict) else {}
            done, total = data.get("done"), data.get("total")
            if (
                isinstance(done, int)
                and isinstance(total, int)
                and not isinstance(done, bool)
            ):
                try:
                    detail = str(message.get("message") or "").strip()
                    elapsed = self.monotonic() - attempt_started[0]
                    tok_s = (
                        (context.tokens / elapsed)
                        if context.tokens > 0 and elapsed >= 0.05
                        else None
                    )
                    spec.progress(
                        done,
                        total,
                        _format_progress(
                            conn_label,
                            done,
                            total,
                            context.batches,
                            detail,
                            tokens_per_second=tok_s,
                        ),
                    )
                except Exception:
                    logger.debug(
                        "A translation progress callback failed", exc_info=True
                    )

        state.engine_started = True
        from . import ai_harness

        conn_cfg = request.get("config", {}).get("connection")
        try:
            with ai_harness.leased_connection(conn_cfg, secrets):
                handle, waited_for_slot = self._submit_worker(
                    spec,
                    state,
                    instance,
                    serving_id,
                    conn_label,
                    request,
                    secrets,
                    context,
                    on_progress,
                )
                if waited_for_slot:
                    state.watch = DeadlineWatch(clock=self.monotonic, **self.deadlines)
                    attempt_started[0] = self.monotonic()
                    if spec.progress is not None and not progress_seen[0]:
                        try:
                            spec.progress(
                                0,
                                total_lines,
                                _format_progress(
                                    conn_label, 0, total_lines, len(stored)
                                ),
                            )
                        except Exception:
                            logger.debug(
                                "A translation progress callback failed", exc_info=True
                            )

                def stop(reason: str) -> None:
                    # A stop of the host's own (the budget ran out): the grace period starts now, and the answer of an
                    # attempt that was told to stop is not taken.
                    state.stop_reason = state.stop_reason or reason
                    state.watch.cancel_requested(reason)
                    handle.cancel(reason)

                context.cancel = stop
                if context.cancel_pending:
                    stop(context.cancel_pending)
                try:
                    outcome = self._await(handle, spec, state, serving_id)
                except JobCancelled:
                    raise
                except _HandoffRequested:
                    raise
                except AttemptFailure:
                    raise
                except _CheckFailed as failed:
                    raise failed.original from None
                except BaseException as error:
                    if state.stop_reason:
                        raise self._stopped(state.stop_reason) from None
                    refusal = context.refusal or (
                        "job_budget" if context.over_budget else None
                    )
                    raise fail.classify(error, budget_refusal=refusal) from None
        except ai_harness.HarnessNotReadyError as error:
            raise AttemptFailure(fail.DEPENDENCY_UNAVAILABLE, str(error)) from None
        return wire.read_result(
            outcome.result, getattr(outcome, "data", b""), len(spec.lines)
        )

    def _submit_worker(
        self,
        spec: JobSpec,
        state: _Run,
        instance,
        serving_id: str,
        conn_label: str,
        request: dict,
        secrets: dict[str, str],
        context: AttemptContext,
        on_progress: Callable[[dict], None],
    ):
        """Submit to a translator worker, waiting outside drain admission when all slots are busy."""
        from app.jobs_queue import JobCancelled
        from provider_hub.runtime.errors import SessionBusy

        submit_kwargs = (
            {"before_send": spec.before_send} if spec.before_send is not None else {}
        )
        waited = False
        waited_time = 0.0
        while True:
            try:
                with self.holds.drain_admission():
                    self._check_drain(instance, serving_id)
                    if spec.transform_mode:
                        from provider_hub.capabilities import (
                            plugin_supports_ai_transform,
                        )

                        if not plugin_supports_ai_transform(serving_id):
                            raise AttemptFailure(
                                fail.DEPENDENCY_UNAVAILABLE,
                                "The selected back end does not support AI transform.",
                            )
                    handle = self.workers.submit(
                        serving_id,
                        request,
                        secrets,
                        context=context,
                        on_progress=on_progress,
                        **submit_kwargs,
                    )
                return handle, waited
            except SessionBusy as busy:
                if waited_time >= self.worker_wait:
                    raise fail.classify(busy) from None
                if not waited:
                    waited = True
                    if spec.progress is not None:
                        try:
                            spec.progress(
                                0,
                                len(spec.lines),
                                f"{conn_label}: waiting for translator slot",
                            )
                        except Exception:
                            logger.debug(
                                "A translation progress callback failed", exc_info=True
                            )
                spec.check_cancel()
                requested = self.routing.take_handoff(state.job_id)
                if requested is not None:
                    raise _HandoffRequested(requested) from None
                state.watch.activity()
                self.sleep(self.poll)
                waited_time += self.poll
            except (GateClosed, JobCancelled):
                raise
            except BaseException as error:
                raise fail.classify(error) from None

    def _stopped(self, reason: str) -> AttemptFailure:
        if reason == "budget_exhausted":
            return AttemptFailure(
                fail.BUDGET_EXHAUSTED, fail.MESSAGES[fail.BUDGET_EXHAUSTED]
            )
        if reason == DEADLINE_EXCEEDED:
            return AttemptFailure(
                DEADLINE_EXCEEDED, "The translation ran past its overall time limit."
            )
        return AttemptFailure(
            INACTIVITY_TIMEOUT, "The translator stopped reporting progress."
        )

    def _await(self, handle, spec: JobSpec, state: _Run, plugin_id: str):
        """Wait for the request, watching the person's Stop, live handoffs, and the job's deadlines."""
        from app.jobs_queue import JobCancelled

        by_person = False
        handoff_target: int | None = None
        while True:
            try:
                outcome = handle.wait(self.poll)
            except TimeoutError:
                pass
            except BaseException:
                if handoff_target is not None:
                    raise _HandoffRequested(handoff_target) from None
                if by_person:
                    raise JobCancelled("The translation was stopped") from None
                raise
            else:
                if handoff_target is not None:
                    raise _HandoffRequested(handoff_target)
                if by_person:
                    raise JobCancelled("The translation was stopped")
                if state.stop_reason or state.watch.deadline_passed():
                    # Told to stop, or past the overall deadline: an answer that arrives in the grace period
                    # is not taken.
                    raise self._stopped(state.stop_reason or DEADLINE_EXCEEDED)
                return outcome
            if not by_person and handoff_target is None:
                try:
                    spec.check_cancel()
                except JobCancelled:
                    by_person = True
                    state.watch.cancel_requested("cancelled")
                    handle.cancel("cancelled")
                    continue
                except BaseException as error:
                    # Whatever the check raised (a sports operation that no longer matches, say), the request
                    # must not be left running and spending.
                    handle.cancel("cancelled")
                    raise _CheckFailed(error) from None
                requested = self.routing.take_handoff(state.job_id)
                if requested is not None:
                    handoff_target = requested
                    state.watch.cancel_requested("handoff")
                    handle.cancel("handoff")
                    continue
            verdict = state.watch.check()
            if verdict.action == DeadlineAction.CANCEL:
                state.stop_reason = verdict.reason
                handle.cancel(verdict.reason)
            elif verdict.action == DeadlineAction.KILL:
                # The worker ignored the cancel for the whole grace period: its answer is discarded and its
                # worker takes no new jobs.
                self.workers.abandon(plugin_id)
                if handoff_target is not None:
                    raise _HandoffRequested(handoff_target)
                if by_person:
                    raise JobCancelled("The translation was stopped")
                raise self._stopped(state.stop_reason or INACTIVITY_TIMEOUT)

    # ------------------------------------------------------------------------------------------- output
    def _compose(
        self, spec: JobSpec, result: wire.EngineResult, target: LanguageSpec
    ) -> tuple[list[str], str | None]:
        """The output lines, one per input line, after Bazarr+'s checks and right-to-left marks."""
        source = [str(line) for line in spec.lines]
        output: list[str] = []
        translated: list[int] = []
        untranslated = 0
        for position, text in enumerate(source):
            if position in result.lines:
                output.append(result.lines[position])
                translated.append(position)
            elif not text.strip():
                output.append(text)
            elif result.partial:
                output.append(text)
                untranslated += 1
            else:
                raise AttemptFailure(
                    fail.OUTPUT_CHECK_FAILED,
                    f"{fail.MESSAGES[fail.OUTPUT_CHECK_FAILED]} A line came back missing.",
                    reason="line_count",
                )
        for position in translated:
            violations = check_line(source[position], output[position], position)
            if violations:
                raise AttemptFailure(
                    fail.OUTPUT_CHECK_FAILED,
                    f"{fail.MESSAGES[fail.OUTPUT_CHECK_FAILED]} {violations[0].message}.",
                    reason=violations[0].code,
                )
        if not spec.transform_mode:
            marked = add_rtl_marks(
                [output[position] for position in translated], target.rtl
            )
            for position, text in zip(translated, marked):
                output[position] = text
        partial_error = None
        if result.partial or untranslated:
            partial_error = (
                f"No translated text was returned for {max(untranslated, len(result.missing))} "
                f"of {len(source)} cues."
            )
        return output, partial_error


def _connection_label(serving, connection, info) -> str:
    """Readable back-end and model label for progress updates."""
    if connection is None:
        return (info.name if info is not None else "") or "Translation engine"
    manifest = getattr(serving, "manifest", None) or getattr(info, "manifest", None)
    raw_types = (
        ((manifest.get("settings") or {}).get("backend_types") or {})
        if hasattr(manifest, "get")
        else {}
    )
    entry = (
        raw_types.get(connection.backend_type) if hasattr(raw_types, "get") else None
    )
    type_label = (
        str(entry.get("label") or "").strip() if hasattr(entry, "get") else ""
    ) or connection.backend_type.replace("_", " ").title()
    return f"{type_label} ({connection.model})" if connection.model else type_label


def _format_token_rate(tokens_per_second: float | None) -> str:
    if tokens_per_second is None or tokens_per_second <= 0:
        return ""
    if tokens_per_second >= 1000:
        return f", {tokens_per_second / 1000:.1f}k tok/s"
    if tokens_per_second >= 10:
        return f", {round(tokens_per_second):,} tok/s"
    return f", {tokens_per_second:.1f} tok/s"


def _format_progress(
    label: str,
    done: int,
    total: int,
    batches: int,
    detail: str = "",
    *,
    tokens_per_second: float | None = None,
) -> str:
    """Build a descriptive, non-empty progress message for Jobs Manager and Activity."""
    prefix = f"{label}: " if label else ""
    batch_part = (
        f", {batches} {'batch' if batches == 1 else 'batches'} done"
        if batches > 0
        else ""
    )
    rate_part = _format_token_rate(tokens_per_second)
    detail_part = f", {detail}" if detail else ""
    if total > 0 and (done > 0 or batches > 0):
        return (
            f"{prefix}{done:,} of {total:,} lines{batch_part}{rate_part}{detail_part}"
        )
    if total > 0:
        return f"{prefix}starting {total:,} lines{rate_part}{detail_part}"
    return f"{prefix}{detail}" if detail else (label or "Translating")


def _is_free(connection) -> bool:
    if connection is None:
        return True
    return (
        not connection.price_input_per_million
        and not connection.price_output_per_million
    )


# ----------------------------------------------------------------------------------------------- upkeep

MAINTENANCE_SECONDS = 3600.0
_maintained_at: float | None = None


def maintain(
    session=None,
    *,
    clock: Callable[[], datetime] = datetime.now,
    limits: CostLimits | None = None,
) -> dict[str, int]:
    """The ledger's and the checkpoints' upkeep: give back the budgets no live job holds, move running jobs'
    budgets into the new month, and delete the checkpoints that ran out. Nothing else schedules these."""
    from sqlalchemy import select

    from app.database import TableTranslatorJob

    from .jobs import ACTIVE_STATES

    if session is None:
        from app.database import database

        session = database
    live = [
        str(row)
        for row in session.execute(
            select(TableTranslatorJob.id).where(
                TableTranslatorJob.state.in_(ACTIVE_STATES)
            )
        )
        .scalars()
        .all()
    ]
    ledger = UsageLedger(session, clock=clock)
    released = ledger.release_stale(live)
    moved = ledger.roll_month(
        limits if limits is not None else configured_cost_limits()
    )
    swept = TranslationJobs(session, clock=clock).sweep()
    return {"released": released, "moved": moved, "swept": swept}


def _maintain_when_due(session, clock, monotonic, limits) -> None:
    """Run the upkeep at most once an hour from the jobs that dispatch. A failure never stops the job."""
    global _maintained_at
    now = monotonic()
    if _maintained_at is not None and now - _maintained_at < MAINTENANCE_SECONDS:
        return
    _maintained_at = now
    try:
        maintain(session, clock=clock, limits=limits())
    except Exception:
        logger.warning("The translation upkeep failed", exc_info=True)


def recover_after_restart(
    session=None, *, clock: Callable[[], datetime] = datetime.now
) -> dict[str, int]:
    """What the dispatcher does once at startup: jobs the restart cut off await a retry, and the upkeep runs.
    Checkpoints stay, so the retry resumes after the last finished batch."""
    if session is None:
        from app.database import database

        session = database
    recovered = TranslationJobs(session, clock=clock).recover_interrupted()
    reconciled = HistoryStore(session, clock=clock).reconcile_orphaned_running()
    return {
        "recovered": len(recovered),
        "reconciled": reconciled,
        **maintain(session, clock=clock),
    }
