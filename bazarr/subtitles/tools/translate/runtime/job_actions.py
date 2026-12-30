# coding=utf-8
"""Activity actions: retry a translation job, hand it to another back end, or cancel it."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Callable, Sequence

from .dispatch import JOB_ROUTING, JobRoutingOverrides
from .history import HistoryStore
from .jobs import (
    ACTIVE_STATES,
    AWAITING_RETRY,
    BUDGET_REFUSALS,
    MAX_RETRY_AGE,
    QUEUED,
    RETRY_EXPIRED,
    RUNNING,
    SOURCE_MISSING,
    JobsQueuePort,
    TranslationJobs,
)
from .limits import TranslationLimits
from .store import TranslatorStore
from .usage import UsageLedger

logger = logging.getLogger(__name__)

_BULK_CANCEL_SCOPES = {
    "waiting": (QUEUED, AWAITING_RETRY),
    "awaiting_retry": (AWAITING_RETRY,),
    "queued": (QUEUED,),
}
_BULK_RETRY_DEFAULT_LIMIT = 50
_BULK_RETRY_MAX_LIMIT = 200
_DUE_RETRY_DEFAULT_BATCH = 5
_STALE_EXPIRY_SCAN_LIMIT = 500

_NON_RETRYABLE_PREFIXES = (
    "autotranslate:",
    "editor:",
    "source:",
    "source-wanted:",
    "source-editor:",
)


class JobActionError(ValueError):
    """Refusal for a retry, handoff, or cancel request, carrying the HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def can_retry_job(
    job_id: str | None,
    media_type: str | None,
    media_id: int | None,
    source_path: str | None,
) -> bool:
    """Whether a job has durable movie/episode identity so Activity can re-enqueue it."""
    if not job_id or not str(job_id).isdigit():
        return False
    if media_type not in ("movie", "movies", "episode") or media_id is None:
        return False
    if not source_path or not isinstance(source_path, str):
        return False
    return not source_path.startswith(_NON_RETRYABLE_PREFIXES)


def parse_target_key(target: str) -> tuple[str, bool, bool]:
    """Split a target key like ``en:forced:hi`` into ``(lang, forced, hi)``."""
    parts = str(target or "").split(":")
    lang = parts[0] if parts else ""
    flags = {flag.lower() for flag in parts[1:]}
    return lang, "forced" in flags, "hi" in flags


def parse_source_path(
    source_path: str,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Extract ``(video_path, source_srt_file, embedded_source)`` from ``TableTranslatorJob.source_path``."""
    if "#embedded:" in source_path:
        video_path, _, track = source_path.partition("#embedded:")
        parts = track.split(":")
        lang = parts[0] if parts else ""
        hi = len(parts) > 1 and parts[1].lower() in ("1", "true", "hi")
        forced = len(parts) > 2 and parts[2].lower() in ("1", "true", "forced")
        return video_path, None, {"language": lang, "hi": hi, "forced": forced}
    return None, source_path, None


def _last_connection_id(
    job, history_row: dict[str, Any] | None, usable: list
) -> int | None:
    if history_row:
        conns = history_row.get("connections") or []
        for item in reversed(conns):
            cid = item.get("connection_id")
            if cid is not None:
                return int(cid)
    pinned = getattr(job, "pinned_connection_id", None)
    if pinned is not None and pinned > 0:
        return int(pinned)
    return usable[0].id if usable else None


def _resolve_target_connection(
    store: TranslatorStore,
    job,
    history_row: dict[str, Any] | None,
    *,
    mode: str,
    connection_id: int | None,
) -> tuple[Any | None, int | None, int | None]:
    """Resolve ``(target_connection, skip_connection_id, last_connection_id)`` on the job's engine."""
    engine_id = (
        (history_row.get("engine_instance_id") if history_row else None)
        or getattr(job, "engine_instance_id", None)
        or store.pointers()[0]
    )
    if engine_id is None:
        if mode == "next" or connection_id is not None:
            raise JobActionError("No translation engine is configured.", 409)
        return None, None, None

    usable = [
        item
        for item in store.list_connections(engine_id)
        if store.connection_usable(item)
    ]
    last_conn_id = _last_connection_id(job, history_row, usable)

    if connection_id is not None:
        chosen = next((item for item in usable if item.id == connection_id), None)
        if chosen is None:
            raise JobActionError(
                "The selected back end is not enabled or usable on this engine.", 409
            )
        skip_id = (
            last_conn_id
            if last_conn_id is not None and last_conn_id != chosen.id
            else None
        )
        return chosen, skip_id, last_conn_id

    if mode == "next":
        if len(usable) < 2:
            raise JobActionError(
                "No other usable back end is available on this engine.", 409
            )
        idx = next(
            (i for i, item in enumerate(usable) if item.id == last_conn_id), None
        )
        chosen = usable[(idx + 1) % len(usable)] if idx is not None else usable[0]
        skip_id = (
            last_conn_id
            if last_conn_id is not None and last_conn_id != chosen.id
            else None
        )
        return chosen, skip_id, last_conn_id

    return None, None, last_conn_id


def _scoped_query(stmt, column, arr_instance_id):
    if arr_instance_id is None:
        return stmt
    return stmt.where(column == arr_instance_id)


def _resolve_media(
    session,
    media_type: str,
    media_id: int,
    arr_instance_id: int | None,
) -> tuple[str, Any, int | None, int | None, int | None]:
    """Load movie or episode metadata row."""
    from app.database import TableEpisodes, TableMovies
    from sqlalchemy import select

    if media_type in ("movie", "movies"):
        stmt = _scoped_query(
            select(TableMovies).where(TableMovies.radarrId == media_id),
            TableMovies.arr_instance_id,
            arr_instance_id,
        )
        row = session.execute(stmt).scalars().first()
        if row is None:
            raise JobActionError("The movie for this job could not be found.", 404)
        return "movie", row, None, None, media_id

    if media_type == "episode":
        stmt = _scoped_query(
            select(TableEpisodes).where(TableEpisodes.sonarrEpisodeId == media_id),
            TableEpisodes.arr_instance_id,
            arr_instance_id,
        )
        row = session.execute(stmt).scalars().first()
        if row is None:
            raise JobActionError("The episode for this job could not be found.", 404)
        return "episode", row, row.sonarrSeriesId, media_id, None

    raise JobActionError("This job type cannot be retried from Activity.", 409)


def retry_or_handoff_job(
    job_id: int,
    *,
    mode: str = "same",
    connection_id: int | None = None,
    session=None,
    routing: JobRoutingOverrides | None = None,
    enqueue_fn=None,
) -> dict[str, Any]:
    """Retry a translation job immediately or pass it to another back end while preserving checkpoints."""
    if session is None:
        from app.database import database

        session = database
    routing = routing if routing is not None else JOB_ROUTING
    if mode not in ("same", "next"):
        raise JobActionError("mode must be 'same' or 'next'", 400)
    if connection_id is not None and (
        isinstance(connection_id, bool) or not isinstance(connection_id, int)
    ):
        raise JobActionError("connection_id must be a whole number", 400)

    jobs = TranslationJobs(session)
    job = jobs.get(job_id)
    if job is None:
        raise JobActionError("Translation job not found.", 404)

    history_row = HistoryStore(session).get_by_job(str(job.id))
    store = TranslatorStore(session)
    target, skip_id, last_conn_id = _resolve_target_connection(
        store, job, history_row, mode=mode, connection_id=connection_id
    )

    queue_port = JobsQueuePort()
    queue_status = queue_port.status(job.queue_job_id) if job.queue_job_id else None

    if job.state == RUNNING and queue_status == "running":
        if target is None:
            raise JobActionError("This translation is already running.", 409)
        if last_conn_id is not None and target.id == last_conn_id:
            raise JobActionError(
                "This translation is already running on that back end.", 409
            )
        routing.request_handoff(job.id, target.id)
        return {
            "action": "handoff",
            "job_id": str(job.id),
            "queue_job_id": job.queue_job_id,
            "connection_id": target.id,
        }

    if job.state == QUEUED and queue_status == "pending":
        if target is not None:
            routing.set_start(
                job.source_path, job.target, target.id, skip_connection_id=skip_id
            )
            return {
                "action": "rerouted",
                "job_id": str(job.id),
                "queue_job_id": job.queue_job_id,
                "connection_id": target.id,
            }
        return {
            "action": "already_queued",
            "job_id": str(job.id),
            "queue_job_id": job.queue_job_id,
            "connection_id": None,
        }

    media_type = history_row.get("media_type") if history_row else None
    media_id = history_row.get("media_id") if history_row else None
    arr_instance_id = history_row.get("arr_instance_id") if history_row else None
    if not can_retry_job(str(job.id), media_type, media_id, job.source_path):
        raise JobActionError(
            "This job cannot be retried from Activity. Start it again from its media page.",
            409,
        )

    norm_type, metadata, series_id, episode_id, radarr_id = _resolve_media(
        session, media_type, media_id, arr_instance_id
    )
    emb_video_path, source_srt_file, embedded_source = parse_source_path(
        job.source_path
    )
    from utilities.path_mappings import path_mappings

    if emb_video_path:
        # Keep the exact video_path recorded on TableTranslatorJob so _job_source_key matches and preserves checkpoints.
        video_path = emb_video_path
        source_srt_file = emb_video_path
    else:
        video_path = path_mappings.path_replace_instance(
            metadata.path, metadata.arr_instance_id, norm_type
        )

    to_lang, forced, hi = parse_target_key(job.target)
    from_lang = (history_row.get("source_language") if history_row else None) or (
        embedded_source.get("language") if embedded_source else None
    )
    if not from_lang and source_srt_file:
        from api.subtitles.utils import subtitles_lang_from_filename

        from_lang = subtitles_lang_from_filename(source_srt_file)
    if not from_lang or not to_lang:
        raise JobActionError(
            "Missing language information needed to retry this translation.", 409
        )

    if job.state == AWAITING_RETRY:
        jobs.make_retry_due(job.id)
    if target is not None:
        routing.set_start(
            job.source_path, job.target, target.id, skip_connection_id=skip_id
        )

    if enqueue_fn is None:
        from subtitles.tools.translate.main import (
            translate_subtitles_file as enqueue_fn,
        )

    try:
        queue_job_id = enqueue_fn(
            video_path=video_path,
            source_srt_file=source_srt_file,
            from_lang=from_lang,
            to_lang=to_lang,
            forced=forced,
            hi=hi,
            media_type=norm_type,
            sonarr_series_id=series_id,
            sonarr_episode_id=episode_id,
            radarr_id=radarr_id,
            metadata=metadata,
            arr_instance_id=getattr(metadata, "arr_instance_id", arr_instance_id),
            embedded_source=embedded_source,
        )
    except ValueError as error:
        if target is not None:
            routing.pop_start(job.source_path, job.target)
        raise JobActionError(str(error), 409) from None
    except Exception:
        if target is not None:
            routing.pop_start(job.source_path, job.target)
        raise

    if not queue_job_id and target is not None:
        routing.pop_start(job.source_path, job.target)

    return {
        "action": "queued",
        "job_id": str(job.id),
        "queue_job_id": queue_job_id or None,
        "connection_id": target.id if target is not None else None,
    }


def cancel_translation_job(job_id: int, *, session=None) -> dict[str, Any]:
    """Cancel a queued, waiting-to-retry, or running translation job."""
    if session is None:
        from app.database import database

        session = database
    jobs = TranslationJobs(session)
    job = jobs.get(job_id)
    if job is None:
        raise JobActionError("Translation job not found.", 404)
    if job.state not in ACTIVE_STATES:
        raise JobActionError("This translation is already finished.", 409)

    if job.queue_job_id:
        from app.jobs_queue import jobs_queue

        port = JobsQueuePort()
        status = port.status(job.queue_job_id)
        if status == "running":
            jobs_queue.cancel_running_job(job.queue_job_id)
            return {
                "action": "cancelling",
                "job_id": str(job.id),
                "queue_job_id": job.queue_job_id,
            }
        removed = jobs_queue.remove_job_from_pending_queue(job_id=job.queue_job_id)
        if not removed and port.status(job.queue_job_id) == "running":
            jobs_queue.cancel_running_job(job.queue_job_id)
            return {
                "action": "cancelling",
                "job_id": str(job.id),
                "queue_job_id": job.queue_job_id,
            }

    if jobs.cancel(job.id, error_class="cancelled", message="Cancelled from Activity."):
        history = HistoryStore(session)
        if history.get_by_job(str(job.id)) is not None:
            history.finish_job(str(job.id), "cancelled")
    return {
        "action": "cancelled",
        "job_id": str(job.id),
        "queue_job_id": None,
    }


def _parse_job_ids(job_ids: Sequence[Any] | None) -> list[int] | None:
    if job_ids is None:
        return None
    if isinstance(job_ids, (str, bytes)) or not isinstance(job_ids, Sequence):
        raise JobActionError("job_ids must be a list of whole numbers.", 400)
    parsed: list[int] = []
    for item in job_ids:
        if isinstance(item, bool):
            raise JobActionError("job_ids must contain whole numbers.", 400)
        if isinstance(item, int) and item > 0:
            parsed.append(item)
        elif isinstance(item, str) and item.isdigit() and int(item) > 0:
            parsed.append(int(item))
        else:
            raise JobActionError("job_ids must contain whole numbers.", 400)
    return parsed


def bulk_cancel_translation_jobs(
    *,
    scope: str = "waiting",
    job_ids: Sequence[Any] | None = None,
    session=None,
    queue_port=None,
    remove_pending_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Cancel waiting (queued and/or awaiting_retry) translation jobs in bulk without disturbing running jobs."""
    if scope not in _BULK_CANCEL_SCOPES:
        raise JobActionError(
            "scope must be 'waiting', 'awaiting_retry', or 'queued'.", 400
        )
    parsed_ids = _parse_job_ids(job_ids)
    if session is None:
        from app.database import database

        session = database
    port = queue_port if queue_port is not None else JobsQueuePort()
    if remove_pending_fn is None:
        from app.jobs_queue import jobs_queue

        def _remove_pending(qid: int) -> bool:
            return bool(jobs_queue.remove_job_from_pending_queue(job_id=qid))

        remove_pending_fn = _remove_pending

    jobs = TranslationJobs(session)
    history = HistoryStore(session)
    rows = jobs.list_by_states(_BULK_CANCEL_SCOPES[scope], job_ids=parsed_ids)
    cancelled = 0
    skipped = 0
    for row in rows:
        if row.state == RUNNING:
            skipped += 1
            continue
        if row.queue_job_id:
            status = port.status(row.queue_job_id)
            if status == "running":
                skipped += 1
                continue
            removed = remove_pending_fn(row.queue_job_id)
            if not removed and port.status(row.queue_job_id) == "running":
                skipped += 1
                continue
        if jobs.cancel(
            row.id, error_class="cancelled", message="Cancelled in bulk from Activity."
        ):
            if history.get_by_job(str(row.id)) is not None:
                history.finish_job(str(row.id), "cancelled")
            cancelled += 1
        else:
            skipped += 1
    return {
        "action": "cancelled",
        "cancelled": cancelled,
        "skipped": skipped,
    }


def bulk_retry_translation_jobs(
    *,
    scope: str = "awaiting_retry",
    job_ids: Sequence[Any] | None = None,
    mode: str = "same",
    connection_id: int | None = None,
    limit: int = _BULK_RETRY_DEFAULT_LIMIT,
    session=None,
    routing: JobRoutingOverrides | None = None,
    enqueue_fn=None,
) -> dict[str, Any]:
    """Re-enqueue awaiting_retry translation jobs in bulk (bounded by ``limit``) while keeping checkpoints."""
    if scope != "awaiting_retry":
        raise JobActionError("scope must be 'awaiting_retry'.", 400)
    if mode not in ("same", "next"):
        raise JobActionError("mode must be 'same' or 'next'.", 400)
    if connection_id is not None and (
        isinstance(connection_id, bool) or not isinstance(connection_id, int)
    ):
        raise JobActionError("connection_id must be a whole number.", 400)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise JobActionError("limit must be a positive whole number.", 400)
    bounded_limit = min(limit, _BULK_RETRY_MAX_LIMIT)
    parsed_ids = _parse_job_ids(job_ids)
    if session is None:
        from app.database import database

        session = database

    jobs = TranslationJobs(session)
    rows = jobs.list_by_states((AWAITING_RETRY,), job_ids=parsed_ids)
    batch = rows[:bounded_limit]
    remaining = max(0, len(rows) - len(batch))
    queued = 0
    skipped = 0
    for row in batch:
        try:
            result = retry_or_handoff_job(
                row.id,
                mode=mode,
                connection_id=connection_id,
                session=session,
                routing=routing,
                enqueue_fn=enqueue_fn,
            )
            if result.get("action") in ("queued", "rerouted", "handoff"):
                queued += 1
            else:
                skipped += 1
        except JobActionError:
            skipped += 1
    return {
        "action": "queued",
        "queued": queued,
        "skipped": skipped,
        "remaining": remaining,
    }


def _target_already_exists(
    session,
    row,
    history_row: dict[str, Any] | None,
) -> tuple[bool, bool]:
    """Return ``(media_missing, target_satisfied)`` for an awaiting_retry job."""
    if not history_row:
        return False, False
    media_type = history_row.get("media_type")
    media_id = history_row.get("media_id")
    arr_instance_id = history_row.get("arr_instance_id")
    if media_type not in ("movie", "movies", "episode") or media_id is None:
        return False, False
    try:
        norm_type, metadata, _series_id, _episode_id, _radarr_id = _resolve_media(
            session, media_type, media_id, arr_instance_id
        )
    except JobActionError as error:
        if error.status == 404:
            return True, False
        return False, False

    emb_video_path, _source_srt_file, _embedded_source = parse_source_path(
        row.source_path
    )
    if emb_video_path:
        video_path = emb_video_path
    else:
        from utilities.path_mappings import path_mappings

        video_path = path_mappings.path_replace_instance(
            metadata.path, metadata.arr_instance_id, norm_type
        )
    to_lang, forced, hi = parse_target_key(row.target)
    if not video_path or not to_lang:
        return False, False
    try:
        from subtitles.tools.translate.core.translator_utils import (
            translated_destination_path,
        )

        dest_path = translated_destination_path(video_path, to_lang, forced, hi)
    except Exception:
        return False, False
    if dest_path and os.path.isfile(dest_path):
        try:
            if os.path.getsize(dest_path) > 0:
                return False, True
        except OSError:
            return False, False
    return False, False


def _source_file_missing(source_path: str | None) -> bool:
    """Whether a durable filesystem source path (or embedded video) is no longer on disk."""
    if not source_path or not isinstance(source_path, str):
        return False
    if source_path.startswith(_NON_RETRYABLE_PREFIXES):
        return False
    emb_video_path, source_srt_file, _embedded_source = parse_source_path(source_path)
    candidate = emb_video_path or source_srt_file
    if not candidate:
        return False
    return not os.path.exists(candidate)


def expire_stale_retries(
    *,
    session=None,
    clock: Callable[[], datetime] = datetime.now,
    max_age: timedelta = MAX_RETRY_AGE,
    limit: int = _STALE_EXPIRY_SCAN_LIMIT,
) -> dict[str, int]:
    """Retire awaiting_retry jobs that are past max age, missing their source, or already satisfied."""
    if session is None:
        from app.database import database

        session = database
    now = clock()
    jobs = TranslationJobs(session, clock=clock)
    history = HistoryStore(session, clock=clock)
    rows = jobs.list_by_states((AWAITING_RETRY,), limit=limit)
    expired = 0
    missing_source = 0
    already_satisfied = 0

    for row in rows:
        anchor = row.created_at or row.updated_at
        if anchor is not None and now - anchor >= max_age:
            days = max(1, int(max_age.total_seconds() // 86400))
            detail = f"Translation retry expired after {days} days."
            if jobs.fail(row.id, error_class=RETRY_EXPIRED, message=detail):
                if history.get_by_job(str(row.id)) is not None:
                    history.finish_job(
                        str(row.id),
                        "failed",
                        error_class=RETRY_EXPIRED,
                        error_detail=detail,
                    )
                expired += 1
            continue

        if _source_file_missing(row.source_path):
            detail = "Source subtitle or media file no longer exists."
            if jobs.cancel(row.id, error_class=SOURCE_MISSING, message=detail):
                if history.get_by_job(str(row.id)) is not None:
                    history.finish_job(
                        str(row.id),
                        "cancelled",
                        error_class=SOURCE_MISSING,
                        error_detail=detail,
                    )
                missing_source += 1
            continue

        history_row = history.get_by_job(str(row.id))
        media_missing, target_satisfied = _target_already_exists(
            session, row, history_row
        )
        if media_missing:
            detail = "Media item no longer exists."
            if jobs.cancel(row.id, error_class=SOURCE_MISSING, message=detail):
                if history_row is not None:
                    history.finish_job(
                        str(row.id),
                        "cancelled",
                        error_class=SOURCE_MISSING,
                        error_detail=detail,
                    )
                missing_source += 1
            continue

        if target_satisfied:
            detail = "A subtitle for this language already exists."
            if jobs.cancel(row.id, error_class="destination_changed", message=detail):
                if history_row is not None:
                    history.finish_job(
                        str(row.id),
                        "cancelled",
                        error_class="destination_changed",
                        error_detail=detail,
                    )
                already_satisfied += 1

    return {
        "expired": expired,
        "missing_source": missing_source,
        "already_satisfied": already_satisfied,
    }


def _monthly_cap_spent(session, clock: Callable[[], datetime]) -> bool:
    try:
        stored = TranslationLimits().read()
        if stored.month_cap_micros is None:
            return False
        _month, committed = UsageLedger(session, clock=clock).month_usage()
        return committed >= stored.month_cap_micros
    except Exception:
        return False


def _has_configured_engine(session) -> bool:
    store = TranslatorStore(session)
    primary_id, fallback_id = store.pointers()
    for engine_id in (primary_id, fallback_id):
        if engine_id is None:
            continue
        instance = store.get_instance(engine_id)
        if instance is not None and instance.enabled:
            return True
    return False


def process_due_translation_retries(
    *,
    session=None,
    clock: Callable[[], datetime] = datetime.now,
    max_batch: int = _DUE_RETRY_DEFAULT_BATCH,
    max_age: timedelta = MAX_RETRY_AGE,
    routing: JobRoutingOverrides | None = None,
    enqueue_fn=None,
    queue_counts_fn: Callable[[], dict[str, int]] | None = None,
    limits_spent_fn: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Sweep stale awaiting_retry jobs and re-enqueue a bounded batch of due retries."""
    from . import runtime_v2_enabled

    if not runtime_v2_enabled():
        return {
            "expired": 0,
            "missing_source": 0,
            "already_satisfied": 0,
            "requeued": 0,
            "skipped": 0,
        }
    if session is None:
        from app.database import database

        session = database

    jobs = TranslationJobs(session, clock=clock)
    jobs.sweep()
    pruned = expire_stale_retries(session=session, clock=clock, max_age=max_age)

    if queue_counts_fn is None:
        from app.jobs_queue import jobs_queue

        queue_counts_fn = jobs_queue.translation_lane_counts

    counts = queue_counts_fn() or {}
    pending = int(counts.get("pending") or 0)
    slots = max(0, int(max_batch) - pending)
    if slots <= 0:
        return {**pruned, "requeued": 0, "skipped": 0}

    month_spent = (
        limits_spent_fn()
        if limits_spent_fn is not None
        else _monthly_cap_spent(session, clock)
    )
    if month_spent or not _has_configured_engine(session):
        return {**pruned, "requeued": 0, "skipped": 0}

    due_ids = jobs.due_retries()
    history = HistoryStore(session, clock=clock)
    requeued = 0
    skipped = 0
    for job_id in due_ids:
        if requeued >= slots:
            break
        job = jobs.get(job_id)
        if job is None or job.state != AWAITING_RETRY:
            continue
        if job.error_class in BUDGET_REFUSALS and month_spent:
            skipped += 1
            continue
        history_row = history.get_by_job(str(job.id))
        media_type = history_row.get("media_type") if history_row else None
        media_id = history_row.get("media_id") if history_row else None
        if not can_retry_job(str(job.id), media_type, media_id, job.source_path):
            skipped += 1
            continue
        try:
            result = retry_or_handoff_job(
                job.id,
                mode="same",
                session=session,
                routing=routing,
                enqueue_fn=enqueue_fn,
            )
            if result.get("action") == "queued":
                requeued += 1
            else:
                skipped += 1
        except JobActionError as error:
            logger.debug("Skipping due translation retry for job %s: %s", job.id, error)
            skipped += 1
    return {**pruned, "requeued": requeued, "skipped": skipped}
