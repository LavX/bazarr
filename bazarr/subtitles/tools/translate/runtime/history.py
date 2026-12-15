# coding=utf-8
"""Translation history: one row per job and one per connection that contributed to it.

The rows are written from Bazarr+'s own records of what happened, never from what a
plugin says about itself. A job that failed over part way is therefore attributed
to every connection and model it used, including a connection that failed over
before it produced a batch and what an attempt spent after its last checkpoint.
Cost and tokens come from the usage ledger (``usage.py``); this module keeps the
rest: who asked, which engine, the status, the failovers and the batches.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import func, inspect as sa_inspect, select

from app.database import (
    TableEpisodes,
    TableMovies,
    TableTranslationHistory,
    TableTranslationHistoryConnection,
    TableTranslationUsage,
    TableTranslatorJob,
)

from .transaction import ledger_transaction

MICROS_PER_DOLLAR = 1_000_000

RUNNING = "running"
FINAL_STATUSES = frozenset(
    {"completed", "partial", "failed", "cancelled", "superseded", "declined"}
)
# A failed job that will be tried again later is not finished.
STATUSES = FINAL_STATUSES | {RUNNING, "awaiting_retry"}
ATTEMPT_OUTCOMES = frozenset({"ok", "failed_over", "failed"})
ERROR_DETAIL_LIMIT = 500
ERROR_CLASS_LIMIT = 100


class HistoryError(ValueError):
    """A request the history refuses, with a reason a person can read."""


def _counted_cost():
    """What a usage row counts for: its actual cost, or its worst case while unsettled."""
    return func.coalesce(
        TableTranslationUsage.actual_micros, TableTranslationUsage.worst_case_micros
    )


def _scrubbed(value: str | None, limit: int = ERROR_DETAIL_LIMIT) -> str | None:
    if not value:
        return None
    from secret_store.scrub import scrub_leaf

    # The value stands alone in its row, so one equal to a short credential is masked whole.
    return str(scrub_leaf(str(value)))[:limit]


def _loads_list(text: str | None) -> list[str]:
    try:
        value = json.loads(text) if text else []
    except ValueError:
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _connection_elapsed_seconds(
    item,
    *,
    is_first: bool,
    is_active: bool,
    row_started_at: datetime | None,
    now: datetime,
) -> float | None:
    """Elapsed active seconds for a single connection row."""
    start = item.created_at
    if (
        is_first
        and row_started_at is not None
        and (start is None or row_started_at < start)
    ):
        start = row_started_at
    end = now if is_active else item.updated_at
    if start is None or end is None:
        return None
    elapsed = (end - start).total_seconds()
    return elapsed if elapsed >= 0 else None


def _fallback_row_elapsed(row, now: datetime) -> float | None:
    if row.started_at is None:
        return None
    if row.finished_at is not None:
        end = row.finished_at
    elif row.status == RUNNING:
        end = now
    else:
        end = row.updated_at
    if end is None:
        return None
    elapsed = (end - row.started_at).total_seconds()
    return elapsed if elapsed >= 0 else None


def _compute_tokens_per_second(
    total_tokens: int,
    elapsed: float | None,
    *,
    min_seconds: float = 0.05,
) -> float | None:
    if total_tokens <= 0 or elapsed is None or elapsed < min_seconds:
        return None
    return round(total_tokens / elapsed, 1)


def _format_source_label(source_path: str | None) -> str | None:
    """Short human label for a subtitle source path without directory prefixes."""
    if not source_path or not isinstance(source_path, str):
        return None
    if "#embedded:" in source_path:
        path_part, _, track = source_path.partition("#embedded:")
        base = os.path.basename(path_part) or path_part
        parts = track.split(":")
        tags = []
        if parts and parts[0]:
            tags.append(parts[0])
        if len(parts) > 1 and parts[1].lower() in ("1", "true", "hi"):
            tags.append("HI")
        if len(parts) > 2 and parts[2].lower() in ("1", "true", "forced"):
            tags.append("forced")
        suffix = f"embedded {', '.join(tags)}" if tags else "embedded"
        return _scrubbed(f"{base} ({suffix})", 200)
    return _scrubbed(os.path.basename(source_path) or source_path, 200)


class HistoryStore:
    def __init__(self, session, *, clock: Callable[[], datetime] = datetime.now):
        self._session = session
        self._clock = clock

    # ------------------------------------------------------------------ writes
    def open_job(
        self,
        job_id: str,
        *,
        media_type: str | None = None,
        media_id: int | None = None,
        media_title: str | None = None,
        arr_instance_id: int | None = None,
        source_language: str | None = None,
        target_language: str | None = None,
        plugin_id: str | None = None,
        plugin_version: str | None = None,
        engine_instance_id: int | None = None,
    ) -> int:
        """Create the job's row, or reopen it for another attempt. Returns the row id."""
        if not job_id:
            raise HistoryError("A history row needs a job id")
        with ledger_transaction(self._session):
            now = self._clock()
            row = self._row(job_id)
            if row is None:
                row = TableTranslationHistory(
                    job_id=job_id, started_at=now, created_at=now
                )
                self._session.add(row)
            row.status = RUNNING
            row.finished_at = None
            row.error_class = None
            row.error_detail = None
            for name, value in (
                ("media_type", media_type),
                ("media_id", media_id),
                ("media_title", media_title),
                ("arr_instance_id", arr_instance_id),
                ("source_language", source_language),
                ("target_language", target_language),
                ("plugin_id", plugin_id),
                ("plugin_version", plugin_version),
                ("engine_instance_id", engine_instance_id),
            ):
                if value is not None:
                    setattr(row, name, value)
            row.updated_at = now
            self._session.flush()
            return row.id

    def start_attempt(
        self,
        job_id: str,
        *,
        connection_id: int,
        backend_type: str = "",
        model: str = "",
    ) -> None:
        """Record the active connection and model as soon as an attempt begins."""
        with ledger_transaction(self._session):
            now = self._clock()
            history = self._require(job_id)
            row = self._connection_row(history, connection_id, backend_type)
            if row.batches == 0 and row.input_tokens == 0 and row.output_tokens == 0:
                row.created_at = now
            if model:
                self._add_model(row, model)
            row.updated_at = history.updated_at = now
            self._session.flush()

    def note_attempt(
        self,
        job_id: str,
        *,
        connection_id: int,
        backend_type: str = "",
        model: str = "",
        outcome: str = "ok",
        error_class: str | None = None,
    ) -> None:
        """Record that an attempt ran on a connection, whether or not it produced a batch."""
        if outcome not in ATTEMPT_OUTCOMES:
            raise HistoryError(f"Unknown attempt outcome: {outcome}")
        with ledger_transaction(self._session):
            now = self._clock()
            history = self._require(job_id)
            row = self._connection_row(history, connection_id, backend_type)
            row.attempts += 1
            if model:
                self._add_model(row, model)
            if outcome != "ok":
                row.last_error_class = _scrubbed(error_class, ERROR_CLASS_LIMIT)
            if outcome == "failed_over":
                row.failed_over = 1
                history.failovers += 1
            row.updated_at = history.updated_at = now
            self._session.flush()

    def record_batches(
        self,
        job_id: str,
        *,
        connection_id: int,
        model: str = "",
        backend_type: str = "",
        count: int = 1,
    ) -> None:
        """Count batches a connection translated, and the model that served them."""
        if count < 1:
            raise HistoryError("A batch count is at least 1")
        with ledger_transaction(self._session):
            now = self._clock()
            history = self._require(job_id)
            row = self._connection_row(history, connection_id, backend_type)
            row.batches += count
            if model:
                self._add_model(row, model)
            row.updated_at = history.updated_at = now
            self._session.flush()

    def note_declined(
        self,
        job_id: str,
        *,
        instance_id: int | None,
        reason: str | None = None,
        taken_over_by: int | None = None,
    ) -> None:
        """Record the engine that declined the job and, when there was one, the engine that took it over."""
        with ledger_transaction(self._session):
            now = self._clock()
            history = self._require(job_id)
            history.declined_by_instance_id = instance_id
            history.declined_reason = _scrubbed(reason)
            history.taken_over_by_instance_id = taken_over_by
            history.updated_at = now
            self._session.flush()

    def finish_job(
        self,
        job_id: str,
        status: str,
        *,
        error_class: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        """Set the job's status, and its end time for a status that ends it. Totals are brought up to date."""
        if status not in STATUSES or status == RUNNING:
            raise HistoryError(f"Not a status a job can end with: {status}")
        with ledger_transaction(self._session):
            now = self._clock()
            history = self._require(job_id)
            history.status = status
            history.error_class = _scrubbed(error_class, ERROR_CLASS_LIMIT)
            history.error_detail = _scrubbed(error_detail)
            history.finished_at = now if status in FINAL_STATUSES else None
            history.updated_at = now
            self.refresh_in_transaction(job_id)
            self._session.flush()

    def refresh_totals(self, job_id: str) -> None:
        """Rebuild the job's tokens and cost, and each connection's, from the usage ledger."""
        with ledger_transaction(self._session):
            self.refresh_in_transaction(job_id)

    def refresh_in_transaction(self, job_id: str) -> None:
        """``refresh_totals`` for a caller that already holds the ledger transaction.

        A job with no history row has nothing to refresh: usage can be recorded before
        a row is opened, and the row picks it up the first time it is refreshed.
        """
        self._session.flush()  # the reads below replace what a loaded row holds, so write pending changes first
        history = self._row(job_id)
        if history is None:
            return
        usage = self._session.execute(
            select(
                TableTranslationUsage.connection_id,
                TableTranslationUsage.backend_type,
                TableTranslationUsage.model,
                TableTranslationUsage.input_tokens,
                TableTranslationUsage.output_tokens,
                _counted_cost().label("micros"),
            ).where(TableTranslationUsage.job_id == job_id)
        ).all()
        history.input_tokens = sum(item.input_tokens for item in usage)
        history.output_tokens = sum(item.output_tokens for item in usage)
        history.cost_micros = int(sum(item.micros for item in usage))
        by_connection: dict[int, list] = {}
        for item in usage:
            if item.connection_id is not None:
                by_connection.setdefault(item.connection_id, []).append(item)
        now = self._clock()
        for connection_id, items in by_connection.items():
            row = self._connection_row(
                history,
                connection_id,
                next((i.backend_type for i in items if i.backend_type), ""),
            )
            new_in = sum(i.input_tokens for i in items)
            new_out = sum(i.output_tokens for i in items)
            new_cost = int(sum(i.micros for i in items))
            if (
                row.input_tokens != new_in
                or row.output_tokens != new_out
                or row.cost_micros != new_cost
            ):
                row.updated_at = now
            row.input_tokens = new_in
            row.output_tokens = new_out
            row.cost_micros = new_cost
            for model in sorted({i.model for i in items if i.model}):
                self._add_model(row, model)
        history.updated_at = now
        self._session.flush()

    def reconcile_orphaned_running(self) -> int:
        """Close history rows left ``running`` after a restart when their job has already moved on."""
        rows = list(
            self._session.execute(
                select(TableTranslationHistory)
                .where(TableTranslationHistory.status == RUNNING)
                .order_by(TableTranslationHistory.id)
                .execution_options(populate_existing=True)
            )
            .scalars()
            .all()
        )
        reconciled = 0
        for row in rows:
            job = (
                self._session.get(TableTranslatorJob, int(row.job_id))
                if row.job_id and str(row.job_id).isdigit()
                else None
            )
            if job is not None and job.state == RUNNING:
                continue
            if job is not None and job.state == "awaiting_retry":
                error_class = job.error_class or "interrupted"
                detail = job.error_message or (
                    "The translation was interrupted by a restart and will resume from its last checkpoint."
                    if error_class == "interrupted"
                    else None
                )
                self.finish_job(
                    row.job_id,
                    "awaiting_retry",
                    error_class=error_class,
                    error_detail=detail,
                )
                reconciled += 1
            elif job is not None and job.state in FINAL_STATUSES:
                self.finish_job(
                    row.job_id,
                    job.state,
                    error_class=job.error_class,
                    error_detail=job.error_message,
                )
                reconciled += 1
            elif job is None:
                self.finish_job(
                    row.job_id,
                    "failed",
                    error_class="interrupted",
                    error_detail="The translation did not finish before a restart.",
                )
                reconciled += 1
        return reconciled

    # ------------------------------------------------------------------- reads
    def get(self, history_id: int) -> dict[str, Any] | None:
        row = self._session.get(TableTranslationHistory, history_id)
        if row is None:
            return None
        return self._serialize([row])[0]

    def get_by_job(self, job_id: str) -> dict[str, Any] | None:
        row = self._row(job_id)
        return None if row is None else self._serialize([row])[0]

    def list_jobs(
        self,
        *,
        start: int = 0,
        length: int = 50,
        status: str | None = None,
        arr_instance_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest first. Returns the page and the number of rows that match."""
        query = select(TableTranslationHistory)
        count = select(func.count()).select_from(TableTranslationHistory)
        if status:
            query = query.where(TableTranslationHistory.status == status)
            count = count.where(TableTranslationHistory.status == status)
        if arr_instance_id is not None:
            query = query.where(
                TableTranslationHistory.arr_instance_id == arr_instance_id
            )
            count = count.where(
                TableTranslationHistory.arr_instance_id == arr_instance_id
            )
        total = int(self._session.execute(count).scalar() or 0)
        query = query.order_by(TableTranslationHistory.id.desc()).offset(max(0, start))
        if length is not None and length >= 0:
            query = query.limit(length)
        rows = list(self._session.execute(query).scalars().all())
        return self._serialize(rows), total

    # ----------------------------------------------------------------- helpers
    def _row(self, job_id: str):
        return self._session.execute(
            select(TableTranslationHistory)
            .where(TableTranslationHistory.job_id == job_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _require(self, job_id: str):
        row = self._row(job_id)
        if row is None:
            raise HistoryError(f"No history row for job {job_id}")
        return row

    def _connection_row(self, history, connection_id: int, backend_type: str):
        row = self._session.execute(
            select(TableTranslationHistoryConnection)
            .where(
                TableTranslationHistoryConnection.history_id == history.id,
                TableTranslationHistoryConnection.connection_id == connection_id,
            )
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if row is None:
            now = self._clock()
            row = TableTranslationHistoryConnection(
                history_id=history.id,
                connection_id=connection_id,
                backend_type=backend_type or "",
                models_json="[]",
                attempts=0,
                batches=0,
                input_tokens=0,
                output_tokens=0,
                cost_micros=0,
                failed_over=0,
                created_at=now,
                updated_at=now,
            )
            self._session.add(row)
            self._session.flush()
        elif backend_type and not row.backend_type:
            row.backend_type = backend_type
        return row

    @staticmethod
    def _add_model(row, model: str) -> None:
        models = _loads_list(row.models_json)
        if model not in models:
            models.append(model)
            row.models_json = json.dumps(models)

    def _resolve_media_routes(self, rows) -> dict[int, str | None]:
        routes: dict[int, str | None] = {row.id: None for row in rows}
        movie_rows = [
            row
            for row in rows
            if row.media_type in ("movie", "movies") and row.media_id is not None
        ]
        episode_rows = [
            row
            for row in rows
            if row.media_type == "episode" and row.media_id is not None
        ]
        if not movie_rows and not episode_rows:
            return routes

        bind = self._session.get_bind()
        inspector = sa_inspect(bind) if bind is not None else None
        if inspector is None:
            return routes

        if movie_rows and inspector.has_table(TableMovies.__tablename__):
            movie_ids = sorted({int(row.media_id) for row in movie_rows})
            movie_exact: dict[tuple[int, int | None], int] = {}
            movie_by_upstream: dict[int, list[int]] = {}
            for local_id, radarr_id, arr_id in self._session.execute(
                select(
                    TableMovies.id, TableMovies.radarrId, TableMovies.arr_instance_id
                ).where(TableMovies.radarrId.in_(movie_ids))
            ).all():
                if radarr_id is None:
                    continue
                movie_exact[(int(radarr_id), arr_id)] = int(local_id)
                movie_by_upstream.setdefault(int(radarr_id), []).append(int(local_id))
            for row in movie_rows:
                uid = int(row.media_id)
                local_id = movie_exact.get((uid, row.arr_instance_id))
                if local_id is None and row.arr_instance_id is None:
                    matches = movie_by_upstream.get(uid) or []
                    if len(matches) == 1:
                        local_id = matches[0]
                if local_id is not None:
                    routes[row.id] = f"/movies/{local_id}"

        if episode_rows and inspector.has_table(TableEpisodes.__tablename__):
            episode_ids = sorted({int(row.media_id) for row in episode_rows})
            ep_exact: dict[tuple[int, int | None], int] = {}
            ep_by_upstream: dict[int, set[int]] = {}
            for series_id, episode_id, arr_id in self._session.execute(
                select(
                    TableEpisodes.series_id,
                    TableEpisodes.sonarrEpisodeId,
                    TableEpisodes.arr_instance_id,
                ).where(TableEpisodes.sonarrEpisodeId.in_(episode_ids))
            ).all():
                if episode_id is None or series_id is None:
                    continue
                ep_exact[(int(episode_id), arr_id)] = int(series_id)
                ep_by_upstream.setdefault(int(episode_id), set()).add(int(series_id))
            for row in episode_rows:
                uid = int(row.media_id)
                series_id = ep_exact.get((uid, row.arr_instance_id))
                if series_id is None and row.arr_instance_id is None:
                    matches = ep_by_upstream.get(uid) or set()
                    if len(matches) == 1:
                        series_id = next(iter(matches))
                if series_id is not None:
                    routes[row.id] = f"/series/{series_id}"

        return routes

    def _serialize(self, rows) -> list[dict[str, Any]]:
        from app.jobs_queue import jobs_queue
        from .job_actions import can_retry_job

        ids = [row.id for row in rows]
        media_routes = self._resolve_media_routes(rows)
        by_history: dict[int, list] = {}
        if ids:
            connections = (
                self._session.execute(
                    select(TableTranslationHistoryConnection)
                    .where(TableTranslationHistoryConnection.history_id.in_(ids))
                    .order_by(TableTranslationHistoryConnection.id)
                )
                .scalars()
                .all()
            )
            for connection in connections:
                by_history.setdefault(connection.history_id, []).append(connection)
        numeric_ids = [
            int(row.job_id) for row in rows if row.job_id and str(row.job_id).isdigit()
        ]
        jobs_by_id: dict[str, tuple[int | None, str | None]] = {}
        if numeric_ids:
            for job_row in self._session.execute(
                select(
                    TableTranslatorJob.id,
                    TableTranslatorJob.queue_job_id,
                    TableTranslatorJob.source_path,
                ).where(TableTranslatorJob.id.in_(numeric_ids))
            ).all():
                jobs_by_id[str(job_row.id)] = (
                    job_row.queue_job_id,
                    job_row.source_path,
                )
        now = self._clock()
        result = []
        for row in rows:
            queue_job_id, source_path = jobs_by_id.get(str(row.job_id), (None, None))
            live = None
            if row.status == RUNNING and queue_job_id is not None:
                live = jobs_queue.get_job_progress(queue_job_id)
            conns = by_history.get(row.id, [])
            total_tokens = (row.input_tokens or 0) + (row.output_tokens or 0)
            row_elapsed = _fallback_row_elapsed(row, now)
            conn_elapseds: list[float | None] = []
            serialized_conns = []
            for idx, item in enumerate(conns):
                is_first = idx == 0
                is_active = row.status == RUNNING and idx == len(conns) - 1
                conn_elapsed = _connection_elapsed_seconds(
                    item,
                    is_first=is_first,
                    is_active=is_active,
                    row_started_at=row.started_at,
                    now=now,
                )
                if (
                    len(conns) == 1
                    and (conn_elapsed is None or conn_elapsed < 0.05)
                    and row_elapsed is not None
                ):
                    conn_elapsed = row_elapsed
                conn_elapseds.append(conn_elapsed)
                conn_tokens = (item.input_tokens or 0) + (item.output_tokens or 0)
                conn_tps = _compute_tokens_per_second(conn_tokens, conn_elapsed)
                serialized_conns.append(
                    {
                        "connection_id": item.connection_id,
                        "backend_type": item.backend_type,
                        "models": _loads_list(item.models_json),
                        "attempts": item.attempts,
                        "batches": item.batches,
                        "input_tokens": item.input_tokens,
                        "output_tokens": item.output_tokens,
                        "cost_micros": item.cost_micros,
                        "cost": item.cost_micros / MICROS_PER_DOLLAR,
                        "tokens_per_second": conn_tps,
                        "failed_over": bool(item.failed_over),
                        "last_error_class": item.last_error_class,
                    }
                )
            if row.status == RUNNING and conns:
                active_elapsed = conn_elapseds[-1]
                active_tokens = (conns[-1].input_tokens or 0) + (
                    conns[-1].output_tokens or 0
                )
                duration_seconds = (
                    round(active_elapsed, 1) if active_elapsed is not None else None
                )
                tokens_per_second = _compute_tokens_per_second(
                    active_tokens, active_elapsed
                )
            else:
                positive = [val for val in conn_elapseds if val is not None and val > 0]
                if positive:
                    active_total = sum(positive)
                    duration_seconds = round(active_total, 1)
                    tokens_per_second = _compute_tokens_per_second(
                        total_tokens, active_total
                    )
                else:
                    duration_seconds = (
                        round(row_elapsed, 1) if row_elapsed is not None else None
                    )
                    tokens_per_second = _compute_tokens_per_second(
                        total_tokens, row_elapsed
                    )
            result.append(
                {
                    "id": row.id,
                    "job_id": row.job_id,
                    "media_type": row.media_type,
                    "media_id": row.media_id,
                    "media_route": media_routes.get(row.id),
                    "media_title": row.media_title,
                    "arr_instance_id": row.arr_instance_id,
                    "source_language": row.source_language,
                    "target_language": row.target_language,
                    "source_label": _format_source_label(source_path),
                    "can_retry": can_retry_job(
                        row.job_id, row.media_type, row.media_id, source_path
                    ),
                    "live": live,
                    "plugin_id": row.plugin_id,
                    "plugin_version": row.plugin_version,
                    "engine_instance_id": row.engine_instance_id,
                    "status": row.status,
                    "input_tokens": row.input_tokens,
                    "output_tokens": row.output_tokens,
                    "cost_micros": row.cost_micros,
                    "cost": row.cost_micros / MICROS_PER_DOLLAR,
                    "duration_seconds": duration_seconds,
                    "tokens_per_second": tokens_per_second,
                    "error_class": row.error_class,
                    "error_detail": row.error_detail,
                    "failovers": row.failovers,
                    "declined_by_instance_id": row.declined_by_instance_id,
                    "declined_reason": row.declined_reason,
                    "taken_over_by_instance_id": row.taken_over_by_instance_id,
                    "started_at": _iso(row.started_at),
                    "finished_at": _iso(row.finished_at),
                    "connections": serialized_conns,
                }
            )
        return result
