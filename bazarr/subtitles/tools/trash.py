# coding=utf-8
"""Restorable subtitle sidecar Trash storage, restore, and retention purge."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select, update
from subliminal.subtitle import SUBTITLE_EXTENSIONS

from app.config import settings
from app.database import (
    TableEpisodes,
    TableMovies,
    TableSportsEvents,
    TableSubtitleTrash,
    database,
)
from app.event_handler import event_stream
from app.get_args import args
from arr_instances.resolution import client_for_instance, scoped
from languages.get_languages import language_from_alpha2
from media_servers.events import publication_callback
from radarr.history import history_log_movie
from radarr.notify import notify_radarr
from sonarr.history import history_log
from sonarr.notify import notify_sonarr
from subtitles.indexer.movies import store_subtitles_movie
from subtitles.indexer.series import store_subtitles
from subtitles.processing import ProcessSubtitlesResult
from subtitles.tools.subsync_engines import (
    quarantine_sync_outputs_after_mutation,
    subtitle_write_lock,
    subtitle_write_locks,
)
from utilities.helper import get_target_folder
from utilities.path_mappings import path_mappings

logger = logging.getLogger(__name__)

MAX_ARCHIVED_SUBTITLE_BYTES = 50 * 1024 * 1024  # 50 MiB safety cap per file
_COPY_CHUNK_BYTES = 64 * 1024
_ORPHAN_MIN_AGE_SECONDS = 3600
_TOMBSTONE_RETENTION_DAYS = 7

_ALLOWED_EXTENSIONS = frozenset(ext.lower() for ext in SUBTITLE_EXTENSIONS)
_TRASH_BLOB_NAME_RE = re.compile(r"^[0-9a-f]{32}(\.[a-z0-9]+)$")


def _is_trash_owned_filename(name: str) -> bool:
    if name.startswith(".staging-"):
        return os.path.splitext(name)[1].lower() in _ALLOWED_EXTENSIONS
    match = _TRASH_BLOB_NAME_RE.match(name)
    return bool(match and match.group(1) in _ALLOWED_EXTENSIONS)


_VALID_MEDIA_TYPES = frozenset(
    {
        "series",
        "movie",
        "sports",
        "source_series",
        "source_movie",
        "source_sports",
    }
)
_VALID_ACTION_TYPES = frozenset(
    {
        "manual_delete",
        "blacklist_delete",
        "upgrade_replace",
        "undo_replace",
        "cleanup",
    }
)


class SubtitleTrashError(Exception):
    """Domain error raised by Subtitle Trash operations."""

    def __init__(self, message: str, *, status: int = 400, code: str = "trash_error"):
        super().__init__(message)
        self.status = status
        self.code = code


def is_trash_enabled() -> bool:
    return bool(getattr(settings.general, "subtitle_trash_enabled", True))


def trash_retention_days() -> int:
    try:
        days = int(getattr(settings.general, "subtitle_trash_retention_days", 30))
    except (TypeError, ValueError):
        days = 30
    return max(1, min(365, days))


def trash_max_size_bytes() -> int:
    try:
        mb = int(getattr(settings.general, "subtitle_trash_max_size_mb", 256))
    except (TypeError, ValueError):
        mb = 256
    return max(10, min(10240, mb)) * 1024 * 1024


def resolve_trash_dir(*, create: bool = True) -> Path:
    configured = str(getattr(settings.general, "subtitle_trash_dir", "") or "").strip()
    if configured:
        raw_path = Path(configured)
    else:
        raw_path = Path(args.config_dir) / "trash" / "subtitles"

    # Reject a symlink trash directory before touching anything inside it.
    if raw_path.is_symlink():
        raise SubtitleTrashError(
            "Configured subtitle trash directory must not be a symlink.",
            status=400,
            code="invalid_trash_dir",
        )
    if create:
        raw_path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(raw_path, 0o700)
        except OSError:
            pass
    if raw_path.is_symlink() or (raw_path.exists() and not raw_path.is_dir()):
        raise SubtitleTrashError(
            "Configured subtitle trash path is not a directory.",
            status=400,
            code="invalid_trash_dir",
        )
    return raw_path.resolve()


def _open_regular_nofollow(path: str | Path) -> tuple[int, os.stat_result]:
    """Open an existing regular file without following symlinks."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise SubtitleTrashError(
            f"Could not open subtitle file safely: {exc}",
            status=409,
            code="file_unreadable",
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise SubtitleTrashError(
                "Only regular subtitle files can be archived or restored.",
                status=400,
                code="not_regular_file",
            )
        return fd, st
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _validate_trash_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or filename in (".", "..")
        or os.path.basename(filename) != filename
    ):
        raise SubtitleTrashError(
            "Invalid trash filename.", status=400, code="invalid_trash_filename"
        )
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _ALLOWED_EXTENSIONS:
        raise SubtitleTrashError(
            "Trash entry does not have a valid subtitle extension.",
            status=400,
            code="invalid_extension",
        )
    return filename


def _resolve_blob_path(trash_dir: Path, trash_filename: str) -> Path:
    safe_name = _validate_trash_filename(trash_filename)
    candidate = trash_dir / safe_name
    if candidate.is_symlink():
        raise SubtitleTrashError(
            "Trash blob must not be a symlink.",
            status=409,
            code="symlink_refused",
        )
    resolved = candidate.resolve()
    try:
        resolved.relative_to(trash_dir)
    except ValueError as exc:
        raise SubtitleTrashError(
            "Trash blob escapes the configured trash directory.",
            status=403,
            code="path_escape",
        ) from exc
    return resolved


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        logger.debug("Could not unlink trash file %s", path, exc_info=True)


def archive_subtitle_to_trash(
    subtitle_path: str,
    *,
    media_path: str,
    original_path: str | None = None,
    media_type: str,
    language: str,
    action_type: str = "manual_delete",
    forced: bool = False,
    hi: bool = False,
    arr_instance_id: int | None = None,
    sonarr_series_id: int | None = None,
    sonarr_episode_id: int | None = None,
    radarr_id: int | None = None,
    sports_event_id: int | None = None,
    source_item_id: int | None = None,
    session=None,
    connection=None,
    now: datetime | None = None,
) -> int | None:
    """Copy a subtitle sidecar into Trash and insert its DB row before unlinking.

    Never unlinks ``subtitle_path`` itself; returns the created ``TableSubtitleTrash.id``
    so the caller can unlink the source file and roll back via
    ``discard_archived_entry`` if unlink fails.
    """
    if not is_trash_enabled() or not subtitle_path:
        return None

    ext = os.path.splitext(subtitle_path)[1].lower()
    if ext not in _ALLOWED_EXTENSIONS:
        return None

    if os.path.islink(subtitle_path):
        logger.warning("Subtitle Trash: refusing to archive symlink %s", subtitle_path)
        return None

    try:
        fd, st = _open_regular_nofollow(subtitle_path)
    except SubtitleTrashError:
        return None

    if st.st_size > MAX_ARCHIVED_SUBTITLE_BYTES:
        os.close(fd)
        logger.warning(
            "Subtitle Trash: skipping oversized file (%d bytes): %s",
            st.st_size,
            subtitle_path,
        )
        return None

    try:
        trash_dir = resolve_trash_dir(create=True)
    except SubtitleTrashError:
        os.close(fd)
        logger.exception("Subtitle Trash: invalid trash directory; skipping archive")
        return None

    trash_filename = f"{uuid.uuid4().hex}{ext}"
    final_path = trash_dir / trash_filename
    tmp_path: str | None = None
    hasher = hashlib.sha256()
    total_bytes = 0

    try:
        with os.fdopen(fd, "rb") as src:
            with tempfile.NamedTemporaryFile(
                dir=os.fspath(trash_dir),
                prefix=".staging-",
                suffix=ext,
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                while True:
                    chunk = src.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_ARCHIVED_SUBTITLE_BYTES:
                        raise SubtitleTrashError(
                            "Subtitle grew beyond maximum archive size.",
                            status=413,
                            code="file_too_large",
                        )
                    hasher.update(chunk)
                    tmp.write(chunk)
                tmp.flush()
                os.fsync(tmp.fileno())
        os.replace(tmp_path, final_path)
        tmp_path = None
    except Exception:
        if tmp_path:
            _safe_unlink(Path(tmp_path))
        _safe_unlink(final_path)
        logger.exception("Subtitle Trash: failed staging copy for %s", subtitle_path)
        return None

    deleted_at = now or datetime.now(timezone.utc).replace(tzinfo=None)
    expires_at = deleted_at + timedelta(days=trash_retention_days())
    norm_media_type = media_type if media_type in _VALID_MEDIA_TYPES else "movie"
    norm_action = action_type if action_type in _VALID_ACTION_TYPES else "manual_delete"
    row_values = {
        "trash_filename": trash_filename,
        "original_path": original_path or subtitle_path,
        "media_path": media_path,
        "media_type": norm_media_type,
        "arr_instance_id": arr_instance_id,
        "sonarr_series_id": sonarr_series_id,
        "sonarr_episode_id": sonarr_episode_id,
        "radarr_id": radarr_id,
        "sports_event_id": sports_event_id,
        "source_item_id": source_item_id,
        "language": str(language or ""),
        "forced": bool(forced),
        "hi": bool(hi),
        "action_type": norm_action,
        "size_bytes": total_bytes,
        "sha256": hasher.hexdigest(),
        "deleted_at": deleted_at,
        "expires_at": expires_at,
    }
    if connection is not None:
        try:
            inserted_id = connection.execute(
                TableSubtitleTrash.__table__.insert()
                .values(**row_values)
                .returning(TableSubtitleTrash.id)
            ).scalar_one()
            return int(inserted_id)
        except Exception:
            _safe_unlink(final_path)
            logger.exception(
                "Subtitle Trash: DB insert failed for %s; removed staged blob",
                subtitle_path,
            )
            return None

    db = session or database
    row: Any = TableSubtitleTrash(**row_values)
    try:
        db.add(row)
        db.commit()
        return int(row.id)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        _safe_unlink(final_path)
        logger.exception(
            "Subtitle Trash: DB insert failed for %s; removed staged blob",
            subtitle_path,
        )
        return None


def discard_archived_entry(
    trash_id: int | None, *, session=None, connection=None
) -> None:
    """Remove a freshly archived Trash row + blob if the caller's unlink failed."""
    if trash_id is None:
        return
    if connection is not None:
        filename = connection.execute(
            select(TableSubtitleTrash.trash_filename).where(
                TableSubtitleTrash.id == trash_id
            )
        ).scalar_one_or_none()
        if filename is None:
            return
        try:
            connection.execute(
                TableSubtitleTrash.__table__.delete().where(
                    TableSubtitleTrash.id == trash_id
                )
            )
        except Exception:
            logger.debug("Could not discard trash row %s", trash_id, exc_info=True)
        try:
            trash_dir = resolve_trash_dir(create=False)
            if trash_dir.exists():
                _safe_unlink(_resolve_blob_path(trash_dir, filename))
        except SubtitleTrashError:
            pass
        return

    db = session or database
    row: Any = db.execute(
        select(TableSubtitleTrash).where(TableSubtitleTrash.id == trash_id)
    ).scalar_one_or_none()
    if row is None:
        return
    filename = row.trash_filename
    try:
        db.delete(row)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return
    try:
        trash_dir = resolve_trash_dir(create=False)
        if trash_dir.exists():
            _safe_unlink(_resolve_blob_path(trash_dir, filename))
    except SubtitleTrashError:
        pass


def _serialize_row(row: Any) -> dict:
    return {
        "id": row.id,
        "original_path": row.original_path,
        "filename": os.path.basename(row.original_path or ""),
        "media_path": row.media_path,
        "media_type": row.media_type,
        "arr_instance_id": row.arr_instance_id,
        "sonarr_series_id": row.sonarr_series_id,
        "sonarr_episode_id": row.sonarr_episode_id,
        "radarr_id": row.radarr_id,
        "sports_event_id": row.sports_event_id,
        "source_item_id": row.source_item_id,
        "language": row.language,
        "forced": bool(row.forced),
        "hi": bool(row.hi),
        "action_type": row.action_type,
        "size_bytes": int(row.size_bytes or 0),
        "deleted_at": row.deleted_at.isoformat() + "Z" if row.deleted_at else None,
        "expires_at": row.expires_at.isoformat() + "Z" if row.expires_at else None,
    }


def list_trashed_subtitles(
    *,
    start: int = 0,
    length: int = 50,
    media_type: str | None = None,
    action_type: str | None = None,
    search: str | None = None,
    session=None,
) -> dict:
    db = session or database
    start = max(0, int(start or 0))
    length = max(1, min(200, int(length or 50)))

    conditions: list[Any] = [
        TableSubtitleTrash.restored_at.is_(None),
        TableSubtitleTrash.purged_at.is_(None),
    ]
    if media_type and media_type != "all":
        if media_type == "series":
            conditions.append(
                TableSubtitleTrash.media_type.in_(["series", "source_series"])
            )
        elif media_type == "movie":
            conditions.append(
                TableSubtitleTrash.media_type.in_(["movie", "source_movie"])
            )
        elif media_type == "sports":
            conditions.append(
                TableSubtitleTrash.media_type.in_(["sports", "source_sports"])
            )
        else:
            conditions.append(TableSubtitleTrash.media_type == media_type)
    if action_type and action_type != "all":
        conditions.append(TableSubtitleTrash.action_type == action_type)
    if search and search.strip():
        needle = f"%{search.strip()}%"
        conditions.append(
            or_(
                TableSubtitleTrash.original_path.ilike(needle),
                TableSubtitleTrash.media_path.ilike(needle),
                TableSubtitleTrash.language.ilike(needle),
            )
        )

    total_row = db.execute(
        select(
            func.count(TableSubtitleTrash.id),
            func.coalesce(func.sum(TableSubtitleTrash.size_bytes), 0),
        ).where(*conditions)
    ).one()
    total = int(total_row[0] or 0)
    total_size_bytes = int(total_row[1] or 0)

    rows = (
        db.execute(
            select(TableSubtitleTrash)
            .where(*conditions)
            .order_by(
                TableSubtitleTrash.deleted_at.desc(), TableSubtitleTrash.id.desc()
            )
            .offset(start)
            .limit(length)
        )
        .scalars()
        .all()
    )
    return {
        "data": [_serialize_row(r) for r in rows],
        "total": total,
        "total_size_bytes": total_size_bytes,
    }


def _resolve_live_owner(row: Any, db) -> tuple[str, str, Any]:
    """Return ``(live_mapped_media_path, live_reversed_media_path, source_ctx)``
    after verifying the owning media item still exists in the database."""
    if row.media_type.startswith("source_"):
        if row.source_item_id is None:
            raise SubtitleTrashError(
                "Owning media source item id is missing.",
                status=409,
                code="owner_missing",
            )
        from media_sources.context import SourceItemGone, resolve_item

        try:
            ctx = resolve_item(row.source_item_id)
        except SourceItemGone as exc:
            raise SubtitleTrashError(
                "Owning media source item no longer exists.",
                status=409,
                code="owner_missing",
            ) from exc
        if not ctx.path:
            raise SubtitleTrashError(
                "Owning media source item no longer exists.",
                status=409,
                code="owner_missing",
            )
        return ctx.path, ctx.path, ctx

    if row.media_type == "series":
        if row.sonarr_episode_id is None:
            raise SubtitleTrashError(
                "Owning episode reference is missing.",
                status=409,
                code="owner_missing",
            )
        ep = db.execute(
            scoped(
                select(TableEpisodes).where(
                    TableEpisodes.sonarrEpisodeId == row.sonarr_episode_id
                ),
                TableEpisodes.arr_instance_id,
                row.arr_instance_id,
            )
        ).scalar_one_or_none()
        if ep is None or not ep.path:
            raise SubtitleTrashError(
                "Owning episode no longer exists.",
                status=409,
                code="owner_missing",
            )
        mapped = path_mappings.path_replace_instance(
            ep.path, row.arr_instance_id, "series"
        )
        return str(mapped or ep.path), str(ep.path), None

    if row.media_type == "movie":
        if row.radarr_id is None:
            raise SubtitleTrashError(
                "Owning movie reference is missing.",
                status=409,
                code="owner_missing",
            )
        mv = db.execute(
            scoped(
                select(TableMovies).where(TableMovies.radarrId == row.radarr_id),
                TableMovies.arr_instance_id,
                row.arr_instance_id,
            )
        ).scalar_one_or_none()
        if mv is None or not mv.path:
            raise SubtitleTrashError(
                "Owning movie no longer exists.",
                status=409,
                code="owner_missing",
            )
        mapped = path_mappings.path_replace_instance(
            mv.path, row.arr_instance_id, "movie"
        )
        return str(mapped or mv.path), str(mv.path), None

    if row.media_type == "sports":
        if row.sports_event_id is None:
            raise SubtitleTrashError(
                "Owning sports event reference is missing.",
                status=409,
                code="owner_missing",
            )
        ev = db.execute(
            scoped(
                select(TableSportsEvents).where(
                    TableSportsEvents.id == row.sports_event_id
                ),
                TableSportsEvents.arr_instance_id,
                row.arr_instance_id,
            )
        ).scalar_one_or_none()
        if ev is None or not ev.path:
            raise SubtitleTrashError(
                "Owning sports event no longer exists.",
                status=409,
                code="owner_missing",
            )
        mapped = path_mappings.path_replace_instance(
            ev.path, row.arr_instance_id, "sports"
        )
        return str(mapped or ev.path), str(ev.path), None

    raise SubtitleTrashError(
        f"Unsupported media type: {row.media_type}",
        status=400,
        code="invalid_media_type",
    )


def _authorized_target_path(row: Any, live_media_path: str, *, is_source: bool) -> Path:
    """Resolve and validate the destination path inside an authorized directory."""
    raw_original = row.original_path or ""
    if is_source:
        mapped_original = raw_original
    elif row.media_type == "series":
        mapped_original = (
            path_mappings.path_replace_instance(
                raw_original, row.arr_instance_id, "series"
            )
            or raw_original
        )
    elif row.media_type == "sports":
        mapped_original = (
            path_mappings.path_replace_instance(
                raw_original, row.arr_instance_id, "sports"
            )
            or raw_original
        )
    else:
        mapped_original = (
            path_mappings.path_replace_instance(
                raw_original, row.arr_instance_id, "movie"
            )
            or raw_original
        )
    mapped_original = str(mapped_original)

    basename = os.path.basename(mapped_original)
    ext = os.path.splitext(basename)[1].lower()
    if (
        not basename
        or basename in (".", "..")
        or "/" in basename
        or "\\" in basename
        or "\x00" in basename
        or ext not in _ALLOWED_EXTENSIONS
    ):
        raise SubtitleTrashError(
            "Invalid destination subtitle filename.",
            status=403,
            code="invalid_destination",
        )

    allowed_dirs: set[Path] = set()
    media_dir = Path(os.path.dirname(live_media_path))
    if media_dir.exists() and not media_dir.is_symlink():
        allowed_dirs.add(media_dir.resolve())
    try:
        target_folder = get_target_folder(live_media_path)
        if target_folder:
            tf = Path(target_folder)
            if tf.exists() and not tf.is_symlink():
                allowed_dirs.add(tf.resolve())
    except Exception:
        pass

    dest_parent = Path(os.path.dirname(mapped_original))
    if dest_parent.is_symlink() or not dest_parent.exists() or not dest_parent.is_dir():
        raise SubtitleTrashError(
            "Authorized destination directory does not exist.",
            status=409,
            code="destination_missing",
        )
    resolved_parent = dest_parent.resolve()
    if resolved_parent not in allowed_dirs:
        raise SubtitleTrashError(
            "Destination path is outside the owning media item's authorized directory.",
            status=403,
            code="destination_outside_library",
        )

    dest = resolved_parent / basename
    if dest.is_symlink():
        raise SubtitleTrashError(
            "Refusing to restore over a symlink destination.",
            status=403,
            code="symlink_refused",
        )
    return dest


def restore_trashed_subtitle(
    trash_id: int, *, overwrite: bool = False, session=None
) -> dict:
    """Restore an archived subtitle sidecar back to its authorized original path."""
    db = session or database
    row: Any = db.execute(
        select(TableSubtitleTrash).where(TableSubtitleTrash.id == trash_id)
    ).scalar_one_or_none()
    if row is None:
        raise SubtitleTrashError("Trash entry not found.", status=404, code="not_found")
    if row.restored_at is not None:
        raise SubtitleTrashError(
            "Trash entry has already been restored.",
            status=409,
            code="already_restored",
        )
    if row.purged_at is not None:
        raise SubtitleTrashError(
            "Trash entry has already been purged.",
            status=409,
            code="already_purged",
        )

    trash_dir = resolve_trash_dir(create=False)
    blob_path = _resolve_blob_path(trash_dir, row.trash_filename)
    if not blob_path.exists():
        raise SubtitleTrashError(
            "Archived subtitle file is missing from Trash storage.",
            status=409,
            code="blob_missing",
        )

    fd, _st = _open_regular_nofollow(blob_path)
    with os.fdopen(fd, "rb") as fh:
        payload = fh.read(MAX_ARCHIVED_SUBTITLE_BYTES + 1)
    if len(payload) > MAX_ARCHIVED_SUBTITLE_BYTES:
        raise SubtitleTrashError(
            "Archived subtitle exceeds maximum allowed size.",
            status=409,
            code="blob_corrupt",
        )
    actual_sha = hashlib.sha256(payload).hexdigest()
    if actual_sha != row.sha256:
        raise SubtitleTrashError(
            "Archived subtitle checksum mismatch.",
            status=409,
            code="blob_corrupt",
        )

    live_media_path, live_reversed_media, source_ctx = _resolve_live_owner(row, db)
    dest = _authorized_target_path(
        row, live_media_path, is_source=(source_ctx is not None)
    )
    dest_str = os.fspath(dest)

    with subtitle_write_locks(live_media_path, dest_str):
        if dest.is_symlink():
            raise SubtitleTrashError(
                "Refusing to restore over a symlink destination.",
                status=403,
                code="symlink_refused",
            )
        if dest.exists() and not overwrite:
            raise SubtitleTrashError(
                "A subtitle already exists at the destination path.",
                status=409,
                code="target_exists",
            )

        claimed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        claim_result: Any = db.execute(
            update(TableSubtitleTrash)
            .where(
                TableSubtitleTrash.id == trash_id,
                TableSubtitleTrash.restored_at.is_(None),
                TableSubtitleTrash.purged_at.is_(None),
            )
            .values(restored_at=claimed_at)
        )
        if not claim_result.rowcount:
            db.expire(row)
            fresh: Any = db.execute(
                select(TableSubtitleTrash).where(TableSubtitleTrash.id == trash_id)
            ).scalar_one_or_none()
            if fresh is not None and fresh.purged_at is not None:
                raise SubtitleTrashError(
                    "Trash entry has already been purged.",
                    status=409,
                    code="already_purged",
                )
            raise SubtitleTrashError(
                "Trash entry has already been restored.",
                status=409,
                code="already_restored",
            )
        db.commit()

        undo_id: int | None = None

        def _release_claim() -> None:
            if undo_id is not None:
                discard_archived_entry(undo_id, session=db)
            db.execute(
                update(TableSubtitleTrash)
                .where(
                    TableSubtitleTrash.id == trash_id,
                    TableSubtitleTrash.restored_at == claimed_at,
                )
                .values(restored_at=None)
            )
            db.commit()

        if dest.exists():
            # Archive the displaced subtitle first so undo itself is reversible.
            try:
                undo_id = archive_subtitle_to_trash(
                    dest_str,
                    media_path=live_reversed_media,
                    original_path=row.original_path,
                    media_type=row.media_type,
                    language=row.language,
                    action_type="undo_replace",
                    forced=bool(row.forced),
                    hi=bool(row.hi),
                    arr_instance_id=row.arr_instance_id,
                    sonarr_series_id=row.sonarr_series_id,
                    sonarr_episode_id=row.sonarr_episode_id,
                    radarr_id=row.radarr_id,
                    sports_event_id=row.sports_event_id,
                    source_item_id=row.source_item_id,
                    session=db,
                )
            except Exception:
                _release_claim()
                raise

        tmp_dest: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=os.fspath(dest.parent),
                prefix=".bazarr-restore-",
                suffix=dest.suffix,
                delete=False,
            ) as tmp:
                tmp_dest = tmp.name
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_dest, dest)
            tmp_dest = None
        except OSError as exc:
            if tmp_dest:
                _safe_unlink(Path(tmp_dest))
            _release_claim()
            raise SubtitleTrashError(
                f"Failed to write restored subtitle: {exc}",
                status=500,
                code="write_failed",
            ) from exc

        state = subtitle_write_lock(live_media_path, os.fspath(dest.parent))
        state.changed(dest_str)
        quarantine_sync_outputs_after_mutation(live_media_path, dest_str)

        pub_type = (
            source_ctx.publication_type if source_ctx is not None else row.media_type
        )
        cb = publication_callback(
            pub_type,
            live_media_path,
            "restore",
            row.arr_instance_id,
            **({"source": source_ctx} if source_ctx is not None else {}),
        )
        if cb:
            try:
                cb(dest_str)
            except Exception:
                logger.debug("Restore publication callback failed", exc_info=True)

    _safe_unlink(blob_path)

    _reindex_and_record_restore(
        row, live_media_path, live_reversed_media, dest_str, source_ctx
    )

    return {
        "restored": True,
        "id": row.id,
        "path": dest_str,
        "original_path": row.original_path,
        "media_type": row.media_type,
        "language": row.language,
    }


def _reindex_and_record_restore(
    row: Any,
    live_media_path: str,
    live_reversed_media: str,
    dest_str: str,
    source_ctx,
) -> None:
    lang_base = (row.language or "").split(":")[0]
    try:
        lang_name = language_from_alpha2(lang_base) if lang_base else row.language
    except Exception:
        lang_name = row.language
    if row.hi:
        lang_name = f"{lang_name} HI"
    elif row.forced:
        lang_name = f"{lang_name} forced"

    result = ProcessSubtitlesResult(
        message=f"{lang_name} subtitles restored from Trash.",
        reversed_path=live_reversed_media,
        downloaded_language_code2=row.language,
        downloaded_provider=None,
        score=None,
        forced=bool(row.forced),
        subtitle_id=None,
        reversed_subtitles_path=row.original_path,
        hearing_impaired=bool(row.hi),
    )

    try:
        if source_ctx is not None:
            from media_sources.history import history_log_source
            from media_sources.indexer import index_and_notify_item

            index_and_notify_item(source_ctx)
            history_log_source(1, source_ctx, result)
            return

        if row.media_type == "series":
            store_subtitles(
                live_reversed_media,
                live_media_path,
                arr_instance_id=row.arr_instance_id,
            )
            if row.sonarr_series_id is not None and row.sonarr_episode_id is not None:
                history_log(
                    1,
                    row.sonarr_series_id,
                    row.sonarr_episode_id,
                    result,
                    arr_instance_id=row.arr_instance_id,
                )
                notify_sonarr(
                    row.sonarr_series_id,
                    arr_client=client_for_instance(
                        database, row.arr_instance_id, enabled_only=False
                    ),
                )
                event_stream(
                    type="series", action="update", payload=row.sonarr_series_id
                )
                event_stream(
                    type="episode-wanted",
                    action="update",
                    payload=row.sonarr_episode_id,
                )
        elif row.media_type == "movie":
            store_subtitles_movie(
                live_reversed_media,
                live_media_path,
                arr_instance_id=row.arr_instance_id,
            )
            if row.radarr_id is not None:
                history_log_movie(
                    1,
                    row.radarr_id,
                    result,
                    arr_instance_id=row.arr_instance_id,
                )
                notify_radarr(
                    row.radarr_id,
                    arr_client=client_for_instance(
                        database, row.arr_instance_id, enabled_only=False
                    ),
                )
                event_stream(
                    type="movie-wanted", action="update", payload=row.radarr_id
                )
        elif row.media_type == "sports":
            from sportarr.history import sports_history_log
            from subtitles.indexer.sports import store_subtitles_sports

            if row.sports_event_id is not None:
                store_subtitles_sports(row.sports_event_id, row.arr_instance_id)
                sports_history_log(1, row.sports_event_id, row.arr_instance_id, result)
                event_stream(
                    type="sports", action="update", payload=row.sports_event_id
                )
    except Exception:
        logger.exception(
            "Subtitle Trash: restored %s to disk, but post-restore reindex/history failed",
            dest_str,
        )


def delete_trashed_subtitle(trash_id: int, *, session=None) -> dict:
    """Permanently delete a single Trash entry and its stored blob."""
    db = session or database
    row: Any = db.execute(
        select(TableSubtitleTrash).where(TableSubtitleTrash.id == trash_id)
    ).scalar_one_or_none()
    if row is None:
        raise SubtitleTrashError("Trash entry not found.", status=404, code="not_found")
    freed = (
        int(row.size_bytes or 0)
        if row.purged_at is None and row.restored_at is None
        else 0
    )
    if row.purged_at is None and row.restored_at is None:
        row.purged_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
    try:
        trash_dir = resolve_trash_dir(create=False)
        if trash_dir.exists():
            _safe_unlink(_resolve_blob_path(trash_dir, row.trash_filename))
    except SubtitleTrashError:
        pass
    return {"deleted": True, "id": trash_id, "freed_bytes": freed}


def purge_trashed_subtitles(
    *, mode: str = "expired", session=None, now: datetime | None = None
) -> dict:
    """Purge expired/over-cap entries (mode='expired') or empty all active Trash (mode='all')."""
    if mode not in ("expired", "all"):
        raise SubtitleTrashError(
            "mode must be 'expired' or 'all'.", status=400, code="invalid_mode"
        )

    db = session or database
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)
    purged_count = 0
    freed_bytes = 0

    try:
        trash_dir = resolve_trash_dir(create=False)
    except SubtitleTrashError:
        trash_dir = None

    active_rows: list[Any] = list(
        db.execute(
            select(TableSubtitleTrash)
            .where(
                TableSubtitleTrash.restored_at.is_(None),
                TableSubtitleTrash.purged_at.is_(None),
            )
            .order_by(TableSubtitleTrash.deleted_at.asc(), TableSubtitleTrash.id.asc())
        )
        .scalars()
        .all()
    )

    to_purge: list[Any] = []
    remaining: list[Any] = []

    if mode == "all":
        to_purge = list(active_rows)
    else:
        for row in active_rows:
            if row.expires_at is not None and row.expires_at <= current:
                to_purge.append(row)
            else:
                remaining.append(row)
        max_bytes = trash_max_size_bytes()
        remaining_bytes = sum(int(r.size_bytes or 0) for r in remaining)
        while remaining and remaining_bytes > max_bytes:
            oldest = remaining.pop(0)
            to_purge.append(oldest)
            remaining_bytes -= int(oldest.size_bytes or 0)

    for row in to_purge:
        row.purged_at = current
        purged_count += 1
        freed_bytes += int(row.size_bytes or 0)
        if trash_dir is not None and trash_dir.exists():
            try:
                _safe_unlink(_resolve_blob_path(trash_dir, row.trash_filename))
            except SubtitleTrashError:
                pass

    # Clean up old tombstones.
    tombstone_cutoff = current - timedelta(days=_TOMBSTONE_RETENTION_DAYS)
    old_tombstones = (
        db.execute(
            select(TableSubtitleTrash).where(
                or_(
                    TableSubtitleTrash.purged_at < tombstone_cutoff,
                    TableSubtitleTrash.restored_at < tombstone_cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    for row in old_tombstones:
        db.delete(row)

    db.commit()

    # Sweep orphaned files in trash_dir not referenced by any remaining active row.
    if trash_dir is not None and trash_dir.exists():
        active_names = {r.trash_filename for r in remaining}
        now_epoch = time.time()
        try:
            for entry in trash_dir.iterdir():
                if entry.name in active_names:
                    continue
                if not _is_trash_owned_filename(entry.name):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    age = now_epoch - entry.stat().st_mtime
                except OSError:
                    continue
                if mode == "all" or age >= _ORPHAN_MIN_AGE_SECONDS:
                    _safe_unlink(entry)
        except OSError:
            logger.debug("Subtitle Trash: orphan sweep skipped", exc_info=True)

    return {"purged": purged_count, "freed_bytes": freed_bytes}
