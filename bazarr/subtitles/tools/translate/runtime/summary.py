# coding=utf-8
"""What the Translation page's status band and Waiting list read: this month's spend and the jobs that have not started.

Both are read-only views over tables and counters that exist already. The month's figure is the usage
ledger's, the same one a cap is checked against: settled cost plus every live reservation, in whole
micro-dollars, handed out as dollars. The waiting list is the translation job table's queued and
awaiting-retry rows, each named from the first source that knows its media: the job's history row, the job
waiting on the in-memory queue, or, failing both, the file and target of the job itself.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping

from sqlalchemy import func, select

from app.database import (
    TableTranslationHistory,
    TableTranslationHistoryConnection,
    TableTranslationUsage,
    TableTranslatorJob,
)

from .history import HistoryStore
from .jobs import AWAITING_RETRY, QUEUED
from .limits import (
    TranslationLimits,
    micros_to_dollars,
    translation_limit as configured_translation_limit,
)
from .usage import UsageLedger

logger = logging.getLogger(__name__)

# The page shows at most this many waiting jobs and says how many more there are.
QUEUE_PAGE = 50
STATS_TIMEFRAMES: dict[str, int | None] = {
    "week": 7,
    "month": 30,
    "trimester": 90,
    "year": 365,
    "all": None,
}

QueueCounts = Callable[[], Mapping[str, int]]
QueueJob = Callable[[int], Mapping[str, Any] | None]
QueuePositions = Callable[[], Mapping[int, int]]
TitleLookup = Callable[[Any, Any, Any, Any, Any], str]


def _queue_counts() -> Mapping[str, int]:
    from app.jobs_queue import jobs_queue

    return jobs_queue.translation_lane_counts()


def _queue_positions() -> Mapping[int, int]:
    from app.jobs_queue import jobs_queue

    return jobs_queue.translation_queue_positions()


def _queue_job(queue_job_id: int) -> Mapping[str, Any] | None:
    """The job waiting on the in-memory queue under this id, as its snapshot, or None."""
    from app.jobs_queue import jobs_queue

    if not queue_job_id:
        return None
    found = jobs_queue.list_jobs_from_queue(job_id=queue_job_id, status="pending")
    return found[0] if found else None


def _title(media_type, radarr_id, series_id, episode_id, arr_instance_id) -> str:
    from subtitles.tools.translate.core.translator_utils import get_title

    return get_title(media_type, radarr_id, series_id, episode_id, arr_instance_id)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _count(value: Any) -> int:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else 0
    )


def _loads_models(text: str | None) -> list[str]:
    try:
        value = json.loads(text) if text else []
    except ValueError:
        return []
    return [str(item) for item in value if item] if isinstance(value, list) else []


def _cost_dollars(micros: int) -> float:
    return micros_to_dollars(max(0, int(micros))) or 0.0


class TranslationSummary:
    def __init__(
        self,
        session,
        *,
        limits: TranslationLimits | None = None,
        queue_counts: QueueCounts | None = None,
        queue_job: QueueJob | None = None,
        queue_positions: QueuePositions | None = None,
        title_lookup: TitleLookup | None = None,
        translation_limit: Callable[[], int | None] | None = None,
        clock: Callable[[], datetime] = datetime.now,
    ):
        self._session = session
        self._limits = limits or TranslationLimits()
        self._queue_counts = queue_counts or _queue_counts
        self._queue_job = queue_job or _queue_job
        self._queue_positions = queue_positions or _queue_positions
        self._title = title_lookup or _title
        self._translation_limit = translation_limit or configured_translation_limit
        self._clock = clock

    # ------------------------------------------------------------- summary
    def summary(self) -> dict[str, Any]:
        stored = self._limits.read()
        month, committed = UsageLedger(self._session, clock=self._clock).month_usage()
        counts = self._queue_counts()
        waiting_for_retry = int(
            self._session.execute(
                select(func.count())
                .select_from(TableTranslatorJob)
                .where(TableTranslatorJob.state == AWAITING_RETRY)
            ).scalar()
            or 0
        )
        return {
            "month": {
                "key": month,
                "spent": micros_to_dollars(committed),
                "cap": micros_to_dollars(stored.month_cap_micros),
            },
            "job_cap": micros_to_dollars(stored.job_cap_micros),
            # A job awaiting its retry is in the job table and not on the in-memory queue, so the two add up.
            "queue": {
                "running": _count(counts.get("running")),
                "pending": _count(counts.get("pending")) + waiting_for_retry,
                "limit": self._translation_limit(),
            },
            # The revision a limits save may claim. The page does not need it; a client that wants to refuse a
            # stale write sends it back as expected_revision.
            "limits_revision": stored.revision,
        }

    # --------------------------------------------------------------- queue
    def queue(self, limit: int = QUEUE_PAGE) -> dict[str, Any]:
        """The jobs that have not started, and how many there are in all, roughly in the order they will run.

        A job whose place on the queue is known comes first, in that order. The rest follow by the time they
        were asked for. Jobs awaiting a retry come last, by the time they are due: a retry goes to the back of
        the queue when its time comes. This is a good guess, not a promise: the queue itself decides what
        starts next.
        """
        waiting = TableTranslatorJob.state.in_((QUEUED, AWAITING_RETRY))
        total = int(
            self._session.execute(
                select(func.count()).select_from(TableTranslatorJob).where(waiting)
            ).scalar()
            or 0
        )
        try:
            places = dict(self._queue_positions())
        except Exception:
            logger.debug("Could not read the queue positions", exc_info=True)
            places = {}
        light = self._session.execute(
            select(
                TableTranslatorJob.id,
                TableTranslatorJob.state,
                TableTranslatorJob.queue_job_id,
                TableTranslatorJob.created_at,
                TableTranslatorJob.retry_at,
            ).where(waiting)
        ).all()
        epoch = datetime.min

        def order(row):
            if row.state == AWAITING_RETRY:
                return (2, 0, row.retry_at or row.created_at or epoch, row.id)
            place = places.get(row.queue_job_id) if row.queue_job_id else None
            return (
                (0, place, epoch, row.id)
                if place is not None
                else (1, 0, row.created_at or epoch, row.id)
            )

        chosen = [row.id for row in sorted(light, key=order)[: max(0, limit)]]
        by_id = (
            {
                row.id: row
                for row in self._session.execute(
                    select(TableTranslatorJob)
                    .where(TableTranslatorJob.id.in_(chosen))
                    .execution_options(populate_existing=True)
                )
                .scalars()
                .all()
            }
            if chosen
            else {}
        )
        history = HistoryStore(self._session)
        return {
            "data": [
                self._queued(by_id[job_id], history)
                for job_id in chosen
                if job_id in by_id
            ],
            "total": total,
        }

    def _queued(self, row, history: HistoryStore) -> dict[str, Any]:
        from .job_actions import can_retry_job

        known = history.get_by_job(str(row.id)) or {}
        conns = known.get("connections") or []
        last_connection_id = next(
            (
                item.get("connection_id")
                for item in reversed(conns)
                if item.get("connection_id") is not None
            ),
            None,
        )
        media = {
            key: known.get(key)
            for key in (
                "media_type",
                "media_id",
                "media_title",
                "source_language",
                "target_language",
            )
        }
        if not all(
            media.get(key)
            for key in ("media_title", "source_language", "target_language")
        ):
            for key, value in self._from_queue_job(row).items():
                if not media.get(key):
                    media[key] = value
        target = row.target.split(":")[0] if isinstance(row.target, str) else None
        return {
            "job_id": str(row.id),
            "media_type": media.get("media_type") or None,
            "media_id": media.get("media_id"),
            "media_title": media.get("media_title")
            or os.path.basename(row.source_path or "")
            or None,
            "source_language": media.get("source_language") or None,
            "target_language": media.get("target_language") or target or None,
            "engine_instance_id": known.get("engine_instance_id")
            or row.engine_instance_id,
            "last_connection_id": last_connection_id,
            "can_retry": can_retry_job(
                str(row.id),
                media.get("media_type"),
                media.get("media_id"),
                row.source_path,
            ),
            "status": row.state,
            "queued_at": _iso(row.created_at),
        }

    def _from_queue_job(self, row) -> dict[str, Any]:
        """What the job waiting on the in-memory queue says about its media. Nothing, when it is not there."""
        try:
            job = self._queue_job(row.queue_job_id) if row.queue_job_id else None
        except Exception:
            logger.debug(
                "Could not read the in-memory queue for a waiting translation",
                exc_info=True,
            )
            return {}
        if not job:
            return {}
        kwargs = job.get("kwargs") or {}
        source = kwargs.get("source")
        if source is not None:
            from media_sources.context import source_item_title

            return {
                "media_type": "source",
                "media_id": source.item_id,
                "media_title": source_item_title(source),
                "source_language": kwargs.get("from_lang"),
                "target_language": kwargs.get("to_lang"),
            }
        from subtitles.tools.translate.core.translator_utils import is_movie_media_type

        # Callers spell a movie "movie" or "movies"; the page is told "movie" either way.
        media_type = kwargs.get("media_type")
        is_movie = is_movie_media_type(media_type)
        if is_movie:
            media_type = "movie"
        media_id = (
            kwargs.get("radarr_id") if is_movie else kwargs.get("sonarr_episode_id")
        )
        title = ""
        try:
            title = self._title(
                media_type,
                kwargs.get("radarr_id"),
                kwargs.get("sonarr_series_id"),
                kwargs.get("sonarr_episode_id"),
                kwargs.get("arr_instance_id"),
            )
        except Exception:
            logger.debug(
                "Could not read the title of a waiting translation", exc_info=True
            )
        return {
            "media_type": media_type,
            "media_id": media_id,
            "media_title": title or None,
            "source_language": kwargs.get("from_lang"),
            "target_language": kwargs.get("to_lang"),
        }

    # --------------------------------------------------------------- stats
    def stats(self, time_frame: str = "month") -> dict[str, Any]:
        """Aggregate translation history, token usage, cost, throughput, and model breakdowns."""
        if time_frame not in STATS_TIMEFRAMES:
            raise ValueError(f"Unsupported timeFrame: {time_frame}")

        base = self.summary()
        days = STATS_TIMEFRAMES[time_frame]
        timestamp_col = func.coalesce(
            TableTranslationHistory.finished_at,
            TableTranslationHistory.started_at,
            TableTranslationHistory.created_at,
        )
        query = select(TableTranslationHistory)
        if days is not None:
            cutoff = self._clock() - timedelta(days=days)
            query = query.where(timestamp_col >= cutoff)

        rows = list(self._session.execute(query).scalars().all())
        history_ids = [row.id for row in rows]
        conns_by_history: dict[int, list[TableTranslationHistoryConnection]] = {}
        if history_ids:
            conns = (
                self._session.execute(
                    select(TableTranslationHistoryConnection)
                    .where(
                        TableTranslationHistoryConnection.history_id.in_(history_ids)
                    )
                    .order_by(TableTranslationHistoryConnection.id)
                )
                .scalars()
                .all()
            )
            for conn in conns:
                conns_by_history.setdefault(conn.history_id, []).append(conn)

        multi_job_ids = sorted(
            {
                row.job_id
                for row in rows
                for conn in conns_by_history.get(row.id, ())
                if len(_loads_models(conn.models_json)) > 1
            }
        )

        usage_by_job_conn: dict[tuple[str, int], list] = {}
        if multi_job_ids:
            usage_rows = self._session.execute(
                select(
                    TableTranslationUsage.job_id,
                    TableTranslationUsage.connection_id,
                    TableTranslationUsage.model,
                    TableTranslationUsage.input_tokens,
                    TableTranslationUsage.output_tokens,
                    TableTranslationUsage.actual_micros,
                    TableTranslationUsage.worst_case_micros,
                ).where(TableTranslationUsage.job_id.in_(multi_job_ids))
            ).all()
            for item in usage_rows:
                if item.connection_id is not None:
                    usage_by_job_conn.setdefault(
                        (item.job_id, item.connection_id), []
                    ).append(item)

        totals, durations = self._empty_totals(), []
        daily_buckets: dict[str, dict[str, Any]] = {}
        model_buckets: dict[tuple[str, str], dict[str, Any]] = {}
        lang_buckets: dict[tuple[str, str], dict[str, Any]] = {}

        for row in rows:
            row_conns = conns_by_history.get(row.id, ())
            row_batches = sum(int(c.batches or 0) for c in row_conns)
            row_in = int(row.input_tokens or 0)
            row_out = int(row.output_tokens or 0)
            row_tokens = row_in + row_out
            row_cost_micros = int(row.cost_micros or 0)

            self._accumulate_totals(
                totals, durations, row, row_batches, row_in, row_out, row_cost_micros
            )
            self._accumulate_daily(
                daily_buckets, row, row_batches, row_tokens, row_cost_micros
            )
            self._accumulate_models(model_buckets, row, row_conns, usage_by_job_conn)
            self._accumulate_language_pair(
                lang_buckets, row, row_tokens, row_cost_micros
            )

        if durations:
            totals["avg_duration_seconds"] = round(sum(durations) / len(durations), 1)
        totals["cost"] = _cost_dollars(totals.pop("_cost_micros"))

        daily = [
            {
                "date": bucket["date"],
                "jobs": bucket["jobs"],
                "completed": bucket["completed"],
                "partial": bucket["partial"],
                "failed": bucket["failed"],
                "batches": bucket["batches"],
                "tokens": bucket["tokens"],
                "cost": _cost_dollars(bucket["cost_micros"]),
            }
            for bucket in sorted(daily_buckets.values(), key=lambda item: item["date"])
        ]

        by_model = [
            {
                "backend_type": bucket["backend_type"],
                "model": bucket["model"],
                "jobs": len(bucket["job_ids"]),
                "batches": bucket["batches"],
                "failovers": bucket["failovers"],
                "input_tokens": bucket["input_tokens"],
                "output_tokens": bucket["output_tokens"],
                "tokens": bucket["input_tokens"] + bucket["output_tokens"],
                "cost": _cost_dollars(bucket["cost_micros"]),
            }
            for bucket in sorted(
                model_buckets.values(),
                key=lambda item: (
                    -item["cost_micros"],
                    -(item["input_tokens"] + item["output_tokens"]),
                    -len(item["job_ids"]),
                    item["model"],
                    item["backend_type"],
                ),
            )
        ]

        by_language_pair = [
            {
                "source_language": bucket["source_language"],
                "target_language": bucket["target_language"],
                "jobs": bucket["jobs"],
                "completed": bucket["completed"],
                "failed": bucket["failed"],
                "tokens": bucket["tokens"],
                "cost": _cost_dollars(bucket["cost_micros"]),
            }
            for bucket in sorted(
                lang_buckets.values(),
                key=lambda item: (
                    -item["jobs"],
                    -item["tokens"],
                    item["target_language"],
                    item["source_language"] or "",
                ),
            )
        ]

        return {
            "time_frame": time_frame,
            "month": base["month"],
            "job_cap": base["job_cap"],
            "queue": base["queue"],
            "totals": totals,
            "daily": daily,
            "by_model": by_model,
            "by_language_pair": by_language_pair,
        }

    @staticmethod
    def _empty_totals() -> dict[str, Any]:
        return {
            "jobs": 0,
            "completed": 0,
            "partial": 0,
            "failed": 0,
            "cancelled": 0,
            "running": 0,
            "awaiting_retry": 0,
            "failovers": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "batches": 0,
            "_cost_micros": 0,
            "avg_duration_seconds": None,
        }

    @staticmethod
    def _accumulate_totals(
        totals: dict[str, Any],
        durations: list[float],
        row: TableTranslationHistory,
        row_batches: int,
        row_in: int,
        row_out: int,
        row_cost_micros: int,
    ) -> None:
        totals["jobs"] += 1
        if row.status in (
            "completed",
            "partial",
            "failed",
            "cancelled",
            "running",
            "awaiting_retry",
        ):
            totals[row.status] += 1
        totals["failovers"] += int(row.failovers or 0)
        totals["input_tokens"] += row_in
        totals["output_tokens"] += row_out
        totals["total_tokens"] += row_in + row_out
        totals["batches"] += row_batches
        totals["_cost_micros"] += row_cost_micros
        if (
            row.status in ("completed", "partial")
            and row.started_at
            and row.finished_at
        ):
            delta = (row.finished_at - row.started_at).total_seconds()
            if delta >= 0:
                durations.append(delta)

    @staticmethod
    def _accumulate_daily(
        daily_buckets: dict[str, dict[str, Any]],
        row: TableTranslationHistory,
        row_batches: int,
        row_tokens: int,
        row_cost_micros: int,
    ) -> None:
        moment = row.finished_at or row.started_at or row.created_at
        if moment is None:
            return
        date_key = moment.strftime("%Y-%m-%d")
        bucket = daily_buckets.setdefault(
            date_key,
            {
                "date": date_key,
                "jobs": 0,
                "completed": 0,
                "partial": 0,
                "failed": 0,
                "batches": 0,
                "tokens": 0,
                "cost_micros": 0,
            },
        )
        bucket["jobs"] += 1
        if row.status in ("completed", "partial", "failed"):
            bucket[row.status] += 1
        bucket["batches"] += row_batches
        bucket["tokens"] += row_tokens
        bucket["cost_micros"] += row_cost_micros

    @staticmethod
    def _model_bucket(
        model_buckets: dict[tuple[str, str], dict[str, Any]],
        backend_type: str,
        model: str,
    ) -> dict[str, Any]:
        return model_buckets.setdefault(
            (backend_type, model),
            {
                "backend_type": backend_type,
                "model": model,
                "job_ids": set(),
                "batches": 0,
                "failovers": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_micros": 0,
            },
        )

    def _accumulate_models(
        self,
        model_buckets: dict[tuple[str, str], dict[str, Any]],
        row: TableTranslationHistory,
        row_conns: list[TableTranslationHistoryConnection],
        usage_by_job_conn: dict[tuple[str, int], list],
    ) -> None:
        if not row_conns:
            row_in = int(row.input_tokens or 0)
            row_out = int(row.output_tokens or 0)
            row_cost = int(row.cost_micros or 0)
            if (
                (row.plugin_id and row.status in ("completed", "partial"))
                or row_in > 0
                or row_out > 0
                or row_cost > 0
            ):
                plugin = row.plugin_id or "unknown"
                bucket = self._model_bucket(model_buckets, plugin, plugin)
                bucket["job_ids"].add(row.id)
                bucket["input_tokens"] += row_in
                bucket["output_tokens"] += row_out
                bucket["cost_micros"] += row_cost
            return

        for conn in row_conns:
            backend_type = conn.backend_type or ""
            models = _loads_models(conn.models_json)
            if len(models) <= 1:
                model_name = models[0] if models else "unknown"
                bucket = self._model_bucket(model_buckets, backend_type, model_name)
                bucket["job_ids"].add(row.id)
                bucket["batches"] += int(conn.batches or 0)
                bucket["failovers"] += 1 if conn.failed_over else 0
                bucket["input_tokens"] += int(conn.input_tokens or 0)
                bucket["output_tokens"] += int(conn.output_tokens or 0)
                bucket["cost_micros"] += int(conn.cost_micros or 0)
                continue

            usage_rows = usage_by_job_conn.get((row.job_id, conn.connection_id), [])
            if not usage_rows:
                bucket = self._model_bucket(model_buckets, backend_type, models[0])
                bucket["job_ids"].add(row.id)
                bucket["batches"] += int(conn.batches or 0)
                bucket["failovers"] += 1 if conn.failed_over else 0
                bucket["input_tokens"] += int(conn.input_tokens or 0)
                bucket["output_tokens"] += int(conn.output_tokens or 0)
                bucket["cost_micros"] += int(conn.cost_micros or 0)
                continue

            per_usage_model: dict[str, dict[str, int]] = {}
            for item in usage_rows:
                model_name = item.model or "unknown"
                entry = per_usage_model.setdefault(
                    model_name,
                    {
                        "calls": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost_micros": 0,
                    },
                )
                entry["calls"] += 1
                entry["input_tokens"] += int(item.input_tokens or 0)
                entry["output_tokens"] += int(item.output_tokens or 0)
                entry["cost_micros"] += int(
                    item.actual_micros
                    if item.actual_micros is not None
                    else (item.worst_case_micros or 0)
                )

            conn_batches = int(conn.batches or 0)
            total_calls = sum(entry["calls"] for entry in per_usage_model.values())
            for idx, (model_name, entry) in enumerate(per_usage_model.items()):
                bucket = self._model_bucket(model_buckets, backend_type, model_name)
                bucket["job_ids"].add(row.id)
                if total_calls == conn_batches:
                    bucket["batches"] += entry["calls"]
                elif idx == 0:
                    bucket["batches"] += conn_batches
                if conn.failed_over and idx == 0:
                    bucket["failovers"] += 1
                bucket["input_tokens"] += entry["input_tokens"]
                bucket["output_tokens"] += entry["output_tokens"]
                bucket["cost_micros"] += entry["cost_micros"]

    @staticmethod
    def _accumulate_language_pair(
        lang_buckets: dict[tuple[str, str], dict[str, Any]],
        row: TableTranslationHistory,
        row_tokens: int,
        row_cost_micros: int,
    ) -> None:
        tgt = (row.target_language or "").strip()
        if not tgt:
            return
        src = (row.source_language or "").strip()
        bucket = lang_buckets.setdefault(
            (src, tgt),
            {
                "source_language": src or None,
                "target_language": tgt,
                "jobs": 0,
                "completed": 0,
                "failed": 0,
                "tokens": 0,
                "cost_micros": 0,
            },
        )
        bucket["jobs"] += 1
        if row.status == "completed":
            bucket["completed"] += 1
        elif row.status == "failed":
            bucket["failed"] += 1
        bucket["tokens"] += row_tokens
        bucket["cost_micros"] += row_cost_micros
