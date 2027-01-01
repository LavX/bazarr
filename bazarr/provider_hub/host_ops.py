# coding=utf-8
"""Universal, DB-ID-scoped host capability handlers for sandboxed plugins.

All filesystem I/O, subtitle write locks, atomic publication, backup snapshots,
Sportarr artifact proofs, Media Sources ownership guards, filtered provider
searches, transcription, and translation stay here behind six minimal host
capabilities:

- ``host.media.v1``: read-only media metadata and instance lookup (no raw paths)
- ``host.subtitles.v1``: read, atomic write, built-in tools, search, transcribe, translate
- ``host.ai_transform.v1``: delegated in ``capabilities.py``
- ``host.plugins.v1``: discovery, step catalog, and cross-plugin RPC (cycle/depth guarded)
- ``host.jobs.v1``: self-targeted async ``JobsQueue`` enqueue and status
- ``host.events.v1``: caller-namespaced async custom plugin event emission (depth/cycle guarded)
"""

from __future__ import annotations

import ast
import base64
import contextlib
import contextvars
import json
import logging
import math
import os
import re
import shutil
import stat
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import capabilities as hub_caps
from . import contributions, plugin_host
from .kinds import get_kind, kind_of
from .runtime.errors import HostCallError
from .sdk_dist.bazarr_plugin_sdk import spillover as _sdk_spillover
from .traits import (
    is_fallback_provider,
    is_generated_subtitle_provider,
    is_installation_active_and_enabled,
)

logger = logging.getLogger(__name__)

MAX_CALL_DEPTH = 2
MAX_EVENT_DEPTH = 2
MAX_EVENT_PAYLOAD_BYTES = 32768
MAX_SELF_ENQUEUED_JOBS = 200
MAX_LIST_ITEMS = 500
MAX_SUBTITLE_BYTES = 16 * 1024 * 1024
BACKUP_MAX_FILES = 200
BACKUP_MAX_BYTES = 50 * 1024 * 1024
ALLOWED_SELF_JOB_OPS = frozenset({"run", "on_task", "on_event", "process"})
ALLOWED_FORMATS = frozenset({"srt", "ass", "ssa", "vtt"})
_MUTATING_SUBTITLE_OPS = frozenset({"write", "save", "delete", "modify", "reindex"})
_OWNERSHIP_TARGET_KEYS = frozenset(
    {"media_type", "id", "arr_instance_id", "arr_instance_key"}
)
_UNSET = object()
_ARR_KIND_MAP = {"episode": "sonarr", "movie": "radarr", "sports": "sportarr"}
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_EVENT_CALLER_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
_EVENT_SHORT_NAME_RE = re.compile(r"\A[a-z][a-z0-9_.-]{0,63}\Z")

_ACTIVE_CALL_STACK: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "provider_hub_active_call_stack", default=()
)
_EVENT_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    "provider_hub_event_depth", default=0
)
_EVENT_ANCESTORS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "provider_hub_event_ancestors", default=()
)
_NO_SUBTITLE_WRITE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "provider_hub_no_subtitle_write", default=False
)
_HOST_VERSION_TRACKER: contextvars.ContextVar[dict[str, str | None] | None] = (
    contextvars.ContextVar("provider_hub_host_version_tracker", default=None)
)

_ENQUEUED_LOCK = threading.Lock()
_ENQUEUED_BY_PLUGIN: dict[str, set[int | str]] = {}
_JOB_OWNER: dict[int, str] = {}
_JOB_RELEASE: dict[int, Callable[[], None]] = {}
_MAX_TRACKED_JOB_OWNERS = 5000


def active_call_depth() -> int:
    return len(_ACTIVE_CALL_STACK.get())


def event_depth() -> int:
    return _EVENT_DEPTH.get()


def event_ancestors() -> tuple[str, ...]:
    return _EVENT_ANCESTORS.get()


def subtitle_writes_blocked() -> bool:
    return bool(
        _NO_SUBTITLE_WRITE.get() or hub_caps.current_search_context() is not None
    )


@contextlib.contextmanager
def provider_no_subtitle_write():
    """Block host subtitle writes for the duration of a provider search or download."""
    token = _NO_SUBTITLE_WRITE.set(True)
    try:
        yield
    finally:
        _NO_SUBTITLE_WRITE.reset(token)


@contextlib.contextmanager
def host_version_tracker(tracker: dict[str, str | None] | None):
    token = _HOST_VERSION_TRACKER.set(tracker)
    try:
        yield
    finally:
        _HOST_VERSION_TRACKER.reset(token)


def _err(code: str, message: str) -> HostCallError:
    return HostCallError(code, message)


def _check_guard(
    allowed: Callable[[], bool] | None,
    cancelled: threading.Event | None,
    timeout: float,
) -> float:
    if allowed is not None and not allowed():
        raise _err("denied", "This plugin may not use this host capability.")
    if cancelled is not None and cancelled.is_set():
        raise _err("cancelled", "The request was cancelled.")
    rem = float(timeout)
    if rem <= 0:
        raise _err("timeout", "The request ran out of time.")
    return rem


def _parse_json_or_literal(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        val = ast.literal_eval(raw)
        return val if isinstance(val, list) else []
    except (ValueError, SyntaxError):
        try:
            val = json.loads(raw)
            return val if isinstance(val, list) else []
        except ValueError:
            return []


def _parse_lang_tag(raw: Any) -> tuple[str, bool, bool]:
    parts = str(raw or "").strip().split(":")
    code = parts[0].strip().lower()
    flags = {p.strip().lower() for p in parts[1:]}
    return code, ("hi" in flags), ("forced" in flags)


def _to_alpha2(raw: Any, default: str = "en") -> str:
    """Normalize an alpha-2 or alpha-3 language tag (stripping flags) to alpha-2 when known."""
    code, _, _ = _parse_lang_tag(raw)
    if not code:
        return default
    if len(code) == 3:
        try:
            from languages.get_languages import alpha2_from_alpha3

            converted = alpha2_from_alpha3(code)
            if converted:
                return str(converted).strip().lower()
        except Exception:
            pass
        try:
            from subzero.language import Language

            alpha2 = getattr(Language(code), "alpha2", None)
            if alpha2:
                return str(alpha2).strip().lower()
        except Exception:
            pass
    return code


def _format_lang_tag(code: str, hi: bool, forced: bool) -> str:
    out = code.strip().lower()
    if hi:
        out += ":hi"
    if forced:
        out += ":forced"
    return out


def _serialize_version(ver: Any) -> str | None:
    if ver is None or len(ver) != 5:
        return None
    return ":".join(str(int(x)) for x in ver)


def _decode_bytes(
    payload: Mapping[str, Any],
    call_temp_dir: Any,
    b64_key: str = "content_b64",
    file_key: str = "content_file",
) -> bytes:
    if payload.get(file_key) is not None:
        fname = hub_caps._validate_spillover_filename(payload.get(file_key), file_key)
        data = hub_caps._read_spillover_json(call_temp_dir, fname)
        if isinstance(data, dict) and isinstance(data.get(b64_key), str):
            raw_b64 = data[b64_key]
        elif isinstance(data, dict) and isinstance(data.get("content"), str):
            raw = data["content"].encode("utf-8")
            if len(raw) > MAX_SUBTITLE_BYTES:
                raise _err("invalid", "Subtitle content exceeds 16 MiB.")
            return raw
        else:
            raise _err("invalid", f"Spillover file {file_key} is missing content.")
    elif isinstance(payload.get(b64_key), str):
        raw_b64 = payload[b64_key]
    elif isinstance(payload.get("content"), str):
        raw = payload["content"].encode("utf-8")
        if len(raw) > MAX_SUBTITLE_BYTES:
            raise _err("invalid", "Subtitle content exceeds 16 MiB.")
        return raw
    else:
        raise _err("invalid", f"{b64_key}, {file_key}, or content is required.")
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except (ValueError, TypeError):
        raise _err("invalid", f"{b64_key} must be valid base64.") from None
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise _err("invalid", "Subtitle content exceeds 16 MiB.")
    return raw


def _read_regular_file_capped_with_version(
    path: str, max_bytes: int = MAX_SUBTITLE_BYTES
) -> tuple[bytes, str | None]:
    """Read a regular file and capture its version from the same open descriptor."""
    from subtitles.tools.subsync_engines import (
        _subtitle_file_version,
        regular_subtitle_version,
        subtitle_write_locks,
    )

    with subtitle_write_locks(path):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        try:
            st_before = os.fstat(fd)
            if not stat.S_ISREG(st_before.st_mode):
                raise OSError("Not a regular file")
            if st_before.st_size > max_bytes:
                raise ValueError(f"File exceeds {max_bytes} bytes")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                data = handle.read(max_bytes + 1)
                st_after = os.fstat(handle.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        if len(data) > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} bytes")
        ver_before = _subtitle_file_version(st_before)
        ver_after = _subtitle_file_version(st_after)
        ver_path = regular_subtitle_version(path)
        if ver_before != ver_after or (
            ver_path is not None and ver_path[:4] != ver_before[:4]
        ):
            raise _err("conflict", "Subtitle file changed while reading.")
        return data, _serialize_version(ver_before)


def _read_regular_file_capped(path: str, max_bytes: int = MAX_SUBTITLE_BYTES) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Not a regular file")
        if st.st_size > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} bytes")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise ValueError(f"File exceeds {max_bytes} bytes")
    return data


def _encode_bytes(
    raw: bytes, call_temp_dir: Any, prefix: str = "sub"
) -> dict[str, Any]:
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise _err("failed", "Subtitle output exceeds 16 MiB.")
    encoded = base64.b64encode(raw).decode("ascii")
    if len(encoded) + 64 > hub_caps._SPILLOVER_MAX_BYTES:
        raise _err("failed", "Encoded subtitle output exceeds spillover limit.")
    if len(encoded) > hub_caps._SPILLOVER_INLINE_LIMIT and call_temp_dir is not None:
        fname = f"{prefix}_{uuid.uuid4().hex[:8]}.json"
        hub_caps._write_spillover_json(call_temp_dir, fname, {"content_b64": encoded})
        return {"content_file": fname}
    return {"content_b64": encoded}


def _backup_subtitle(subtitle_path: str) -> None:
    if (
        not subtitle_path
        or not os.path.isfile(subtitle_path)
        or os.path.islink(subtitle_path)
    ):
        return
    try:
        from app.get_args import args

        backup_dir = Path(args.config_dir) / "subtitle_backups"
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        safe = (
            _SAFE_NAME_RE.sub("_", os.path.basename(subtitle_path))[:120] or "subtitle"
        )
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = backup_dir / f"{safe}.{stamp}.{uuid.uuid4().hex[:6]}.bak"
        shutil.copy2(subtitle_path, dest)
        entries = sorted(
            (p for p in backup_dir.iterdir() if p.is_file() and not p.is_symlink()),
            key=lambda p: p.stat().st_mtime_ns,
        )
        total = sum(p.stat().st_size for p in entries)
        while entries and (len(entries) > BACKUP_MAX_FILES or total > BACKUP_MAX_BYTES):
            oldest = entries.pop(0)
            try:
                total -= oldest.stat().st_size
                oldest.unlink()
            except OSError:
                break
    except Exception:
        logger.warning("Could not write subtitle backup snapshot", exc_info=True)


def _norm_str_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _norm_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return None


@dataclass
class ResolvedTarget:
    media_type: str
    item_id: int
    arr_instance_id: int | None
    video_path: str
    db_path: str
    title: str
    year: int | None
    profile_id: int | None
    series_id: int | None
    scene_name: str | None
    raw_subtitles: list[Any]
    missing_subtitles: list[str]
    audio_language: list[str]
    source_context: Any = None
    sports_context: Any = None
    entity: str | None = None
    tmdb_id: str | None = None
    tvdb_id: int | None = None
    imdb_id: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    league_id: int | None = None
    sport: str | None = None
    season: int | None = None
    source_group_id: int | None = None
    source_kind: str | None = None
    series_title: str | None = None
    league_title: str | None = None
    seasons: list[int] | None = None


def _parse_int_id(value: Any, label: str, *, allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _err("invalid", f"{label} must be a positive integer.")
    return value


def resolve_instance_id(
    media_type: str,
    arr_instance_id: Any = None,
    arr_instance_key: Any = None,
) -> int | None:
    if media_type == "source":
        if arr_instance_id is not None or arr_instance_key not in (None, ""):
            raise _err(
                "invalid",
                "arr_instance_id and arr_instance_key are not valid for source items.",
            )
        return None
    kind = _ARR_KIND_MAP.get(media_type)
    if kind is None:
        raise _err("invalid", f"Unsupported media_type '{media_type}'.")
    from app.database import database
    from arr_instances.repository import ArrInstanceRepository

    repo = ArrInstanceRepository(database)
    by_id = None
    if arr_instance_id is not None:
        iid = _parse_int_id(arr_instance_id, "arr_instance_id")
        by_id = repo.get(iid)
        if by_id is None or by_id.kind != kind or not by_id.enabled:
            raise _err("not_found", f"Unknown or disabled {kind} instance {iid}.")
    by_key = None
    if arr_instance_key not in (None, ""):
        if not isinstance(arr_instance_key, str) or len(arr_instance_key) > 128:
            raise _err("invalid", "arr_instance_key must be a string.")
        by_key = repo.get_by_key(kind, arr_instance_key.strip())
        if by_key is None or not by_key.enabled:
            raise _err("not_found", f"Unknown or disabled {kind} instance key.")
    if by_id is not None and by_key is not None:
        if by_id.id != by_key.id:
            raise _err(
                "invalid",
                "arr_instance_id and arr_instance_key refer to different instances.",
            )
        return by_id.id
    if by_id is not None:
        return by_id.id
    if by_key is not None:
        return by_key.id
    enabled = repo.list(kind=kind, enabled_only=True)
    if len(enabled) > 1:
        raise _err(
            "invalid",
            f"Multiple {kind} instances are enabled; specify arr_instance_id or arr_instance_key.",
        )
    return enabled[0].id if len(enabled) == 1 else None


def _scope_owner(
    stmt: Any, col: Any, arr_instance_id: int | None, *, match_null: bool = False
) -> Any:
    if match_null and arr_instance_id is None:
        return stmt.where(col.is_(None))
    from arr_instances.resolution import scoped

    return scoped(stmt, col, arr_instance_id)


def resolve_media_target(
    target: Any, *, allow_legacy_unscoped: bool = False
) -> ResolvedTarget:
    """Resolve a DB-ID-only target descriptor into host-internal metadata."""
    if not isinstance(target, Mapping):
        raise _err("invalid", "target must be an object.")
    media_type = str(target.get("media_type") or "").strip().lower()
    if media_type == "series":
        media_type = "episode"
    item_id = _parse_int_id(target.get("id"), "target.id")
    match_null = False
    if (
        allow_legacy_unscoped
        and target.get("arr_instance_id") is None
        and target.get("arr_instance_key") in (None, "")
    ):
        if media_type != "source" and media_type not in _ARR_KIND_MAP:
            raise _err("invalid", f"Unsupported media_type '{media_type}'.")
        arr_instance_id = None
        match_null = True
    else:
        arr_instance_id = resolve_instance_id(
            media_type, target.get("arr_instance_id"), target.get("arr_instance_key")
        )

    from app.database import (
        TableEpisodes,
        TableMovies,
        TableShows,
        TableSportsEvents,
        TableSportsLeagues,
        database,
        select,
    )
    from utilities.path_mappings import path_mappings

    if media_type == "episode":
        from sqlalchemy import and_, or_

        same_owner = or_(
            TableEpisodes.arr_instance_id == TableShows.arr_instance_id,
            and_(
                TableEpisodes.arr_instance_id.is_(None),
                TableShows.arr_instance_id.is_(None),
            ),
        )
        row = database.execute(
            _scope_owner(
                select(
                    TableEpisodes,
                    TableShows.profileId,
                    TableShows.title.label("series_title"),
                    TableShows.year,
                    TableShows.tmdbId.label("show_tmdb_id"),
                    TableShows.tvdbId.label("show_tvdb_id"),
                    TableShows.imdbId.label("show_imdb_id"),
                )
                .join(
                    TableShows,
                    and_(
                        TableEpisodes.sonarrSeriesId == TableShows.sonarrSeriesId,
                        same_owner,
                    ),
                )
                .where(TableEpisodes.sonarrEpisodeId == item_id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
                match_null=match_null,
            )
        ).first()
        if row is None:
            raise _err("not_found", f"Episode {item_id} not found.")
        ep = row[0]
        mapped = path_mappings.path_replace_instance(
            ep.path, ep.arr_instance_id, "episode"
        )
        season_num = _norm_int(getattr(ep, "season", None))
        episode_num = _norm_int(getattr(ep, "episode", None))
        return ResolvedTarget(
            media_type="episode",
            item_id=ep.sonarrEpisodeId,
            arr_instance_id=ep.arr_instance_id,
            video_path=str(mapped or ep.path or ""),
            db_path=str(ep.path or ""),
            title=f"{row.series_title} - {ep.title}",
            year=int(row.year) if str(row.year or "").isdigit() else None,
            profile_id=row.profileId,
            series_id=ep.sonarrSeriesId,
            scene_name=ep.sceneName,
            raw_subtitles=_parse_json_or_literal(ep.subtitles),
            missing_subtitles=[
                str(x) for x in _parse_json_or_literal(ep.missing_subtitles)
            ],
            audio_language=[
                str(x.get("name") or x) if isinstance(x, Mapping) else str(x)
                for x in _parse_json_or_literal(ep.audio_language)
            ],
            tmdb_id=_norm_str_id(getattr(row, "show_tmdb_id", None)),
            tvdb_id=_norm_int(getattr(row, "show_tvdb_id", None)),
            imdb_id=_norm_str_id(getattr(row, "show_imdb_id", None)),
            season_number=season_num,
            episode_number=episode_num,
            season=season_num,
            series_title=_norm_str_id(getattr(row, "series_title", None)),
        )

    if media_type == "movie":
        mv = database.execute(
            _scope_owner(
                select(TableMovies).where(TableMovies.radarrId == item_id),
                TableMovies.arr_instance_id,
                arr_instance_id,
                match_null=match_null,
            )
        ).scalar_one_or_none()
        if mv is None:
            raise _err("not_found", f"Movie {item_id} not found.")
        mapped = path_mappings.path_replace_instance(
            mv.path, mv.arr_instance_id, "movie"
        )
        return ResolvedTarget(
            media_type="movie",
            item_id=mv.radarrId,
            arr_instance_id=mv.arr_instance_id,
            video_path=str(mapped or mv.path or ""),
            db_path=str(mv.path or ""),
            title=str(mv.title or ""),
            year=int(mv.year) if str(mv.year or "").isdigit() else None,
            profile_id=mv.profileId,
            series_id=None,
            scene_name=mv.sceneName,
            raw_subtitles=_parse_json_or_literal(mv.subtitles),
            missing_subtitles=[
                str(x) for x in _parse_json_or_literal(mv.missing_subtitles)
            ],
            audio_language=[
                str(x.get("name") or x) if isinstance(x, Mapping) else str(x)
                for x in _parse_json_or_literal(mv.audio_language)
            ],
            tmdb_id=_norm_str_id(getattr(mv, "tmdbId", None)),
            imdb_id=_norm_str_id(getattr(mv, "imdbId", None)),
        )

    if media_type == "sports":
        ev = database.execute(
            _scope_owner(
                select(TableSportsEvents).where(TableSportsEvents.id == item_id),
                TableSportsEvents.arr_instance_id,
                arr_instance_id,
                match_null=match_null,
            )
        ).scalar_one_or_none()
        if ev is None:
            raise _err("not_found", f"Sports event {item_id} not found.")
        from sportarr.identity import resolve_event_in_session

        sctx = resolve_event_in_session(database, ev.id, ev.arr_instance_id)
        league_row = None
        if getattr(ev, "league_id", None) is not None:
            league_row = database.execute(
                _scope_owner(
                    select(TableSportsLeagues).where(
                        TableSportsLeagues.id == ev.league_id
                    ),
                    TableSportsLeagues.arr_instance_id,
                    ev.arr_instance_id,
                    match_null=match_null,
                )
            ).scalar_one_or_none()
        ev_season = _norm_int(getattr(ev, "season", None))
        ev_episode = _norm_int(getattr(ev, "episode", None))
        return ResolvedTarget(
            media_type="sports",
            item_id=ev.id,
            arr_instance_id=ev.arr_instance_id,
            video_path=sctx.mapped_path,
            db_path=ev.path,
            title=str(ev.title or ""),
            year=None,
            profile_id=sctx.profile_id,
            series_id=None,
            scene_name=ev.sceneName,
            raw_subtitles=_parse_json_or_literal(ev.subtitles),
            missing_subtitles=[
                str(x) for x in _parse_json_or_literal(ev.missing_subtitles)
            ],
            audio_language=[
                str(x.get("name") or x) if isinstance(x, Mapping) else str(x)
                for x in _parse_json_or_literal(ev.audio_language)
            ],
            sports_context=sctx,
            entity="event",
            league_id=_norm_int(getattr(ev, "league_id", None)),
            sport=_norm_str_id(getattr(league_row, "sport", None))
            if league_row is not None
            else None,
            season=ev_season,
            season_number=ev_season,
            episode_number=ev_episode,
            league_title=_norm_str_id(getattr(league_row, "title", None))
            if league_row is not None
            else None,
        )

    if media_type == "source":
        from media_sources import repository
        from media_sources.context import SourceItemGone, resolve_item

        try:
            sctx = resolve_item(item_id)
        except SourceItemGone:
            raise _err("not_found", f"Source item {item_id} not found.") from None
        row = repository.get_item(item_id)
        if row is None:
            raise _err("not_found", f"Source item {item_id} not found.")
        group_id = _norm_int(getattr(row, "group_id", None))
        source_kind = _norm_str_id(getattr(row, "kind", None))
        group = repository.get_group(group_id) if group_id is not None else None
        if source_kind == "episode" and group is not None:
            tmdb_id = _norm_str_id(getattr(group, "tmdb_id", None)) or _norm_str_id(
                getattr(row, "tmdb_id", None)
            )
            tvdb_id = _norm_int(getattr(group, "tvdb_id", None)) or _norm_int(
                getattr(row, "tvdb_id", None)
            )
            imdb_id = _norm_str_id(getattr(group, "imdb_id", None)) or _norm_str_id(
                getattr(row, "imdb_id", None)
            )
        else:
            tmdb_id = _norm_str_id(getattr(row, "tmdb_id", None))
            tvdb_id = _norm_int(getattr(row, "tvdb_id", None))
            imdb_id = _norm_str_id(getattr(row, "imdb_id", None))
        row_season = _norm_int(getattr(row, "season", None))
        row_episode = _norm_int(getattr(row, "episode", None))
        resolved_season = (
            row_season
            if row_season is not None
            else (
                _norm_int(getattr(row, "year", None))
                if source_kind == "sports_event"
                else None
            )
        )
        return ResolvedTarget(
            media_type="source",
            item_id=sctx.item_id,
            arr_instance_id=None,
            video_path=sctx.path,
            db_path=sctx.path,
            title=str(sctx.title or ""),
            year=sctx.year,
            profile_id=sctx.profile_id,
            series_id=None,
            scene_name=sctx.scene_name,
            raw_subtitles=_parse_json_or_literal(getattr(row, "subtitles", None)),
            missing_subtitles=[
                str(x)
                for x in _parse_json_or_literal(getattr(row, "missing_subtitles", None))
            ],
            audio_language=[sctx.audio_language] if sctx.audio_language else [],
            source_context=sctx,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            imdb_id=imdb_id,
            season_number=row_season,
            episode_number=row_episode,
            season=resolved_season,
            source_group_id=group_id,
            source_kind=source_kind,
            series_title=_norm_str_id(getattr(group, "title", None))
            if source_kind == "episode" and group is not None
            else None,
            league_title=_norm_str_id(getattr(group, "title", None))
            if source_kind == "sports_event" and group is not None
            else None,
        )

    raise _err("invalid", f"Unsupported media_type '{media_type}'.")


def resolve_series_target(target: Any) -> ResolvedTarget:
    """Resolve a DB-ID-only series target against ``TableShows.sonarrSeriesId``."""
    if not isinstance(target, Mapping):
        raise _err("invalid", "target must be an object.")
    media_type = str(target.get("media_type") or "").strip().lower()
    if media_type != "series":
        raise _err("invalid", f"Unsupported media_type '{media_type}'.")
    item_id = _parse_int_id(target.get("id"), "target.id")
    arr_instance_id = resolve_instance_id(
        "episode", target.get("arr_instance_id"), target.get("arr_instance_key")
    )
    from app.database import TableEpisodes, TableShows, database, select

    show = database.execute(
        _scope_owner(
            select(TableShows).where(TableShows.sonarrSeriesId == item_id),
            TableShows.arr_instance_id,
            arr_instance_id,
        )
    ).scalar_one_or_none()
    if show is None:
        raise _err("not_found", f"Series {item_id} not found.")
    show_seasons: list[int] = []
    try:
        season_rows = database.execute(
            _scope_owner(
                select(TableEpisodes.season)
                .where(TableEpisodes.sonarrSeriesId == show.sonarrSeriesId)
                .distinct(),
                TableEpisodes.arr_instance_id,
                show.arr_instance_id,
            )
        ).scalars()
        show_seasons = sorted(
            {s for s in (_norm_int(v) for v in season_rows) if s is not None and s > 0}
        )
    except Exception:
        show_seasons = []
    return ResolvedTarget(
        media_type="series",
        item_id=show.sonarrSeriesId,
        arr_instance_id=show.arr_instance_id,
        video_path="",
        db_path=str(show.path or ""),
        title=str(show.title or ""),
        year=int(show.year) if str(show.year or "").isdigit() else None,
        profile_id=show.profileId,
        series_id=show.sonarrSeriesId,
        scene_name=None,
        raw_subtitles=[],
        missing_subtitles=[],
        audio_language=[],
        tmdb_id=_norm_str_id(getattr(show, "tmdbId", None)),
        tvdb_id=_norm_int(getattr(show, "tvdbId", None)),
        imdb_id=_norm_str_id(getattr(show, "imdbId", None)),
        series_title=_norm_str_id(getattr(show, "title", None)),
        seasons=show_seasons,
    )


def resolve_sports_league_target(target: Any) -> ResolvedTarget:
    """Resolve a DB-ID-only sports league target against ``TableSportsLeagues.id``."""
    if not isinstance(target, Mapping):
        raise _err("invalid", "target must be an object.")
    media_type = str(target.get("media_type") or "").strip().lower()
    if media_type != "sports":
        raise _err("invalid", f"Unsupported media_type '{media_type}'.")
    item_id = _parse_int_id(target.get("id"), "target.id")
    arr_instance_id = resolve_instance_id(
        "sports", target.get("arr_instance_id"), target.get("arr_instance_key")
    )
    from app.database import TableSportsEvents, TableSportsLeagues, database, select

    league = database.execute(
        _scope_owner(
            select(TableSportsLeagues).where(TableSportsLeagues.id == item_id),
            TableSportsLeagues.arr_instance_id,
            arr_instance_id,
        )
    ).scalar_one_or_none()
    if league is None:
        raise _err("not_found", f"Sports league {item_id} not found.")
    league_seasons: list[int] = []
    try:
        season_rows = database.execute(
            _scope_owner(
                select(TableSportsEvents.season)
                .where(TableSportsEvents.league_id == league.id)
                .distinct(),
                TableSportsEvents.arr_instance_id,
                league.arr_instance_id,
            )
        ).scalars()
        league_seasons = sorted(
            {s for s in (_norm_int(v) for v in season_rows) if s is not None and s > 0}
        )
    except Exception:
        league_seasons = []
    return ResolvedTarget(
        media_type="sports",
        item_id=league.id,
        arr_instance_id=league.arr_instance_id,
        video_path="",
        db_path=str(league.path or ""),
        title=str(league.title or ""),
        year=None,
        profile_id=league.profileId,
        series_id=None,
        scene_name=None,
        raw_subtitles=[],
        missing_subtitles=[],
        audio_language=[],
        entity="league",
        league_id=league.id,
        sport=_norm_str_id(getattr(league, "sport", None)),
        league_title=_norm_str_id(getattr(league, "title", None)),
        seasons=league_seasons,
    )


def resolve_source_group_target(target: Any) -> ResolvedTarget:
    """Resolve a DB-ID-only Local Media Source group target against ``TableSourceGroups.id``."""
    if not isinstance(target, Mapping):
        raise _err("invalid", "target must be an object.")
    media_type = str(target.get("media_type") or "").strip().lower()
    if media_type != "source":
        raise _err("invalid", f"Unsupported media_type '{media_type}'.")
    item_id = _parse_int_id(target.get("id"), "target.id")
    resolve_instance_id(
        "source", target.get("arr_instance_id"), target.get("arr_instance_key")
    )
    from media_sources import repository
    from media_sources.indexer import effective_profile_id

    group = repository.get_group(item_id)
    if group is None:
        raise _err("not_found", f"Source group {item_id} not found.")
    lib_id = getattr(group, "library_id", None)
    library = repository.get_library(lib_id) if lib_id is not None else None
    if library is not None and getattr(library, "source_id", None) != getattr(
        group, "source_id", None
    ):
        library = None
    group_profile_id = effective_profile_id(group, library=library)
    source_kind = _norm_str_id(getattr(group, "kind", None))
    group_seasons: list[int] = []
    try:
        from app.database import TableSourceItems, database, select

        rows = database.execute(
            select(TableSourceItems.season, TableSourceItems.year).where(
                TableSourceItems.group_id == group.id
            )
        ).all()
        found_seasons: set[int] = set()
        for r in rows:
            s_val = _norm_int(getattr(r, "season", None))
            if s_val is None and source_kind == "league":
                s_val = _norm_int(getattr(r, "year", None))
            if s_val is not None and s_val > 0:
                found_seasons.add(s_val)
        group_seasons = sorted(found_seasons)
    except Exception:
        group_seasons = []
    title_str = str(getattr(group, "title", "") or "")
    return ResolvedTarget(
        media_type="source",
        item_id=group.id,
        arr_instance_id=None,
        video_path="",
        db_path=str(getattr(group, "group_key", "") or ""),
        title=title_str,
        year=_norm_int(getattr(group, "year", None)),
        profile_id=group_profile_id,
        series_id=None,
        scene_name=None,
        raw_subtitles=[],
        missing_subtitles=[],
        audio_language=[],
        entity="group",
        tmdb_id=_norm_str_id(getattr(group, "tmdb_id", None)),
        tvdb_id=_norm_int(getattr(group, "tvdb_id", None)),
        imdb_id=_norm_str_id(getattr(group, "imdb_id", None)),
        source_group_id=group.id,
        source_kind=source_kind,
        series_title=title_str or None if source_kind == "show" else None,
        league_title=title_str or None if source_kind == "league" else None,
        seasons=group_seasons,
    )


def resolve_target_by_path(
    media_type: str, video_path: str, arr_instance_id: int | None = None
) -> dict[str, Any] | None:
    """Internal helper to map a host-verified video path to its DB target descriptor."""
    from app.database import (
        TableEpisodes,
        TableMovies,
        TableSportsEvents,
        database,
        select,
    )
    from arr_instances.resolution import scoped
    from utilities.path_mappings import path_mappings

    norm = "episode" if media_type == "series" else media_type
    try:
        if norm == "source":
            from media_sources import repository

            row = repository.get_item_by_path(video_path)
            return (
                {"media_type": "source", "id": row.id, "arr_instance_id": None}
                if row
                else None
            )
        if norm == "episode":
            rev = path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "series"
            )
            row = database.execute(
                scoped(
                    select(
                        TableEpisodes.sonarrEpisodeId, TableEpisodes.arr_instance_id
                    ).where(TableEpisodes.path == rev),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            return (
                {
                    "media_type": "episode",
                    "id": row.sonarrEpisodeId,
                    "arr_instance_id": row.arr_instance_id,
                }
                if row
                else None
            )
        if norm == "movie":
            rev = path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "movie"
            )
            row = database.execute(
                scoped(
                    select(TableMovies.radarrId, TableMovies.arr_instance_id).where(
                        TableMovies.path == rev
                    ),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            return (
                {
                    "media_type": "movie",
                    "id": row.radarrId,
                    "arr_instance_id": row.arr_instance_id,
                }
                if row
                else None
            )
        if norm == "sports":
            rev = path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "sports"
            )
            row = database.execute(
                scoped(
                    select(
                        TableSportsEvents.id, TableSportsEvents.arr_instance_id
                    ).where(TableSportsEvents.path == rev),
                    TableSportsEvents.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            return (
                {
                    "media_type": "sports",
                    "id": row.id,
                    "arr_instance_id": row.arr_instance_id,
                }
                if row
                else None
            )
    except Exception:
        return None
    return None


def _subtitle_entries(rt: ResolvedTarget) -> list[tuple[dict[str, Any], str | None]]:
    """Return list of (sanitized_descriptor, host_mapped_path_or_None)."""
    from subtitles.tools.subsync_engines import regular_subtitle_version
    from utilities.path_mappings import path_mappings

    out: list[tuple[dict[str, Any], str | None]] = []
    map_kind = {"episode": "episode", "movie": "movie", "sports": "sports"}.get(
        rt.media_type
    )
    for item in rt.raw_subtitles:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        code, hi, forced = _parse_lang_tag(item[0])
        raw_path = item[1]
        embedded = raw_path in (None, "")
        mapped: str | None = None
        fmt = "srt"
        fver = None
        if not embedded:
            path_str = str(raw_path)
            if rt.media_type == "source":
                mapped = path_str
            else:
                try:
                    mapped = path_mappings.path_replace_instance(
                        path_str, rt.arr_instance_id, map_kind
                    )
                except Exception:
                    mapped = path_str
            mapped_str = str(mapped or path_str)
            mapped = mapped_str
            ext = os.path.splitext(mapped_str)[1].lstrip(".").lower()
            fmt = ext if ext else "srt"
            fver = _serialize_version(regular_subtitle_version(mapped_str))
        desc = {
            "language": code,
            "hi": hi,
            "forced": forced,
            "embedded": embedded,
            "format": fmt,
            "filename": os.path.basename(mapped) if not embedded and mapped else None,
            "file_version": fver,
            "combined": (
                not embedded and ".combined." in os.path.basename(mapped or "").lower()
            ),
        }
        out.append((desc, mapped))
    return out


def _profile_languages(profile_id: int | None) -> list[str]:
    if profile_id is None:
        return []
    try:
        from app.database import TableLanguagesProfiles, database, select

        raw_items = database.execute(
            select(TableLanguagesProfiles.items).where(
                TableLanguagesProfiles.profileId == profile_id
            )
        ).scalar_one_or_none()
        if not raw_items:
            return []
        parsed = json.loads(raw_items) if isinstance(raw_items, str) else raw_items
        if not isinstance(parsed, list):
            return []
        langs: list[str] = []
        seen: set[str] = set()
        for entry in parsed:
            raw_lang = entry.get("language") if isinstance(entry, Mapping) else entry
            if not isinstance(raw_lang, str) or not raw_lang.strip():
                continue
            code = _to_alpha2(raw_lang, default="")
            if code and code not in seen:
                seen.add(code)
                langs.append(code)
        return langs
    except Exception:
        return []


def _serialize_target(rt: ResolvedTarget) -> dict[str, Any]:
    from subtitles.tools.subsync_engines import subtitle_source_version

    has_file = bool(rt.video_path and os.path.isfile(rt.video_path))
    subs = [desc for desc, _ in _subtitle_entries(rt)]
    target_obj: dict[str, Any] = {
        "media_type": rt.media_type,
        "id": rt.item_id,
        "arr_instance_id": rt.arr_instance_id,
    }
    if rt.entity is not None:
        target_obj["entity"] = rt.entity
    return {
        "target": target_obj,
        "title": rt.title,
        "year": rt.year,
        "profile_id": rt.profile_id,
        "profile_languages": _profile_languages(rt.profile_id),
        "has_file": has_file,
        "source_version": _serialize_version(subtitle_source_version(rt.video_path))
        if has_file
        else None,
        "audio_languages": list(rt.audio_language),
        "subtitles": subs,
        "missing_subtitles": list(rt.missing_subtitles),
        "entity": rt.entity,
        "tmdb_id": rt.tmdb_id,
        "tvdb_id": rt.tvdb_id,
        "imdb_id": rt.imdb_id,
        "series_id": rt.series_id,
        "series_title": rt.series_title,
        "season_number": rt.season_number,
        "episode_number": rt.episode_number,
        "league_id": rt.league_id,
        "league_title": rt.league_title,
        "sport": rt.sport,
        "season": rt.season,
        "seasons": list(rt.seasons) if rt.seasons is not None else [],
        "source_group_id": rt.source_group_id,
        "source_kind": rt.source_kind,
    }


def _duration_seconds(video_path: str | None) -> float | None:
    """How long the video runs, or None when that cannot be read. Starts ffprobe, so not for lists."""
    if not video_path or not os.path.isfile(video_path):
        return None
    try:
        from utilities.waveform_peaks import _duration

        seconds = _duration(video_path)
    except Exception:
        logger.debug("Could not read a video's duration", exc_info=True)
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _find_indexed_subtitle(
    rt: ResolvedTarget, sub_ref: Any
) -> tuple[dict[str, Any], str]:
    if not isinstance(sub_ref, Mapping):
        raise _err("invalid", "subtitle_ref must be an object.")
    wanted_lang, ref_hi, ref_forced = _parse_lang_tag(sub_ref.get("language"))
    if "hi" in sub_ref:
        ref_hi = bool(sub_ref["hi"])
    if "forced" in sub_ref:
        ref_forced = bool(sub_ref["forced"])
    wanted_ver = sub_ref.get("file_version")
    raw_filename = sub_ref.get("filename")
    wanted_filename: str | None = None
    if raw_filename is not None:
        if (
            not isinstance(raw_filename, str)
            or not raw_filename.strip()
            or "/" in raw_filename
            or "\\" in raw_filename
            or raw_filename in (".", "..")
            or os.path.basename(raw_filename) != raw_filename
        ):
            raise _err("invalid", "subtitle_ref.filename must be a plain file name.")
        wanted_filename = raw_filename
    raw_format = sub_ref.get("format")
    wanted_format = (
        str(raw_format).strip().lstrip(".").lower()
        if isinstance(raw_format, str) and raw_format.strip()
        else None
    )

    matches: list[tuple[dict[str, Any], str]] = []
    version_mismatch = False
    for desc, mapped in _subtitle_entries(rt):
        if desc["embedded"] or not mapped:
            continue
        if (
            desc["language"] == wanted_lang
            and desc["hi"] == ref_hi
            and desc["forced"] == ref_forced
        ):
            if (
                wanted_filename is not None
                and os.path.basename(mapped) != wanted_filename
            ):
                continue
            if wanted_format is not None and desc["format"] != wanted_format:
                continue
            if wanted_ver is not None and desc["file_version"] != wanted_ver:
                version_mismatch = True
                continue
            matches.append((desc, mapped))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise _err(
            "invalid",
            "Multiple indexed subtitles match this subtitle_ref; specify filename or format.",
        )
    if version_mismatch:
        raise _err("conflict", "Indexed subtitle file version no longer matches.")
    raise _err("not_found", "Matching indexed external subtitle was not found.")


# --------------------------------------------------------------------------- host.media.v1


def host_media_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    op = payload.get("op")
    if op == "resolve_instance":
        media_type = str(payload.get("media_type") or "")
        iid = resolve_instance_id(
            media_type, payload.get("arr_instance_id"), payload.get("arr_instance_key")
        )
        return {"arr_instance_id": iid}
    if op == "get_item":
        raw_target = payload.get("target")
        if isinstance(raw_target, Mapping):
            target_mt = str(raw_target.get("media_type") or "").strip().lower()
            target_entity = str(raw_target.get("entity") or "").strip().lower() or None
            if target_mt == "series":
                rt = resolve_series_target(raw_target)
            elif target_mt == "sports" and target_entity == "league":
                rt = resolve_sports_league_target(raw_target)
            elif target_mt == "source" and target_entity == "group":
                rt = resolve_source_group_target(raw_target)
            else:
                rt = resolve_media_target(raw_target)
        else:
            rt = resolve_media_target(raw_target)
        return {
            "item": {
                **_serialize_target(rt),
                "duration_seconds": _duration_seconds(rt.video_path),
            }
        }
    if op == "list_items":
        media_types = payload.get("media_types") or [
            "episode",
            "movie",
            "sports",
            "source",
        ]
        if not isinstance(media_types, list):
            raise _err("invalid", "media_types must be a list.")
        raw_limit = payload.get("limit", 100)
        if (
            isinstance(raw_limit, bool)
            or not isinstance(raw_limit, int)
            or raw_limit < 1
        ):
            raise _err("invalid", "limit must be a positive integer.")
        limit = min(raw_limit, MAX_LIST_ITEMS)
        raw_offset = payload.get("offset", 0)
        if (
            isinstance(raw_offset, bool)
            or not isinstance(raw_offset, int)
            or raw_offset < 0
        ):
            raise _err("invalid", "offset must be a non-negative integer.")
        profile_ids = payload.get("profile_ids")
        pid_set = (
            {
                int(x)
                for x in profile_ids
                if isinstance(x, int) and not isinstance(x, bool)
            }
            if isinstance(profile_ids, list)
            else None
        )
        missing_only = bool(payload.get("missing_only", False))
        filter_series_id = _norm_int(payload.get("series_id"))
        filter_source_group_id = _norm_int(payload.get("source_group_id"))
        filter_league_id = _norm_int(payload.get("league_id"))
        filter_season = _norm_int(
            payload.get("season_number")
            if payload.get("season_number") is not None
            else payload.get("season")
        )
        raw_arr_instance_id = payload.get("arr_instance_id")
        raw_arr_instance_key = payload.get("arr_instance_key")
        has_instance_filter = (
            raw_arr_instance_id is not None or raw_arr_instance_key not in (None, "")
        )

        def _resolve_list_instance(norm_type: str) -> tuple[bool, int | None]:
            if not has_instance_filter:
                return (True, None)
            try:
                inst = resolve_instance_id(
                    norm_type, raw_arr_instance_id, raw_arr_instance_key
                )
                return (True, inst)
            except HostCallError as exc:
                if len(media_types) > 1 and exc.code == "not_found":
                    return (False, None)
                raise

        from app.database import (
            TableEpisodes,
            TableMovies,
            TableShows,
            TableSportsEvents,
            database,
            select,
        )

        items: list[dict[str, Any]] = []
        seen = 0
        for mtype in media_types:
            norm = "episode" if mtype == "series" else str(mtype)
            if len(items) >= limit:
                break
            if norm == "episode":
                ok_inst, filter_inst_id = _resolve_list_instance("episode")
                if not ok_inst:
                    continue
                from sqlalchemy import and_, or_

                same_owner = or_(
                    TableEpisodes.arr_instance_id == TableShows.arr_instance_id,
                    and_(
                        TableEpisodes.arr_instance_id.is_(None),
                        TableShows.arr_instance_id.is_(None),
                    ),
                )
                stmt = (
                    select(
                        TableEpisodes.sonarrEpisodeId,
                        TableEpisodes.arr_instance_id,
                        TableShows.profileId,
                        TableEpisodes.missing_subtitles,
                    )
                    .join(
                        TableShows,
                        and_(
                            TableEpisodes.sonarrSeriesId == TableShows.sonarrSeriesId,
                            same_owner,
                        ),
                    )
                    .order_by(TableEpisodes.id.desc())
                )
                if has_instance_filter:
                    stmt = _scope_owner(
                        stmt, TableEpisodes.arr_instance_id, filter_inst_id
                    )
                if filter_series_id is not None:
                    stmt = stmt.where(TableEpisodes.sonarrSeriesId == filter_series_id)
                if filter_season is not None:
                    stmt = stmt.where(TableEpisodes.season == filter_season)
                for r in database.execute(stmt).all():
                    if pid_set is not None and r.profileId not in pid_set:
                        continue
                    if missing_only and not _parse_json_or_literal(r.missing_subtitles):
                        continue
                    if seen < raw_offset:
                        seen += 1
                        continue
                    try:
                        items.append(
                            _serialize_target(
                                resolve_media_target(
                                    {
                                        "media_type": "episode",
                                        "id": r.sonarrEpisodeId,
                                        "arr_instance_id": r.arr_instance_id,
                                    },
                                    allow_legacy_unscoped=True,
                                )
                            )
                        )
                    except HostCallError:
                        continue
                    if len(items) >= limit:
                        break
            elif norm == "movie":
                ok_inst, filter_inst_id = _resolve_list_instance("movie")
                if not ok_inst:
                    continue
                stmt = select(
                    TableMovies.radarrId,
                    TableMovies.arr_instance_id,
                    TableMovies.profileId,
                    TableMovies.missing_subtitles,
                ).order_by(TableMovies.radarrId.desc())
                if has_instance_filter:
                    stmt = _scope_owner(
                        stmt, TableMovies.arr_instance_id, filter_inst_id
                    )
                for r in database.execute(stmt).all():
                    if pid_set is not None and r.profileId not in pid_set:
                        continue
                    if missing_only and not _parse_json_or_literal(r.missing_subtitles):
                        continue
                    if seen < raw_offset:
                        seen += 1
                        continue
                    try:
                        items.append(
                            _serialize_target(
                                resolve_media_target(
                                    {
                                        "media_type": "movie",
                                        "id": r.radarrId,
                                        "arr_instance_id": r.arr_instance_id,
                                    },
                                    allow_legacy_unscoped=True,
                                )
                            )
                        )
                    except HostCallError:
                        continue
                    if len(items) >= limit:
                        break
            elif norm == "sports":
                ok_inst, filter_inst_id = _resolve_list_instance("sports")
                if not ok_inst:
                    continue
                stmt = select(
                    TableSportsEvents.id,
                    TableSportsEvents.arr_instance_id,
                    TableSportsEvents.missing_subtitles,
                ).order_by(TableSportsEvents.id.desc())
                if has_instance_filter:
                    stmt = _scope_owner(
                        stmt, TableSportsEvents.arr_instance_id, filter_inst_id
                    )
                if filter_league_id is not None:
                    stmt = stmt.where(TableSportsEvents.league_id == filter_league_id)
                if filter_season is not None:
                    stmt = stmt.where(TableSportsEvents.season == filter_season)
                for r in database.execute(stmt).all():
                    if missing_only and not _parse_json_or_literal(r.missing_subtitles):
                        continue
                    try:
                        rt = resolve_media_target(
                            {
                                "media_type": "sports",
                                "id": r.id,
                                "arr_instance_id": r.arr_instance_id,
                            },
                            allow_legacy_unscoped=True,
                        )
                    except Exception:
                        continue
                    if pid_set is not None and rt.profile_id not in pid_set:
                        continue
                    if seen < raw_offset:
                        seen += 1
                        continue
                    items.append(_serialize_target(rt))
                    if len(items) >= limit:
                        break
            elif norm == "source":
                if has_instance_filter:
                    if len(media_types) == 1:
                        raise _err(
                            "invalid",
                            "arr_instance_id and arr_instance_key are not supported for source items.",
                        )
                    continue
                from media_sources import repository

                page_size = min(MAX_LIST_ITEMS, max(50, limit))
                src_offset = 0
                while len(items) < limit:
                    batch = repository.list_items(limit=page_size, offset=src_offset)
                    if not batch:
                        break
                    for r in batch:
                        if (
                            filter_source_group_id is not None
                            and getattr(r, "group_id", None) != filter_source_group_id
                        ):
                            continue
                        if filter_season is not None:
                            r_season = _norm_int(getattr(r, "season", None))
                            if (
                                r_season is None
                                and getattr(r, "kind", None) == "sports_event"
                            ):
                                r_season = _norm_int(getattr(r, "year", None))
                            if r_season != filter_season:
                                continue
                        if missing_only and not _parse_json_or_literal(
                            getattr(r, "missing_subtitles", None)
                        ):
                            continue
                        try:
                            rt = resolve_media_target(
                                {"media_type": "source", "id": r.id}
                            )
                        except Exception:
                            continue
                        if pid_set is not None and rt.profile_id not in pid_set:
                            continue
                        if seen < raw_offset:
                            seen += 1
                            continue
                        items.append(_serialize_target(rt))
                        if len(items) >= limit:
                            break
                    if len(batch) < page_size:
                        break
                    src_offset += len(batch)
        return {"items": items}
    raise _err("unsupported", "Unsupported host.media.v1 operation.")


# --------------------------------------------------------------------------- host.subtitles.v1


def _validate_destination_override(
    destination_override: str, ext: str, save_copy_suffix: str | None
) -> str:
    if not save_copy_suffix:
        dest_ext = os.path.splitext(destination_override)[1].lstrip(".").lower()
        if dest_ext and dest_ext != ext:
            raise _err(
                "invalid",
                f"Output format '{ext}' does not match destination extension '.{dest_ext}'.",
            )
    return destination_override


def _matching_external_subtitles(
    rt: ResolvedTarget, lang_code: str, hi: bool, forced: bool
) -> list[tuple[dict[str, Any], str, str]]:
    matched: list[tuple[dict[str, Any], str, str]] = []
    for desc, mapped in _subtitle_entries(rt):
        if desc["embedded"] or not mapped:
            continue
        if (
            desc["language"] == lang_code
            and desc["hi"] == hi
            and desc["forced"] == forced
        ):
            entry_ext = os.path.splitext(mapped)[1].lstrip(".").lower()
            matched.append((desc, mapped, entry_ext))
    return matched


def _match_versioned_destination(
    same_ext: Sequence[tuple[dict[str, Any], str]],
    other_ext: Sequence[tuple[dict[str, Any], str, str]],
    *,
    ext: str,
    expected_file_version: str,
    save_copy_suffix: str | None,
) -> str | None:
    for desc, mapped in same_ext:
        if desc["file_version"] == expected_file_version:
            return mapped
    for desc, mapped, entry_ext in other_ext:
        if desc["file_version"] == expected_file_version:
            if entry_ext and not save_copy_suffix:
                raise _err(
                    "invalid",
                    f"Output format '{ext}' does not match existing subtitle extension '.{entry_ext}'.",
                )
            return mapped
    return None


def _resolve_write_destination(
    rt: ResolvedTarget,
    *,
    lang_code: str,
    hi: bool,
    forced: bool,
    ext: str,
    expected_file_version: str | None,
    destination_override: str | None,
    save_copy_suffix: str | None,
) -> str:
    if destination_override is not None:
        return _validate_destination_override(
            destination_override, ext, save_copy_suffix
        )

    entries = _matching_external_subtitles(rt, lang_code, hi, forced)
    same_ext = [(d, p) for d, p, e in entries if e == ext]
    other_ext = [(d, p, e) for d, p, e in entries if e != ext]
    if expected_file_version is not None:
        versioned = _match_versioned_destination(
            same_ext,
            other_ext,
            ext=ext,
            expected_file_version=expected_file_version,
            save_copy_suffix=save_copy_suffix,
        )
        if versioned is not None:
            return versioned
    if same_ext:
        return same_ext[0][1]
    if save_copy_suffix and other_ext:
        return other_ext[0][1]

    from subtitles.tools.embedded_extract import output_paths

    candidates = output_paths(
        rt.video_path, lang_code, hi, forced, (f".{ext}",), create=True
    )
    return (
        candidates[0]
        if candidates
        else f"{os.path.splitext(rt.video_path)[0]}.{lang_code}.{ext}"
    )


def _apply_save_copy_suffix(
    destination: str, lang_code: str, ext: str, save_copy_suffix: str
) -> str:
    safe_suffix = re.sub(r"[^A-Za-z0-9_-]+", "", str(save_copy_suffix))[:24] or "copy"
    stem, _cur_ext = os.path.splitext(destination)
    # Keep trailing language and HI/forced tokens (e.g. .en.hi.forced) at the end
    # so Bazarr reindexing and media servers preserve language and flag detection.
    trailing_tokens: list[str] = []
    flag_tokens = {"hi", "sdh", "cc", "forced"}
    while "." in stem:
        base, tail = stem.rsplit(".", 1)
        if tail.lower() in flag_tokens:
            trailing_tokens.insert(0, tail)
            stem = base
        else:
            break
    if lang_code and stem.lower().endswith(f".{lang_code.lower()}"):
        cut = len(lang_code) + 1
        trailing_tokens.insert(0, stem[-(cut - 1) :])
        stem = stem[:-cut]
    suffix_part = ".".join([safe_suffix, *trailing_tokens])
    return f"{stem}.{suffix_part}.{ext}"


def _record_plugin_write_history(
    rt: ResolvedTarget,
    destination: str,
    language_tag: str,
    history_note: str | None,
    provider_label: str,
) -> None:
    note = history_note or f"Updated by {provider_label}"
    source_ctx = getattr(rt, "source_context", None)
    if rt.media_type == "source" and source_ctx is not None:
        from media_sources.subtitle_tools import log_source_edit

        with contextlib.suppress(Exception):
            log_source_edit(source_ctx, destination, language_tag, note)
        return
    logger.info(
        "BAZARR %s updated %s subtitle (%s): %s",
        provider_label,
        rt.media_type,
        language_tag,
        note,
    )


def _notify_arr_after_write(rt: ResolvedTarget) -> None:
    with contextlib.suppress(Exception):
        from app.database import database
        from arr_instances.resolution import client_for_instance

        arr_client = (
            client_for_instance(database, rt.arr_instance_id, enabled_only=False)
            if rt.arr_instance_id is not None
            else None
        )
        if rt.media_type == "episode" and rt.series_id is not None:
            from sonarr.notify import notify_sonarr

            notify_sonarr(rt.series_id, arr_client=arr_client)
        elif rt.media_type == "movie":
            from radarr.notify import notify_radarr

            notify_radarr(rt.item_id, arr_client=arr_client)


def _replace_subtitle_file(
    destination: str,
    orig_destination: str,
    content: bytes,
    *,
    expected_file_version: str | None,
    create_backup: bool,
) -> str | None:
    from subtitles.new_subtitle import write_bytes_atomically
    from subtitles.tools.subsync_engines import regular_subtitle_version
    from utilities.post_processing import set_chmod

    if expected_file_version is not None:
        actual = _serialize_version(regular_subtitle_version(orig_destination))
        if actual != expected_file_version:
            raise _err("conflict", "Subtitle file changed before write.")
    if create_backup and os.path.isfile(destination):
        _backup_subtitle(destination)
    parent = os.path.dirname(destination) or "."
    os.makedirs(parent, exist_ok=True)
    write_bytes_atomically(destination, content, replace=True)
    with contextlib.suppress(Exception):
        set_chmod(subtitles_path=destination)
    return _serialize_version(regular_subtitle_version(destination))


def _write_subtitle_atomically(
    rt: ResolvedTarget,
    *,
    content: bytes,
    language: str,
    hi: bool,
    forced: bool,
    fmt: str,
    expected_file_version: str | None,
    create_backup: bool,
    destination_override: str | None = None,
    save_copy_suffix: str | None = None,
    history_note: str | None = None,
    provider_label: str = "plugin",
) -> tuple[str, str | None]:
    """Atomic subtitle write across episode, movie, sports, and source."""
    from subtitles.tools.embedded_extract import reindex
    from subtitles.tools.subsync_engines import (
        subtitle_mutation,
        subtitle_write_locks,
    )

    ext = fmt.lstrip(".").lower()
    if ext not in ALLOWED_FORMATS:
        ext = "srt"
    lang_code, _, _ = _parse_lang_tag(language)
    destination = _resolve_write_destination(
        rt,
        lang_code=lang_code,
        hi=hi,
        forced=forced,
        ext=ext,
        expected_file_version=expected_file_version,
        destination_override=destination_override,
        save_copy_suffix=save_copy_suffix,
    )
    orig_destination = destination
    if save_copy_suffix:
        destination = _apply_save_copy_suffix(
            destination, lang_code, ext, save_copy_suffix
        )

    track = SimpleNamespace(
        media_type=rt.media_type,
        media_id=rt.item_id,
        local_id=rt.item_id,
        series_id=rt.series_id,
        arr_instance_id=rt.arr_instance_id,
        video_path=rt.video_path,
        db_path=rt.db_path,
        language=lang_code,
        language_code=_format_lang_tag(lang_code, hi, forced),
        hi=hi,
        forced=forced,
        label=lang_code,
        source_context=getattr(rt, "source_context", None),
    )

    if rt.media_type == "sports":
        from sportarr.subtitles import (
            candidate_signature,
            sports_file_publication,
            sports_manual_operation,
        )

        with sports_manual_operation(rt.item_id, rt.arr_instance_id) as (
            sctx,
            _val,
            _guard,
            _vp,
        ):
            sig = candidate_signature(sctx)
            with (
                subtitle_write_locks(sctx.mapped_path, destination),
                sports_file_publication(sctx, sig, output_path=destination),
            ):
                new_ver = _replace_subtitle_file(
                    destination,
                    orig_destination,
                    content,
                    expected_file_version=expected_file_version,
                    create_backup=create_backup,
                )
            _record_plugin_write_history(
                rt, destination, track.language_code, history_note, provider_label
            )
            reindex(track)
            return destination, new_ver

    mutation_kwargs: dict[str, Any] = {}
    if rt.media_type == "source":
        from media_sources.indexer import SourcePublicationOwnerIndex

        mutation_kwargs["ownership_index"] = SourcePublicationOwnerIndex()

    with subtitle_mutation(rt.video_path, destination, **mutation_kwargs):
        new_ver = _replace_subtitle_file(
            destination,
            orig_destination,
            content,
            expected_file_version=expected_file_version,
            create_backup=create_backup,
        )
    _record_plugin_write_history(
        rt, destination, track.language_code, history_note, provider_label
    )
    reindex(track)
    _notify_arr_after_write(rt)
    return destination, new_ver


def _subtitle_extensions() -> frozenset[str]:
    from subliminal.subtitle import SUBTITLE_EXTENSIONS

    return frozenset(ext.lower() for ext in SUBTITLE_EXTENSIONS) | {".idx", ".sup"}


def _caller_has_permission(
    caller_id: str,
    permission: str,
    caller_permissions: Iterable[str] | None = None,
) -> bool:
    if caller_permissions is not None:
        return permission in caller_permissions
    if not caller_id:
        return False
    row = plugin_host.installation(caller_id)
    if not is_installation_active_and_enabled(caller_id, row):
        return False
    manifest = row.get("manifest") if isinstance(row, Mapping) else None
    return plugin_host.manifest_has_permission(manifest, permission)


def _validate_media_write_video_path(video_path: str | None) -> str | None:
    if not isinstance(video_path, str):
        return None
    cleaned = video_path.strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or not os.path.isabs(cleaned)
        or ".." in re.split(r"[\\/]", cleaned)
    ):
        return None
    try:
        st = os.lstat(cleaned)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return cleaned


def _has_symlink_below(base_dir: str, candidate: str) -> bool:
    try:
        rel = Path(candidate).relative_to(base_dir)
    except ValueError:
        return True
    cur = Path(base_dir)
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _validate_sidecar_subtitle_path(rt: ResolvedTarget, candidate_path: str) -> str:
    """Validate that ``candidate_path`` is a regular sidecar subtitle inside ``dirname(rt.video_path)``."""
    if not isinstance(candidate_path, str) or not candidate_path.strip():
        raise _err("invalid", "Subtitle path must be a non-empty string.")
    if (
        "\x00" in candidate_path
        or not os.path.isabs(candidate_path)
        or ".." in re.split(r"[\\/]", candidate_path)
    ):
        raise _err("denied", "Subtitle path is invalid.")
    if not rt.video_path or not os.path.isfile(rt.video_path):
        raise _err("not_found", "Target video file does not exist.")
    try:
        st = os.lstat(candidate_path)
    except FileNotFoundError:
        raise _err("not_found", "Subtitle file does not exist.") from None
    except OSError:
        raise _err("denied", "Subtitle file could not be accessed.") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise _err("denied", "Subtitle path must be a regular non-symlink file.")

    real_video = os.path.realpath(rt.video_path)
    real_sub = os.path.realpath(candidate_path)
    lexical_media_dir = os.path.normpath(
        os.path.abspath(os.path.dirname(os.path.abspath(rt.video_path)))
    )
    real_media_dir = os.path.realpath(lexical_media_dir)
    if real_sub == real_video:
        raise _err("denied", "Refusing to delete the target video file.")
    try:
        if os.path.samefile(candidate_path, rt.video_path):
            raise _err("denied", "Refusing to delete the target video file.")
    except OSError:
        raise _err("denied", "Target media file could not be verified.") from None
    try:
        common = os.path.commonpath([real_media_dir, real_sub])
    except ValueError:
        common = ""
    if common != real_media_dir or real_sub == real_media_dir:
        raise _err("denied", "Subtitle path is outside the target media directory.")

    cand_lex = os.path.normpath(os.path.abspath(candidate_path))
    if not (
        (
            cand_lex.startswith(lexical_media_dir.rstrip(os.sep) + os.sep)
            and not _has_symlink_below(lexical_media_dir, cand_lex)
        )
        or (
            cand_lex.startswith(real_media_dir.rstrip(os.sep) + os.sep)
            and not _has_symlink_below(real_media_dir, cand_lex)
        )
    ):
        raise _err(
            "denied", "Subtitle path traverses a symlink inside the media directory."
        )

    ext = os.path.splitext(real_sub)[1].lower()
    if ext not in _subtitle_extensions():
        raise _err(
            "denied",
            f"Refusing to delete non-subtitle file extension '{ext or '(none)'}'.",
        )
    return candidate_path


def _resolve_media_write_paths(
    rt: ResolvedTarget,
    *,
    host_subtitle_path: str | None = None,
    subtitle_ref: Any = None,
) -> tuple[str | None, str | None, list[str]]:
    """Return ``(video_path, subtitle_path, extra_read_files)`` for a host-resolved target."""
    valid_video = _validate_media_write_video_path(rt.video_path)
    if valid_video is None:
        return None, None, []

    valid_exts = _subtitle_extensions()

    def _check_sub_candidate(path: str | None) -> str | None:
        if not isinstance(path, str):
            return None
        cleaned = path.strip()
        if (
            not cleaned
            or "\x00" in cleaned
            or not os.path.isabs(cleaned)
            or ".." in re.split(r"[\\/]", cleaned)
        ):
            return None
        try:
            st = os.lstat(cleaned)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        try:
            if os.path.samefile(cleaned, valid_video):
                return None
        except OSError:
            return None
        if os.path.splitext(cleaned)[1].lower() not in valid_exts:
            return None
        return cleaned

    sub_path = _check_sub_candidate(host_subtitle_path)
    if sub_path is None and isinstance(subtitle_ref, Mapping):
        try:
            _desc, mapped = _find_indexed_subtitle(rt, subtitle_ref)
        except HostCallError:
            mapped = None
        sub_path = _check_sub_candidate(mapped)

    extra_reads: list[str] = []
    if sub_path is not None:
        real_media_dir = os.path.realpath(os.path.dirname(os.path.abspath(valid_video)))
        real_sub = os.path.realpath(sub_path)
        try:
            inside = os.path.commonpath([real_media_dir, real_sub]) == real_media_dir
        except ValueError:
            inside = False
        if not inside:
            extra_reads.append(sub_path)
    return valid_video, sub_path, extra_reads


def _reindex_media_target(rt: ResolvedTarget) -> None:
    """Re-scan Bazarr's subtitle index for ``rt`` with fresh embedded track probing."""
    from app.event_handler import event_stream

    if rt.media_type == "source":
        from media_sources.indexer import index_and_notify_item

        if rt.source_context is None:
            raise _err("not_found", "Source context could not be resolved.")
        index_and_notify_item(rt.source_context)
        return
    if rt.media_type == "sports":
        from subtitles.indexer.sports import store_subtitles_sports

        store_subtitles_sports(rt.item_id, rt.arr_instance_id, use_cache=False)
        with contextlib.suppress(Exception):
            event_stream(type="sports", action="update", payload=rt.item_id)
        return
    if rt.media_type == "episode":
        from subtitles.indexer.series import store_subtitles

        store_subtitles(
            rt.db_path,
            rt.video_path,
            use_cache=False,
            arr_instance_id=rt.arr_instance_id,
        )
        with contextlib.suppress(Exception):
            if rt.series_id is not None:
                event_stream(type="series", payload=rt.series_id)
            event_stream(type="episode", payload=rt.item_id)
        return
    if rt.media_type == "movie":
        from subtitles.indexer.movies import store_subtitles_movie

        store_subtitles_movie(
            rt.db_path,
            rt.video_path,
            use_cache=False,
            arr_instance_id=rt.arr_instance_id,
        )
        with contextlib.suppress(Exception):
            event_stream(type="movie", payload=rt.item_id)
        return
    raise _err("invalid", f"Unsupported media_type '{rt.media_type}'.")


def _extract_ban_list(raw_ban_list: Any) -> dict[str, list[Any]] | None:
    if raw_ban_list is None:
        return None
    if isinstance(raw_ban_list, Mapping):
        return {
            "must_contain": list(raw_ban_list.get("must_contain") or ()),
            "must_not_contain": list(raw_ban_list.get("must_not_contain") or ()),
        }
    must_contain = getattr(raw_ban_list, "must_contain", None)
    must_not_contain = getattr(raw_ban_list, "must_not_contain", None)
    if must_contain is None and must_not_contain is None:
        return None
    return {
        "must_contain": list(must_contain or ()),
        "must_not_contain": list(must_not_contain or ()),
    }


def _build_filtered_search_pool(base_pool: Any, allowed_providers: list[str]) -> Any:
    from subliminal_patch.core import SZProviderPool

    raw_configs = getattr(base_pool, "provider_configs", None)
    provider_configs = dict(raw_configs) if isinstance(raw_configs, Mapping) else {}
    lang_equals = getattr(base_pool, "lang_equals", None)
    if lang_equals is None:
        lang_equals = getattr(base_pool, "language_equals", None)
    return SZProviderPool(
        providers=allowed_providers,
        provider_configs=provider_configs,
        blacklist=getattr(base_pool, "blacklist", None),
        ban_list=_extract_ban_list(getattr(base_pool, "ban_list", None)),
        throttle_callback=getattr(base_pool, "throttle_callback", None),
        throttle_announce=getattr(base_pool, "throttle_announce", None),
        pre_download_hook=getattr(base_pool, "pre_download_hook", None),
        post_download_hook=getattr(base_pool, "post_download_hook", None),
        language_hook=getattr(base_pool, "language_hook", None),
        language_equals=list(lang_equals) if lang_equals is not None else None,
        adoption_gate=getattr(base_pool, "adoption_gate", None),
    )


def _resolve_search_scope(rt: ResolvedTarget) -> tuple[str, dict[str, Any]]:
    if rt.media_type == "source":
        source_ctx = getattr(rt, "source_context", None)
        if source_ctx is None:
            raise _err("not_found", "Source context could not be resolved.")
        return source_ctx.media_type, {"source": source_ctx}
    if rt.media_type == "sports":
        sports_ctx = getattr(rt, "sports_context", None)
        if sports_ctx is None:
            raise _err("not_found", "Sports context could not be resolved.")
        return "sports", {"context": sports_ctx}
    return ("series" if rt.media_type == "episode" else "movie"), {}


def _filter_search_providers(base_pool: Any, req_providers: Any) -> list[str]:
    from subliminal_patch.core import SZProviderPool

    allowed_providers = [
        p
        for p in (base_pool.providers or ())
        if p not in SZProviderPool._FALLBACK_PROVIDER_NAMES
        and not is_fallback_provider(p)
        and not is_generated_subtitle_provider(p)
    ]
    if req_providers is None:
        return allowed_providers
    if not isinstance(req_providers, list):
        raise _err("invalid", "providers must be a list.")
    wanted_providers = {
        str(p).strip() for p in req_providers if isinstance(p, str) and p.strip()
    }
    return [p for p in allowed_providers if p in wanted_providers]


def _search_score_bounds(
    rt: ResolvedTarget, pool_type: str, payload: Mapping[str, Any]
) -> tuple[float, float]:
    from app.config import settings
    from subtitles.utils import _get_scores

    source_ctx = getattr(rt, "source_context", None)
    use_sports_min = rt.media_type == "sports" or (
        source_ctx is not None and getattr(source_ctx, "kind", None) == "sports_event"
    )
    min_movie = (
        getattr(
            settings.general,
            "minimum_score_sports",
            settings.general.minimum_score_movie,
        )
        if use_sports_min
        else settings.general.minimum_score_movie
    )
    min_score, max_score, _ = _get_scores(
        pool_type,
        min_movie,
        settings.general.minimum_score,
    )
    raw_min_score = payload.get("min_score")
    if isinstance(raw_min_score, (int, float)) and not isinstance(raw_min_score, bool):
        min_score = int(float(raw_min_score) * max_score / 100.0)
    return min_score, max_score


def _handle_subtitle_search(
    rt: ResolvedTarget, payload: Mapping[str, Any], call_temp_dir: Any
) -> dict[str, Any]:
    if not os.path.isfile(rt.video_path):
        raise _err("not_found", "Target video file does not exist.")
    from languages.get_languages import alpha3_from_alpha2
    from subzero.language import Language
    from subtitles.download import _get_pool
    from subtitles.pool import _update_pool
    from subtitles.utils import get_video

    pool_type, scope_kwargs = _resolve_search_scope(rt)
    # The pool keeps the providers of its last search until it is updated.
    _update_pool(pool_type, rt.profile_id, **scope_kwargs)
    base_pool = _get_pool(pool_type, rt.profile_id, **scope_kwargs)
    allowed_providers = _filter_search_providers(base_pool, payload.get("providers"))
    if not allowed_providers:
        return {"found": False}
    lang_raw = str(payload.get("target_language") or "en").strip()
    alpha3 = alpha3_from_alpha2(lang_raw) if len(lang_raw) == 2 else lang_raw
    lang_obj = Language(
        alpha3 or "eng",
        hi=bool(payload.get("hi", False)),
        forced=bool(payload.get("forced", False)),
    )
    video = get_video(
        rt.video_path,
        rt.title,
        rt.scene_name or "None",
        providers=allowed_providers,
        media_type=pool_type,
        **scope_kwargs,
    )
    min_score, max_score = _search_score_bounds(rt, pool_type, payload)
    filtered_pool = _build_filtered_search_pool(base_pool, allowed_providers)
    try:
        with provider_no_subtitle_write():
            filtered = list(filtered_pool.list_subtitles(video, {lang_obj}) or ())
            if not filtered:
                return {"found": False}
            best = filtered_pool.download_best_subtitles(
                filtered,
                video,
                {lang_obj},
                min_score=int(min_score),
                hearing_impaired="force HI" if lang_obj.hi else "don't prefer",
                only_one=True,
                fallback_allowed=False,
            )
    finally:
        with contextlib.suppress(Exception):
            filtered_pool.terminate()
    if not best:
        return {"found": False}
    sub = best[0]
    raw = bytes(sub.content or b"")
    score_pct = (
        round(float(getattr(sub, "score", 0)) * 100.0 / max_score, 2)
        if max_score
        else 0.0
    )
    return {
        "found": True,
        **_encode_bytes(raw, call_temp_dir, "search"),
        "format": str(getattr(sub, "format", None) or "srt"),
        "provider": str(getattr(sub, "provider_name", "") or ""),
        "score": score_pct,
    }


def host_subtitles_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    caller_id: str = "plugin",
    caller_permissions: Iterable[str] | None = None,
    call_temp_dir: Any = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    job_id: int | None = None,
) -> dict[str, Any]:
    _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    op = payload.get("op")
    if op in _MUTATING_SUBTITLE_OPS and subtitle_writes_blocked():
        raise _err(
            "denied", "Subtitle writes are not permitted during provider search."
        )
    rt = resolve_media_target(payload.get("target"))

    if op == "read":
        desc, mapped = _find_indexed_subtitle(rt, payload.get("subtitle_ref"))
        try:
            raw = _read_regular_file_capped(mapped, MAX_SUBTITLE_BYTES)
        except ValueError as exc:
            raise _err("invalid", str(exc)) from None
        except OSError:
            raise _err(
                "not_found", "Subtitle file is missing or not a regular file."
            ) from None
        return {
            **_encode_bytes(raw, call_temp_dir, "read"),
            "format": desc["format"],
            "language": desc["language"],
            "hi": desc["hi"],
            "forced": desc["forced"],
            "file_version": desc["file_version"],
        }

    if op == "write":
        raw = _decode_bytes(payload, call_temp_dir)
        lang = _to_alpha2(payload.get("language"), "en")
        hi = bool(payload.get("hi", False))
        forced = bool(payload.get("forced", False))
        fmt = str(payload.get("format") or "srt").lower()
        expected_ver = payload.get("expected_file_version")
        if expected_ver is not None and not isinstance(expected_ver, str):
            raise _err("invalid", "expected_file_version must be a string.")
        create_backup = bool(payload.get("create_backup", True))
        note = str(payload.get("history_note") or "").strip()[:256] or None
        save_copy_suffix = (
            str(payload.get("output_suffix") or "copy")
            if payload.get("output_mode") == "keep_original_and_save_copy"
            else None
        )
        written_dest, new_ver = _write_subtitle_atomically(
            rt,
            content=raw,
            language=lang,
            hi=hi,
            forced=forced,
            fmt=fmt,
            expected_file_version=expected_ver,
            create_backup=create_backup,
            save_copy_suffix=save_copy_suffix,
            history_note=note,
            provider_label=caller_id,
        )
        tracker = _HOST_VERSION_TRACKER.get()
        if tracker is not None and new_ver is not None:
            tracked_path = tracker.get("path")
            if tracked_path is None or os.path.realpath(written_dest) == tracked_path:
                tracker["file_version"] = new_ver
        ext = fmt.lstrip(".").lower()
        if ext not in ALLOWED_FORMATS:
            ext = "srt"
        return {
            "file_version": new_ver,
            "language": _parse_lang_tag(lang)[0],
            "hi": hi,
            "forced": forced,
            "format": ext,
        }

    if op == "transcribe":
        if not os.path.isfile(rt.video_path):
            raise _err("not_found", "Target video file does not exist.")
        from subtitles import whisper_runtime

        target_lang = str(payload.get("target_language") or "en").strip()
        raw_params = payload.get("params")
        t_params: Mapping[str, Any] = (
            raw_params if isinstance(raw_params, Mapping) else {}
        )
        search_ctx = hub_caps.current_search_context()
        if search_ctx is not None:
            keys = search_ctx.get("attempted_transcriber_keys")
            if isinstance(keys, set):
                keys.add(hub_caps.transcriber_attempt_key(rt.video_path, target_lang))
                if (
                    target_lang.lower() == "auto"
                    and search_ctx.get("target_language") is not None
                ):
                    keys.add(
                        hub_caps.transcriber_attempt_key(
                            rt.video_path, search_ctx["target_language"]
                        )
                    )
        res = whisper_runtime.transcribe_video(
            rt.video_path,
            target_lang,
            audio_languages=rt.audio_language or None,
            task=str(t_params["task"]) if t_params.get("task") else None,
            on_progress=on_progress,
            cancel_check=(lambda: bool(cancelled and cancelled.is_set())),
        )
        if isinstance(res, Mapping) and res.get("empty"):
            raise _err("not_found", "Transcriber produced no subtitle cues.")
        raw_out: bytes | None = None
        if (
            isinstance(res, Mapping)
            and isinstance(res.get("content_b64"), str)
            and res.get("content_b64")
        ):
            try:
                raw_out = base64.b64decode(res["content_b64"], validate=True)
            except (ValueError, TypeError):
                raise _err(
                    "failed", "Transcriber returned invalid base64 content."
                ) from None
        elif isinstance(res, Mapping) and isinstance(res.get("srt"), str):
            raw_out = res["srt"].encode("utf-8")
        elif isinstance(res, Mapping) and isinstance(res.get("content"), str):
            raw_out = res["content"].encode("utf-8")
        if not raw_out or not raw_out.strip():
            raise _err("failed", "Transcriber returned no subtitle content.")
        out_lang = (
            str(res.get("output_language") or res.get("language") or target_lang)
            if isinstance(res, Mapping)
            else target_lang
        )
        return {
            **_encode_bytes(raw_out, call_temp_dir, "transcribe"),
            "format": str(res.get("format") or "srt")
            if isinstance(res, Mapping)
            else "srt",
            "language": out_lang,
        }

    if op == "translate":
        import pysubs2
        from app.jobs_queue import JobCancelled
        from secret_store.scrub import scrub_text
        from subtitles.tools.translate.runtime.dispatch import (
            DispatchFailed,
            Dispatcher,
            GateClosed,
            JobSpec,
        )

        raw = _decode_bytes(payload, call_temp_dir)
        fmt = str(payload.get("format") or "srt").lstrip(".").lower()
        if fmt not in ALLOWED_FORMATS:
            raise _err("invalid", f"Unsupported subtitle format '{fmt}'.")
        src_lang = str(payload.get("source_language") or "auto")
        dst_lang = str(payload.get("target_language") or "").strip()
        if not dst_lang:
            raise _err("invalid", "target_language is required.")
        pinned_conn_id = None
        raw_conn_id = payload.get("connection_id")
        if raw_conn_id not in (None, ""):
            try:
                if isinstance(raw_conn_id, bool):
                    raise ValueError("bool")
                pinned_conn_id = int(raw_conn_id)
                if pinned_conn_id <= 0:
                    raise ValueError("non-positive")
            except (TypeError, ValueError):
                raise _err(
                    "invalid", "connection_id must be a positive integer."
                ) from None
        subs = pysubs2.SSAFile.from_string(
            raw.decode("utf-8", errors="replace"), format_=fmt
        )
        dialogue_events = [ev for ev in subs.events if not ev.is_comment]
        lines = [ev.text for ev in dialogue_events]
        run_key = str(job_id) if job_id is not None else uuid.uuid4().hex[:12]

        def _check_translate_cancel() -> None:
            if cancelled is not None and cancelled.is_set():
                raise JobCancelled("Cancelled", job_id=job_id)

        spec = JobSpec(
            source_key=f"plugin:{caller_id}:{run_key}",
            target_key=f"translate:{dst_lang}",
            lines=lines,
            source_language=src_lang,
            target_language=dst_lang,
            media={"type": rt.media_type, "title": rt.title, "year": rt.year},
            history_media={
                "media_type": rt.media_type,
                "media_id": rt.item_id,
                "media_title": rt.title,
                "arr_instance_id": rt.arr_instance_id,
            },
            pinned_connection_id=pinned_conn_id,
            queue_job_id=job_id,
            check_cancel=_check_translate_cancel,
        )
        try:
            outcome = Dispatcher().run(spec)
        except JobCancelled as exc:
            raise _err("cancelled", "Translation cancelled.") from exc
        except (DispatchFailed, GateClosed) as exc:
            code = (
                "budget_exceeded"
                if "cap"
                in str(
                    getattr(exc, "error_class", "") or getattr(exc, "reason", "")
                ).lower()
                else "failed"
            )
            raise _err(code, scrub_text(str(exc))) from exc
        if outcome.lines is None or len(outcome.lines) != len(dialogue_events):
            raise _err("failed", "Translation produced incomplete output.")
        for ev, new_text in zip(dialogue_events, outcome.lines):
            ev.text = new_text
        if outcome.complete is not None:
            outcome.complete()
        out_bytes = subs.to_string(fmt).encode("utf-8")
        return {
            **_encode_bytes(out_bytes, call_temp_dir, "translate"),
            "format": fmt,
            "language": dst_lang,
        }

    if op == "run_tool":
        tool = str(payload.get("tool") or "").strip().lower()
        raw_params = payload.get("params")
        params: Mapping[str, Any] = (
            raw_params if isinstance(raw_params, Mapping) else {}
        )
        fmt = str(payload.get("format") or "srt").lower()
        if fmt not in ALLOWED_FORMATS:
            fmt = "srt"
        lang = _to_alpha2(payload.get("language"), "en")
        with tempfile.TemporaryDirectory(prefix="bazarr_htool_") as stage:
            os.chmod(stage, 0o700)
            if tool in ("sync", "sync_check", "mods"):
                raw = _decode_bytes(payload, call_temp_dir)
                safe_lang = (
                    _SAFE_NAME_RE.sub(
                        "_", lang.replace("/", "_").replace("\\", "_")
                    ).strip(".")[:32]
                    or "en"
                )
                staged = os.path.join(stage, f"staged.{safe_lang}.{fmt}")
                Path(staged).write_bytes(raw)
                if tool == "sync_check":
                    from app.jobs_queue import JobCancelled
                    from subtitles.tools.sync_check import (
                        UnknownEngineError,
                        check_sync,
                    )

                    if bool(payload.get("forced", False)):
                        raise _err(
                            "unsupported",
                            "A forced subtitle has too few lines to check against the audio.",
                        )
                    if not os.path.isfile(rt.video_path):
                        raise _err("not_found", "Target video file does not exist.")
                    try:
                        measured = check_sync(
                            rt.video_path,
                            staged,
                            engines=params.get("engines"),
                            language=lang,
                            hi=bool(payload.get("hi", False)),
                            arr_instance_id=rt.arr_instance_id,
                            job_id=job_id,
                            cancel=cancelled,
                        )
                    except UnknownEngineError as exc:
                        raise _err("invalid", str(exc)) from exc
                    except JobCancelled as exc:
                        raise _err("cancelled", "The check was cancelled.") from exc
                    return {"engines": measured}
                extra: dict[str, Any] = {}
                if tool == "sync":
                    from subtitles.sync import sync_subtitles
                    from subtitles.tools.subsync_engines import OUTPUT_MODE_OVERWRITE

                    synced = sync_subtitles(
                        video_path=rt.video_path,
                        srt_path=staged,
                        srt_lang=lang,
                        forced=bool(payload.get("forced", False)),
                        hi=bool(payload.get("hi", False)),
                        percent_score=0,
                        force_sync=True,
                        job_id=job_id,
                        owns_job_progress=False,
                        track_job_progress=False,
                        arr_instance_id=rt.arr_instance_id,
                        max_offset_seconds=params.get("max_offset_seconds"),
                        gss=params.get("gss"),
                        no_fix_framerate=params.get("no_fix_framerate"),
                        # Only the staged file is returned, whatever the user keeps for their own syncs.
                        output_mode=OUTPUT_MODE_OVERWRITE,
                    )
                    extra["synced"] = synced is True
                else:
                    from subtitles.tools.mods import subtitles_apply_mods

                    mods = params.get("mods")
                    if not isinstance(mods, list) or not mods:
                        raise _err(
                            "invalid", "mods tool requires a non-empty mods list."
                        )
                    subtitles_apply_mods(
                        language=lang,
                        subtitle_path=staged,
                        mods=[str(m) for m in mods],
                        video_path=rt.video_path,
                        arr_instance_id=rt.arr_instance_id,
                    )
                out_bytes = Path(staged).read_bytes()
                return {
                    **_encode_bytes(out_bytes, call_temp_dir, tool),
                    "format": fmt,
                    **extra,
                }
            if tool == "extract":
                from subtitles.tools.embedded_extract import (
                    ExtractionError,
                    NotExtractable,
                    TrackNotFound,
                    _extract_files,
                    resolve_track,
                )

                try:
                    track = resolve_track(
                        rt.media_type,
                        rt.item_id,
                        rt.arr_instance_id,
                        lang,
                        bool(payload.get("hi", False)),
                        bool(payload.get("forced", False)),
                    )
                    exts, files = _extract_files(
                        track, params.get("codec"), stage, text_only=True
                    )
                except (NotExtractable, TrackNotFound) as exc:
                    raise _err("not_found", str(exc)) from exc
                except ExtractionError as exc:
                    raise _err("invalid", str(exc)) from exc
                if not files:
                    raise _err(
                        "not_found", "No matching embedded text track was extracted."
                    )
                out_fmt = str(exts[0]).lstrip(".").lower()
                return {
                    **_encode_bytes(
                        Path(files[0]).read_bytes(), call_temp_dir, "extract"
                    ),
                    "format": out_fmt,
                }
            if tool == "ocr":
                from languages.get_languages import alpha3_from_alpha2
                from subtitles.tools.embedded_extract import (
                    ExtractionError,
                    NotExtractable,
                    TrackNotFound,
                    resolve_track,
                )
                from subtitles.tools.embedded_ocr import (
                    OcrBusy,
                    bitmap_family,
                    ocr_codec,
                    ocr_engine,
                    ocr_stream,
                    one_run_at_a_time,
                    subtitle_canvas,
                )
                from subtitles.tools.ocr.pipeline import run_ocr
                from subtitles.tools.ocr.tesseract import ocr_available

                if not ocr_available():
                    raise _err(
                        "unavailable", "OCR is not available on this installation."
                    )
                try:
                    track = resolve_track(
                        rt.media_type,
                        rt.item_id,
                        rt.arr_instance_id,
                        lang,
                        bool(payload.get("hi", False)),
                        bool(payload.get("forced", False)),
                    )
                    codec = ocr_codec(track, params.get("codec"))
                    alpha3 = alpha3_from_alpha2(track.language) or track.language
                    with one_run_at_a_time():
                        index = ocr_stream(track, codec)
                        canvas = subtitle_canvas(
                            track.video_path, index, bitmap_family(codec)
                        )
                        res = run_ocr(
                            track.video_path,
                            index,
                            alpha3,
                            ocr_engine(),
                            canvas_size=canvas,
                        )
                except OcrBusy as exc:
                    raise _err("rate_limited", str(exc)) from exc
                except (NotExtractable, TrackNotFound) as exc:
                    raise _err("not_found", str(exc)) from exc
                except ExtractionError as exc:
                    raise _err("invalid", str(exc)) from exc
                return {
                    **_encode_bytes(res.srt.encode("utf-8"), call_temp_dir, "ocr"),
                    "format": "srt",
                }
            raise _err("unsupported", f"Unsupported built-in tool '{tool}'.")

    if op == "search":
        return _handle_subtitle_search(rt, payload, call_temp_dir)

    if op == "delete":
        if not _caller_has_permission(caller_id, "media_write", caller_permissions):
            raise _err(
                "denied",
                "Deleting subtitles requires the media_write permission.",
            )
        expected_ver = payload.get("expected_file_version")
        if expected_ver is not None and not isinstance(expected_ver, str):
            raise _err("invalid", "expected_file_version must be a string.")
        sub_ref = payload.get("subtitle_ref")
        raw_sub_path = payload.get("subtitle_path")
        if raw_sub_path is not None and not isinstance(raw_sub_path, str):
            raise _err("invalid", "subtitle_path must be a string.")

        if sub_ref is not None:
            desc, mapped = _find_indexed_subtitle(rt, sub_ref)
            if raw_sub_path is not None:
                validated_override = _validate_sidecar_subtitle_path(rt, raw_sub_path)
                if os.path.realpath(validated_override) != os.path.realpath(mapped):
                    raise _err("denied", "subtitle_path does not match subtitle_ref.")
            target_sub = _validate_sidecar_subtitle_path(rt, mapped)
            if expected_ver is None and isinstance(sub_ref, Mapping):
                ref_ver = sub_ref.get("file_version")
                if ref_ver is not None:
                    if not isinstance(ref_ver, str):
                        raise _err(
                            "invalid", "subtitle_ref.file_version must be a string."
                        )
                    expected_ver = ref_ver
        elif raw_sub_path is not None:
            target_sub = _validate_sidecar_subtitle_path(rt, raw_sub_path)
            real_target_sub = os.path.realpath(target_sub)
            desc = None
            for cand_desc, cand_mapped in _subtitle_entries(rt):
                if cand_desc["embedded"] or not cand_mapped:
                    continue
                if os.path.realpath(cand_mapped) == real_target_sub:
                    desc = cand_desc
                    break
            if desc is None:
                raise _err(
                    "not_found", "Matching indexed external subtitle was not found."
                )
        else:
            raise _err("invalid", "subtitle_ref is required.")

        from subtitles.tools.delete import _delete_subtitle_file
        from subtitles.tools.subsync_engines import regular_subtitle_version

        def _revalidate_delete() -> None:
            if os.path.islink(target_sub):
                raise _err("denied", "Refusing to delete symlinked subtitle path.")
            try:
                if os.path.samefile(target_sub, rt.video_path):
                    raise _err("denied", "Refusing to delete the target video file.")
            except FileNotFoundError:
                raise _err("not_found", "Subtitle file does not exist.") from None
            if expected_ver is not None:
                actual = _serialize_version(regular_subtitle_version(target_sub))
                if actual != expected_ver:
                    raise _err("conflict", "Subtitle file changed before delete.")

        ownership_index = None
        if rt.media_type == "source":
            from media_sources.indexer import SourcePublicationOwnerIndex

            ownership_index = SourcePublicationOwnerIndex()

        removed = _delete_subtitle_file(
            rt.video_path,
            target_sub,
            revalidate=_revalidate_delete,
            ownership_index=ownership_index,
        )
        if not removed:
            raise _err("failed", "Subtitle file could not be deleted.")
        if bool(payload.get("reindex", True)):
            _reindex_media_target(rt)
        return {
            "deleted": True,
            "language": desc["language"],
            "hi": desc["hi"],
            "forced": desc["forced"],
            "format": desc["format"],
        }

    if op == "reindex":
        _reindex_media_target(rt)
        return {"ok": True, "reindexed": True}

    raise _err("unsupported", "Unsupported host.subtitles.v1 operation.")


# --------------------------------------------------------------------------- host.plugins.v1


def _build_catalog() -> dict[str, Any]:
    installations = plugin_host.load_installations()
    plugins: list[dict[str, Any]] = []
    for pid in sorted(installations):
        row = installations[pid]
        if not is_installation_active_and_enabled(pid, row):
            continue
        manifest = row.get("manifest") if isinstance(row, Mapping) else {}
        provides = (
            list(manifest.get("provides") or ())
            if isinstance(manifest, Mapping)
            else []
        )
        plugins.append(
            {
                "id": pid,
                "name": str(
                    (manifest.get("name") if isinstance(manifest, Mapping) else None)
                    or pid
                ),
                "kind": kind_of(row),
                "provides": provides,
                "version": row.get("active_version"),
            }
        )
    regular_providers: list[str] = []
    try:
        from app.get_providers import get_providers
        from subliminal_patch.core import SZProviderPool

        regular_providers.extend(
            str(name)
            for name in get_providers() or ()
            if (
                name not in SZProviderPool._FALLBACK_PROVIDER_NAMES
                and not is_fallback_provider(name)
                and not is_generated_subtitle_provider(name)
            )
        )
    except Exception:
        pass
    tools = ["sync", "sync_check", "mods", "extract"]
    with contextlib.suppress(Exception):
        from subtitles.tools.ocr.tesseract import ocr_available

        if ocr_available():
            tools.append("ocr")
    return {
        "plugins": plugins,
        "builtin_tools": tools,
        "regular_providers": regular_providers,
    }


def _check_pinned_option_allowed(
    slot: str, target_plugin: str, request_obj: Mapping[str, Any], pin: str
) -> None:
    option_id = str(
        request_obj.get("action_id") or request_obj.get("option_id") or ""
    ).strip()
    if not option_id:
        raise _err(
            "denied", f"Profile pin for '{slot}' requires an explicit option id."
        )
    if ":" in pin:
        pin_pid, pin_opt = pin.split(":", 1)
        if (target_plugin, option_id) != (pin_pid, pin_opt):
            raise _err(
                "denied",
                f"Option '{target_plugin}:{option_id}' does not match pinned option '{pin}' for '{slot}'.",
            )
        status, reason = contributions.resolve_selectable_option(slot, pin)
        if status != "ok":
            raise _err(
                "denied", reason or f"Pinned option '{pin}' for '{slot}' is not active."
            )
        return
    status, reason, owner = contributions.resolve_selectable_option_owner(slot, pin)
    if status != "ok":
        raise _err(
            "denied", reason or f"Pinned option '{pin}' for '{slot}' is not active."
        )
    if owner != target_plugin or option_id != pin:
        raise _err(
            "denied",
            f"Option '{target_plugin}:{option_id}' does not match pinned option '{pin}' for '{slot}'.",
        )


def _canonical_ownership_target(ownership: Mapping[str, Any]) -> dict[str, Any] | None:
    iid = ownership.get("arr_instance_id")
    if iid is not None and (isinstance(iid, bool) or not isinstance(iid, int)):
        try:
            iid = int(iid)
        except (TypeError, ValueError):
            iid = None
    if ownership.get("sonarrEpisodeId"):
        return {
            "media_type": "episode",
            "id": int(ownership["sonarrEpisodeId"]),
            "arr_instance_id": iid,
        }
    if ownership.get("radarrId"):
        return {
            "media_type": "movie",
            "id": int(ownership["radarrId"]),
            "arr_instance_id": iid,
        }
    ov_path = (
        ownership.get("original_path")
        or ownership.get("video_path")
        or ownership.get("path")
    )
    if ov_path:
        for candidate_type in ("episode", "movie", "sports", "source"):
            resolved_target = resolve_target_by_path(candidate_type, str(ov_path), iid)
            if resolved_target is not None:
                return resolved_target
    return None


def _verify_supplied_target(supplied: Any, canonical: Mapping[str, Any]) -> None:
    if not isinstance(supplied, Mapping):
        raise _err("denied", "Caller target does not match the active media item.")
    if any(str(key) not in _OWNERSHIP_TARGET_KEYS for key in supplied):
        raise _err("denied", "Caller target does not match the active media item.")
    sup_type = str(supplied.get("media_type") or "").strip().lower()
    if sup_type == "series":
        sup_type = "episode"
    sup_id = supplied.get("id")
    if isinstance(sup_id, bool) or not isinstance(sup_id, int):
        raise _err("denied", "Caller target does not match the active media item.")
    can_type = str(canonical.get("media_type") or "").strip().lower()
    can_id = canonical.get("id")
    can_iid = canonical.get("arr_instance_id")
    sup_iid = supplied.get("arr_instance_id")
    raw_key = supplied.get("arr_instance_key")
    if raw_key not in (None, ""):
        try:
            sup_iid = resolve_instance_id(sup_type, sup_iid, raw_key)
        except HostCallError:
            raise _err(
                "denied", "Caller target does not match the active media item."
            ) from None
    elif sup_iid is not None and (
        isinstance(sup_iid, bool) or not isinstance(sup_iid, int)
    ):
        raise _err("denied", "Caller target does not match the active media item.")
    if (
        sup_type != can_type
        or sup_id != can_id
        or (sup_iid is not None and sup_iid != can_iid)
        or (
            can_iid is not None
            and "arr_instance_id" in supplied
            and supplied.get("arr_instance_id") is None
        )
        or (can_type == "source" and sup_iid is not None)
    ):
        raise _err("denied", "Caller target does not match the active media item.")


def host_plugins_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    caller_id: str = "plugin",
    call_temp_dir: Any = None,
    job_id: int | None = None,
) -> dict[str, Any]:
    remaining = _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    op = payload.get("op")
    if op == "catalog":
        return _build_catalog()
    if op == "list":
        want_kind = payload.get("kind")
        want_provides = payload.get("provides")
        entries = _build_catalog()["plugins"]
        if want_kind:
            entries = [e for e in entries if e["kind"] == want_kind]
        if want_provides:
            entries = [e for e in entries if want_provides in e["provides"]]
        return {"plugins": entries}
    if op == "call":
        target_plugin = str(payload.get("plugin_id") or "").strip()
        target_op = str(payload.get("target_op") or "").strip()
        if not target_plugin or not target_op:
            raise _err("invalid", "plugin_id and target_op are required.")
        stack = _ACTIVE_CALL_STACK.get()
        if len(stack) >= MAX_CALL_DEPTH:
            raise _err("denied", "Maximum plugin call depth exceeded.")
        if target_plugin == caller_id or target_plugin in stack:
            raise _err("denied", f"Recursive plugin call to '{target_plugin}' refused.")
        row = plugin_host.installation(target_plugin)
        if not is_installation_active_and_enabled(target_plugin, row):
            raise _err("not_found", f"Plugin '{target_plugin}' is not active.")
        kind = get_kind(kind_of(row))
        public_ops = getattr(kind, "public_ops", frozenset())
        if target_op not in public_ops:
            raise _err(
                "denied",
                f"Operation '{target_op}' is not callable on '{target_plugin}'.",
            )
        req = payload.get("request")
        req_dict = dict(req) if isinstance(req, Mapping) else {}
        if "video_path" in req_dict or "subtitle_path" in req_dict:
            raise _err(
                "invalid",
                "Caller may not pass video_path or subtitle_path across plugins.",
            )
        if req_dict.get("content_file") is not None:
            try:
                req_dict = _sdk_spillover.unpack_fields(
                    call_temp_dir,
                    req_dict,
                    file_keys=("content_file",),
                    allowed_keys=("content_b64", "srt_b64", "content"),
                )
            except _sdk_spillover.SpilloverError as exc:
                raise _err(exc.code, str(exc)) from exc
            if not any(
                isinstance(req_dict.get(key), str)
                for key in ("content_b64", "srt_b64", "content")
            ):
                raise _err("invalid", "Spillover file content_file is missing content.")

        # Attach sanitized read-only search context and host-verified target when called from a provider search.
        search_ctx = hub_caps.current_search_context()
        caller_slot: str | None = None
        profile_options: dict[str, str] = {}
        pin = ""
        sc_out: dict[str, Any] | None = None
        if search_ctx is not None:
            caller_row = plugin_host.installation(caller_id) if caller_id else None
            caller_manifest = (
                caller_row.get("manifest") if isinstance(caller_row, Mapping) else None
            )
            caller_slot = hub_caps.required_option_slot(caller_manifest)
            raw_profile_options = search_ctx.get("profile_options")
            if isinstance(raw_profile_options, Mapping):
                profile_options = {
                    str(k): str(v).strip()
                    for k, v in raw_profile_options.items()
                    if isinstance(k, str) and isinstance(v, str) and v.strip()
                }
            if caller_slot:
                pin = profile_options.get(caller_slot, "")
            sc_out = {
                "is_upgrade": bool(search_ctx.get("is_upgrade", False)),
                "profile_id": search_ctx.get("profile_id"),
                "profile_options": dict(profile_options),
            }

        def _with_match_context(body: dict[str, Any]) -> dict[str, Any]:
            if sc_out is not None and target_op == "match":
                body["search_context"] = {
                    **sc_out,
                    "profile_options": dict(profile_options),
                }
                body["is_upgrade"] = bool(sc_out["is_upgrade"])
            return body

        no_write = bool(_NO_SUBTITLE_WRITE.get() or search_ctx is not None)
        if no_write:
            if req_dict.get("write") not in (None, False):
                raise _err(
                    "denied",
                    "Subtitle writes are not permitted during provider search.",
                )
            if target_op == "run" and req_dict.get("write") is None:
                req_dict["write"] = False

        if search_ctx is not None:
            if caller_slot and pin and target_op == "match":
                if ":" in pin:
                    if pin.split(":", 1)[0] != target_plugin:
                        return _with_match_context({"candidates": []})
                    pin_status, _ = contributions.resolve_selectable_option(
                        caller_slot, pin
                    )
                    if pin_status != "ok":
                        return _with_match_context({"candidates": []})
                else:
                    pin_status, _reason, pin_owner = (
                        contributions.resolve_selectable_option_owner(caller_slot, pin)
                    )
                    if pin_status == "ambiguous":
                        return _with_match_context(
                            {"candidates": [], "ambiguous": True}
                        )
                    if pin_status != "ok" or pin_owner != target_plugin:
                        return _with_match_context({"candidates": []})
            if caller_slot and pin and target_op == "run":
                _check_pinned_option_allowed(caller_slot, target_plugin, req_dict, pin)
            assert sc_out is not None
            req_dict["search_context"] = {
                **sc_out,
                "profile_options": dict(profile_options),
            }
            if job_id is None:
                job_id = search_ctx.get("job_id")
            cancelled = hub_caps._combine_cancel_events(
                search_ctx.get("cancel_event"), cancelled
            )
        ownership = hub_caps._HOST_VIDEO_OWNERSHIP.get()
        if isinstance(ownership, Mapping):
            canonical = _canonical_ownership_target(ownership)
            supplied = req_dict.get("target")
            if canonical is not None:
                if supplied is not None:
                    _verify_supplied_target(supplied, canonical)
                req_dict["target"] = dict(canonical)
            elif supplied is not None:
                raise _err(
                    "denied",
                    "Caller target cannot be supplied when verified media ownership cannot be resolved.",
                )

        if target_op == "match" and req_dict.get("target") is not None:
            try:
                serialized = _serialize_target(resolve_media_target(req_dict["target"]))
                req_dict["subtitles"] = serialized["subtitles"]
                req_dict["has_existing_subtitle"] = any(
                    not s.get("embedded") for s in serialized["subtitles"]
                )
            except HostCallError:
                req_dict.pop("subtitles", None)
                req_dict.pop("has_existing_subtitle", None)

        try:
            target_ctx, cfg, target_secrets = plugin_host.optional_context_config(
                target_plugin
            )
        except plugin_host.PluginHostError as exc:
            raise _err(exc.code or "failed", exc.message) from exc
        req_dict["config"] = cfg
        target_manifest = row.get("manifest") if isinstance(row, Mapping) else {}
        if target_op == "describe":
            call_secrets: dict[str, str] | None = None
            allow_network = False
        else:
            target_perms = (
                target_manifest.get("permissions")
                if isinstance(target_manifest, Mapping)
                else ()
            )
            allow_network = isinstance(target_perms, list) and "network" in target_perms
            call_secrets = (
                plugin_host._secrets_for(target_ctx, cfg, target_secrets)
                if target_ctx is not None
                and getattr(target_ctx, "page", _UNSET) is not None
                else None
            )
        raw_timeout = payload.get("timeout")
        if raw_timeout is None:
            call_timeout = remaining
        else:
            if isinstance(raw_timeout, bool) or not isinstance(
                raw_timeout, (int, float)
            ):
                raise _err("invalid", "timeout must be a positive finite number.")
            req_timeout = float(raw_timeout)
            if not math.isfinite(req_timeout) or req_timeout <= 0:
                raise _err("invalid", "timeout must be a positive finite number.")
            call_timeout = min(remaining, req_timeout)

        def _is_plugin_call_cancelled() -> bool:
            if cancelled is not None and cancelled.is_set():
                return True
            if job_id is not None:
                from app.jobs_queue import JobCancelled, jobs_queue

                try:
                    jobs_queue.raise_if_cancelled(job_id)
                except JobCancelled:
                    return True
            return False

        mw_video_path: str | None = None
        mw_extra_reads: list[str] = []
        allow_media_write = False
        if (
            target_op in ("process", "run")
            and not no_write
            and req_dict.get("target") is not None
            and plugin_host.manifest_has_permission(target_manifest, "media_write")
        ):
            mw_rt = resolve_media_target(req_dict["target"])
            mw_video_path, mw_sub_path, mw_extra_reads = _resolve_media_write_paths(
                mw_rt,
                subtitle_ref=req_dict.get("subtitle_ref"),
            )
            if mw_video_path is not None:
                allow_media_write = True
                req_dict["video_path"] = mw_video_path
                if mw_sub_path is not None:
                    req_dict["subtitle_path"] = mw_sub_path

        token = _ACTIVE_CALL_STACK.set((*stack, caller_id))
        no_write_token = _NO_SUBTITLE_WRITE.set(no_write)
        try:
            call_params = {} if target_op == "describe" else {"request": req_dict}
            result = plugin_host.call_plugin(
                target_plugin,
                target_op,
                call_params,
                secrets=call_secrets or None,
                timeout=call_timeout,
                video_path=mw_video_path,
                heavy=(target_op in ("run", "process")),
                network=allow_network,
                job_id=job_id,
                cancel_check=_is_plugin_call_cancelled,
                allow_video_path_from_params=False,
                allow_media_write=allow_media_write,
                extra_read_files=mw_extra_reads,
                spillover_io=True,
            )
        except plugin_host.PluginHostError as exc:
            raise _err(exc.code or "failed", exc.message) from exc
        finally:
            _NO_SUBTITLE_WRITE.reset(no_write_token)
            _ACTIVE_CALL_STACK.reset(token)
        out = _with_match_context(
            dict(result) if isinstance(result, dict) else {"result": result}
        )
        try:
            out = _sdk_spillover.pack_fields(
                call_temp_dir,
                out,
                file_key="content_file",
                keys=("content_b64", "srt_b64", "content"),
                prefix="plugin_res",
            )
        except _sdk_spillover.SpilloverError as exc:
            raise _err("failed", str(exc)) from exc
        return out

    raise _err("unsupported", "Unsupported host.plugins.v1 operation.")


# --------------------------------------------------------------------------- host.jobs.v1


def run_queued_plugin_job(
    plugin_id: str,
    op: str,
    request_payload: dict[str, Any],
    *,
    job_id: int | None = None,
    host_subtitle_path: str | None = None,
    event_depth: int = 0,
    event_ancestors: Sequence[str] = (),
    no_subtitle_write: bool = False,
) -> Any:
    """``JobsQueue`` worker entry for self-enqueued plugin jobs and UI actions."""
    from app.jobs_queue import JobCancelled, JobFailed, jobs_queue

    restored_depth = (
        max(0, event_depth)
        if isinstance(event_depth, int) and not isinstance(event_depth, bool)
        else 0
    )
    restored_ancestors = tuple(
        str(item) for item in event_ancestors if isinstance(item, str) and item
    )
    depth_token = _EVENT_DEPTH.set(restored_depth)
    ancestors_token = _EVENT_ANCESTORS.set(restored_ancestors)
    no_write_token = _NO_SUBTITLE_WRITE.set(
        bool(no_subtitle_write or _NO_SUBTITLE_WRITE.get())
    )
    try:
        row = plugin_host.installation(plugin_id)
        if not is_installation_active_and_enabled(plugin_id, row):
            raise JobFailed(f"Plugin '{plugin_id}' is not active.", retryable=False)
        try:
            ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
        except plugin_host.PluginHostError as exc:
            raise JobFailed(exc.message, retryable=False) from exc
        req = {k: v for k, v in request_payload.items() if not str(k).startswith("_")}
        req.pop("video_path", None)
        req.pop("subtitle_path", None)
        req["config"] = cfg
        manifest = row.get("manifest") if isinstance(row, Mapping) else {}
        perms = manifest.get("permissions") if isinstance(manifest, Mapping) else ()
        allow_network = isinstance(perms, list) and "network" in perms
        call_secrets = (
            plugin_host._secrets_for(ctx, cfg, secrets)
            if ctx is not None and getattr(ctx, "page", _UNSET) is not None
            else None
        )

        def _on_progress(event: dict[str, Any]) -> None:
            if job_id is None or not isinstance(event, Mapping):
                return
            kwargs: dict[str, Any] = {}
            if event.get("message"):
                kwargs["progress_message"] = str(event["message"])
            raw_data = event.get("data")
            data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}
            raw_done = data.get("done") if "done" in data else data.get("value")
            raw_total = data.get("total") if "total" in data else data.get("max")
            if isinstance(raw_done, int) and not isinstance(raw_done, bool):
                kwargs["progress_value"] = raw_done
            if isinstance(raw_total, int) and not isinstance(raw_total, bool):
                kwargs["progress_max"] = raw_total
            if kwargs:
                with contextlib.suppress(Exception):
                    jobs_queue.update_job_progress(job_id=job_id, **kwargs)

        def _is_cancelled() -> bool:
            if job_id is None:
                return False
            try:
                jobs_queue.raise_if_cancelled(job_id)
            except JobCancelled:
                return True
            return False

        # When op == "process" and a target + subtitle_ref (or host-supplied host_subtitle_path)
        # are given without raw bytes, read on the host, run the plugin in memory, and publish atomically.
        auto_io_target = None
        auto_io_path = None
        auto_io_ver = None
        auto_io_meta: dict[str, Any] = {}
        if (
            op == "process"
            and "content" not in req
            and "content_b64" not in req
            and req.get("target")
        ):
            if subtitle_writes_blocked():
                raise JobFailed(
                    "Subtitle writes are not permitted during provider search.",
                    retryable=False,
                )

            try:
                auto_io_target = resolve_media_target(req["target"])
                if isinstance(host_subtitle_path, str) and host_subtitle_path:
                    auto_io_path = host_subtitle_path
                    fmt = (
                        os.path.splitext(host_subtitle_path)[1].lstrip(".").lower()
                        or "srt"
                    )
                    auto_io_meta = {
                        "language": str(req.get("language") or "en"),
                        "hi": bool(req.get("hi", False)),
                        "forced": bool(req.get("forced", False)),
                        "format": fmt,
                    }
                else:
                    desc, auto_io_path = _find_indexed_subtitle(
                        auto_io_target, req.get("subtitle_ref")
                    )
                    auto_io_meta = desc
            except HostCallError as exc:
                raise JobFailed(exc.message, retryable=False) from exc
            try:
                raw_sub, auto_io_ver = _read_regular_file_capped_with_version(
                    auto_io_path, MAX_SUBTITLE_BYTES
                )
            except HostCallError as exc:
                raise JobFailed(exc.message, retryable=False) from exc
            except ValueError as exc:
                raise JobFailed(str(exc), retryable=False) from exc
            except OSError as exc:
                raise JobFailed(
                    "Subtitle file is missing or not a regular file.", retryable=False
                ) from exc
            req["content_b64"] = base64.b64encode(raw_sub).decode("ascii")
            req["format"] = auto_io_meta["format"]
            req["language"] = auto_io_meta["language"]
            req["hi"] = bool(auto_io_meta.get("hi", False))
            req["forced"] = bool(auto_io_meta.get("forced", False))
            req["media"] = {
                "type": auto_io_target.media_type,
                "title": auto_io_target.title,
                "year": auto_io_target.year,
            }
            req["dry_run"] = False

        mw_video_path: str | None = None
        mw_extra_reads: list[str] = []
        allow_media_write = False
        if (
            op in ("process", "run")
            and not subtitle_writes_blocked()
            and plugin_host.manifest_has_permission(manifest, "media_write")
            and (auto_io_target is not None or req.get("target"))
        ):
            try:
                mw_target = (
                    auto_io_target
                    if auto_io_target is not None
                    else resolve_media_target(req["target"])
                )
            except HostCallError as exc:
                raise JobFailed(exc.message, retryable=False) from exc
            mw_video_path, mw_sub_path, mw_extra_reads = _resolve_media_write_paths(
                mw_target,
                host_subtitle_path=auto_io_path or host_subtitle_path,
                subtitle_ref=req.get("subtitle_ref"),
            )
            if mw_video_path is not None:
                allow_media_write = True
                req["video_path"] = mw_video_path
                if mw_sub_path is not None:
                    req["subtitle_path"] = mw_sub_path

        params = (
            {"task_id": req.get("task_id", ""), "config": cfg}
            if op == "on_task"
            else {"event": req, "config": cfg}
            if op == "on_event"
            else {"request": req}
        )
        try:
            result = plugin_host.call_plugin(
                plugin_id,
                op,
                params,
                secrets=call_secrets or None,
                timeout=3600.0,
                video_path=mw_video_path,
                heavy=True,
                network=allow_network,
                job_id=job_id,
                on_progress=_on_progress,
                cancel_check=_is_cancelled,
                allow_video_path_from_params=False,
                allow_media_write=allow_media_write,
                extra_read_files=mw_extra_reads,
                spillover_io=True,
            )
            if auto_io_target is not None and isinstance(result, Mapping):
                out_raw: bytes | None = None
                if isinstance(result.get("content_b64"), str):
                    out_raw = base64.b64decode(result["content_b64"], validate=True)
                elif isinstance(result.get("content"), str):
                    out_raw = result["content"].encode("utf-8")
                if out_raw is not None:
                    if subtitle_writes_blocked():
                        raise JobFailed(
                            "Subtitle writes are not permitted during provider search.",
                            retryable=False,
                        )
                    create_backup = bool(cfg.get("create_backup", True))
                    summary = str(result.get("summary") or f"Processed by {plugin_id}")[
                        :256
                    ]
                    out_mode = str(
                        result.get("output_mode")
                        or cfg.get("default_output_mode")
                        or "overwrite_with_backup"
                    )
                    save_copy_suffix = (
                        str(result.get("output_suffix") or "copy")
                        if out_mode == "keep_original_and_save_copy"
                        else None
                    )
                    _write_subtitle_atomically(
                        auto_io_target,
                        content=out_raw,
                        language=auto_io_meta["language"],
                        hi=bool(auto_io_meta.get("hi", False)),
                        forced=bool(auto_io_meta.get("forced", False)),
                        fmt=str(result.get("format") or auto_io_meta["format"]),
                        expected_file_version=auto_io_ver,
                        create_backup=create_backup,
                        destination_override=auto_io_path,
                        save_copy_suffix=save_copy_suffix,
                        history_note=summary,
                        provider_label=plugin_id,
                    )
            return result
        except (plugin_host.PluginHostError, HostCallError) as exc:
            if exc.code == "cancelled":
                raise JobCancelled("Cancelled", job_id=job_id) from exc
            raise JobFailed(exc.message, retryable=False) from exc
    finally:
        _NO_SUBTITLE_WRITE.reset(no_write_token)
        _EVENT_ANCESTORS.reset(ancestors_token)
        _EVENT_DEPTH.reset(depth_token)
        if job_id is not None:
            release_fn: Callable[[], None] | None = None
            with _ENQUEUED_LOCK:
                release_fn = _JOB_RELEASE.pop(job_id, None)
                bucket = _ENQUEUED_BY_PLUGIN.get(plugin_id)
                if bucket is not None:
                    bucket.discard(job_id)
            if release_fn is not None:
                release_fn()


def host_jobs_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    caller_id: str = "plugin",
) -> dict[str, Any]:
    _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    op = payload.get("op")
    from api.queued_job import queued_job_response
    from app.jobs_queue import jobs_queue

    if op == "enqueue":
        target_op = str(payload.get("target_op") or "run").strip()
        if target_op not in ALLOWED_SELF_JOB_OPS:
            raise _err(
                "invalid",
                f"target_op must be one of: {', '.join(sorted(ALLOWED_SELF_JOB_OPS))}.",
            )
        req = payload.get("request")
        req_dict = dict(req) if isinstance(req, Mapping) else {}
        if "video_path" in req_dict or "subtitle_path" in req_dict:
            raise _err(
                "invalid",
                "Queued plugin jobs may not carry video_path or subtitle_path.",
            )
        if any(isinstance(k, str) and k.startswith("_") for k in req_dict):
            raise _err(
                "invalid",
                "Reserved '_' keys are not allowed in queued plugin requests.",
            )
        job_name = str(payload.get("job_name") or f"Plugin {caller_id}: {target_op}")[
            :160
        ]
        cur_event_depth = _EVENT_DEPTH.get()
        cur_event_ancestors = _EVENT_ANCESTORS.get()
        cur_no_write = subtitle_writes_blocked()
        job_kwargs: dict[str, Any] = {
            "plugin_id": caller_id,
            "op": target_op,
            "request_payload": req_dict,
        }
        if cur_event_depth > 0 or cur_event_ancestors:
            job_kwargs["event_depth"] = cur_event_depth
            job_kwargs["event_ancestors"] = list(cur_event_ancestors)
        if cur_no_write:
            job_kwargs["no_subtitle_write"] = True
        token_id = uuid.uuid4().hex
        released_flag = threading.Event()
        bound_jid: list[int] = []

        def _release_slot(owner: str = caller_id, slot_token: str = token_id) -> None:
            with _ENQUEUED_LOCK:
                if released_flag.is_set():
                    return
                released_flag.set()
                b = _ENQUEUED_BY_PLUGIN.get(owner)
                if b is not None:
                    b.discard(slot_token)
                if bound_jid:
                    _JOB_RELEASE.pop(bound_jid[0], None)

        with _ENQUEUED_LOCK:
            bucket = _ENQUEUED_BY_PLUGIN.setdefault(caller_id, set())
            if len(bucket) >= MAX_SELF_ENQUEUED_JOBS:
                raise _err("rate_limited", "Too many queued jobs for this plugin.")
            bucket.add(token_id)
        try:
            raw_jid = jobs_queue.feed_jobs_pending_queue(
                job_name=job_name,
                module="provider_hub.host_ops",
                func="run_queued_plugin_job",
                kwargs=job_kwargs,
                is_progress=True,
                on_terminal=_release_slot,
            )
        except Exception:
            _release_slot()
            raise
        jid: int | None = (
            raw_jid
            if isinstance(raw_jid, int) and not isinstance(raw_jid, bool)
            else None
        )
        if jid is None:
            _release_slot()
        else:
            with _ENQUEUED_LOCK:
                if not released_flag.is_set():
                    bound_jid.append(jid)
                    _JOB_RELEASE[jid] = _release_slot
                _JOB_OWNER[jid] = caller_id
                while len(_JOB_OWNER) > _MAX_TRACKED_JOB_OWNERS:
                    evicted = next(iter(_JOB_OWNER))
                    _JOB_OWNER.pop(evicted, None)
                    _JOB_RELEASE.pop(evicted, None)
        return queued_job_response(jid)
    if op == "status":
        status_jid = _parse_int_id(payload.get("job_id"), "job_id")
        if status_jid is None:
            raise _err("invalid", "job_id must be a positive integer.")
        with _ENQUEUED_LOCK:
            if _JOB_OWNER.get(status_jid) != caller_id:
                raise _err("not_found", f"Job {status_jid} was not found.")
        return {"job_id": status_jid, "status": jobs_queue.get_job_status(status_jid)}
    raise _err("unsupported", "Unsupported host.jobs.v1 operation.")


# --------------------------------------------------------------------------- host.events.v1


def host_events_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    caller_id: str = "plugin",
) -> dict[str, Any]:
    _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    if payload.get("op") != "emit":
        raise _err("unsupported", "Unsupported host.events.v1 operation.")
    if not isinstance(caller_id, str) or not _EVENT_CALLER_RE.fullmatch(caller_id):
        raise _err("denied", "Invalid caller plugin id.")
    short_name = payload.get("event")
    if not isinstance(short_name, str) or not _EVENT_SHORT_NAME_RE.fullmatch(
        short_name
    ):
        raise _err(
            "invalid",
            "event must match ^[a-z][a-z0-9_.-]{0,63}$.",
        )
    if "payload" in payload:
        raw_event_payload = payload["payload"]
        if not isinstance(raw_event_payload, Mapping):
            raise _err("invalid", "Event payload must be a JSON object.")
    else:
        raw_event_payload = {}
    try:
        encoded = json.dumps(
            dict(raw_event_payload),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise _err(
            "invalid",
            "Event payload must be a JSON-serializable object without NaN or Infinity.",
        ) from None
    if len(encoded) > MAX_EVENT_PAYLOAD_BYTES:
        raise _err(
            "invalid",
            f"Event payload exceeds {MAX_EVENT_PAYLOAD_BYTES} bytes.",
        )
    clean_payload = json.loads(encoded.decode("utf-8"))
    current_depth = _EVENT_DEPTH.get()
    if current_depth >= MAX_EVENT_DEPTH:
        raise _err("denied", "Maximum plugin event call depth exceeded.")
    full_event = f"plugin.{caller_id}.{short_name}"
    from .hooks import events as plugin_events

    emitted = plugin_events.emit_custom_plugin_event(
        full_event,
        clean_payload,
        caller_id=caller_id,
        depth=current_depth + 1,
        no_subtitle_write=subtitle_writes_blocked(),
    )
    if isinstance(emitted, Mapping):
        queued = int(emitted.get("queued", 0))
        dropped = int(emitted.get("dropped", 0))
    else:
        queued = int(emitted)
        dropped = 0
    result: dict[str, Any] = {"event": full_event, "queued": queued}
    if dropped > 0:
        result["dropped"] = dropped
    return result


# --------------------------------------------------------------------------- host.egress.v1


_MAX_EGRESS_PROBE_BYTES = 65536
_EGRESS_PROBE_TIMEOUT_MIN = 1.0
_EGRESS_PROBE_TIMEOUT_MAX = 15.0


def _assert_egress_proxy_caller(caller_id: str) -> Mapping[str, Any] | None:
    """Verify that ``caller_id`` is an installed ``egress_proxy`` plugin when present in state."""
    from .kinds import EGRESS_PROXY

    row = hub_caps.live_row(caller_id)
    if row is not None and kind_of(row) != EGRESS_PROXY:
        raise _err("denied", "Only egress_proxy plugins may call host.egress.v1.")
    return row


def _probe_url_through_proxy(
    url: str,
    proxy_url: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Perform a bounded HTTP(S) GET strictly through ``proxy_url`` with redirects blocked."""
    import time as _time
    import urllib.error
    import urllib.parse
    import urllib.request

    from .egress_router import is_private_or_local_ip

    raw_url = str(url or "").strip()
    if (
        not raw_url
        or len(raw_url) > 2048
        or any(ch.isspace() or ord(ch) < 32 for ch in raw_url)
    ):
        raise _err("invalid", "Probe URL must be a valid http:// or https:// URL.")
    parsed = urllib.parse.urlsplit(raw_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise _err(
            "invalid", "Probe URL must be a clean public http:// or https:// URL."
        )
    host_lower = parsed.hostname.strip().lower().rstrip(".")
    if (
        host_lower == "localhost"
        or host_lower.endswith(".localhost")
        or "." not in host_lower
    ):
        raise _err("denied", "Probe URL must target a public hostname.")
    try:
        import ipaddress

        ip_obj = ipaddress.ip_address(host_lower.strip("[]"))
        if is_private_or_local_ip(ip_obj):
            raise _err("denied", "Probe URL must not target a private or local IP.")
    except ValueError:
        pass

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"Redirect refused (HTTP {code})",
                headers,
                fp,
            )

    class _StrictProxyHandler(urllib.request.ProxyHandler):
        """Force traffic strictly through ``proxy_url`` without consulting ``NO_PROXY``."""

        def proxy_open(self, req, proxy, type):
            orig_type = req.type
            p = urllib.parse.urlsplit(proxy)
            proxy_type = p.scheme or orig_type
            if p.username and p.password:
                import base64 as _b64

                creds = _b64.b64encode(
                    f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password)}".encode(
                        "utf-8"
                    )
                ).decode("ascii")
                req.add_header("Proxy-authorization", f"Basic {creds}")
            hostport = p.hostname or ""
            if ":" in hostport and not hostport.startswith("["):
                hostport = f"[{hostport}]"
            if p.port is not None:
                hostport = f"{hostport}:{p.port}"
            req.set_proxy(hostport, proxy_type)
            if orig_type == proxy_type or orig_type == "https":
                return None
            return self.parent.open(req, timeout=req.timeout)

    clamped_timeout = max(
        _EGRESS_PROBE_TIMEOUT_MIN,
        min(_EGRESS_PROBE_TIMEOUT_MAX, float(timeout_seconds)),
    )
    opener = urllib.request.build_opener(
        _StrictProxyHandler({"http": proxy_url, "https": proxy_url}),
        _NoRedirect(),
    )
    req = urllib.request.Request(
        raw_url,
        headers={
            "Accept": "application/json, text/plain;q=0.9",
            "User-Agent": "Bazarr+",
        },
        method="GET",
    )
    t0 = _time.monotonic()
    try:
        with opener.open(req, timeout=clamped_timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            body_bytes = resp.read(_MAX_EGRESS_PROBE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        elapsed = int((_time.monotonic() - t0) * 1000)
        code = int(getattr(exc, "code", 502))
        exc.close()
        return {
            "ok": False,
            "status_code": code,
            "latency_ms": elapsed,
            "error": f"Probe returned HTTP {code}.",
        }
    except Exception as exc:
        elapsed = int((_time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": elapsed,
            "error": f"Probe failed through egress proxy ({type(exc).__name__}).",
        }

    elapsed = int((_time.monotonic() - t0) * 1000)
    truncated = body_bytes[:_MAX_EGRESS_PROBE_BYTES]
    text = truncated.decode("utf-8", errors="replace")
    parsed_json: dict[str, Any] | None = None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            parsed_json = obj
    except ValueError:
        parsed_json = None
    return {
        "ok": 200 <= status_code < 300,
        "status_code": status_code,
        "latency_ms": elapsed,
        "json": parsed_json,
        "text": text[:4096],
    }


def host_egress_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    caller_id: str = "plugin",
) -> dict[str, Any]:
    """Handle ``host.egress.v1`` RPC calls strictly from ``egress_proxy`` plugins."""
    _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    caller_row = _assert_egress_proxy_caller(caller_id)

    from .egress_router import (
        EgressRoute,
        MODE_DISABLED,
        MODE_MANAGED_SERVICE,
        VALID_MODES,
        get_egress_router,
        list_configured_local_targets,
    )
    from .kinds.egress_proxy import (
        restart_network_workers_after_drain,
        worker_kill_switch_enforced,
    )

    router = get_egress_router()
    op = str(payload.get("op") or "").strip()

    if op == "get_state":
        snap = router.snapshot()
        try:
            from . import managed_services

            list_comp = getattr(managed_services, "list_egress_companions", None)
            if callable(list_comp):
                comp_res = list_comp()
                if isinstance(comp_res, (list, tuple)):
                    snap["companions"] = list(comp_res)
        except Exception:
            pass
        return snap

    if op == "list_local_targets":
        return {"targets": list_configured_local_targets()}

    if op == "probe_through_proxy":
        if not router.is_routing_active():
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": 0,
                "error": "Egress router is not actively routing.",
            }
        proxy_url = router.core_proxy_url()
        if not proxy_url:
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": 0,
                "error": "Egress loopback proxy is not bound.",
            }
        raw_timeout = payload.get("timeout_seconds", 10.0)
        try:
            probe_timeout = float(raw_timeout)
        except (TypeError, ValueError):
            raise _err("invalid", "timeout_seconds must be a number.") from None
        return _probe_url_through_proxy(
            str(payload.get("url") or ""),
            proxy_url,
            min(probe_timeout, max(1.0, float(timeout))),
        )

    if op == "apply_route":
        route_data = payload.get("route")
        if not isinstance(route_data, Mapping):
            raise _err("invalid", "route must be an object.")
        mode = str(route_data.get("mode") or MODE_DISABLED).strip()
        if mode not in VALID_MODES:
            raise _err("invalid", f"Unsupported egress mode: {mode!r}.")

        # Singleton ownership check: refuse hijacking or disabling another active egress_proxy plugin's route.
        current_owner = router.route.plugin_id
        if (
            router.is_routing_active()
            and current_owner
            and current_owner != caller_id
            and hub_caps.live_active(current_owner)
        ):
            raise _err(
                "conflict",
                f"Another egress_proxy plugin ({current_owner}) is currently active.",
            )

        upstream_url = str(route_data.get("proxy_url") or "").strip() or None
        upstream_user = str(route_data.get("proxy_username") or "").strip() or None
        upstream_pass = str(route_data.get("proxy_password") or "").strip() or None
        front_net_cidrs: tuple[str, ...] = ()

        if mode == MODE_MANAGED_SERVICE and not upstream_url:
            svc_plugin_id = str(route_data.get("service_plugin_id") or "").strip()
            if svc_plugin_id:
                try:
                    from . import managed_services

                    endpoint_fn = getattr(
                        managed_services, "egress_proxy_endpoint_for", None
                    )
                    if callable(endpoint_fn):
                        ep = endpoint_fn(svc_plugin_id)
                        if isinstance(ep, Mapping):
                            upstream_url = ep.get("proxy_url") or upstream_url
                            upstream_user = ep.get("proxy_username") or upstream_user
                            upstream_pass = ep.get("proxy_password") or upstream_pass
                            cidrs = ep.get("front_net_cidrs") or ()
                            if isinstance(cidrs, (list, tuple)):
                                front_net_cidrs = tuple(str(c) for c in cidrs if c)
                except Exception:
                    logger.debug(
                        "Could not resolve managed egress service endpoint for %s",
                        svc_plugin_id,
                        exc_info=True,
                    )

        raw_bypass = route_data.get("bypass_rules")
        if raw_bypass is None:
            bypass_rules: tuple[str, ...] = ()
        elif isinstance(raw_bypass, (list, tuple)) and all(
            isinstance(item, str) for item in raw_bypass
        ):
            bypass_rules = tuple(item.strip() for item in raw_bypass if item.strip())
        else:
            raise _err("invalid", "bypass_rules must be a list of strings.")

        raw_manifest = (
            caller_row.get("manifest") if isinstance(caller_row, Mapping) else None
        )
        manifest = raw_manifest if isinstance(raw_manifest, Mapping) else {}
        plugin_name = str(route_data.get("label") or manifest.get("name") or caller_id)

        prev_state = (router.is_routing_active(), worker_kill_switch_enforced(router))
        try:
            snapshot = router.apply_route(
                EgressRoute(
                    plugin_id=None if mode == MODE_DISABLED else caller_id,
                    plugin_name=None if mode == MODE_DISABLED else plugin_name,
                    mode=mode,
                    upstream_proxy_url=upstream_url,
                    upstream_username=upstream_user,
                    upstream_password=upstream_pass,
                    kill_switch=bool(route_data.get("kill_switch", True)),
                    bypass_rules=bypass_rules,
                    bypass_local_targets=bool(
                        route_data.get("bypass_local_targets", True)
                    ),
                    route_remote_arr=bool(route_data.get("route_remote_arr", False)),
                    front_net_cidrs=front_net_cidrs,
                )
            )
        except ValueError as exc:
            raise _err("invalid", str(exc)) from None

        next_state = (router.is_routing_active(), worker_kill_switch_enforced(router))
        if next_state != prev_state:
            restart_network_workers_after_drain()
        return snapshot

    raise _err("unsupported", "Unsupported host.egress.v1 operation.")


# --------------------------------------------------------------------------- host.managed_service.v1


def host_managed_service_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    caller_id: str = "plugin",
) -> dict[str, Any]:
    """Handle ``host.managed_service.v1`` RPC calls strictly from ``egress_proxy`` plugins."""
    _check_guard(allowed, cancelled, timeout)
    if not isinstance(payload, Mapping):
        raise _err("invalid", "Payload must be an object.")
    _assert_egress_proxy_caller(caller_id)

    from . import managed_services

    op = str(payload.get("op") or "").strip()

    if op == "host_capabilities":
        return managed_services.managed_service_host_capabilities()

    service_plugin_id = str(
        payload.get("service_plugin_id") or payload.get("plugin_id") or ""
    ).strip()
    if not service_plugin_id:
        raise _err("invalid", "service_plugin_id is required.")

    # Scope host.managed_service.v1 strictly to egress_proxy OCI daemon services
    # so an egress_proxy plugin can never control unrelated managed services.
    if not managed_services.is_egress_managed_service_target(
        service_plugin_id, allow_uninstalled=(op == "status")
    ):
        raise _err(
            "denied",
            "host.managed_service.v1 may only target egress_proxy managed services.",
        )

    try:
        if op == "reconcile":
            raw_env = payload.get("env")
            if raw_env is not None and not isinstance(raw_env, Mapping):
                raise _err("invalid", "env must be an object.")
            raw_secrets = payload.get("secret_files")
            if raw_secrets is not None and not isinstance(raw_secrets, Mapping):
                raise _err("invalid", "secret_files must be an object.")
            return managed_services.reconcile_managed_service(
                service_plugin_id,
                env={str(k): str(v) for k, v in (raw_env or {}).items()},
                secret_files={str(k): str(v) for k, v in (raw_secrets or {}).items()},
                start=bool(payload.get("start", True)),
                force_recreate=bool(payload.get("force_recreate", False)),
            )
        if op == "status":
            return managed_services.managed_service_status(service_plugin_id)
        if op == "restart":
            return managed_services.restart_managed_service(service_plugin_id)
        if op == "stop":
            return managed_services.stop_managed_service(
                service_plugin_id,
                wipe_secrets=bool(payload.get("wipe_secrets", False)),
            )
        if op == "logs":
            raw_tail = payload.get("tail", 120)
            try:
                tail = int(raw_tail)
            except (TypeError, ValueError):
                raise _err("invalid", "tail must be an integer.") from None
            return managed_services.managed_service_logs(service_plugin_id, tail=tail)
    except managed_services.ManagedServiceError as exc:
        raise _err(exc.code, exc.message) from None

    raise _err("unsupported", "Unsupported host.managed_service.v1 operation.")
