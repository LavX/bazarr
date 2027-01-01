# coding=utf-8
"""Four-domain bulk action executor for the Raw Subtitle Manager (/subtitles)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select

from app.config import save_settings, settings
from app.database import (
    TableBlacklist,
    TableBlacklistMovie,
    TableBlacklistSports,
    TableSubtitleInventory,
    database,
)
from app.get_providers import reset_throttled_providers
from app.jobs_queue import jobs_queue
from subtitles.inventory import (
    ORIGIN_EMBEDDED,
    ORIGIN_UNATTRIBUTED,
    ORIGIN_USER_GENERATED,
    ORIGIN_USER_TRANSLATED,
    build_inventory_filters,
    set_subtitle_trust,
    sync_item_inventory,
)
from subtitles.translation_origin import (
    GENERATED_SUBTITLE_PROVIDERS,
    is_user_owned_translation,
)

logger = logging.getLogger(__name__)

VALID_BULK_ACTIONS = (
    "delete",
    "delete_exclude",
    "delete_exclude_research",
    "trust",
    "untrust",
)


def is_row_blacklistable(row: Any) -> bool:
    """Whether an inventory row can be added to a provider blacklist."""
    if row.is_embedded:
        return False
    if row.origin in (
        ORIGIN_EMBEDDED,
        ORIGIN_UNATTRIBUTED,
        ORIGIN_USER_TRANSLATED,
        ORIGIN_USER_GENERATED,
    ):
        return False
    if is_user_owned_translation(action=row.history_action, provider=row.provider):
        return False
    provider = (row.provider or "").strip().lower()
    if not provider or provider in GENERATED_SUBTITLE_PROVIDERS:
        return False
    subs_id = (row.subs_id or "").strip()
    if not subs_id:
        return False
    return True


def select_inventory_rows(
    *,
    ids: list[int] | None = None,
    filter_params: dict[str, Any] | None = None,
    session=None,
) -> list[Any]:
    """Resolve explicit row IDs or a filter selection into inventory rows."""
    db = database if session is None else session
    t = TableSubtitleInventory
    if ids is not None and (ids or filter_params is None):
        clean_ids = [
            int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)
        ]
        if not clean_ids:
            return []
        return list(
            db.execute(select(t).where(t.id.in_(clean_ids)).order_by(t.id.asc()))
            .scalars()
            .all()
        )
    conditions = build_inventory_filters(filter_params or {})
    return list(
        db.execute(select(t).where(*conditions).order_by(t.id.asc())).scalars().all()
    )


def _resolve_episode_sonarr_series_id(session, row: Any) -> int | None:
    """Resolve upstream ``TableEpisodes.sonarrSeriesId`` for a local episode row."""
    from app.database import TableEpisodes

    val = session.execute(
        select(TableEpisodes.sonarrSeriesId).where(
            TableEpisodes.id == int(row.media_id)
        )
    ).scalar()
    return int(val) if val is not None else None


def _blacklist_arr_row(
    session, row: Any, *, sonarr_series_id: int | None = None
) -> bool:
    """Idempotently blacklist an episode or movie subtitle row."""
    if not is_row_blacklistable(row):
        return False
    if row.media_type == "movie":
        if row.upstream_id is None:
            return False
        existing = session.execute(
            select(TableBlacklistMovie.id).where(
                TableBlacklistMovie.radarr_id == row.upstream_id,
                TableBlacklistMovie.arr_instance_id.is_not_distinct_from(
                    row.arr_instance_id
                ),
                TableBlacklistMovie.provider == row.provider,
                TableBlacklistMovie.subs_id == row.subs_id,
            )
        ).first()
        if existing:
            return False
        from radarr.blacklist import blacklist_log_movie

        blacklist_log_movie(
            radarr_id=row.upstream_id,
            provider=row.provider,
            subs_id=row.subs_id,
            language=row.language_raw,
            arr_instance_id=row.arr_instance_id,
        )
        return True

    if row.media_type == "episode":
        upstream_series_id = (
            sonarr_series_id
            if sonarr_series_id is not None
            else _resolve_episode_sonarr_series_id(session, row)
        )
        if row.upstream_id is None or upstream_series_id is None:
            return False
        existing = session.execute(
            select(TableBlacklist.id).where(
                TableBlacklist.sonarr_episode_id == row.upstream_id,
                TableBlacklist.arr_instance_id.is_not_distinct_from(
                    row.arr_instance_id
                ),
                TableBlacklist.provider == row.provider,
                TableBlacklist.subs_id == row.subs_id,
            )
        ).first()
        if existing:
            return False
        from sonarr.blacklist import blacklist_log

        blacklist_log(
            sonarr_series_id=upstream_series_id,
            sonarr_episode_id=row.upstream_id,
            provider=row.provider,
            subs_id=row.subs_id,
            language=row.language_raw,
            arr_instance_id=row.arr_instance_id,
        )
        return True

    return False


def _blacklist_sports_row(session, row: Any) -> bool:
    """Idempotently blacklist a sports subtitle using its composite key."""
    if not is_row_blacklistable(row) or row.arr_instance_id is None:
        return False
    existing = session.execute(
        select(TableBlacklistSports.id).where(
            TableBlacklistSports.arr_instance_id == row.arr_instance_id,
            TableBlacklistSports.event_id == row.media_id,
            TableBlacklistSports.provider == row.provider,
            TableBlacklistSports.subs_id == row.subs_id,
        )
    ).first()
    if existing:
        return False
    session.add(
        TableBlacklistSports(
            arr_instance_id=row.arr_instance_id,
            event_id=row.media_id,
            league_id=row.series_id,
            provider=row.provider,
            subs_id=row.subs_id,
            language=row.language_raw,
            timestamp=datetime.now(),
        )
    )
    session.flush()
    return True


def _enable_global_mt_block() -> None:
    if getattr(settings.general, "block_provider_machine_translated", True) is not True:
        save_settings([("settings-general-block_provider_machine_translated", "true")])
    try:
        reset_throttled_providers()
    except Exception:
        logger.debug("Provider pool refresh skipped", exc_info=True)


def _refresh_provider_pool() -> None:
    try:
        from subtitles import pool as subtitles_pool

        subtitles_pool._pools.clear()
    except Exception:
        pass
    try:
        reset_throttled_providers()
    except Exception:
        logger.debug("Provider pool refresh skipped", exc_info=True)


def _is_sports_indexed_subtitle(
    session, context, path: str, mapped_subtitle: str
) -> bool:
    """Verify the subtitle path is recorded in the sports event's current index."""
    import ast
    import os

    from app.database import TableSportsEvents
    from utilities.path_mappings import path_mappings

    recorded = session.execute(
        select(TableSportsEvents.subtitles).where(
            TableSportsEvents.id == context.event_id,
            TableSportsEvents.arr_instance_id == context.arr_instance_id,
        )
    ).scalar()
    try:
        entries = ast.literal_eval(recorded or "[]")
    except (SyntaxError, TypeError, ValueError):
        return False
    if not isinstance(entries, (list, tuple)):
        return False
    wanted = {os.path.normpath(path), os.path.normpath(mapped_subtitle)}
    for entry in entries:
        if (
            not isinstance(entry, (list, tuple))
            or len(entry) < 2
            or not isinstance(entry[1], str)
        ):
            continue
        known = os.path.normpath(entry[1])
        mapped_entry = path_mappings.path_replace_instance(
            entry[1], context.arr_instance_id, "sports"
        )
        if known in wanted or (
            isinstance(mapped_entry, str) and os.path.normpath(mapped_entry) in wanted
        ):
            return True
    return False


def _delete_one_row(
    session,
    row: Any,
    *,
    do_blacklist: bool,
) -> tuple[bool, bool, str | None]:
    """Delete one inventory row across all 4 domains.

    Returns ``(deleted, blacklisted, skipped_reason)``.
    """
    from subtitles.tools.delete import delete_subtitles
    from subtitles.tools.delete_ownership import (
        SubtitleDeletionError,
        resolve_subtitle_for_deletion,
    )

    if row.is_embedded:
        return False, False, "embedded"

    blacklistable = do_blacklist and is_row_blacklistable(row)

    if row.media_type in ("movie", "episode"):
        kind = "movie" if row.media_type == "movie" else "series"
        if row.upstream_id is None:
            return False, False, "missing_owner"
        sonarr_series_id = (
            _resolve_episode_sonarr_series_id(session, row)
            if kind == "series"
            else None
        )
        if kind == "series" and sonarr_series_id is None:
            return False, False, "missing_owner"
        try:
            owned = resolve_subtitle_for_deletion(
                kind,
                row.upstream_id,
                row.subtitles_path,
                row.arr_instance_id,
                session=session,
            )
        except SubtitleDeletionError as exc:
            return False, False, f"ownership:{exc.status}"

        removed = delete_subtitles(
            media_type=kind,
            language=row.language,
            forced=row.forced,
            hi=row.hi,
            media_path=owned.media_path,
            subtitles_path=owned.stored_path,
            sonarr_series_id=sonarr_series_id,
            sonarr_episode_id=row.upstream_id if kind == "series" else None,
            radarr_id=row.upstream_id if kind == "movie" else None,
            arr_instance_id=row.arr_instance_id,
            revalidate=owned.revalidate,
        )
        if not removed:
            return False, False, "delete_failed"
        blacklisted = (
            _blacklist_arr_row(session, row, sonarr_series_id=sonarr_series_id)
            if blacklistable
            else False
        )
        sync_item_inventory(row.media_type, row.media_id, session=session)
        return True, blacklisted, None

    if row.media_type == "sports":
        from sportarr.errors import SportsNotFound
        from sportarr.subtitles import sports_manual_operation
        from utilities.path_mappings import path_mappings
        from utilities.security_guards import subtitle_path_within_area

        if row.arr_instance_id is None:
            return False, False, "missing_owner"
        try:
            with sports_manual_operation(
                row.media_id, row.arr_instance_id
            ) as operation:
                context, revalidate, _guard, _video = operation
                mapped_subtitle = path_mappings.path_replace_instance(
                    row.subtitles_path, context.arr_instance_id, "sports"
                )
                if not isinstance(mapped_subtitle, str) or not mapped_subtitle:
                    return False, False, "ownership:403"
                if not subtitle_path_within_area(
                    mapped_subtitle,
                    context.mapped_path,
                    subfolder_mode=settings.general.subfolder,
                    custom_subfolder=settings.general.subfolder_custom,
                ):
                    return False, False, "ownership:403"
                if not _is_sports_indexed_subtitle(
                    session, context, row.subtitles_path, mapped_subtitle
                ):
                    return False, False, "ownership:403"
                removed = delete_subtitles(
                    media_type="sports",
                    language=row.language,
                    forced=row.forced,
                    hi=row.hi,
                    media_path=context.mapped_path,
                    subtitles_path=row.subtitles_path,
                    arr_instance_id=context.arr_instance_id,
                    sports_event_id=context.event_id,
                    revalidate=revalidate,
                )
        except SportsNotFound:
            return False, False, "ownership:404"
        except (OSError, ValueError):
            return False, False, "ownership:409"
        if not removed:
            return False, False, "delete_failed"
        blacklisted = _blacklist_sports_row(session, row) if blacklistable else False
        sync_item_inventory("sports", row.media_id, session=session)
        return True, blacklisted, None

    if row.media_type == "source":
        from app.database import TableSourceHistory
        from media_sources.context import SourceItemGone, resolve_item
        from subtitles.tools.delete_ownership import SubtitleDeletionError

        try:
            source_ctx = resolve_item(row.media_id)
        except SourceItemGone:
            return False, False, "ownership:404"
        blacklist_info = None
        if blacklistable and row.provider and row.subs_id:
            hist_id = session.execute(
                select(TableSourceHistory.id)
                .where(
                    TableSourceHistory.item_id == row.media_id,
                    TableSourceHistory.provider == row.provider,
                    TableSourceHistory.subs_id == row.subs_id,
                    TableSourceHistory.action.in_((1, 2, 3)),
                )
                .order_by(
                    TableSourceHistory.timestamp.desc(),
                    TableSourceHistory.id.desc(),
                )
                .limit(1)
            ).scalar()
            if hist_id is not None:
                blacklist_info = (int(hist_id), row.provider, row.subs_id)
        try:
            removed = delete_subtitles(
                media_type="source",
                language=row.language,
                forced=row.forced,
                hi=row.hi,
                media_path=source_ctx.path,
                subtitles_path=row.subtitles_path,
                source=source_ctx,
                blacklist=blacklist_info,
            )
        except SubtitleDeletionError as exc:
            return False, False, f"ownership:{exc.status}"
        if not removed:
            return False, False, "delete_failed"
        sync_item_inventory("source", row.media_id, session=session)
        return True, blacklist_info is not None, None

    return False, False, "unsupported_domain"


def _queue_research_for_items(
    items: set[tuple[str, int, int | None, int | None]],
) -> int:
    """Trigger wanted/missing subtitle search for affected items after pool refresh."""
    queued = 0
    for media_type, media_id, upstream_id, arr_instance_id in items:
        try:
            if media_type == "movie" and upstream_id is not None:
                from subtitles.wanted.movies import wanted_download_subtitles_movie

                wanted_download_subtitles_movie(
                    upstream_id, arr_instance_id=arr_instance_id
                )
                queued += 1
            elif media_type == "episode" and upstream_id is not None:
                from subtitles.wanted.series import wanted_download_subtitles

                wanted_download_subtitles(upstream_id, arr_instance_id=arr_instance_id)
                queued += 1
            elif media_type == "sports" and arr_instance_id is not None:
                from sportarr.workflows import search_event

                search_event(media_id, arr_instance_id)
                queued += 1
            elif media_type == "source":
                from media_sources.service import queue_search

                queue_search(media_id)
                queued += 1
        except Exception:
            logger.debug(
                "Post-delete re-search skipped for %s %s",
                media_type,
                media_id,
                exc_info=True,
            )
    return queued


def execute_inventory_bulk(
    *,
    action: str,
    ids: list[int] | None = None,
    filter_params: dict[str, Any] | None = None,
    also_block_provider_mt: bool = False,
    note: str | None = None,
    session=None,
    cancel_check=None,
    progress_cb=None,
) -> dict[str, int]:
    """Execute a bulk action across selected or filtered inventory rows."""
    if action not in VALID_BULK_ACTIONS:
        raise ValueError(f"Unsupported bulk action: {action}")

    db = database if session is None else session
    rows = select_inventory_rows(ids=ids, filter_params=filter_params, session=db)

    summary = {
        "matched": len(rows),
        "deleted": 0,
        "blacklisted": 0,
        "skipped_blacklist": 0,
        "skipped_embedded": 0,
        "skipped_other": 0,
        "trusted": 0,
        "untrusted": 0,
        "researched": 0,
    }

    if also_block_provider_mt:
        _enable_global_mt_block()

    if action in ("trust", "untrust"):
        changed = set_subtitle_trust(
            rows, trusted=(action == "trust"), note=note, session=db
        )
        if action == "trust":
            summary["trusted"] = changed
        else:
            summary["untrusted"] = changed
        return summary

    do_blacklist = action in ("delete_exclude", "delete_exclude_research")
    do_research = action == "delete_exclude_research"
    research_targets: set[tuple[str, int, int | None, int | None]] = set()
    total = len(rows)

    for idx, row in enumerate(rows, 1):
        if cancel_check and cancel_check():
            break
        if row.is_embedded:
            summary["skipped_embedded"] += 1
            if progress_cb:
                progress_cb(idx, total)
            continue

        can_blacklist = is_row_blacklistable(row)
        deleted, blacklisted, reason = _delete_one_row(
            db, row, do_blacklist=do_blacklist
        )
        if deleted:
            summary["deleted"] += 1
            if do_blacklist:
                if blacklisted:
                    summary["blacklisted"] += 1
                elif not can_blacklist:
                    summary["skipped_blacklist"] += 1
            if do_research:
                research_targets.add(
                    (row.media_type, row.media_id, row.upstream_id, row.arr_instance_id)
                )
        else:
            summary["skipped_other"] += 1
        if progress_cb:
            progress_cb(idx, total)

    if do_research and research_targets:
        _refresh_provider_pool()
        summary["researched"] = _queue_research_for_items(research_targets)

    return summary


def run_inventory_bulk_job(
    action: str,
    ids: list[int] | None = None,
    filter_params: dict[str, Any] | None = None,
    also_block_provider_mt: bool = False,
    note: str | None = None,
    job_id=None,
):
    """Cancellable jobs_queue entrypoint for bulk inventory actions."""
    if not job_id:
        return jobs_queue.add_job_from_function(
            f"Subtitles bulk action: {action}", is_progress=True
        )

    def _cancelled():
        from app.jobs_queue import JobCancelled

        try:
            jobs_queue.raise_if_cancelled(job_id)
        except JobCancelled:
            return True
        return False

    def _progress(done: int, total: int):
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value=done,
            progress_max=total or 1,
            progress_message=f"Processed {done}/{total} subtitles",
        )

    return execute_inventory_bulk(
        action=action,
        ids=ids,
        filter_params=filter_params,
        also_block_provider_mt=also_block_provider_mt,
        note=note,
        cancel_check=_cancelled,
        progress_cb=_progress,
    )


def run_inventory_scan_job(
    mode: str,
    ids: list[int] | None = None,
    filter_params: dict[str, Any] | None = None,
    job_id=None,
):
    """Cancellable jobs_queue entrypoint for heuristic or AI sample MT scan."""
    if not job_id:
        return jobs_queue.add_job_from_function(
            "Subtitles AI quality check"
            if mode == "ai_sample"
            else "Subtitles Heuristic MT scan",
            is_progress=True,
        )

    from subtitles.inventory_scan import (
        scan_inventory_ai_sample,
        scan_inventory_heuristic,
    )

    rows = select_inventory_rows(ids=ids, filter_params=filter_params)

    def _cancelled():
        from app.jobs_queue import JobCancelled

        try:
            jobs_queue.raise_if_cancelled(job_id)
        except JobCancelled:
            return True
        return False

    def _progress(done: int, total: int):
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value=done,
            progress_max=total or 1,
            progress_message=f"Scanned {done}/{total} subtitles",
        )

    if mode == "ai_sample":
        return scan_inventory_ai_sample(
            rows, cancel_check=_cancelled, progress_cb=_progress
        )
    return scan_inventory_heuristic(
        rows, cancel_check=_cancelled, progress_cb=_progress
    )
