# coding=utf-8
"""Provisional AI subtitle tracking, pinning, and human-only upgrade guards."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import and_, delete, or_, select, update

from app.config import settings
from app.database import (
    TableEpisodes,
    TableMovies,
    TableProvisionalSubtitles,
    TableSportsEvents,
    database,
    get_profiles_list,
)
from arr_instances.resolution import scoped
from subtitles.translation_origin import (
    GENERATED_SUBTITLE_PROVIDERS,
    is_third_party_ai_translated,
    is_third_party_machine_translated,
)

VALID_PROVISIONAL_MEDIA_TYPES = frozenset({"episode", "movie", "sports", "source"})
DEFAULT_PROVISIONAL_MAX_AGE_DAYS = 30
MAX_PROVISIONAL_MAX_AGE_DAYS = 365


def utcnow_naive() -> datetime:
    """Return current UTC timestamp as naive datetime matching Bazarr DB columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def normalize_arr_instance_id(arr_instance_id: int | None) -> int:
    """Store NULL arr_instance_id as 0 so unique indexes behave identically on SQLite/PG."""
    if arr_instance_id is None:
        return 0
    return int(arr_instance_id)


def canonical_language_key(
    language: str, *, hi: bool = False, forced: bool = False
) -> str:
    """Return canonical language key (``en``, ``en:hi``, ``en:forced``)."""
    raw = str(language or "").strip()
    if not raw:
        return ""
    if ":" in raw:
        return raw
    if forced:
        return f"{raw}:forced"
    if hi:
        return f"{raw}:hi"
    return raw


def provisional_max_age_days() -> int:
    """Return bounded provisional auto-upgrade window in days (1..365)."""
    raw = getattr(settings.general, "provisional_ai_max_age_days", None)
    try:
        days = int(raw) if raw is not None else DEFAULT_PROVISIONAL_MAX_AGE_DAYS
    except (TypeError, ValueError):
        days = DEFAULT_PROVISIONAL_MAX_AGE_DAYS
    return max(1, min(MAX_PROVISIONAL_MAX_AGE_DAYS, days))


def is_provisional_enabled_for_profile(profile_id: int | None) -> bool:
    """Return True if provisional AI tracking is opted in globally or on *profile_id*."""
    if getattr(settings.general, "provisional_ai_enabled", False) is True:
        return True
    if profile_id is None:
        return False
    try:
        profile = get_profiles_list(profile_id=profile_id)
    except Exception:
        return False
    return bool(isinstance(profile, dict) and profile.get("provisional_ai_upgrade"))


def _is_generated_provider_name(provider_name: Any) -> bool:
    if not isinstance(provider_name, str) or not provider_name.strip():
        return False
    normalized = provider_name.strip().lower()
    if normalized in GENERATED_SUBTITLE_PROVIDERS:
        return True
    try:
        from provider_hub.traits import is_fallback_provider

        return bool(is_fallback_provider(normalized))
    except Exception:
        return False


def provisional_human_only_candidate_guard(
    subtitle: Any, *, downloaded: bool = True
) -> str | None:
    """Reject generated, AI-translated, and machine-translated candidates for provisional upgrades.

    Enforced strictly regardless of global ``block_provider_machine_translated`` so
    a provisional AI subtitle can never trigger an infinite translate/replace loop.
    """
    if subtitle is None:
        return None
    provider_name = getattr(subtitle, "provider_name", None)
    if _is_generated_provider_name(provider_name):
        return "provisional_generated_provider_rejected"
    if is_third_party_machine_translated(subtitle):
        return "provisional_mt_rejected"
    if is_third_party_ai_translated(subtitle):
        return "provisional_ai_rejected"
    return None


def record_provisional_subtitle(
    *,
    media_type: str,
    media_id: int,
    arr_instance_id: int | None,
    language: str,
    subtitle_path: str,
    source_provider: str | None = None,
    profile_id: int | None = None,
    force: bool = False,
    now: datetime | None = None,
    session: Any = None,
) -> bool:
    """Upsert a provisional AI tracking row when enabled for the profile or globally."""
    if media_type not in VALID_PROVISIONAL_MEDIA_TYPES:
        return False
    if not force and not is_provisional_enabled_for_profile(profile_id):
        return False
    lang_key = canonical_language_key(language)
    if not lang_key or not subtitle_path:
        return False

    db = session or database
    owner = normalize_arr_instance_id(arr_instance_id)
    ts = now or utcnow_naive()
    expires = ts + timedelta(days=provisional_max_age_days())

    existing = db.execute(
        select(TableProvisionalSubtitles.id).where(
            TableProvisionalSubtitles.media_type == media_type,
            TableProvisionalSubtitles.media_id == int(media_id),
            TableProvisionalSubtitles.arr_instance_id == owner,
            TableProvisionalSubtitles.language == lang_key,
        )
    ).first()
    if existing:
        db.execute(
            update(TableProvisionalSubtitles)
            .where(TableProvisionalSubtitles.id == existing.id)
            .values(
                subtitle_path=str(subtitle_path),
                source_provider=str(source_provider) if source_provider else None,
                created_at=ts,
                expires_at=expires,
                pinned_at=None,
            )
        )
    else:
        db.add(
            TableProvisionalSubtitles(
                media_type=media_type,
                media_id=int(media_id),
                arr_instance_id=owner,
                language=lang_key,
                subtitle_path=str(subtitle_path),
                source_provider=str(source_provider) if source_provider else None,
                created_at=ts,
                expires_at=expires,
                pinned_at=None,
            )
        )
        db.flush()
    return True


def clear_provisional_subtitle(
    *,
    media_type: str | None = None,
    media_id: int | None = None,
    arr_instance_id: int | None = None,
    language: str | None = None,
    subtitle_path: str | None = None,
    session: Any = None,
) -> int:
    """Remove matching provisional tracking row(s) after human replacement or deletion."""
    db = session or database
    clauses = []
    if media_type is not None:
        clauses.append(TableProvisionalSubtitles.media_type == media_type)

    match_clauses = []
    if media_id is not None and language:
        item_clause = [
            TableProvisionalSubtitles.media_id == int(media_id),
            TableProvisionalSubtitles.language == canonical_language_key(language),
        ]
        if arr_instance_id is not None or media_type in ("episode", "movie", "sports"):
            item_clause.append(
                TableProvisionalSubtitles.arr_instance_id
                == normalize_arr_instance_id(arr_instance_id)
            )
        match_clauses.append(and_(*item_clause))
    if subtitle_path:
        match_clauses.append(
            TableProvisionalSubtitles.subtitle_path == str(subtitle_path)
        )
    if not match_clauses:
        return 0

    clauses.append(or_(*match_clauses))
    try:
        result = db.execute(delete(TableProvisionalSubtitles).where(and_(*clauses)))
        return int(getattr(result, "rowcount", 0) or 0)
    except Exception:
        logging.debug("Could not clear provisional subtitle row", exc_info=True)
        return 0


def clear_provisional_on_human_save(
    *,
    media_type: str,
    subtitle_path: str | None = None,
    video_path: str | None = None,
    language: str | None = None,
    provider: str | None = None,
    machine_translated: bool = False,
    arr_instance_id: int | None = None,
    source_item_id: int | None = None,
    media_id: int | None = None,
    session: Any = None,
) -> int:
    """Clear any matching provisional AI row when a human subtitle is saved/uploaded/deleted.

    Skips generated/fallback/MT providers so AI translations never clear provisional tracking.
    Matches by ``subtitle_path`` OR ``(media_id, arr_instance_id, language)`` so cross-extension
    replacements (for example ``.ass`` replacing ``.srt``) also clear stale provisional badges.
    """
    if machine_translated or _is_generated_provider_name(provider):
        return 0

    norm_type = "episode" if media_type == "series" else media_type
    if source_item_id is not None:
        norm_type = "source"
        media_id = int(source_item_id)
        arr_instance_id = 0
    if norm_type not in VALID_PROVISIONAL_MEDIA_TYPES:
        return 0

    db = session or database
    resolved_id = media_id
    if (
        resolved_id is None
        and video_path
        and norm_type in ("episode", "movie", "sports")
    ):
        try:
            if norm_type == "episode":
                resolved_id = db.execute(
                    scoped(
                        select(TableEpisodes.id).where(
                            TableEpisodes.path == str(video_path)
                        ),
                        TableEpisodes.arr_instance_id,
                        arr_instance_id,
                    )
                ).scalar_one_or_none()
            elif norm_type == "movie":
                resolved_id = db.execute(
                    scoped(
                        select(TableMovies.id).where(
                            TableMovies.path == str(video_path)
                        ),
                        TableMovies.arr_instance_id,
                        arr_instance_id,
                    )
                ).scalar_one_or_none()
            elif norm_type == "sports":
                resolved_id = db.execute(
                    scoped(
                        select(TableSportsEvents.id).where(
                            TableSportsEvents.path == str(video_path)
                        ),
                        TableSportsEvents.arr_instance_id,
                        arr_instance_id,
                    )
                ).scalar_one_or_none()
        except Exception:
            resolved_id = None

    return clear_provisional_subtitle(
        media_type=norm_type,
        media_id=int(resolved_id) if resolved_id is not None else None,
        arr_instance_id=arr_instance_id,
        language=language,
        subtitle_path=subtitle_path,
        session=db,
    )


def pin_provisional_subtitle(
    *,
    media_type: str,
    media_id: int,
    arr_instance_id: int | None = None,
    language: str | None = None,
    subtitle_path: str | None = None,
    now: datetime | None = None,
    session: Any = None,
) -> bool:
    """Pin (approve) a provisional AI subtitle so future upgrade passes leave it alone."""
    if media_type not in VALID_PROVISIONAL_MEDIA_TYPES:
        return False
    db = session or database
    owner = normalize_arr_instance_id(arr_instance_id)
    clauses = [
        TableProvisionalSubtitles.media_type == media_type,
        TableProvisionalSubtitles.media_id == int(media_id),
        TableProvisionalSubtitles.arr_instance_id == owner,
    ]
    selectors = []
    if language:
        selectors.append(
            TableProvisionalSubtitles.language == canonical_language_key(language)
        )
    if subtitle_path:
        selectors.append(TableProvisionalSubtitles.subtitle_path == str(subtitle_path))
    if not selectors:
        return False
    clauses.append(or_(*selectors))

    rows = db.execute(
        select(TableProvisionalSubtitles.id, TableProvisionalSubtitles.pinned_at).where(
            and_(*clauses)
        )
    ).all()
    if not rows:
        return False

    ts = now or utcnow_naive()
    unpinned_ids = [r.id for r in rows if r.pinned_at is None]
    if unpinned_ids:
        db.execute(
            update(TableProvisionalSubtitles)
            .where(TableProvisionalSubtitles.id.in_(unpinned_ids))
            .values(pinned_at=ts)
        )
    return True


def _provisional_row_columns():
    return (
        TableProvisionalSubtitles.id,
        TableProvisionalSubtitles.media_type,
        TableProvisionalSubtitles.media_id,
        TableProvisionalSubtitles.arr_instance_id,
        TableProvisionalSubtitles.language,
        TableProvisionalSubtitles.subtitle_path,
        TableProvisionalSubtitles.source_provider,
        TableProvisionalSubtitles.created_at,
        TableProvisionalSubtitles.expires_at,
        TableProvisionalSubtitles.pinned_at,
    )


def list_active_provisional_rows(
    media_type: str,
    *,
    media_ids: Sequence[int] | None = None,
    now: datetime | None = None,
    session: Any = None,
) -> list[Any]:
    """Return all active (unpinned, unexpired) provisional rows for *media_type*.

    Selects explicit columns so callers may pass either an ORM ``Session`` or a
    SQLAlchemy Core ``Connection`` (such as inside Media Sources transactions).
    """
    if media_type not in VALID_PROVISIONAL_MEDIA_TYPES:
        return []
    db = session or database
    ts = now or utcnow_naive()
    stmt = (
        select(*_provisional_row_columns())
        .where(
            TableProvisionalSubtitles.media_type == media_type,
            TableProvisionalSubtitles.pinned_at.is_(None),
            TableProvisionalSubtitles.expires_at > ts,
        )
        .order_by(TableProvisionalSubtitles.created_at.asc())
    )
    if media_ids is not None:
        id_list = [int(mid) for mid in media_ids]
        if not id_list:
            return []
        stmt = stmt.where(TableProvisionalSubtitles.media_id.in_(id_list))
    return list(db.execute(stmt).all())


def list_pinned_provisional_rows(
    media_type: str,
    *,
    media_ids: Sequence[int] | None = None,
    session: Any = None,
) -> list[Any]:
    """Return all pinned provisional rows for *media_type* (protected from upgrades)."""
    if media_type not in VALID_PROVISIONAL_MEDIA_TYPES:
        return []
    db = session or database
    stmt = select(*_provisional_row_columns()).where(
        TableProvisionalSubtitles.media_type == media_type,
        TableProvisionalSubtitles.pinned_at.is_not(None),
    )
    if media_ids is not None:
        id_list = [int(mid) for mid in media_ids]
        if not id_list:
            return []
        stmt = stmt.where(TableProvisionalSubtitles.media_id.in_(id_list))
    return list(db.execute(stmt).all())


def active_provisional_lookup(
    media_type: str,
    media_ids: Iterable[int],
    *,
    now: datetime | None = None,
    session: Any = None,
) -> dict[tuple[int, int], set[str]]:
    """Batch-fetch active provisional language keys keyed by ``(media_id, owner_id)``.

    Uses a single chunked SQL query per page so listing endpoints incur zero N+1 overhead.
    """
    ids = sorted({int(mid) for mid in media_ids if mid is not None})
    if not ids or media_type not in VALID_PROVISIONAL_MEDIA_TYPES:
        return {}
    db = session or database
    ts = now or utcnow_naive()
    lookup: dict[tuple[int, int], set[str]] = {}
    for start in range(0, len(ids), 900):
        chunk = ids[start : start + 900]
        try:
            rows = db.execute(
                select(
                    TableProvisionalSubtitles.media_id,
                    TableProvisionalSubtitles.arr_instance_id,
                    TableProvisionalSubtitles.language,
                ).where(
                    TableProvisionalSubtitles.media_type == media_type,
                    TableProvisionalSubtitles.media_id.in_(chunk),
                    TableProvisionalSubtitles.pinned_at.is_(None),
                    TableProvisionalSubtitles.expires_at > ts,
                )
            ).all()
        except Exception:
            logging.debug(
                "Could not batch-query provisional subtitles for %s",
                media_type,
                exc_info=True,
            )
            return {}
        for row in rows:
            key = (int(row.media_id), int(row.arr_instance_id or 0))
            lookup.setdefault(key, set()).add(row.language)
    return lookup


def annotate_provisional_subtitles(
    items: Sequence[dict[str, Any]],
    media_type: str,
    *,
    subtitles_field: str = "subtitles",
    session: Any = None,
) -> None:
    """Attach ``provisional_ai: True`` onto matching external subtitle dicts in batch."""
    if not items:
        return
    ids = [
        item["id"]
        for item in items
        if isinstance(item, dict)
        and item.get("id") is not None
        and (media_type == "source" or item.get("origin") != "source")
    ]
    if not ids:
        return
    lookup = active_provisional_lookup(media_type, ids, session=session)
    if not lookup:
        return
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        if media_type != "source" and item.get("origin") == "source":
            continue
        owner = normalize_arr_instance_id(item.get("arr_instance_id"))
        active_langs = lookup.get((int(item["id"]), owner))
        if not active_langs:
            continue
        for sub in item.get(subtitles_field) or ():
            if not isinstance(sub, dict) or not sub.get("path"):
                continue
            code2 = sub.get("code2") or ""
            lang_key = canonical_language_key(
                code2,
                hi=bool(sub.get("hi")),
                forced=bool(sub.get("forced")),
            )
            if lang_key in active_langs or sub.get("language") in active_langs:
                sub["provisional_ai"] = True
