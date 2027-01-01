# coding=utf-8
"""Unified subtitle inventory projection across Episodes, Movies, Sports, and Media Sources.

Maintains a normalized SQL projection (``table_subtitle_inventory``) joined with
durable trust markers (``table_subtitle_trust``) and MT scan results
(``table_subtitle_scan_cache``) so the Raw Subtitle Manager (``/subtitles``)
filters, facets, sorts, and paginates 100k+ live subtitles with zero disk I/O.
"""

from __future__ import annotations

import ast
import json
import logging
import os
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, or_, select

from app.config import settings
from app.database import (
    TableEpisodes,
    TableHistory,
    TableHistoryMovie,
    TableHistorySports,
    TableMovies,
    TableShows,
    TableSourceHistory,
    TableSourceItems,
    TableSportsEvents,
    TableSportsLeagues,
    TableSubtitleInventory,
    TableSubtitleScanCache,
    TableSubtitleTrust,
    database,
)
from subtitles.indexer.entries import entry_codec
from subtitles.translation_origin import (
    FILE_REPLACING_HISTORY_ACTIONS,
    ORIGIN_PROVIDER_HUMAN,
    ORIGIN_THIRD_PARTY_AI,
    ORIGIN_THIRD_PARTY_MT,
    ORIGIN_USER_GENERATED,
    ORIGIN_USER_TRANSLATED,
    PROVIDER_HISTORY_ACTIONS,
    is_third_party_ai_translated_row,
    is_third_party_machine_translated_row,
    is_user_owned_translation,
)

logger = logging.getLogger(__name__)

ORIGIN_LEGACY_SUBTITLECAT = "legacy_subtitlecat"
ORIGIN_UPLOADED = "uploaded"
ORIGIN_EXTRACTED = "extracted"
ORIGIN_EMBEDDED = "embedded"
ORIGIN_UNATTRIBUTED = "unattributed"

VALID_MEDIA_TYPES = ("episode", "movie", "sports", "source")
VALID_ORIGINS = (
    ORIGIN_PROVIDER_HUMAN,
    ORIGIN_THIRD_PARTY_MT,
    ORIGIN_LEGACY_SUBTITLECAT,
    ORIGIN_THIRD_PARTY_AI,
    ORIGIN_USER_TRANSLATED,
    ORIGIN_USER_GENERATED,
    ORIGIN_UPLOADED,
    ORIGIN_EXTRACTED,
    ORIGIN_EMBEDDED,
    ORIGIN_UNATTRIBUTED,
)


def make_owner_scope_key(
    media_type: str,
    arr_instance_id: int | None = None,
    source_id: int | None = None,
) -> str:
    """Deterministic non-null scope key for SQLite and PostgreSQL unique indexes."""
    if media_type == "source":
        return f"source:{int(source_id)}" if source_id is not None else "source:default"
    if arr_instance_id is not None:
        return f"arr:{int(arr_instance_id)}"
    return "arr:default"


def _norm_path_key(path: str | None) -> str:
    if not isinstance(path, str) or not path:
        return ""
    return os.path.normcase(os.path.normpath(path))


def _parse_language_raw(raw: str) -> tuple[str, bool, bool]:
    parts = [p.strip() for p in str(raw or "").split(":") if p.strip()]
    base = parts[0].lower() if parts else "und"
    mods = {p.lower() for p in parts[1:]}
    return base, "hi" in mods, "forced" in mods


def _format_from_path(path: str) -> str | None:
    _, ext = os.path.splitext(path)
    ext = ext.lstrip(".").strip().lower()
    return ext or None


def _parse_subtitles_list(raw: str | None) -> list[list[Any]]:
    if not raw:
        return []
    try:
        parsed = ast.literal_eval(raw)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return []
    if not isinstance(parsed, list):
        return []
    return [list(item) for item in parsed if isinstance(item, (list, tuple)) and item]


def classify_inventory_origin(
    *,
    is_embedded: bool,
    history_row: Any | None,
) -> tuple[
    str, str | None, str | None, int | None, int | None, int | None, datetime | None
]:
    """Classify one live subtitle using its latest file-replacing history row.

    Returns ``(origin, provider, subs_id, action, score, score_out_of, downloaded_at)``.
    A latest history row with ``action == 0`` (deleted) breaks stale provenance,
    returning ``ORIGIN_UNATTRIBUTED`` with ``provider=None`` and ``subs_id=None``.
    """
    if is_embedded:
        return ORIGIN_EMBEDDED, None, None, None, None, None, None

    if history_row is None:
        return ORIGIN_UNATTRIBUTED, None, None, None, None, None, None

    action = getattr(history_row, "action", None)
    if action == 0:
        return ORIGIN_UNATTRIBUTED, None, None, 0, None, None, None

    provider = getattr(history_row, "provider", None)
    provider_clean = (
        provider.strip() if isinstance(provider, str) and provider.strip() else None
    )
    provider_lower = provider_clean.lower() if provider_clean else None
    subs_id = getattr(history_row, "subs_id", None)
    subs_id_str = str(subs_id) if subs_id is not None and str(subs_id) != "" else None
    score = getattr(history_row, "score", None)
    score_out_of = getattr(history_row, "score_out_of", None)
    downloaded_at = getattr(history_row, "timestamp", None)
    ai_flag = getattr(history_row, "ai_translated", None)
    mt_flag = getattr(history_row, "machine_translated", None)

    if action == 4:
        return (
            ORIGIN_UPLOADED,
            provider_clean,
            None,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    if action == 8:
        return (
            ORIGIN_EXTRACTED,
            provider_clean,
            None,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    if is_user_owned_translation(action=action, provider=provider_lower):
        origin = (
            ORIGIN_USER_GENERATED
            if provider_lower == "whisperai"
            else ORIGIN_USER_TRANSLATED
        )
        return (
            origin,
            provider_clean,
            None,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    if is_third_party_machine_translated_row(
        action=action, provider=provider_lower, machine_translated=mt_flag
    ):
        return (
            ORIGIN_THIRD_PARTY_MT,
            provider_clean,
            subs_id_str,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    if (
        action in PROVIDER_HISTORY_ACTIONS
        and provider_lower == "subtitlecat"
        and mt_flag is None
    ):
        # Pre-v2.9.0 SubtitleCat downloads before machine_translated was stored.
        return (
            ORIGIN_LEGACY_SUBTITLECAT,
            provider_clean,
            subs_id_str,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    if is_third_party_ai_translated_row(
        action=action,
        provider=provider_lower,
        ai_translated=ai_flag,
        machine_translated=mt_flag,
    ):
        return (
            ORIGIN_THIRD_PARTY_AI,
            provider_clean,
            subs_id_str,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    if action in PROVIDER_HISTORY_ACTIONS:
        return (
            ORIGIN_PROVIDER_HUMAN,
            provider_clean,
            subs_id_str,
            action,
            score,
            score_out_of,
            downloaded_at,
        )
    return (
        ORIGIN_UNATTRIBUTED,
        provider_clean,
        None,
        action,
        score,
        score_out_of,
        downloaded_at,
    )


def _latest_history_by_path(rows) -> dict[str, Any]:
    """Build ``norm_path -> latest file-replacing history row`` (rows ordered newest first)."""
    latest: dict[str, Any] = {}
    for row in rows:
        raw_path = getattr(row, "subtitles_path", None)
        key = _norm_path_key(raw_path)
        if not key or key in latest:
            continue
        latest[key] = row
    return latest


def _rows_for_media_item(
    *,
    media_type: str,
    media_id: int,
    upstream_id: int | None,
    series_id: int | None,
    arr_instance_id: int | None,
    source_id: int | None,
    media_title: str,
    secondary_title: str | None,
    video_path: str | None,
    subtitles_raw: str | None,
    history_by_path: dict[str, Any],
    now: datetime,
) -> list[dict[str, Any]]:
    scope = make_owner_scope_key(
        media_type, arr_instance_id=arr_instance_id, source_id=source_id
    )
    entries = _parse_subtitles_list(subtitles_raw)
    out: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    embedded_counter = 0

    for entry in entries:
        lang_raw = str(entry[0])
        base_lang, hi, forced = _parse_language_raw(lang_raw)
        path_val = entry[1] if len(entry) > 1 else None
        is_embedded = not (isinstance(path_val, str) and bool(path_val))

        if is_embedded:
            raw_idx = entry[5] if len(entry) >= 6 else None
            stream_idx = (
                raw_idx
                if isinstance(raw_idx, int)
                and not isinstance(raw_idx, bool)
                and raw_idx >= 0
                else None
            )
            idx_token = stream_idx if stream_idx is not None else embedded_counter
            embedded_counter += 1
            sub_path = f"embedded:{lang_raw}:{idx_token}"
            codec = entry_codec(entry)
            filename = f"Embedded ({codec.upper()})" if codec else "Embedded track"
            fmt = codec
            file_size = None
            hist = None
        else:
            sub_path = str(path_val)
            filename = os.path.basename(sub_path) or sub_path
            fmt = _format_from_path(sub_path)
            raw_size = entry[2] if len(entry) > 2 else None
            file_size = (
                int(raw_size)
                if isinstance(raw_size, int)
                and not isinstance(raw_size, bool)
                and raw_size >= 0
                else None
            )
            hist = history_by_path.get(_norm_path_key(sub_path))

        if sub_path in seen_paths:
            continue
        seen_paths.add(sub_path)

        (
            origin,
            provider,
            subs_id,
            action,
            score,
            score_out_of,
            downloaded_at,
        ) = classify_inventory_origin(is_embedded=is_embedded, history_row=hist)

        out.append(
            {
                "media_type": media_type,
                "media_id": int(media_id),
                "upstream_id": int(upstream_id) if upstream_id is not None else None,
                "series_id": int(series_id) if series_id is not None else None,
                "arr_instance_id": (
                    int(arr_instance_id) if arr_instance_id is not None else None
                ),
                "source_id": int(source_id) if source_id is not None else None,
                "owner_scope_key": scope,
                "media_title": media_title or "",
                "secondary_title": secondary_title,
                "video_path": video_path,
                "subtitles_path": sub_path,
                "filename": filename,
                "language": base_lang,
                "language_raw": lang_raw,
                "hi": hi,
                "forced": forced,
                "is_embedded": is_embedded,
                "format": fmt,
                "file_size": file_size,
                "provider": provider,
                "subs_id": subs_id,
                "history_action": action,
                "origin": origin,
                "score": score,
                "score_out_of": score_out_of,
                "downloaded_at": downloaded_at,
                "updated_at": now,
            }
        )
    return out


def _dialect_name(db) -> str:
    """Resolve the SQLAlchemy dialect name from either a Session or a Connection."""
    bind = db.get_bind() if hasattr(db, "get_bind") else db
    return bind.dialect.name


def _upsert_inventory_rows(session, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    dialect = _dialect_name(session)
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

    update_cols = [
        "upstream_id",
        "series_id",
        "arr_instance_id",
        "source_id",
        "media_title",
        "secondary_title",
        "video_path",
        "filename",
        "language",
        "language_raw",
        "hi",
        "forced",
        "is_embedded",
        "format",
        "file_size",
        "provider",
        "subs_id",
        "history_action",
        "origin",
        "score",
        "score_out_of",
        "downloaded_at",
        "updated_at",
    ]
    chunk_size = 200
    for start in range(0, len(rows), chunk_size):
        batch = rows[start : start + chunk_size]
        stmt = dialect_insert(TableSubtitleInventory).values(batch)
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                "media_type",
                "media_id",
                "owner_scope_key",
                "subtitles_path",
            ],
            set_={col: getattr(stmt.excluded, col) for col in update_cols},
        )
        session.execute(stmt)


def _replace_item_inventory(
    session,
    media_type: str,
    media_id: int,
    scope: str,
    rows: list[dict[str, Any]],
) -> int:
    _upsert_inventory_rows(session, rows)
    live_paths = [r["subtitles_path"] for r in rows]
    stale_cond = [
        TableSubtitleInventory.media_type == media_type,
        TableSubtitleInventory.media_id == int(media_id),
        TableSubtitleInventory.owner_scope_key == scope,
    ]
    if live_paths:
        stale_cond.append(TableSubtitleInventory.subtitles_path.notin_(live_paths))
    session.execute(delete(TableSubtitleInventory).where(*stale_cond))
    return len(rows)


def sync_item_inventory(
    media_type: str,
    media_id: int,
    *,
    session=None,
) -> int:
    """Incrementally project one media item's live subtitles into ``table_subtitle_inventory``.

    Performs zero disk I/O (reads only DB tables). Safe to call from indexers,
    history writers, and deletion handlers.
    """
    if media_type not in VALID_MEDIA_TYPES:
        return 0
    db = database if session is None else session
    now = datetime.now()

    if media_type == "movie":
        row = db.execute(
            select(
                TableMovies.id,
                TableMovies.radarrId,
                TableMovies.arr_instance_id,
                TableMovies.title,
                TableMovies.path,
                TableMovies.subtitles,
            ).where(TableMovies.id == int(media_id))
        ).first()
        if row is None:
            db.execute(
                delete(TableSubtitleInventory).where(
                    TableSubtitleInventory.media_type == "movie",
                    TableSubtitleInventory.media_id == int(media_id),
                )
            )
            return 0
        hist_rows = db.execute(
            select(
                TableHistoryMovie.subtitles_path,
                TableHistoryMovie.action,
                TableHistoryMovie.provider,
                TableHistoryMovie.subs_id,
                TableHistoryMovie.ai_translated,
                TableHistoryMovie.machine_translated,
                TableHistoryMovie.score,
                TableHistoryMovie.score_out_of,
                TableHistoryMovie.timestamp,
            )
            .where(
                TableHistoryMovie.radarrId == row.radarrId,
                TableHistoryMovie.arr_instance_id.is_not_distinct_from(
                    row.arr_instance_id
                ),
                TableHistoryMovie.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
                TableHistoryMovie.subtitles_path.is_not(None),
            )
            .order_by(TableHistoryMovie.timestamp.desc(), TableHistoryMovie.id.desc())
        ).all()
        scope = make_owner_scope_key("movie", arr_instance_id=row.arr_instance_id)
        projected = _rows_for_media_item(
            media_type="movie",
            media_id=row.id,
            upstream_id=row.radarrId,
            series_id=None,
            arr_instance_id=row.arr_instance_id,
            source_id=None,
            media_title=row.title or "",
            secondary_title=None,
            video_path=row.path,
            subtitles_raw=row.subtitles,
            history_by_path=_latest_history_by_path(hist_rows),
            now=now,
        )
        return _replace_item_inventory(db, "movie", row.id, scope, projected)

    if media_type == "episode":
        row = db.execute(
            select(
                TableEpisodes.id,
                TableEpisodes.series_id.label("ep_series_id"),
                TableEpisodes.sonarrEpisodeId,
                TableEpisodes.sonarrSeriesId,
                TableEpisodes.arr_instance_id,
                TableEpisodes.season,
                TableEpisodes.episode,
                TableEpisodes.title.label("episode_title"),
                TableEpisodes.path,
                TableEpisodes.subtitles,
                TableShows.id.label("local_series_id"),
                TableShows.title.label("series_title"),
            )
            .outerjoin(
                TableShows,
                and_(
                    TableEpisodes.sonarrSeriesId == TableShows.sonarrSeriesId,
                    TableEpisodes.arr_instance_id.is_not_distinct_from(
                        TableShows.arr_instance_id
                    ),
                ),
            )
            .where(TableEpisodes.id == int(media_id))
        ).first()
        if row is None:
            db.execute(
                delete(TableSubtitleInventory).where(
                    TableSubtitleInventory.media_type == "episode",
                    TableSubtitleInventory.media_id == int(media_id),
                )
            )
            return 0
        hist_rows = db.execute(
            select(
                TableHistory.subtitles_path,
                TableHistory.action,
                TableHistory.provider,
                TableHistory.subs_id,
                TableHistory.ai_translated,
                TableHistory.machine_translated,
                TableHistory.score,
                TableHistory.score_out_of,
                TableHistory.timestamp,
            )
            .where(
                TableHistory.sonarrEpisodeId == row.sonarrEpisodeId,
                TableHistory.arr_instance_id.is_not_distinct_from(row.arr_instance_id),
                TableHistory.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
                TableHistory.subtitles_path.is_not(None),
            )
            .order_by(TableHistory.timestamp.desc(), TableHistory.id.desc())
        ).all()
        ep_tag = (
            f"S{int(row.season):02d}E{int(row.episode):02d}"
            if row.season is not None and row.episode is not None
            else ""
        )
        secondary = " ".join(p for p in (ep_tag, row.episode_title or "") if p) or None
        scope = make_owner_scope_key("episode", arr_instance_id=row.arr_instance_id)
        projected = _rows_for_media_item(
            media_type="episode",
            media_id=row.id,
            upstream_id=row.sonarrEpisodeId,
            series_id=row.local_series_id
            if row.local_series_id is not None
            else row.ep_series_id,
            arr_instance_id=row.arr_instance_id,
            source_id=None,
            media_title=row.series_title or row.episode_title or "",
            secondary_title=secondary,
            video_path=row.path,
            subtitles_raw=row.subtitles,
            history_by_path=_latest_history_by_path(hist_rows),
            now=now,
        )
        return _replace_item_inventory(db, "episode", row.id, scope, projected)

    if media_type == "sports":
        row = db.execute(
            select(
                TableSportsEvents.id,
                TableSportsEvents.sportarrEventId,
                TableSportsEvents.league_id,
                TableSportsEvents.arr_instance_id,
                TableSportsEvents.title,
                TableSportsEvents.path,
                TableSportsEvents.subtitles,
                TableSportsLeagues.title.label("league_title"),
            )
            .outerjoin(
                TableSportsLeagues,
                TableSportsEvents.league_id == TableSportsLeagues.id,
            )
            .where(TableSportsEvents.id == int(media_id))
        ).first()
        if row is None:
            db.execute(
                delete(TableSubtitleInventory).where(
                    TableSubtitleInventory.media_type == "sports",
                    TableSubtitleInventory.media_id == int(media_id),
                )
            )
            return 0
        hist_rows = db.execute(
            select(
                TableHistorySports.subtitles_path,
                TableHistorySports.action,
                TableHistorySports.provider,
                TableHistorySports.subs_id,
                TableHistorySports.ai_translated,
                TableHistorySports.machine_translated,
                TableHistorySports.score,
                TableHistorySports.score_out_of,
                TableHistorySports.timestamp,
            )
            .where(
                TableHistorySports.event_id == row.id,
                TableHistorySports.arr_instance_id == row.arr_instance_id,
                TableHistorySports.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
                TableHistorySports.subtitles_path.is_not(None),
            )
            .order_by(TableHistorySports.timestamp.desc(), TableHistorySports.id.desc())
        ).all()
        scope = make_owner_scope_key("sports", arr_instance_id=row.arr_instance_id)
        projected = _rows_for_media_item(
            media_type="sports",
            media_id=row.id,
            upstream_id=row.sportarrEventId,
            series_id=row.league_id,
            arr_instance_id=row.arr_instance_id,
            source_id=None,
            media_title=row.title or "",
            secondary_title=row.league_title,
            video_path=row.path,
            subtitles_raw=row.subtitles,
            history_by_path=_latest_history_by_path(hist_rows),
            now=now,
        )
        return _replace_item_inventory(db, "sports", row.id, scope, projected)

    # media_type == "source"
    row = db.execute(
        select(
            TableSourceItems.id,
            TableSourceItems.source_id,
            TableSourceItems.group_id,
            TableSourceItems.title,
            TableSourceItems.path,
            TableSourceItems.subtitles,
        ).where(TableSourceItems.id == int(media_id))
    ).first()
    if row is None:
        db.execute(
            delete(TableSubtitleInventory).where(
                TableSubtitleInventory.media_type == "source",
                TableSubtitleInventory.media_id == int(media_id),
            )
        )
        return 0
    hist_rows = db.execute(
        select(
            TableSourceHistory.subtitles_path,
            TableSourceHistory.action,
            TableSourceHistory.provider,
            TableSourceHistory.subs_id,
            TableSourceHistory.ai_translated,
            TableSourceHistory.machine_translated,
            TableSourceHistory.score,
            TableSourceHistory.score_out_of,
            TableSourceHistory.timestamp,
        )
        .where(
            TableSourceHistory.item_id == row.id,
            TableSourceHistory.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
            TableSourceHistory.subtitles_path.is_not(None),
        )
        .order_by(TableSourceHistory.timestamp.desc(), TableSourceHistory.id.desc())
    ).all()
    scope = make_owner_scope_key("source", source_id=row.source_id)
    projected = _rows_for_media_item(
        media_type="source",
        media_id=row.id,
        upstream_id=None,
        series_id=row.group_id,
        arr_instance_id=None,
        source_id=row.source_id,
        media_title=row.title or os.path.basename(row.path or "") or "",
        secondary_title=None,
        video_path=row.path,
        subtitles_raw=row.subtitles,
        history_by_path=_latest_history_by_path(hist_rows),
        now=now,
    )
    return _replace_item_inventory(db, "source", row.id, scope, projected)


def safe_sync_item_inventory(
    media_type: str, media_id: int | None, *, session=None
) -> None:
    """Best-effort incremental sync hook that never raises into callers."""
    if media_id is None:
        return
    try:
        sync_item_inventory(media_type, int(media_id), session=session)
    except Exception:
        logger.debug(
            "Best-effort subtitle inventory sync failed for %s %s",
            media_type,
            media_id,
            exc_info=True,
        )


def rebuild_subtitle_inventory(*, session=None) -> int:
    """Full DB-only rebuild of ``table_subtitle_inventory`` across all 4 domains.

    Preserves ``table_subtitle_trust`` and ``table_subtitle_scan_cache`` and
    performs zero ``os.stat()`` or filesystem reads.
    """
    db = database if session is None else session
    now = datetime.now()
    all_rows: list[dict[str, Any]] = []

    # 1. Movies
    movie_hist: dict[tuple[Any, int], dict[str, Any]] = {}
    for h in db.execute(
        select(
            TableHistoryMovie.arr_instance_id,
            TableHistoryMovie.radarrId,
            TableHistoryMovie.subtitles_path,
            TableHistoryMovie.action,
            TableHistoryMovie.provider,
            TableHistoryMovie.subs_id,
            TableHistoryMovie.ai_translated,
            TableHistoryMovie.machine_translated,
            TableHistoryMovie.score,
            TableHistoryMovie.score_out_of,
            TableHistoryMovie.timestamp,
        )
        .where(
            TableHistoryMovie.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
            TableHistoryMovie.subtitles_path.is_not(None),
        )
        .order_by(TableHistoryMovie.timestamp.desc(), TableHistoryMovie.id.desc())
    ).all():
        key = (h.arr_instance_id, h.radarrId)
        bucket = movie_hist.setdefault(key, {})
        pkey = _norm_path_key(h.subtitles_path)
        if pkey and pkey not in bucket:
            bucket[pkey] = h

    for m in db.execute(
        select(
            TableMovies.id,
            TableMovies.radarrId,
            TableMovies.arr_instance_id,
            TableMovies.title,
            TableMovies.path,
            TableMovies.subtitles,
        ).where(TableMovies.subtitles.is_not(None), TableMovies.subtitles != "[]")
    ).all():
        all_rows.extend(
            _rows_for_media_item(
                media_type="movie",
                media_id=m.id,
                upstream_id=m.radarrId,
                series_id=None,
                arr_instance_id=m.arr_instance_id,
                source_id=None,
                media_title=m.title or "",
                secondary_title=None,
                video_path=m.path,
                subtitles_raw=m.subtitles,
                history_by_path=movie_hist.get((m.arr_instance_id, m.radarrId), {}),
                now=now,
            )
        )

    # 2. Episodes
    ep_hist: dict[tuple[Any, int], dict[str, Any]] = {}
    for h in db.execute(
        select(
            TableHistory.arr_instance_id,
            TableHistory.sonarrEpisodeId,
            TableHistory.subtitles_path,
            TableHistory.action,
            TableHistory.provider,
            TableHistory.subs_id,
            TableHistory.ai_translated,
            TableHistory.machine_translated,
            TableHistory.score,
            TableHistory.score_out_of,
            TableHistory.timestamp,
        )
        .where(
            TableHistory.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
            TableHistory.subtitles_path.is_not(None),
        )
        .order_by(TableHistory.timestamp.desc(), TableHistory.id.desc())
    ).all():
        key = (h.arr_instance_id, h.sonarrEpisodeId)
        bucket = ep_hist.setdefault(key, {})
        pkey = _norm_path_key(h.subtitles_path)
        if pkey and pkey not in bucket:
            bucket[pkey] = h

    show_info = {
        (s.arr_instance_id, s.sonarrSeriesId): (s.id, s.title)
        for s in db.execute(
            select(
                TableShows.id,
                TableShows.arr_instance_id,
                TableShows.sonarrSeriesId,
                TableShows.title,
            )
        ).all()
    }
    for ep in db.execute(
        select(
            TableEpisodes.id,
            TableEpisodes.series_id,
            TableEpisodes.sonarrEpisodeId,
            TableEpisodes.sonarrSeriesId,
            TableEpisodes.arr_instance_id,
            TableEpisodes.season,
            TableEpisodes.episode,
            TableEpisodes.title,
            TableEpisodes.path,
            TableEpisodes.subtitles,
        ).where(TableEpisodes.subtitles.is_not(None), TableEpisodes.subtitles != "[]")
    ).all():
        ep_tag = (
            f"S{int(ep.season):02d}E{int(ep.episode):02d}"
            if ep.season is not None and ep.episode is not None
            else ""
        )
        secondary = " ".join(p for p in (ep_tag, ep.title or "") if p) or None
        show_entry = show_info.get((ep.arr_instance_id, ep.sonarrSeriesId))
        local_series_id = show_entry[0] if show_entry is not None else ep.series_id
        series_title = show_entry[1] if show_entry is not None else (ep.title or "")
        all_rows.extend(
            _rows_for_media_item(
                media_type="episode",
                media_id=ep.id,
                upstream_id=ep.sonarrEpisodeId,
                series_id=local_series_id,
                arr_instance_id=ep.arr_instance_id,
                source_id=None,
                media_title=series_title,
                secondary_title=secondary,
                video_path=ep.path,
                subtitles_raw=ep.subtitles,
                history_by_path=ep_hist.get(
                    (ep.arr_instance_id, ep.sonarrEpisodeId), {}
                ),
                now=now,
            )
        )

    # 3. Sports
    sports_hist: dict[tuple[Any, int], dict[str, Any]] = {}
    for h in db.execute(
        select(
            TableHistorySports.arr_instance_id,
            TableHistorySports.event_id,
            TableHistorySports.subtitles_path,
            TableHistorySports.action,
            TableHistorySports.provider,
            TableHistorySports.subs_id,
            TableHistorySports.ai_translated,
            TableHistorySports.machine_translated,
            TableHistorySports.score,
            TableHistorySports.score_out_of,
            TableHistorySports.timestamp,
        )
        .where(
            TableHistorySports.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
            TableHistorySports.subtitles_path.is_not(None),
        )
        .order_by(TableHistorySports.timestamp.desc(), TableHistorySports.id.desc())
    ).all():
        key = (h.arr_instance_id, h.event_id)
        bucket = sports_hist.setdefault(key, {})
        pkey = _norm_path_key(h.subtitles_path)
        if pkey and pkey not in bucket:
            bucket[pkey] = h

    league_titles = {
        lg.id: lg.title
        for lg in db.execute(
            select(TableSportsLeagues.id, TableSportsLeagues.title)
        ).all()
    }
    for ev in db.execute(
        select(
            TableSportsEvents.id,
            TableSportsEvents.sportarrEventId,
            TableSportsEvents.league_id,
            TableSportsEvents.arr_instance_id,
            TableSportsEvents.title,
            TableSportsEvents.path,
            TableSportsEvents.subtitles,
        ).where(
            TableSportsEvents.subtitles.is_not(None),
            TableSportsEvents.subtitles != "[]",
        )
    ).all():
        all_rows.extend(
            _rows_for_media_item(
                media_type="sports",
                media_id=ev.id,
                upstream_id=ev.sportarrEventId,
                series_id=ev.league_id,
                arr_instance_id=ev.arr_instance_id,
                source_id=None,
                media_title=ev.title or "",
                secondary_title=league_titles.get(ev.league_id),
                video_path=ev.path,
                subtitles_raw=ev.subtitles,
                history_by_path=sports_hist.get((ev.arr_instance_id, ev.id), {}),
                now=now,
            )
        )

    # 4. Media Sources
    source_hist: dict[int, dict[str, Any]] = {}
    for h in db.execute(
        select(
            TableSourceHistory.item_id,
            TableSourceHistory.subtitles_path,
            TableSourceHistory.action,
            TableSourceHistory.provider,
            TableSourceHistory.subs_id,
            TableSourceHistory.ai_translated,
            TableSourceHistory.machine_translated,
            TableSourceHistory.score,
            TableSourceHistory.score_out_of,
            TableSourceHistory.timestamp,
        )
        .where(
            TableSourceHistory.action.in_(FILE_REPLACING_HISTORY_ACTIONS),
            TableSourceHistory.subtitles_path.is_not(None),
        )
        .order_by(TableSourceHistory.timestamp.desc(), TableSourceHistory.id.desc())
    ).all():
        bucket = source_hist.setdefault(h.item_id, {})
        pkey = _norm_path_key(h.subtitles_path)
        if pkey and pkey not in bucket:
            bucket[pkey] = h

    for item in db.execute(
        select(
            TableSourceItems.id,
            TableSourceItems.source_id,
            TableSourceItems.group_id,
            TableSourceItems.title,
            TableSourceItems.path,
            TableSourceItems.subtitles,
        ).where(
            TableSourceItems.subtitles.is_not(None), TableSourceItems.subtitles != "[]"
        )
    ).all():
        all_rows.extend(
            _rows_for_media_item(
                media_type="source",
                media_id=item.id,
                upstream_id=None,
                series_id=item.group_id,
                arr_instance_id=None,
                source_id=item.source_id,
                media_title=item.title or os.path.basename(item.path or "") or "",
                secondary_title=None,
                video_path=item.path,
                subtitles_raw=item.subtitles,
                history_by_path=source_hist.get(item.id, {}),
                now=now,
            )
        )

    _upsert_inventory_rows(db, all_rows)
    live_keys = {
        (r["media_type"], r["media_id"], r["owner_scope_key"], r["subtitles_path"])
        for r in all_rows
    }
    existing = db.execute(
        select(
            TableSubtitleInventory.id,
            TableSubtitleInventory.media_type,
            TableSubtitleInventory.media_id,
            TableSubtitleInventory.owner_scope_key,
            TableSubtitleInventory.subtitles_path,
        )
    ).all()
    stale_ids = [
        row.id
        for row in existing
        if (row.media_type, row.media_id, row.owner_scope_key, row.subtitles_path)
        not in live_keys
    ]
    for start in range(0, len(stale_ids), 500):
        batch_ids = stale_ids[start : start + 500]
        db.execute(
            delete(TableSubtitleInventory).where(
                TableSubtitleInventory.id.in_(batch_ids)
            )
        )
    return len(all_rows)


def _csv_values(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = []
        for item in raw:
            items.extend(_csv_values(item))
        return items
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _trusted_exists(t=TableSubtitleInventory):
    return (
        select(TableSubtitleTrust.id)
        .where(
            TableSubtitleTrust.media_type == t.media_type,
            TableSubtitleTrust.media_id == t.media_id,
            TableSubtitleTrust.owner_scope_key == t.owner_scope_key,
            TableSubtitleTrust.subtitles_path == t.subtitles_path,
        )
        .exists()
    )


def build_inventory_filters(params: dict[str, Any]) -> list[Any]:
    """Translate API query/filter parameters into SQLAlchemy WHERE clauses."""
    t = TableSubtitleInventory
    conditions: list[Any] = []

    include_embedded = str(params.get("include_embedded", "false")).lower() in (
        "1",
        "true",
        "yes",
    )
    if not include_embedded:
        conditions.append(t.is_embedded.is_(False))

    search = str(params.get("search") or "").strip()
    if search:
        pattern = f"%{search}%"
        conditions.append(
            or_(
                t.media_title.ilike(pattern),
                t.secondary_title.ilike(pattern),
                t.filename.ilike(pattern),
                t.subtitles_path.ilike(pattern),
            )
        )

    providers = _csv_values(params.get("provider"))
    if providers:
        lowered = [p.lower() for p in providers]
        conditions.append(func.lower(t.provider).in_(lowered))

    origins = _csv_values(params.get("origin"))
    if origins:
        conditions.append(t.origin.in_(origins))

    languages = _csv_values(params.get("language"))
    if languages:
        conditions.append(t.language.in_([lang.lower() for lang in languages]))

    media_types = _csv_values(params.get("media_type"))
    if media_types:
        conditions.append(t.media_type.in_(media_types))

    scopes = _csv_values(params.get("owner_scope_key"))
    if scopes:
        conditions.append(t.owner_scope_key.in_(scopes))

    formats = _csv_values(params.get("format"))
    if formats:
        conditions.append(func.lower(t.format).in_([f.lower() for f in formats]))

    variant = str(params.get("variant") or "").strip().lower()
    if variant == "normal":
        conditions.append(and_(t.hi.is_(False), t.forced.is_(False)))
    elif variant == "hi":
        conditions.append(t.hi.is_(True))
    elif variant == "forced":
        conditions.append(t.forced.is_(True))

    trusted_filter = str(params.get("trusted") or "").strip().lower()
    if trusted_filter in ("true", "1", "yes"):
        conditions.append(_trusted_exists(t))
    elif trusted_filter in ("false", "0", "no"):
        conditions.append(~_trusted_exists(t))

    scan_status = str(params.get("scan_status") or "").strip().lower()
    if scan_status == "flagged":
        conditions.append(
            select(TableSubtitleScanCache.id)
            .where(
                TableSubtitleScanCache.media_type == t.media_type,
                TableSubtitleScanCache.media_id == t.media_id,
                TableSubtitleScanCache.owner_scope_key == t.owner_scope_key,
                TableSubtitleScanCache.subtitles_path == t.subtitles_path,
                TableSubtitleScanCache.verdict.in_(("flagged", "suspected")),
            )
            .exists()
        )
        if trusted_filter not in ("true", "1", "yes"):
            conditions.append(~_trusted_exists(t))
    elif scan_status == "clean":
        conditions.append(
            select(TableSubtitleScanCache.id)
            .where(
                TableSubtitleScanCache.media_type == t.media_type,
                TableSubtitleScanCache.media_id == t.media_id,
                TableSubtitleScanCache.owner_scope_key == t.owner_scope_key,
                TableSubtitleScanCache.subtitles_path == t.subtitles_path,
                TableSubtitleScanCache.verdict == "clean",
            )
            .exists()
        )
    elif scan_status == "unscanned":
        conditions.append(
            ~select(TableSubtitleScanCache.id)
            .where(
                TableSubtitleScanCache.media_type == t.media_type,
                TableSubtitleScanCache.media_id == t.media_id,
                TableSubtitleScanCache.owner_scope_key == t.owner_scope_key,
                TableSubtitleScanCache.subtitles_path == t.subtitles_path,
            )
            .exists()
        )

    return conditions


def inventory_capabilities() -> dict[str, Any]:
    """Host capabilities reported alongside inventory queries."""
    trash_enabled = bool(getattr(settings.general, "subtitle_trash_enabled", False))
    trash_days = int(
        getattr(settings.general, "subtitle_trash_retention_days", 30) or 30
    )
    block_mt = (
        getattr(settings.general, "block_provider_machine_translated", True) is True
    )

    # Dedicated AI sample quality-check RPC is not yet exposed by translator
    # plugins; report unavailable honestly rather than running regex heuristics.
    ai_available = False
    ai_engine_label = None

    return {
        "trash_enabled": trash_enabled,
        "trash_retention_days": trash_days,
        "ai_check_available": ai_available,
        "ai_engine_label": ai_engine_label,
        "block_provider_mt": block_mt,
    }


def _scan_map_for_rows(session, rows: list[Any]) -> dict[tuple, dict[str, Any]]:
    if not rows:
        return {}
    keys = {
        (r.media_type, r.media_id, r.owner_scope_key, r.subtitles_path) for r in rows
    }
    paths = list({r.subtitles_path for r in rows})
    scan_rows = (
        session.execute(
            select(TableSubtitleScanCache)
            .where(TableSubtitleScanCache.subtitles_path.in_(paths))
            .order_by(
                TableSubtitleScanCache.scanned_at.desc(),
                TableSubtitleScanCache.id.desc(),
            )
        )
        .scalars()
        .all()
    )
    out: dict[tuple, dict[str, Any]] = {}
    for s in scan_rows:
        key = (s.media_type, s.media_id, s.owner_scope_key, s.subtitles_path)
        if key not in keys:
            continue
        # Prefer ai_sample over heuristic if both exist, else newest.
        existing = out.get(key)
        if (
            existing is not None
            and existing["tier"] == "ai_sample"
            and s.tier != "ai_sample"
        ):
            continue
        if existing is None or (
            s.tier == "ai_sample" and existing["tier"] != "ai_sample"
        ):
            signals = []
            samples = []
            try:
                signals = json.loads(s.signals_json) if s.signals_json else []
            except (TypeError, ValueError):
                signals = []
            try:
                samples = json.loads(s.sample_lines_json) if s.sample_lines_json else []
            except (TypeError, ValueError):
                samples = []
            out[key] = {
                "tier": s.tier,
                "verdict": s.verdict,
                "confidence": s.confidence,
                "signals": signals,
                "sample_lines": samples,
                "engine_label": s.engine_label,
                "scanned_at": s.scanned_at.isoformat() if s.scanned_at else None,
            }
    return out


def _trust_set_for_rows(session, rows: list[Any]) -> set[tuple]:
    if not rows:
        return set()
    paths = list({r.subtitles_path for r in rows})
    trusted = session.execute(
        select(
            TableSubtitleTrust.media_type,
            TableSubtitleTrust.media_id,
            TableSubtitleTrust.owner_scope_key,
            TableSubtitleTrust.subtitles_path,
        ).where(TableSubtitleTrust.subtitles_path.in_(paths))
    ).all()
    return {(r[0], r[1], r[2], r[3]) for r in trusted}


def query_subtitle_inventory(
    params: dict[str, Any],
    *,
    session=None,
) -> dict[str, Any]:
    """SQL-filtered, sorted, paginated inventory query + facets + capabilities (zero disk I/O)."""
    db = database if session is None else session
    t = TableSubtitleInventory
    conditions = build_inventory_filters(params)

    start = max(0, int(params.get("start") or 0))
    length = int(params.get("length") or 50)
    length = max(1, min(length, 500))

    sort_col_map = {
        "media_title": t.media_title,
        "filename": t.filename,
        "language": t.language,
        "provider": t.provider,
        "origin": t.origin,
        "format": t.format,
        "score": t.score,
        "downloaded_at": t.downloaded_at,
        "updated_at": t.updated_at,
        "file_size": t.file_size,
    }
    sort_by = str(params.get("sort_by") or "downloaded_at")
    sort_dir = str(params.get("sort_dir") or "desc").lower()
    col = sort_col_map.get(sort_by, t.downloaded_at)
    order_expr = (
        col.asc().nulls_last() if sort_dir == "asc" else col.desc().nulls_last()
    )

    total = db.execute(select(func.count(t.id)).where(*conditions)).scalar() or 0

    rows: list[Any] = list(
        db.execute(
            select(t)
            .where(*conditions)
            .order_by(order_expr, t.id.desc())
            .offset(start)
            .limit(length)
        )
        .scalars()
        .all()
    )

    trusted_keys = _trust_set_for_rows(db, rows)
    scan_map = _scan_map_for_rows(db, rows)

    data = []
    for row in rows:
        key = (row.media_type, row.media_id, row.owner_scope_key, row.subtitles_path)
        scan = scan_map.get(key)
        data.append(
            {
                "id": row.id,
                "media_type": row.media_type,
                "media_id": row.media_id,
                "upstream_id": row.upstream_id,
                "series_id": row.series_id,
                "arr_instance_id": row.arr_instance_id,
                "source_id": row.source_id,
                "owner_scope_key": row.owner_scope_key,
                "media_title": row.media_title,
                "secondary_title": row.secondary_title,
                "video_path": row.video_path,
                "subtitles_path": row.subtitles_path,
                "filename": row.filename,
                "language": row.language,
                "language_raw": row.language_raw,
                "hi": bool(row.hi),
                "forced": bool(row.forced),
                "is_embedded": bool(row.is_embedded),
                "format": row.format,
                "file_size": row.file_size,
                "provider": row.provider,
                "subs_id": row.subs_id,
                "history_action": row.history_action,
                "origin": row.origin,
                "score": row.score,
                "score_out_of": row.score_out_of,
                "downloaded_at": (
                    row.downloaded_at.isoformat() if row.downloaded_at else None
                ),
                "trusted": key in trusted_keys,
                "scan": scan,
            }
        )

    # Facets respect include_embedded so quick counts match the active view mode.
    include_embedded = str(params.get("include_embedded", "false")).lower() in (
        "1",
        "true",
        "yes",
    )
    base_cond = [] if include_embedded else [t.is_embedded.is_(False)]

    provider_facets = {
        (p or ""): int(cnt)
        for p, cnt in db.execute(
            select(t.provider, func.count(t.id))
            .where(*base_cond, t.provider.is_not(None))
            .group_by(t.provider)
        ).all()
        if p
    }
    origin_facets = {
        o: int(cnt)
        for o, cnt in db.execute(
            select(t.origin, func.count(t.id)).where(*base_cond).group_by(t.origin)
        ).all()
    }
    language_facets = {
        lang: int(cnt)
        for lang, cnt in db.execute(
            select(t.language, func.count(t.id)).where(*base_cond).group_by(t.language)
        ).all()
    }
    format_facets = {
        fmt: int(cnt)
        for fmt, cnt in db.execute(
            select(t.format, func.count(t.id))
            .where(*base_cond, t.format.is_not(None))
            .group_by(t.format)
        ).all()
        if fmt
    }

    scan_flagged_count = (
        db.execute(
            select(func.count(t.id)).where(
                *base_cond,
                ~_trusted_exists(t),
                select(TableSubtitleScanCache.id)
                .where(
                    TableSubtitleScanCache.media_type == t.media_type,
                    TableSubtitleScanCache.media_id == t.media_id,
                    TableSubtitleScanCache.owner_scope_key == t.owner_scope_key,
                    TableSubtitleScanCache.subtitles_path == t.subtitles_path,
                    TableSubtitleScanCache.verdict.in_(("flagged", "suspected")),
                )
                .exists(),
            )
        ).scalar()
        or 0
    )

    all_count = sum(origin_facets.values())
    subtitlecat_count = sum(
        cnt for p, cnt in provider_facets.items() if p.lower() == "subtitlecat"
    )
    quick_counts = {
        "all": all_count,
        "subtitlecat": subtitlecat_count,
        "third_party_mt": origin_facets.get(ORIGIN_THIRD_PARTY_MT, 0)
        + origin_facets.get(ORIGIN_LEGACY_SUBTITLECAT, 0),
        "unattributed": origin_facets.get(ORIGIN_UNATTRIBUTED, 0),
        "user_translated": origin_facets.get(ORIGIN_USER_TRANSLATED, 0),
        "scan_flagged": int(scan_flagged_count),
    }

    return {
        "data": data,
        "total": int(total),
        "facets": {
            "providers": provider_facets,
            "origins": origin_facets,
            "languages": language_facets,
            "formats": format_facets,
            "quick_counts": quick_counts,
        },
        "capabilities": inventory_capabilities(),
    }


def set_subtitle_trust(
    rows: list[TableSubtitleInventory],
    *,
    trusted: bool,
    note: str | None = None,
    session=None,
) -> int:
    """Mark or unmark durable trust for inventory rows."""
    if not rows:
        return 0
    db = database if session is None else session
    now = datetime.now()
    count = 0
    if trusted:
        dialect = _dialect_name(db)
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as dialect_insert
        else:
            from sqlalchemy.dialects.sqlite import insert as dialect_insert

        for row in rows:
            stmt = (
                dialect_insert(TableSubtitleTrust)
                .values(
                    media_type=row.media_type,
                    media_id=row.media_id,
                    owner_scope_key=row.owner_scope_key,
                    subtitles_path=row.subtitles_path,
                    note=note,
                    trusted_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[
                        "media_type",
                        "media_id",
                        "owner_scope_key",
                        "subtitles_path",
                    ],
                    set_={"note": note, "trusted_at": now},
                )
            )
            db.execute(stmt)
            count += 1
    else:
        for row in rows:
            res = db.execute(
                delete(TableSubtitleTrust).where(
                    TableSubtitleTrust.media_type == row.media_type,
                    TableSubtitleTrust.media_id == row.media_id,
                    TableSubtitleTrust.owner_scope_key == row.owner_scope_key,
                    TableSubtitleTrust.subtitles_path == row.subtitles_path,
                )
            )
            count += int(getattr(res, "rowcount", 0) or 0)
    return count
