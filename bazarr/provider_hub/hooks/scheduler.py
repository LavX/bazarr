# coding=utf-8
"""Universal dynamic APScheduler bridge for plugin-declared tasks.

Any live-worker plugin returning ``tasks`` in ``contributions(config)`` gets
registered under ``System -> Tasks`` with job id ``plugin:<plugin_id>:<task_id>``.
The host validates schedule syntax and enforces a date-independent 15-minute
minimum cadence (including full 28-year Gregorian midnight wrap checks for
5-field cron expressions). All sweep queries, filtering, and deduplication stay
inside the plugin via ``on_task``.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from typing import Any, Mapping

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .. import contributions, plugin_host
from ..sdk_dist.bazarr_plugin_sdk import contributions as _sdk_contributions
from ..traits import is_installation_active_and_enabled

logger = logging.getLogger(__name__)

JOB_PREFIX = "plugin:"
MIN_INTERVAL_MINUTES = _sdk_contributions.MIN_INTERVAL_MINUTES
MAX_INTERVAL_DAYS = _sdk_contributions.MAX_INTERVAL_DAYS
TASK_TIMEOUT_SECONDS = 3600.0


def _in_a_century() -> int:
    return datetime.now().year + 100


def _validate_cron_expression(expression: str) -> CronTrigger:
    expr = _sdk_contributions.validate_cron_expression(expression)
    try:
        trigger = CronTrigger.from_crontab(expr)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid cron expression '{expr}': {exc}") from exc
    now = datetime.now(trigger.timezone)
    if trigger.get_next_fire_time(None, now) is None:
        raise ValueError(f"cron expression '{expr}' never fires")
    return trigger


def validate_schedule(schedule: Any) -> dict[str, Any]:
    """Validate and normalize a plugin task schedule definition."""
    normalized = _sdk_contributions.validate_schedule(schedule)
    if normalized.get("type") == "cron":
        _validate_cron_expression(str(normalized["expression"]))
    return normalized


def build_trigger(schedule: Mapping[str, Any], timezone: Any):
    kind = schedule.get("type")
    if kind == "manual":
        return CronTrigger(year=_in_a_century(), timezone=timezone)
    if kind == "interval":
        kwargs = {
            k: int(schedule[k])
            for k in ("minutes", "hours", "days")
            if schedule.get(k) is not None
        }
        return IntervalTrigger(timezone=timezone, **kwargs)
    if kind == "cron":
        return CronTrigger.from_crontab(str(schedule["expression"]), timezone=timezone)
    raise ValueError(f"unsupported schedule type: {kind}")


def _trigger_signature(trigger: Any) -> tuple[Any, ...]:
    if isinstance(trigger, IntervalTrigger):
        return ("interval", int(trigger.interval.total_seconds()))
    if isinstance(trigger, CronTrigger):
        return ("cron", tuple(str(f) for f in trigger.fields))
    return (type(trigger).__name__, str(trigger))


def _jobs_queue():
    from app.jobs_queue import jobs_queue

    return jobs_queue


def run_plugin_task(
    plugin_id: str,
    task_id: str,
    task_name: str | None = None,
    *,
    job_id: int | None = None,
    wait_for_completion: bool = True,
) -> Any:
    """Execute one plugin-declared task on ``JobsQueue``."""
    # Keep zero local bindings before add_job_from_function because it inspects
    # caller_frame.f_locals and binds every local against this function signature.
    if not job_id:
        _jobs_queue().add_job_from_function(
            task_name or f"Plugin task: {plugin_id}/{task_id}",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return None

    from app.jobs_queue import JobCancelled, JobFailed, jobs_queue

    row = plugin_host.installation(plugin_id)
    if not is_installation_active_and_enabled(plugin_id, row):
        raise JobFailed(f"Plugin '{plugin_id}' is not active.", retryable=False)

    try:
        ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
    except plugin_host.PluginHostError as exc:
        raise JobFailed(exc.message, retryable=False) from exc
    manifest = row.get("manifest") if isinstance(row, Mapping) else {}
    perms = manifest.get("permissions") if isinstance(manifest, Mapping) else ()
    allow_network = isinstance(perms, list) and "network" in perms
    call_secrets = (
        plugin_host._secrets_for(ctx, cfg, secrets) if ctx is not None else None
    )

    def _on_progress(event: dict[str, Any]) -> None:
        if not isinstance(event, Mapping):
            return
        msg = str(event.get("message") or "")
        raw_data = event.get("data")
        data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}
        kwargs: dict[str, Any] = {}
        if msg:
            kwargs["progress_message"] = msg
        raw_done = data.get("done") if "done" in data else data.get("value")
        raw_total = data.get("total") if "total" in data else data.get("max")
        if isinstance(raw_done, int) and not isinstance(raw_done, bool):
            kwargs["progress_value"] = raw_done
        if isinstance(raw_total, int) and not isinstance(raw_total, bool):
            kwargs["progress_max"] = raw_total
        if kwargs:
            try:
                jobs_queue.update_job_progress(job_id=job_id, **kwargs)
            except Exception:
                pass

    def _is_cancelled() -> bool:
        try:
            jobs_queue.raise_if_cancelled(job_id)
        except JobCancelled:
            return True
        return False

    try:
        return plugin_host.call_plugin(
            plugin_id,
            "on_task",
            {"task_id": task_id, "config": cfg},
            secrets=call_secrets or None,
            timeout=TASK_TIMEOUT_SECONDS,
            heavy=True,
            network=allow_network,
            job_id=job_id,
            on_progress=_on_progress,
            cancel_check=_is_cancelled,
            allow_video_path_from_params=False,
        )
    except plugin_host.PluginHostError as exc:
        if exc.code == "cancelled":
            raise JobCancelled("Cancelled", job_id=job_id) from exc
        raise JobFailed(exc.message, retryable=False) from exc


def configure_plugin_jobs(
    aps_scheduler: Any, timezone: Any, *, no_tasks: bool = False
) -> bool:
    """Reconcile ``plugin:<plugin_id>:<task_id>`` jobs. Returns True when any job changed."""
    all_c = contributions.all_contributions()
    plugins_with_tasks = [pid for pid, c in all_c.items() if c.get("tasks")]
    multiple_plugins = len(plugins_with_tasks) > 1
    installations = plugin_host.load_installations()

    desired: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
    for plugin_id in plugins_with_tasks:
        row = installations.get(plugin_id) or {}
        manifest = row.get("manifest") if isinstance(row, Mapping) else {}
        plugin_name = str(
            (manifest.get("name") if isinstance(manifest, Mapping) else None)
            or plugin_id
        )
        for task in all_c[plugin_id].get("tasks") or ():
            tid = task["id"]
            job_key = f"{JOB_PREFIX}{plugin_id}:{tid}"
            base_name = str(task["name"])
            display = f"{base_name} ({plugin_name})" if multiple_plugins else base_name
            desired[job_key] = (
                display,
                task["schedule"],
                {
                    "plugin_id": plugin_id,
                    "task_id": tid,
                    "task_name": display,
                    "wait_for_completion": True,
                },
            )

    changed = False
    existing_plugin_jobs = {
        job.id: job
        for job in aps_scheduler.get_jobs()
        if str(job.id).startswith(JOB_PREFIX)
    }
    for stale_id in set(existing_plugin_jobs) - set(desired):
        aps_scheduler.remove_job(stale_id)
        changed = True

    for job_key, (display, schedule, kwargs) in sorted(desired.items()):
        try:
            trigger = build_trigger(schedule, timezone)
        except ValueError as exc:
            logger.warning(
                "Skipping invalid plugin task schedule for %s: %s", job_key, exc
            )
            if job_key in existing_plugin_jobs:
                aps_scheduler.remove_job(job_key)
                changed = True
            continue
        existing = existing_plugin_jobs.get(job_key)
        if (
            existing is not None
            and existing.name == display
            and _trigger_signature(existing.trigger) == _trigger_signature(trigger)
        ):
            if no_tasks and existing.next_run_time is not None:
                aps_scheduler.modify_job(job_key, next_run_time=None)
                changed = True
            continue
        add_kwargs: dict[str, Any] = {
            "id": job_key,
            "name": display,
            "trigger": trigger,
            "max_instances": 1,
            "coalesce": True,
            "misfire_grace_time": 15,
            "replace_existing": True,
            "kwargs": kwargs,
        }
        if no_tasks:
            add_kwargs["next_run_time"] = None
        aps_scheduler.add_job(run_plugin_task, **add_kwargs)
        changed = True
    return changed


def refresh() -> None:
    """Reconcile plugin tasks without importing or starting ``app.scheduler``."""
    module = sys.modules.get("app.scheduler")
    if module is None:
        return
    try:
        module.scheduler.reconcile_plugin_tasks()
    except Exception:
        logger.exception("Could not refresh plugin scheduled tasks")
