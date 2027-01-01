# coding=utf-8

import os

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.events import EVENT_JOB_SUBMITTED, EVENT_JOB_EXECUTED, EVENT_JOB_ERROR
from datetime import datetime, timedelta
from calendar import day_name
from random import randrange
from tzlocal import get_localzone

import zoneinfo
from dateutil import tz
import logging

from app.announcements import get_announcements_to_file
from sonarr.sync.series import update_series_for_instance
from radarr.sync.movies import update_movies_for_instance
from arr_instances.repository import ArrInstanceRepository
from subtitles.indexer.movies import movies_full_scan_subtitles
from subtitles.indexer.series import series_full_scan_subtitles
from subtitles.wanted import (
    wanted_search_missing_subtitles_series,
    wanted_search_missing_subtitles_movies,
)
from subtitles.upgrade import upgrade_subtitles
from subtitles.mass_operations import mass_batch_operation
from utilities.cache import cache_maintenance
from provider_hub.worker import reap_idle_workers
from utilities.health import check_health
from utilities.backup import backup_to_zip
from utilities.pretty_date import pretty_date
from provider_hub.tasks import provider_hub_check_updates

from . import activity
from .config import settings
from .database import database
from .get_args import args
from .event_handler import event_stream

if not args.no_update:
    from .check_update import check_if_new_update, check_releases
else:
    from .check_update import check_releases

from dateutil.relativedelta import relativedelta

NO_INTERVAL = "None"
NEVER_DATE = "Never"
ONE_YEAR_IN_SECONDS = 60 * 60 * 24 * 365


def a_long_time_from_now(job):
    # job isn't scheduled at all
    if job.next_run_time is None:
        return True

    # currently defined as more than a year from now
    delta = job.next_run_time - datetime.now(job.next_run_time.tzinfo)
    return delta.total_seconds() > ONE_YEAR_IN_SECONDS


def in_a_century():
    century = datetime.now() + relativedelta(years=100)
    return century.year


def _release_session_after_job(event):
    """Drop the scoped_session bound to this APScheduler worker thread
    after every job completes (success OR failure). Without this, the
    thread-keyed scoped_session accumulates identity-map and Row state
    across job runs, since the Flask request-teardown that normally
    calls database.remove() never fires for scheduler-driven jobs.

    APScheduler dispatches event listeners synchronously in the same
    thread that ran the job (apscheduler/schedulers/base.py
    _dispatch_event), so calling database.remove() here correctly
    releases the session keyed to this worker thread.
    """
    try:
        database.remove()
    except Exception:
        # Listener errors must not propagate into APScheduler's event
        # bus or it will start swallowing other listeners. Log and move
        # on; a failed cleanup is recoverable on the next job's listener.
        logging.exception("BAZARR failed to release database session after job")


def _compat_usage_prune():
    """Prune Distribution Hub usage rows older than the configured retention so
    compat_usage cannot grow unbounded. No-op when the endpoint is disabled."""
    try:
        if not bool(settings.compat_endpoint.enabled):
            return
        from compat import meter

        meter.prune(int(settings.compat_endpoint.usage_retention_days))
    except Exception:
        logging.exception("BAZARR failed to prune Distribution Hub usage table")


# How long a Hub worker may sit unused before it is reclaimed. Generous on
# purpose: a search burst walks several providers with gaps between them, and
# respawning mid-burst would trade memory for latency the user actually feels.
PROVIDER_HUB_WORKER_IDLE_SECONDS = 30 * 60


def _reap_idle_provider_hub_workers():
    reap_idle_workers(PROVIDER_HUB_WORKER_IDLE_SECONDS)


def _process_due_translation_retries():
    """Expire stale awaiting_retry translation jobs and re-enqueue a bounded batch of due retries."""
    try:
        from subtitles.tools.translate.runtime.job_actions import (
            process_due_translation_retries,
        )

        process_due_translation_retries()
    except Exception:
        logging.exception("BAZARR failed to process due translation retries")


def _purge_subtitle_trash():
    """Purge expired or over-cap subtitle sidecars from Trash."""
    try:
        from subtitles.tools.trash import purge_trashed_subtitles

        purge_trashed_subtitles(mode="expired")
    except Exception:
        logging.exception("BAZARR failed to purge subtitle trash")


class Scheduler:
    def __init__(self):
        self.__running_tasks = []

        # delete empty TZ environment variable to prevent UserWarning
        if os.environ.get("TZ") == "":
            del os.environ["TZ"]

        try:
            self.timezone = get_localzone()
        except zoneinfo.ZoneInfoNotFoundError:
            logging.error(
                "BAZARR cannot use the specified timezone and will use UTC instead."
            )
            self.timezone = tz.gettz("UTC")
        else:
            logging.info(f"Scheduler will use this timezone: {self.timezone}")  # noqa: G004

        self.aps_scheduler = BackgroundScheduler(
            {"apscheduler.timezone": self.timezone}
        )
        self.__tag_scheduled_runs()

        # task listener
        def task_listener_add(event):
            if event.job_id not in self.__running_tasks:
                self.__running_tasks.append(event.job_id)
                event_stream(type="task")

        def task_listener_remove(event):
            if event.job_id in self.__running_tasks:
                self.__running_tasks.remove(event.job_id)
                event_stream(type="task")

        self.aps_scheduler.add_listener(task_listener_add, EVENT_JOB_SUBMITTED)
        self.aps_scheduler.add_listener(
            task_listener_remove, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR
        )
        self.aps_scheduler.add_listener(
            _release_session_after_job, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR
        )

        # configure all tasks
        self.__cache_cleanup_task()
        self.__provider_hub_worker_reaper_task()
        self.__translation_retry_pump_task()
        self.__subtitle_trash_purge_task()
        self.__compat_usage_prune_task()
        self.__check_health_task()
        self.update_configurable_tasks()

        self.aps_scheduler.start()

    def __tag_scheduled_runs(self):
        """Tag each scheduled execution thread with its task id, for observation.

        Several recurring tasks enqueue a JobsQueue child and block on it, so a
        status reader that counts the task and the child sees two searches where
        there is one. The child inherits this tag and the summary prefers it.

        The tag is applied by wrapping the executor's worker pool, not the
        registered callables: a job's ``func`` has to stay the exact object that
        was registered, and APScheduler's own submission arguments are forwarded
        untouched, so scheduling, results and exceptions are unchanged.
        """
        executor = ThreadPoolExecutor()
        executor._pool = activity.tagged_scheduler_pool(executor._pool)
        try:
            self.aps_scheduler.add_executor(executor, "default")
        except Exception:
            logging.exception(
                "Scheduler run tagging is unavailable; task correlation is degraded"
            )

    def update_configurable_tasks(self):
        self.__sonarr_update_task()
        self.__radarr_update_task()
        self.__sportarr_update_task()
        self.__sonarr_full_update_task()
        self.__radarr_full_update_task()
        self.__update_bazarr_task()
        self.__search_wanted_subtitles_task()
        self.__upgrade_subtitles_task()
        self.__mass_sync_task()
        self.__provider_hub_update_task()
        self.__media_sources_task()
        self.__plugin_tasks()
        self.__randomize_interval_task()
        self.__automatic_backup()
        if args.no_tasks:
            self.__no_task()

    def execute_job_now(self, taskid):
        self.aps_scheduler.modify_job(taskid, next_run_time=datetime.now())

    def get_running_tasks(self):
        return self.__running_tasks

    def get_task_list(self):
        def get_time_from_interval(td_object):
            seconds = int(td_object.total_seconds())
            periods = [
                ("year", 60 * 60 * 24 * 365),
                ("month", 60 * 60 * 24 * 30),
                ("day", 60 * 60 * 24),
                ("hour", 60 * 60),
                ("minute", 60),
                ("second", 1),
            ]
            if seconds > ONE_YEAR_IN_SECONDS:
                # more than a year is None
                return NO_INTERVAL
            strings = []
            for period_name, period_seconds in periods:
                if seconds >= period_seconds:
                    period_value, seconds = divmod(seconds, period_seconds)
                    has_s = "s" if period_value > 1 else ""
                    strings.append("%s %s%s" % (period_value, period_name, has_s))

            return ", ".join(strings) if strings else "0 seconds"

        def get_time_from_cron(cron):
            month = str(cron[1])
            day_of_month = str(cron[2])
            week = str(cron[3])
            day = str(cron[4])
            hour = str(cron[5])
            minute = str(cron[6])
            second = str(cron[7])

            if (
                month == "*"
                and day_of_month == "*"
                and week == "*"
                and minute == "0"
                and second == "0"
                and (day == "*" or (day.isdigit() and 0 <= int(day) < 7))
                and (hour == "*" or hour.isdigit())
            ):
                if day == "*":
                    text = "every day"
                else:
                    text = f"every {day_name[int(day)]}"
                if hour != "*":
                    text += f" at {hour}:00"
                return text

            return f"cron: {minute} {hour} {day_of_month} {month} {day}"

        task_list = []
        for job in self.aps_scheduler.get_jobs():
            next_run = NEVER_DATE
            if job.next_run_time:
                if a_long_time_from_now(job):
                    # Never for IntervalTrigger jobs
                    next_run = NEVER_DATE
                else:
                    next_run = pretty_date(job.next_run_time.replace(tzinfo=None))
            if isinstance(job.trigger, CronTrigger):
                if a_long_time_from_now(job):
                    # Never for CronTrigger jobs
                    next_run = NEVER_DATE
                else:
                    if job.next_run_time:
                        next_run = pretty_date(job.next_run_time.replace(tzinfo=None))

            if job.id in self.__running_tasks:
                running = True
            else:
                running = False

            if isinstance(job.trigger, IntervalTrigger):
                interval = get_time_from_interval(
                    job.trigger.__getstate__()["interval"]
                )
                if interval != NO_INTERVAL:
                    interval = f"every {interval}"
                # else:
                #     interval = "100 Year Interval"
                task_list.append(
                    {
                        "name": job.name,
                        "interval": interval,
                        "next_run_in": next_run,
                        "next_run_time": next_run,
                        "job_id": job.id,
                        "job_running": running,
                    }
                )
            elif isinstance(job.trigger, CronTrigger):
                if a_long_time_from_now(job):
                    interval = NO_INTERVAL
                else:
                    interval = get_time_from_cron(job.trigger.fields)
                task_list.append(
                    {
                        "name": job.name,
                        "interval": interval,
                        "next_run_in": next_run,
                        "next_run_time": next_run,
                        "job_id": job.id,
                        "job_running": running,
                    }
                )

        return task_list

    def __sonarr_update_task(self):
        if settings.general.use_sonarr:
            instances = ArrInstanceRepository(database).list(
                "sonarr", enabled_only=True
            )
            # One per-instance job per ENABLED instance, including when there is
            # exactly one. The lone instance is synced from its arr_instances row
            # (via update_series_for_instance -> client_for_instance), NOT from the
            # legacy scalar settings.sonarr.* that the removed Host form used to
            # write: the Connections UI now writes host + key only to the
            # arr_instances table, so the scalars diverge after the backfill and a
            # scalar job would sync stale config (#156). The backfill guarantees an
            # enabled Sonarr has at least one instance row, so dropping the scalar
            # fallback never silently stops sync for a real install. Zero enabled
            # instances -> register no sync job (the existing "nothing to sync"
            # intent).
            for inst in instances:
                self.aps_scheduler.add_job(
                    update_series_for_instance,
                    "interval",
                    minutes=int(settings.sonarr.series_sync),
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id=f"update_series_{inst.id}",
                    name=f"Sync with Sonarr ({inst.name})",
                    replace_existing=True,
                    kwargs=dict(arr_instance_id=inst.id, wait_for_completion=True),
                )

    def __radarr_update_task(self):
        if settings.general.use_radarr:
            instances = ArrInstanceRepository(database).list(
                "radarr", enabled_only=True
            )
            # Radarr counterpart of __sonarr_update_task: one per-instance job per
            # enabled instance (the lone instance included), no scalar fallback,
            # no job when there are zero enabled instances (#156).
            for inst in instances:
                self.aps_scheduler.add_job(
                    update_movies_for_instance,
                    "interval",
                    minutes=int(settings.radarr.movies_sync),
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id=f"update_movies_{inst.id}",
                    name=f"Sync with Radarr ({inst.name})",
                    replace_existing=True,
                    kwargs=dict(arr_instance_id=inst.id, wait_for_completion=True),
                )

    def __media_sources_task(self):
        # A media source problem must never stop the rest of the schedule from being rebuilt.
        try:
            from media_sources.schedule import configure_source_jobs

            configure_source_jobs(self.aps_scheduler, database)
        except Exception:
            logging.exception("BAZARR could not configure the media source tasks")

    def __plugin_tasks(self):
        try:
            from provider_hub.hooks.scheduler import configure_plugin_jobs

            configure_plugin_jobs(
                self.aps_scheduler, self.timezone, no_tasks=bool(args.no_tasks)
            )
        except Exception:
            logging.exception("BAZARR could not configure the plugin tasks")

    def reconcile_plugin_tasks(self):
        """Sync only ``plugin:*`` jobs without randomizing unrelated intervals."""
        try:
            from provider_hub.hooks.scheduler import configure_plugin_jobs

            changed = configure_plugin_jobs(
                self.aps_scheduler, self.timezone, no_tasks=bool(args.no_tasks)
            )
            if changed:
                event_stream(type="task")
        except Exception:
            logging.exception("BAZARR could not reconcile the plugin tasks")

    def __sportarr_update_task(self):
        from sportarr.scheduler import configure_sports_jobs

        configure_sports_jobs(self.aps_scheduler, database)

    def __provider_hub_worker_reaper_task(self):
        # Hub workers are spawned lazily per pool and provider and nothing else
        # reclaims them: the pool's own recycle only fires the next time that
        # pool is searched, so on a quiet install the fleet sits at full size
        # indefinitely at 17.6 to 44.6 MiB a process. Reaping is cheap because
        # request() respawns a stopped worker, so the only cost of being wrong
        # is a cold start on the next search, measured at 0.5 to 1.7 s.
        self.aps_scheduler.add_job(
            _reap_idle_provider_hub_workers,
            "interval",
            minutes=10,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            id="provider_hub_worker_reaper",
            name="Provider Hub Idle Worker Cleanup",
        )

    def __translation_retry_pump_task(self):
        self.aps_scheduler.add_job(
            _process_due_translation_retries,
            "interval",
            minutes=5,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            id="translation_due_retries",
            name="Translation Due Retries and Cleanup",
        )

    def __subtitle_trash_purge_task(self):
        self.aps_scheduler.add_job(
            _purge_subtitle_trash,
            "interval",
            hours=24,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            id="subtitle_trash_purge",
            name="Subtitle Trash Retention Purge",
        )

    def __cache_cleanup_task(self):
        self.aps_scheduler.add_job(
            cache_maintenance,
            "interval",
            hours=24,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=15,
            id="cache_cleanup",
            name="Cache Maintenance",
            kwargs=dict(wait_for_completion=True),
        )

    def __compat_usage_prune_task(self):
        self.aps_scheduler.add_job(
            _compat_usage_prune,
            "interval",
            hours=24,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            id="compat_usage_prune",
            name="Distribution Hub Usage Cleanup",
        )

    def __check_health_task(self):
        self.aps_scheduler.add_job(
            check_health,
            "interval",
            hours=6,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=15,
            id="check_health",
            name="Check Health",
            kwargs=dict(wait_for_completion=True),
        )

    def __automatic_backup(self):
        backup = settings.backup.frequency
        if backup == "Daily":
            trigger = {"hour": settings.backup.hour}
        elif backup == "Weekly":
            trigger = {"day_of_week": settings.backup.day, "hour": settings.backup.hour}
        else:
            trigger = {"year": in_a_century()}
        self.aps_scheduler.add_job(
            backup_to_zip,
            "cron",
            **trigger,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=15,
            id="backup",
            name="Backup Database and Configuration File",
            replace_existing=True,
            kwargs=dict(wait_for_completion=True),
        )

    def __sonarr_full_update_task(self):
        if settings.general.use_sonarr:
            full_update = settings.sonarr.full_update
            if full_update == "Daily":
                self.aps_scheduler.add_job(
                    series_full_scan_subtitles,
                    "cron",
                    hour=settings.sonarr.full_update_hour,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="series_full_scan_subtitles",
                    name="Index All Existing Episodes Subtitles",
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )
            elif full_update == "Weekly":
                self.aps_scheduler.add_job(
                    series_full_scan_subtitles,
                    "cron",
                    day_of_week=settings.sonarr.full_update_day,
                    hour=settings.sonarr.full_update_hour,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="series_full_scan_subtitles",
                    name="Index All Existing Episodes Subtitles",
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )
            elif full_update == "Manually":
                self.aps_scheduler.add_job(
                    series_full_scan_subtitles,
                    "cron",
                    year=in_a_century(),
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="series_full_scan_subtitles",
                    kwargs=dict(wait_for_completion=True),
                    name="Index All Existing Episodes Subtitles",
                    replace_existing=True,
                )

    def __radarr_full_update_task(self):
        if settings.general.use_radarr:
            full_update = settings.radarr.full_update
            if full_update == "Daily":
                self.aps_scheduler.add_job(
                    movies_full_scan_subtitles,
                    "cron",
                    hour=settings.radarr.full_update_hour,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    kwargs=dict(wait_for_completion=True),
                    id="movies_full_scan_subtitles",
                    name="Index All Existing Movies Subtitles",
                    replace_existing=True,
                )
            elif full_update == "Weekly":
                self.aps_scheduler.add_job(
                    movies_full_scan_subtitles,
                    "cron",
                    day_of_week=settings.radarr.full_update_day,
                    hour=settings.radarr.full_update_hour,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="movies_full_scan_subtitles",
                    name="Index All Existing Movies Subtitles",
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )
            elif full_update == "Manually":
                self.aps_scheduler.add_job(
                    movies_full_scan_subtitles,
                    "cron",
                    year=in_a_century(),
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="movies_full_scan_subtitles",
                    name="Index All Existing Movies Subtitles",
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )

    def __update_bazarr_task(self):
        if not args.no_update and os.environ["BAZARR_VERSION"] not in ["", "unknown"]:
            task_name = "Update Bazarr"

            if settings.general.auto_update:
                self.aps_scheduler.add_job(
                    check_if_new_update,
                    "interval",
                    hours=6,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="update_bazarr",
                    name=task_name,
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )
            else:
                self.aps_scheduler.add_job(
                    check_if_new_update,
                    "cron",
                    year=in_a_century(),
                    hour=4,
                    id="update_bazarr",
                    name=task_name,
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )
                self.aps_scheduler.add_job(
                    check_releases,
                    "interval",
                    hours=3,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=15,
                    id="update_release",
                    name="Update Release Info",
                    replace_existing=True,
                    kwargs=dict(wait_for_completion=True),
                )

        else:
            self.aps_scheduler.add_job(
                check_releases,
                "interval",
                hours=3,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=15,
                id="update_release",
                name="Update Release Info",
                replace_existing=True,
                kwargs=dict(wait_for_completion=True),
            )

        self.aps_scheduler.add_job(
            get_announcements_to_file,
            "interval",
            hours=6,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=15,
            id="update_announcements",
            name="Update Announcements File",
            replace_existing=True,
            kwargs=dict(wait_for_completion=True),
        )

    def __search_wanted_subtitles_task(self):
        if settings.general.use_sonarr:
            self.aps_scheduler.add_job(
                wanted_search_missing_subtitles_series,
                "interval",
                hours=int(settings.general.wanted_search_frequency),
                max_instances=1,
                coalesce=True,
                misfire_grace_time=15,
                id="wanted_search_missing_subtitles_series",
                replace_existing=True,
                name="Search for Missing Series Subtitles",
                kwargs=dict(wait_for_completion=True),
            )
        if settings.general.use_radarr:
            self.aps_scheduler.add_job(
                wanted_search_missing_subtitles_movies,
                "interval",
                hours=int(settings.general.wanted_search_frequency_movie),
                max_instances=1,
                coalesce=True,
                misfire_grace_time=15,
                id="wanted_search_missing_subtitles_movies",
                name="Search for Missing Movies Subtitles",
                replace_existing=True,
                kwargs=dict(wait_for_completion=True),
            )

    def __upgrade_subtitles_task(self):
        enabled = settings.general.use_sonarr or settings.general.use_radarr
        if not enabled:
            try:
                from media_sources.schedule import has_enabled_source

                enabled = has_enabled_source(database)
            except Exception:
                logging.exception("BAZARR could not check for enabled media sources")

        if enabled:
            self.aps_scheduler.add_job(
                upgrade_subtitles,
                "interval",
                hours=int(settings.general.upgrade_frequency),
                max_instances=1,
                coalesce=True,
                misfire_grace_time=15,
                id="upgrade_subtitles",
                kwargs=dict(wait_for_completion=True),
                name="Upgrade Previously Downloaded Subtitles",
                replace_existing=True,
            )
        elif self.aps_scheduler.get_job("upgrade_subtitles"):
            self.aps_scheduler.remove_job("upgrade_subtitles")

    def __mass_sync_task(self):
        self.aps_scheduler.add_job(
            mass_batch_operation,
            "cron",
            year=in_a_century(),
            max_instances=1,
            coalesce=True,
            misfire_grace_time=15,
            id="mass_sync_subtitles",
            name="Mass Sync All Subtitles",
            replace_existing=True,
        )

    def __provider_hub_update_task(self):
        self.aps_scheduler.add_job(
            provider_hub_check_updates,
            "interval",
            hours=6,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=15,
            id="provider_hub_update_check",
            name="Check Provider Hub Updates",
            replace_existing=True,
            kwargs=dict(wait_for_completion=True),
        )

    def __randomize_interval_task(self):
        for job in self.aps_scheduler.get_jobs():
            if isinstance(job.trigger, IntervalTrigger):
                # do not randomize the Never jobs
                if job.trigger.interval.total_seconds() > ONE_YEAR_IN_SECONDS:
                    continue
                self.aps_scheduler.modify_job(
                    job.id,
                    next_run_time=datetime.now(tz=self.timezone)
                    + timedelta(
                        seconds=randrange(
                            int(job.trigger.interval.total_seconds() * 0.75),
                            int(job.trigger.interval.total_seconds()),
                        )
                    ),
                )

    def __no_task(self):
        for job in self.aps_scheduler.get_jobs():
            self.aps_scheduler.modify_job(job.id, next_run_time=None)


scheduler = Scheduler()
