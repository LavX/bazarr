# coding=utf-8
"""Scan a source: ask its kind what is in each library, then keep the item rows in step with the answer.

Kind-agnostic. It consumes ``SourceKind.enumerate`` and does the rest, in three phases per library: walk and match
every file without writing, resolve the groups, then write in batches. A row is deleted only when its own stored
path is absent from a disk whose roots are readable, or when its path was reused by another row's file; a
listing that is incomplete, an empty one over a library that holds items, or a root that moved to another device
and holds none of the known files deletes nothing. An unmounted share must never empty a library.
"""

import logging
import os
import threading
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from app.jobs_queue import JobCancelled, JobFailed, jobs_queue
from media_servers.http import MediaServerError
from utilities.video_analyzer import capture_permission_errors

from . import groups as group_rules
from . import identify, identity, repository
from .analysis import UNKNOWN_STREAM_COLUMNS, read_metadata, stamp_index
from .db import source_transaction
from .indexer import SourceOutputOwnerIndex, index_item
from .kinds import UnknownSourceKind, get_kind

BATCH_SIZE = 500
# PostgreSQL refuses an index entry of more than about 2,700 bytes. A path above this is logged and skipped, on
# every dialect, so that a library behaves the same wherever it runs.
MAX_PATH_BYTES = 2600
# A scan that started this long ago and never finished is taken for a crashed one, not a running one.
STALE_SCAN_HOURS = 6
INVALIDATED_FILE_INDEX = UNKNOWN_STREAM_COLUMNS | dict(
    subtitles=None, missing_subtitles=None, indexed_at=None
)
# A negative missing_scans holds a path conflict until a complete scan matches the file.
# The number of subsequent misses is the distance below this value.
_SERVER_PATH_CONFLICT = -1


@dataclass
class LibraryScan:
    library_id: int
    status: str = "ok"
    message: str = ""
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    moved: int = 0
    handed_over: int = 0
    held: int = 0
    skipped: int = 0
    deferred: int = 0
    permission_denied: int = 0
    library_name: str = ""
    item_ids: list = field(default_factory=list)
    retry: bool = False


def _root_snapshot(roots):
    """The identity of each readable root, or None when any root cannot be checked."""
    if not roots:
        return None
    states = {}
    for root in roots:
        state = group_rules.stat_directory(root.local_path)
        if state.status != "dir" or not os.access(root.local_path, os.R_OK | os.X_OK):
            return None
        states[root.local_path] = state
    return states


def _under(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _server_path_is_gone(path, roots, snapshot):
    """Only a mapped local root can vouch for the absence of the stored path."""
    if not any(
        root.local_path in snapshot
        and _under(path, root.local_path)
        and _under(os.path.realpath(path), os.path.realpath(root.local_path))
        for root in roots
    ):
        return False
    return identity.path_is_gone(path)


def _chunks(values, size=None):
    size = size or BATCH_SIZE
    for start in range(0, len(values), size):
        yield values[start : start + size]


_library_locks = {}
_library_locks_guard = threading.Lock()
_scan_lock = threading.Lock()
_active_scans_lock = threading.Lock()
_active_source_scans = Counter()
_active_library_scans = Counter()
_active_scan_cancels = []


def _scan_job_matches(args, kwargs, source_id, library_id=None):
    job_source = kwargs.get("source_id")
    if job_source is None and args:
        job_source = args[0]
    if job_source != source_id:
        return False
    if library_id is None:
        return True
    job_library = kwargs.get("library_id")
    if job_library is None and len(args) > 1:
        job_library = args[1]
    return job_library in (None, library_id)


@contextmanager
def _cancellation_scope(cancel, *, source_id=None, library_id=None):
    event = threading.Event()
    entry = (source_id, library_id, event)
    with _active_scans_lock:
        _active_scan_cancels.append(entry)

    def combined_cancel():
        if event.is_set():
            if library_id is not None:
                raise JobCancelled(f"Library {library_id} was removed during scan")
            raise JobCancelled(f"Media source {source_id} was removed during scan")
        if cancel is not None:
            cancel()

    try:
        yield combined_cancel
    finally:
        with _active_scans_lock:
            try:
                _active_scan_cancels.remove(entry)
            except ValueError:
                pass


def cancel_scans_for_source(source_id):
    """Signal cancellation to active and pending scans belonging to ``source_id``."""
    with _active_scans_lock:
        for sid, _lid, event in _active_scan_cancels:
            if sid == source_id:
                event.set()
    jobs_queue.cancel_running_job_matches(
        __name__,
        scan_media_source.__name__,
        lambda args, kwargs: _scan_job_matches(args, kwargs, source_id),
    )


def cancel_scans_for_library(source_id, library_id):
    """Signal cancellation to active and pending scans touching ``library_id``."""
    with _active_scans_lock:
        for sid, lid, event in _active_scan_cancels:
            if sid == source_id and lid in (None, library_id):
                event.set()
    jobs_queue.cancel_running_job_matches(
        __name__,
        scan_media_source.__name__,
        lambda args, kwargs: _scan_job_matches(args, kwargs, source_id, library_id),
    )


def scanning_ids():
    """Currently executing source and library scan ids."""
    with _active_scans_lock:
        return (
            {sid for sid, count in _active_source_scans.items() if count > 0},
            {lid for lid, count in _active_library_scans.items() if count > 0},
        )


def _notify_scan_state(*, include_badges=False):
    try:
        from app.event_handler import event_stream, socketio

        if socketio.server is not None:
            event_stream(type="source-item", payload=None)
            if include_badges:
                event_stream(type="badges")
    except Exception:
        logging.debug(
            "BAZARR could not emit source scan state notification", exc_info=True
        )


@contextmanager
def _track_scan(*, source_id=None, library_id=None):
    with _active_scans_lock:
        if source_id is not None:
            _active_source_scans[source_id] += 1
        if library_id is not None:
            _active_library_scans[library_id] += 1
    _notify_scan_state()
    try:
        yield
    finally:
        with _active_scans_lock:
            if source_id is not None:
                _active_source_scans[source_id] -= 1
                if _active_source_scans[source_id] <= 0:
                    _active_source_scans.pop(source_id, None)
            if library_id is not None:
                _active_library_scans[library_id] -= 1
                if _active_library_scans[library_id] <= 0:
                    _active_library_scans.pop(library_id, None)
        _notify_scan_state(include_badges=library_id is not None)


def library_lock(library_id):
    """The lock one scan of a library holds. Two scans of one library at once would race on the same group keys and
    paths, and the second would end in a constraint error."""
    with _library_locks_guard:
        return _library_locks.setdefault(library_id, threading.Lock())


def finish_library_root_edit(source_id, library_id, lock, *, changed):
    # A reserved job may have finished reading the old roots. Pending jobs still read the new mappings.
    # Serialize this handoff with scan requests and library lock lookup so a new job can use the new roots.
    with _library_locks_guard:
        try:
            if changed:
                jobs_queue.invalidate_running_job_matches(
                    __name__,
                    scan_media_source.__name__,
                    lambda kwargs: (
                        kwargs.get("source_id") == source_id
                        and kwargs.get("library_id") in (None, library_id)
                    ),
                )
        finally:
            lock.release()


class ShadowContext:
    """The arr rows a scan run checks source files against, read once per run however many libraries it scans."""

    def __init__(self, session=None):
        self.session = session
        self._index = None
        self._read = False

    def index(self):
        if not self._read:
            self._read = True
            try:
                self._index = identity.ArrOwners.load(self.session).index()
            except Exception:
                logging.exception(
                    "BAZARR could not read the arr rows to check source files against"
                )
        return self._index


def _file_values(found):
    values = dict(
        file_dev=found.dev,
        file_ino=found.ino,
        file_size=found.size,
        file_mtime_ns=found.mtime_ns,
        last_seen_at=datetime.now(),
        missing_scans=0,
        server_missing=0,
    )
    if found.hints is not None:
        values["external_id"] = found.hints.external_id
    return values


def _item_values(found, identified, keep_identity=False):
    """The columns a scan writes for a file. An identity the user set is theirs: a changed or moved file keeps
    it, and only what the name alone says (the release name) is recomputed."""
    values = _file_values(found)
    if keep_identity:
        values["scene_name"] = identified["scene_name"]
    else:
        values.update(identified)
    if found.hints is not None:
        values["external_id"] = found.hints.external_id
    return values


def scan_library(
    source, library, *, cancel=None, session=None, shadow_context=None, progress=None
) -> LibraryScan:
    """Scan one library and record the outcome on it. Never raises for a readable or unreadable root. A library
    already being scanned is not scanned again: the answer says so and nothing is changed or recorded."""
    lock = library_lock(library.id)
    if not lock.acquire(blocking=False):
        return LibraryScan(
            library_id=library.id,
            status="busy",
            message="Another scan of this library is already running. Nothing was changed.",
        )
    try:
        with _cancellation_scope(
            cancel, source_id=source.id, library_id=library.id
        ) as scoped_cancel:
            # A scan can take another library's item and put it in a different group. Serialize scans across
            # libraries so no scan can apply item or group decisions made before another scan's handover.
            while not _scan_lock.acquire(timeout=0.25):
                scoped_cancel()
            try:
                current_source = repository.get_source(source.id, session)
                current_library = repository.get_library(library.id, session)
                if (
                    current_source is None
                    or current_library is None
                    or current_library.source_id != source.id
                ):
                    return LibraryScan(
                        library.id,
                        status="unavailable",
                        message="The library was removed before its scan.",
                    )
                if not current_source.enabled or not current_library.enabled:
                    return LibraryScan(
                        library.id,
                        status="disabled",
                        message="The library was disabled before its scan.",
                    )
                with _track_scan(library_id=current_library.id):
                    return _scan_library(
                        current_source,
                        current_library,
                        scoped_cancel,
                        session,
                        shadow_context or ShadowContext(session),
                        progress=progress,
                    )
            finally:
                _scan_lock.release()
    finally:
        lock.release()


def _roots_empty(roots):
    """True when no root holds anything at all, not even a folder. An unreadable root counts as empty: nothing
    can be vouched for."""
    for root in roots:
        try:
            with os.scandir(root.local_path) as entries:
                if any(True for _ in entries):
                    return False
        except OSError:
            continue
    return True


def _group_directory_vouches(group):
    """The group's folder is still there and is the very folder recorded at the last scan (the device ignored)."""
    state = group_rules.stat_directory(group.group_key)
    return (
        state.status == "dir"
        and group.dir_ino is not None
        and state.ino == group.dir_ino
    )


class _ForeignGuard:
    """Keep the settings and filesystem evidence used to release another library's item."""

    def __init__(self, session, cancel, destination):
        self.session = session
        self.cancel = cancel
        self.destination = destination
        self.settings_by_library = {}
        self.walks = {}

    def _read_settings(self, holder):
        library = repository.get_library(holder.library_id, self.session)
        source = repository.get_source(holder.source_id, self.session)
        if (
            library is None
            or source is None
            or library.source_id != source.id
            or library.content_kind != holder.content_kind
            or library.enabled != holder.library_enabled
            or source.enabled != holder.source_enabled
        ):
            return None
        revision = None
        if source.kind != "folder":
            from .kinds.media_server import server_row

            try:
                revision = server_row(
                    source.media_server_instance_id, source.kind, self.session
                ).revision
            except MediaServerError:
                return None
        roots = repository.get_roots(holder.library_id, self.session)
        return _ScanSettings(source, library, roots, revision)

    def snapshot(self, holder):
        if holder.library_id not in self.settings_by_library:
            self.settings_by_library[holder.library_id] = self._read_settings(holder)
        return self.settings_by_library[holder.library_id]

    def snapshots(self, holders):
        snapshots = [
            self.settings_by_library.get(library_id)
            for library_id in {holder.library_id for holder in holders}
        ]
        if any(snapshot is None for snapshot in snapshots):
            raise _ForeignClaimChanged
        return snapshots

    def _walk(self, holder):
        settings = self.snapshot(holder)
        if settings is None:
            return None
        source, library, roots = settings.source, settings.library, settings.roots
        before = _root_snapshot(roots)
        if before is None or any(
            root.last_dev != before[root.local_path].dev for root in roots
        ):
            return None
        try:
            kind = (
                get_kind(source.kind)
                if source.kind == "folder"
                else get_kind(source.kind, self.session)
            )
        except UnknownSourceKind:
            return None
        server = settings.revision is not None
        options = {"roots": roots} if server else {}
        if kind.validate_library(source, library, **options):
            return None
        if server:
            options["revision"] = settings.revision
        listing = kind.enumerate(source, library, self.cancel, **options)
        try:
            found_video = False
            for _ in listing:
                found_video = True
        except MediaServerError as error:
            if error.code == "configuration_changed":
                return None
            raise
        if (
            found_video
            and listing.complete
            and not listing.drifted
            and not listing.unstable
            and _root_snapshot(roots) == before
        ):
            return roots, before, listing.directory_states
        return None

    def vouches(self, holder, found):
        if holder.library_id not in self.walks:
            self.walks[holder.library_id] = self._walk(holder)
        walk = self.walks[holder.library_id]
        if walk is None:
            return False
        roots, snapshot, directories = walk
        if _root_snapshot(roots) != snapshot:
            self.walks[holder.library_id] = None
            return False
        # A mount can sit below a configured root. Recheck the ancestors of the path being released.
        directory = os.path.dirname(holder.path)
        while directory and directory != os.path.dirname(directory):
            if directory in directories and directory not in snapshot:
                if group_rules.stat_directory(directory) != directories[
                    directory
                ] or not os.access(directory, os.R_OK | os.X_OK):
                    return False
            directory = os.path.dirname(directory)
        return identity.path_can_release(holder.path, found)

    def can_release(self, holder, found, alias):
        if alias:
            live = identity.stat_file(holder.path)
            return live is not None and (live.dev, live.ino) == (found.dev, found.ino)
        return self.vouches(holder, found)


@contextmanager
def _admission_transaction(session, guard, outer_releases=None, *, holders=()):
    """Verify every release just before commit. Savepoints pass their releases to the outer transaction."""
    releases = []
    outer_failed = False
    try:
        with source_transaction(session) as connection:
            if outer_releases is None and holders:
                _check_scan_settings(
                    guard.destination,
                    connection,
                    lock=True,
                    foreign=guard.snapshots(holders),
                )
            failed = False
            try:
                yield connection, releases
            except BaseException:
                failed = True
                raise
            finally:
                if not failed and outer_releases is None:
                    for holder, found, alias in releases:
                        if not guard.can_release(holder, found, alias):
                            raise _ForeignClaimChanged
    except BaseException:
        outer_failed = True
        raise
    finally:
        if not outer_failed and outer_releases is not None:
            outer_releases.extend(releases)


class _ServerScanChanged(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _root_configuration(roots):
    return [(row.id, row.local_path, row.server_path) for row in roots]


@dataclass(frozen=True)
class _ScanSettings:
    source: object
    library: object
    roots: list
    revision: int | None

    def check(self, target):
        _check_scan_settings(self, target)

    def check_owners(self, current_source, current_library, target, *, primary):
        source, library = self.source, self.library
        if (
            current_source is None
            or current_source.created_at != source.created_at
            or current_library is None
            or current_library.created_at != library.created_at
        ):
            if not primary:
                raise _ForeignClaimChanged
            raise _ServerScanChanged(
                "unavailable",
                "The media source or library was removed during the scan.",
            )
        if primary and (not current_source.enabled or not current_library.enabled):
            raise _ServerScanChanged(
                "disabled", "The media source or library was disabled during the scan."
            )
        if (
            (
                current_source.kind,
                current_source.media_server_instance_id,
                current_source.enabled,
            )
            != (source.kind, source.media_server_instance_id, source.enabled)
            or (
                current_library.source_id,
                current_library.locator,
                current_library.content_kind,
            )
            != (library.source_id, library.locator, library.content_kind)
            or current_library.enabled != library.enabled
            or current_library.updated_at != library.updated_at
            or _root_configuration(repository.get_roots(library.id, target))
            != _root_configuration(self.roots)
        ):
            if not primary:
                raise _ForeignClaimChanged
            raise MediaServerError("configuration_changed")

    @contextmanager
    def write(self, session, *, foreign=()):
        with source_transaction(session) as connection:
            _check_scan_settings(self, connection, lock=True, foreign=foreign)
            yield connection


def _check_scan_settings(destination, target, *, lock=False, foreign=()):
    from .kinds.media_server import check_server_revision

    settings = (destination, *foreign)
    # Match the parent-to-child order of settings edits and deletes, independent of the direction of transfer.
    # Root edits take their library row first. Take all settings locks before touching groups or items.
    for snapshot in sorted(
        (item for item in settings if item.revision is not None),
        key=lambda item: item.source.media_server_instance_id,
    ):
        try:
            check_server_revision(
                snapshot.source.media_server_instance_id,
                snapshot.source.kind,
                snapshot.revision,
                target,
                lock=lock,
                require_enabled=snapshot is destination,
            )
        except MediaServerError:
            if snapshot is not destination:
                raise _ForeignClaimChanged from None
            raise
    sources = {
        key: repository.get_source(key, target, lock_config=lock)
        for key in sorted({snapshot.source.id for snapshot in settings})
    }
    libraries = {
        key: repository.get_library(key, target, for_update=lock)
        for key in sorted({snapshot.library.id for snapshot in settings})
    }
    for snapshot in settings:
        snapshot.check_owners(
            sources[snapshot.source.id],
            libraries[snapshot.library.id],
            target,
            primary=snapshot is destination and destination.revision is not None,
        )


def _scan_library(
    source, library, cancel, session, shadow_context, *, progress=None
) -> LibraryScan:
    result = LibraryScan(library_id=library.id)
    server = source.kind != "folder"
    roots = repository.get_roots(library.id, session)
    scan = None
    if server:
        from .kinds.media_server import server_row

        try:
            saved = server_row(source.media_server_instance_id, source.kind, session)
            if not saved.enabled:
                raise MediaServerError("source_connection_unavailable")
        except MediaServerError:
            result.status = "partial"
            result.message = "The saved media server connection is unavailable."
            repository.record_library_scan(
                library.id,
                result.status,
                result.message,
                session,
                created_at=library.created_at,
            )
            return result
        scan = _ScanSettings(source, library, roots, saved.revision)
    try:
        return _scan_library_snapshot(
            source,
            library,
            roots,
            scan,
            result,
            cancel,
            session,
            shadow_context,
            progress=progress,
        )
    except _ServerScanChanged as error:
        if error.status == "root_missing":
            result = LibraryScan(library.id, status=error.status, message=str(error))
            repository.record_library_scan(
                library.id,
                result.status,
                result.message,
                session,
                created_at=library.created_at,
            )
        else:
            result.status, result.message = error.status, str(error)
    except MediaServerError as error:
        if scan is None or error.code != "configuration_changed":
            raise
        current = repository.get_library(library.id, session)
        current_source = repository.get_source(source.id, session)
        if (
            current is None
            or current.created_at != library.created_at
            or current_source is None
            or current_source.created_at != source.created_at
        ):
            result.status = "unavailable"
            result.message = "The media source or library was removed during the scan."
            return result
        if not current.enabled or not current_source.enabled:
            result.status = "disabled"
            result.message = "The media source or library was disabled during the scan."
            return result
        result.status = "partial"
        result.message = (
            "The saved connection or library settings changed during the scan."
        )
        result.retry = True
        repository.record_library_scan(
            library.id,
            result.status,
            result.message,
            session,
            created_at=library.created_at,
        )
    return result


def _scan_library_snapshot(
    source,
    library,
    roots,
    scan,
    result,
    cancel,
    session,
    shadow_context,
    *,
    progress=None,
):
    server = scan is not None
    kind = get_kind(source.kind, session) if server else get_kind(source.kind)
    rows = repository.library_items(library.id, session)
    grouped = library.content_kind != "movie"
    groups = (
        {row.id: row for row in repository.library_groups(library.id, session)}
        if grouped
        else {}
    )

    def refuse(status, message):
        result.status = status
        result.message = message
        if server:
            with scan.write(session) as connection:
                repository.record_library_scan(library.id, status, message, connection)
        else:
            repository.record_library_scan(library.id, status, message, session)
        return result

    root_snapshot = _root_snapshot(roots)
    if root_snapshot is None:
        return refuse(
            "root_missing", "The folder is missing or unreadable. Nothing was changed."
        )

    # The path was checked when the library was added; it is checked again, since a folder can become a link
    # into the configuration folder or a library can be changed in the database.
    problems = (
        kind.validate_library(source, library, roots=roots)
        if server
        else kind.validate_library(source, library)
    )
    if problems:
        return refuse(
            "error",
            " ".join(problem.message for problem in problems) + " Nothing was changed.",
        )

    if progress is not None:
        progress("Scanning files...")
    listing = (
        kind.enumerate(source, library, cancel, roots=roots, revision=scan.revision)
        if server
        else kind.enumerate(source, library, cancel)
    )
    discovered = list(listing)
    if server:
        scan.check(session)
    if listing.unstable or _root_snapshot(roots) != root_snapshot:
        return refuse(
            "root_missing",
            "A folder became unavailable or changed during the scan. Nothing was changed.",
        )

    looks_empty = (
        ((rows or groups) and _roots_empty(roots))
        if server
        else (rows or (groups and _roots_empty(roots)))
    )
    if not discovered and looks_empty:
        # An empty walk over a library that holds items, or shows, looks like an unmounted share.
        return refuse(
            "root_missing",
            "The folder looks empty while it still holds known files. Nothing was "
            "changed. If it was emptied on purpose, remove the library.",
        )

    changed_roots = {
        root.local_path
        for root in roots
        if root.last_dev is not None
        and root.last_dev != root_snapshot[root.local_path].dev
    }

    def ignore_dev(found):
        return any(_under(found.path, root) for root in changed_roots)

    too_long = [
        found
        for found in discovered
        if len(found.path.encode("utf-8")) > MAX_PATH_BYTES
    ]
    for found in too_long:
        logging.warning(
            "BAZARR the source file path is too long to be stored and was skipped: %s",
            found.path,
        )
    if too_long:
        discovered = [
            found
            for found in discovered
            if len(found.path.encode("utf-8")) <= MAX_PATH_BYTES
        ]
        result.skipped += len(too_long)

    complete = listing.complete
    partial_server = server and (not complete or listing.drifted)
    if partial_server:
        held = [
            row
            for row in rows
            if row.path in listing.ambiguous_paths or row.missing_scans < 0
        ]
        if held:
            held_paths = {row.path for row in held}
            held_ids = {row.external_id for row in held}
            discovered = [
                found
                for found in discovered
                if found.path not in held_paths
                and found.hints.external_id not in held_ids
            ]
    foreign_guard = _ForeignGuard(
        session, cancel, scan or _ScanSettings(source, library, roots, None)
    )
    matching = identity.match_library(
        discovered,
        rows,
        ignore_dev=ignore_dev,
        library_content_kind=library.content_kind,
        foreign_lookup=lambda inodes, paths: repository.foreign_candidates(
            inodes, paths, library.id, session
        ),
        foreign_vouched=lambda holder, found: (
            complete and not listing.drifted and foreign_guard.vouches(holder, found)
        ),
        by_server_id=server,
        partial_server=partial_server,
    )
    for holder, _, alias in matching.handovers:
        if alias:
            foreign_guard.snapshot(holder)

    # A remounted root has to vouch for what this library knows: a file it holds by identity, or, for a library
    # that holds only folders, a folder that is the one recorded.
    vouched = matching.identity_matched or (
        not rows and any(_group_directory_vouches(group) for group in groups.values())
    )
    if changed_roots and (rows or groups) and not vouched:
        # The root is on another device and holds none of the files this library knows. It may be the share
        # remounted empty-handed, or another filesystem altogether: either way nothing here can be vouched for.
        return refuse(
            "root_missing",
            "The folder is on a different device than at the last scan and holds none "
            "of the known files. Nothing was changed. If the library was replaced on "
            "purpose, remove it and add it again.",
        )

    result.status = "ok" if complete and not listing.drifted else "partial"
    if listing.problems:
        result.message = "; ".join(listing.problems[:3])
    if cancel is not None:
        cancel()

    follows_directories = grouped and getattr(kind, "groups_are_directories", False)
    plan = None
    group_identities = {}
    if follows_directories and complete:
        plan, group_identities = _plan_groups(
            groups, matching, bool(changed_roots), roots
        )
        group_for_dir = dict(plan.target)
    elif follows_directories and groups:
        # An incomplete walk decides no group: a folder is trusted only when its group has a file matched at home
        # in this very walk, which is step one of the rules decided on what was seen.
        group_for_dir = {
            found.group_key: row.group_id
            for row, found in matching.unchanged + matching.moved
            if row.group_id in groups
            and groups[row.group_id].group_key == found.group_key
        }
    else:
        group_for_dir = {row.group_key: row.id for row in groups.values()}

    presence = {}
    displaced = {}
    if server:
        scan.check(session)
        presence, confirmed_missing = _server_presence(
            source, kind, rows, listing, result, cancel, scan.revision
        )
        if complete and not listing.drifted:
            local_destinations = {found.path for _, found in matching.moved}
            displaced = {
                row.path: row
                for row in matching.displaced
                if row.id in confirmed_missing and row.path in local_destinations
            }
    decisions = _decide(
        matching,
        groups,
        plan,
        group_for_dir,
        grouped,
        follows_directories,
        complete,
        roots,
        foreign_guard,
        server=server,
        server_displaced=displaced,
    )
    if server and complete and not listing.drifted:
        decisions.disk_roots = (roots, root_snapshot)
        decisions.gone_on_disk = {
            row.id: row.path
            for row in matching.unmatched
            if row.external_id not in listing.seen_external_ids
            and _server_path_is_gone(row.path, roots, root_snapshot)
        }
        decisions.delete_ids.extend(decisions.gone_on_disk)
    if _root_snapshot(roots) != root_snapshot:
        return refuse(
            "root_missing",
            "A folder became unavailable or changed during the scan. Nothing was changed.",
        )

    result.deferred = decisions.deferred
    write_args = (
        library,
        decisions,
        plan,
        group_identities,
        group_for_dir,
        result,
        cancel,
    )
    write = scan.write if server else source_transaction
    foreign = [holder for holder, _, handover in decisions.repathed if handover]
    foreign.extend(decisions.foreign_to_close.values())
    if server:
        try:
            with write(session, foreign=foreign_guard.snapshots(foreign)) as connection:
                if _root_snapshot(roots) != root_snapshot:
                    raise _ServerScanChanged(
                        "root_missing", "A folder changed before the scan could write."
                    )
                if library.content_kind == "series" or decisions.foreign_to_close:
                    # The transaction holds item locks through all phases. Preserve show-before-episode
                    # ordering even for unchanged episodes and foreign owners.
                    shows = set(groups) if library.content_kind == "series" else set()
                    shows.update(
                        holder.group_id
                        for holder in foreign
                        if holder.kind == "episode"
                    )
                    for batch in _chunks(sorted(shows - {None})):
                        repository.lock_show_groups(connection, batch)
                with _admission_transaction(connection, decisions.foreign_guard) as (
                    target,
                    releases,
                ):
                    inserted, refused_groups = _write_library(
                        *write_args, target, releases
                    )
                for root in roots:
                    if root.local_path not in changed_roots or complete:
                        repository.record_root_device(
                            root.id, root_snapshot[root.local_path].dev, connection
                        )
                written = set(result.item_ids)
                for item_id, change in presence.items():
                    if item_id not in written:
                        repository.update_item(
                            item_id, connection, owner_library_id=library.id, **change
                        )
                if complete and groups:
                    repository.delete_empty_groups(
                        groups.keys() - refused_groups,
                        connection,
                        owner_library_id=library.id,
                    )
                if _root_snapshot(roots) != root_snapshot:
                    raise _ServerScanChanged(
                        "root_missing", "A folder changed before the scan could commit."
                    )
        except (_GroupedAdmissionRefused, _ForeignClaimChanged):
            result = LibraryScan(library.id)
            return refuse(
                "partial",
                "An incoming file could not be written. No item or group changes were saved.",
            )
    elif decisions.required_paths:
        # These incoming files release rows whose groups give up their keys. A rejected write must also
        # roll back the group keys, so these scans keep the key changes and item writes together.
        try:
            with _admission_transaction(
                session, decisions.foreign_guard, holders=foreign
            ) as (connection, releases):
                inserted, _ = _write_library(*write_args, connection, releases)
        except (_GroupedAdmissionRefused, _ForeignClaimChanged):
            result = LibraryScan(library.id)
            return refuse(
                "partial",
                "An incoming file could not be written. No item or group changes were saved.",
            )
    else:
        inserted, _ = _write_library(*write_args, session)

    if plan is not None:
        for line in plan.log:
            logging.info(line)

    if not server:
        for root in roots:
            if root.local_path not in changed_roots or complete:
                repository.record_root_device(
                    root.id, root_snapshot[root.local_path].dev, session
                )

    if progress is not None:
        progress("Identifying titles...")
    _identify_pending(
        source,
        kind,
        library,
        decisions,
        cancel,
        session,
        scan.write if scan else None,
        inserted=inserted,
    )
    _refresh_shadows(
        library.id,
        decisions,
        inserted,
        set(result.item_ids),
        session,
        shadow_context,
        scan.write if scan else None,
    )

    # The subtitle listing is rebuilt for every item on every scan, whether or not its video changed. One
    # ownership index serves the whole pass.
    ownership_index = SourceOutputOwnerIndex()
    total_items = len(result.item_ids)
    step = max(1, total_items // 20) if total_items else 1
    with capture_permission_errors() as index_permission_errors:
        for idx, item_id in enumerate(result.item_ids, 1):
            if cancel is not None:
                cancel()
            if progress is not None and (
                idx == 1 or idx == total_items or idx % step == 0
            ):
                progress(
                    f"Indexing subtitles ({idx}/{total_items})...", idx, total_items
                )
            if server:
                index_item(item_id, session, ownership_index, write_transaction=write)
            else:
                index_item(item_id, session, ownership_index)

    denied_paths = dict.fromkeys(
        (*listing.permission_denied, *index_permission_errors.keys())
    )
    if denied_paths:
        result.permission_denied = len(denied_paths)
        if result.status == "ok":
            result.status = "partial"

    scan_result = refuse(
        result.status, _summary(result, matching, listing, denied_paths=denied_paths)
    )
    written_ids = set(result.item_ids)
    imported_ids = {
        item_id for item_id, _found in (inserted or ()) if item_id in written_ids
    }
    for row_obj, _found, _handover in decisions.repathed:
        if row_obj is not None and row_obj.id in written_ids:
            imported_ids.add(row_obj.id)
    for row_obj, _found in decisions.path_only:
        if row_obj is not None and row_obj.id in written_ids:
            imported_ids.add(row_obj.id)
    if imported_ids:
        items = []
        for imp_id in sorted(imported_ids):
            rec = repository.get_item(imp_id, session)
            if (
                rec is not None
                and getattr(rec, "path", None)
                and rec.path not in denied_paths
            ):
                items.append(
                    {
                        "media_type": "source",
                        "id": imp_id,
                        "arr_instance_id": None,
                        "video_path": rec.path,
                    }
                )
        if items:
            from provider_hub.hooks.events import enqueue_media_imported_batch

            enqueue_media_imported_batch(items)
    return scan_result


def _write_library(
    library,
    decisions,
    plan,
    group_identities,
    group_for_dir,
    result,
    cancel,
    session,
    outer_releases=None,
):
    if plan is not None and not plan.writes_nothing:
        with source_transaction(session) as connection:

            def update_group(group_id, connection, **values):
                identity_fields = (
                    group_identities.get(group_id, {}).keys() & values.keys()
                )
                write = (
                    repository.update_show_identity
                    if identity_fields and library.content_kind == "series"
                    else repository.update_group
                )
                write(
                    group_id,
                    connection,
                    owner_library_id=library.id,
                    protect_user=identity_fields,
                    **values,
                )

            group_rules.apply_plan(plan, connection, update_group, group_identities)

    grouped = library.content_kind != "movie"
    created = _create_groups(library, decisions, group_for_dir, session)
    group_for_dir.update(created)
    if cancel is not None:
        cancel()

    for batch in _chunks(decisions.delete_ids):
        with source_transaction(session) as connection:
            if decisions.disk_roots is not None:
                roots, snapshot = decisions.disk_roots
                if _root_snapshot(roots) != snapshot:
                    break
                batch = [
                    item_id
                    for item_id in batch
                    if _server_path_is_gone(
                        decisions.gone_on_disk[item_id], roots, snapshot
                    )
                ]
            result.deleted += repository.delete_items(
                batch, connection, owner_library_id=library.id
            )

    _write_unchanged(
        library, decisions, group_for_dir, grouped, result, session, cancel
    )
    refused_groups = _write_repathed(
        library,
        decisions,
        group_for_dir,
        grouped,
        result,
        session,
        cancel,
        outer_releases,
    )
    _write_path_only(
        library, decisions, group_for_dir, result, session, cancel, outer_releases
    )
    inserted = _insert_new(
        library, decisions, group_for_dir, result, session, cancel, outer_releases
    )

    # Wait until the other writes can use the group. Keep existing destinations available for the retry.
    repository.delete_empty_groups(
        refused_groups.intersection(created.values()),
        session,
        owner_library_id=library.id,
    )
    if plan is not None:
        repository.delete_empty_groups(plan.gone, session, owner_library_id=library.id)
    return inserted, refused_groups


def _summary(result, matching, listing, *, denied_paths=None):
    count = (
        result.unchanged
        + result.updated
        + result.inserted
        + result.moved
        + result.handed_over
    )
    summary = (
        f"{result.inserted} added, {result.updated} changed, {result.deleted} removed, "
        f"{count} file{'s' if count != 1 else ''}"
    )
    if result.moved or result.handed_over:
        summary += f"; {result.moved + result.handed_over} renamed or moved"
    held = Counter()
    for found, holder in matching.supplied:
        held[(holder.source_name, True)] += 1
    for found, holder in matching.held_elsewhere:
        held[(holder.source_name, False, holder.content_kind)] += 1
    for found, holder in matching.deferred_foreign:
        held[(holder.source_name, None, holder.content_kind)] += 1
    for key, number in sorted(held.items(), key=str):
        if key[1]:
            summary += f"; {number} already supplied by {key[0]}"
        elif key[1] is None:
            summary += (
                f"; {number} held by {key[0]}, a {key[2]} library that cannot be checked right now "
                f"(its own scan decides)"
            )
        else:
            summary += (
                f"; {number} held by {key[0]}, a {key[2]} library, which is disabled"
            )
    result.held = sum(held.values())
    if result.skipped:
        summary += f"; {result.skipped} could not be added (see the log)"
    if result.deferred:
        summary += f"; {result.deferred} left for a scan that can read the whole folder"
    if listing.ungrouped:
        summary += f"; {listing.ungrouped} video file(s) directly in the library folder have no show and were not added"
    if listing.unmapped:
        summary += f"; {listing.unmapped} server path(s) did not match one library root"
    if listing.unavailable:
        summary += f"; {listing.unavailable} listed video file(s) unavailable locally"
    if listing.skipped_names:
        summary += f"; {listing.skipped_names} file(s) with a name that is not valid UTF-8 were skipped"
    if denied_paths:
        sample_paths = list(denied_paths)
        count_denied = len(sample_paths)
        shown = ", ".join(sample_paths[:3])
        remainder = count_denied - 3
        if remainder > 0:
            shown = f"{shown}, and {remainder} more (see bazarr.log)"
        else:
            shown = f"{shown} (see bazarr.log)"
        summary += (
            f"; {count_denied} path{'s' if count_denied != 1 else ''} could not be read "
            f"due to permissions: {shown}. Check file permissions and the user and group Bazarr+ runs as"
        )
    return f"{summary}. {result.message}".strip() if result.message else summary


@dataclass
class _Decisions:
    foreign_guard: _ForeignGuard
    unchanged: list = field(default_factory=list)  # (row, found)
    alias: list = field(
        default_factory=list
    )  # (row, found, the folder of the row's own path)
    repathed: list = field(default_factory=list)  # (row, found, handover: bool)
    path_only: list = field(default_factory=list)  # (row, found), kept
    new: list = field(default_factory=list)  # found
    delete_ids: list = field(default_factory=list)
    admission_displaced: dict = field(
        default_factory=dict
    )  # destination path -> the displaced local row
    foreign_to_close: dict = field(
        default_factory=dict
    )  # destination path -> the foreign row
    foreign_aliases: set = field(default_factory=set)
    required_paths: set = field(
        default_factory=set
    )  # incoming paths whose groups give up their keys
    deferred: int = 0
    #: The walk was incomplete in a library whose groups follow directories: no group is created or changed.
    conservative: bool = False
    #: directory -> the old group a handover came from, whose settings an alias directory carries over
    carry_from: dict = field(default_factory=dict)
    server: bool = False
    disk_roots: tuple | None = None
    gone_on_disk: dict = field(default_factory=dict)
    server_displaced: dict = field(default_factory=dict)


def _own_directory(path, roots):
    """The first-level folder (the show) a path lies in, under whichever root holds it, or None."""
    for root in roots:
        base = root.local_path
        if path.startswith(base.rstrip(os.sep) + os.sep):
            first = path[len(base.rstrip(os.sep)) + 1 :].split(os.sep)[0]
            if os.sep in path[len(base.rstrip(os.sep)) + 1 :]:
                return os.path.join(base, first)
    return None


def _plan_groups(groups, matching, dev_changed, roots):
    """Resolve every group of a folder library before making any changes."""
    held_dirs = defaultdict(list)
    for row, found in matching.unchanged + matching.moved:
        if row.group_id is not None:
            held_dirs[row.group_id].append(found.group_key)
    for row, found in matching.alias_unchanged:
        # The file is found at another path while the row's own path still holds it: the row is where it was.
        own = _own_directory(row.path, roots)
        if row.group_id is not None and own is not None:
            held_dirs[row.group_id].append(own)
    new_content = Counter(found.group_key for found in matching.new)
    new_content.update(found.group_key for _, found in matching.path_only)
    plan = group_rules.plan_groups(
        list(groups.values()),
        held_dirs,
        new_content,
        group_rules.stat_directory,
        dev_changed=dev_changed,
        protected={row.group_id for row in matching.protected},
    )
    # Looked up before the transaction: a lookup can be slow and holds nothing.
    identities = {}
    for group_id in plan.reidentify:
        directory = plan.move.get(group_id) or groups[group_id].group_key
        identify_directory = (
            identify.identify_league
            if groups[group_id].kind == "league"
            else identify.identify_group
        )
        identities[group_id] = identify_directory(directory)
    return plan, identities


def _decide(
    matching,
    groups,
    plan,
    group_for_dir,
    grouped,
    follows_directories,
    complete,
    roots,
    foreign_guard,
    *,
    server=False,
    server_displaced=None,
):
    """Turn the matching into writes. Nothing is deferred on a complete walk. On an incomplete one nothing that
    needs a group decision is done, and nothing is written to a path that a row which has to wait still holds:
    only a folder whose group has a file matched at home may take files, and only rows whose identity matched in
    this walk are touched."""
    decisions = _Decisions(
        foreign_guard, server=server, server_displaced=server_displaced or {}
    )
    decisions.foreign_to_close.update(
        (found.path, holder) for holder, found in matching.closed_foreign
    )
    decisions.foreign_aliases.update(
        found.path for _, found, alias in matching.handovers if alias
    )
    # With no group yet (the first scan) nothing can be moving anywhere, so a fresh group is always safe.
    decisions.conservative = (
        grouped and follows_directories and not complete and bool(groups)
    )
    # Rows that would be deleted because their path was reused cannot be, on an incomplete walk: whatever wants
    # their path waits, and so does whatever wants the path of a row that waits.
    # A listing alone cannot vacate the path of an omitted server item. A confirmed missing item retains its
    # identity and releases its path only as part of the competing move.
    blocked = (
        set()
        if complete and not server
        else {
            row.path
            for row in matching.displaced
            if row.path not in decisions.server_displaced
        }
    )
    blocked.update(row.path for row in matching.deferred_replacements)
    decisions.deferred += len(matching.deferred_replacements)

    def trusted(found):
        return not (decisions.conservative and found.group_key not in group_for_dir)

    moves = [(row, found, False) for row, found in matching.moved]
    moves += [(holder, found, True) for holder, found, _ in matching.handovers]
    waiting = set()
    changed = True
    while changed:
        changed = False
        for index, (row, found, handover) in enumerate(moves):
            if index in waiting:
                continue
            if found.path in blocked or not trusted(found):
                waiting.add(index)
                if not handover:
                    blocked.add(row.path)
                changed = True
    for index, (row, found, handover) in enumerate(moves):
        if index in waiting:
            decisions.deferred += 1
            continue
        decisions.repathed.append((row, found, handover))
        if handover and row.group_id is not None:
            decisions.carry_from.setdefault(found.group_key, row.group_id)

    decisions.unchanged = list(matching.unchanged)
    decisions.alias = [
        (
            row,
            found,
            _own_directory(row.path, roots) if grouped and not server else None,
        )
        for row, found in matching.alias_unchanged
    ]
    new = list(matching.new)
    for row, found in matching.path_only:
        if not grouped or server:
            decisions.path_only.append((row, found))
        elif plan is not None:
            if plan.target.get(found.group_key) == row.group_id:
                decisions.path_only.append((row, found))
            else:
                # The row's group left or is gone: the row is closed, and the file is new where it is.
                if found.path in decisions.foreign_to_close:
                    decisions.admission_displaced[found.path] = row
                else:
                    decisions.delete_ids.append(row.id)
                new.append(found)
        elif group_for_dir.get(found.group_key) == row.group_id:
            decisions.path_only.append((row, found))
        else:
            decisions.deferred += 1
    for found in new:
        if found.path not in blocked and trusted(found):
            decisions.new.append(found)
        else:
            decisions.deferred += 1
    if complete and not server:
        incoming = {found.path for _, found, handover in decisions.repathed if handover}
        for row in matching.displaced:
            if row.path in incoming:
                decisions.admission_displaced[row.path] = row
            else:
                decisions.delete_ids.append(row.id)
        for row in matching.unmatched:
            if identity.path_is_gone(row.path):
                decisions.delete_ids.append(row.id)
    if plan is not None:
        rekeyed = plan.gone | plan.move.keys()
        decisions.required_paths.update(
            path
            for path, row in decisions.admission_displaced.items()
            if row.group_id in rekeyed
        )
    return decisions


def _create_groups(library, decisions, group_for_dir, session):
    """A fresh group for every directory that holds a file to write and that no group holds (step 6), parsed and
    identified fresh from its own name. Returns ``{directory: group id}``."""
    needed = set()
    if library.content_kind == "movie":
        return {}
    for row, found in [] if decisions.conservative else decisions.unchanged:
        needed.add(found.group_key)
    if not decisions.conservative:
        needed.update(own for _, _, own in decisions.alias if own is not None)
    for row, found, _ in decisions.repathed:
        needed.add(found.group_key)
    for row, found in decisions.path_only:
        needed.add(found.group_key)
    needed.update(found.group_key for found in decisions.new)
    needed = sorted(
        path for path in needed if path is not None and path not in group_for_dir
    )
    created = {}
    sports = library.content_kind == "sports"
    identify_directory = identify.identify_league if sports else identify.identify_group
    group_kind = "league" if sports else "show"
    for batch in _chunks(needed):
        values = []
        for directory in batch:
            identified = identify_directory(directory)
            state = group_rules.stat_directory(directory)
            carried = _carried_settings(directory, decisions, state, session)
            values.append(
                (
                    directory,
                    {
                        **identified,
                        "dir_dev": state.dev,
                        "dir_ino": state.ino,
                        **carried,
                    },
                )
            )
        with source_transaction(session) as connection:
            for directory, extra in values:
                extra = dict(extra)
                title = extra.pop("title")
                created[directory] = repository.create_group(
                    source_id=library.source_id,
                    library_id=library.id,
                    kind=group_kind,
                    group_key=directory,
                    title=title,
                    target=connection,
                    **extra,
                )
    return created


def _carried_settings(directory, decisions, state, session):
    """The group-level user settings a fresh group takes over, only when it is the same physical directory as
    the group the item came from (an alias of it): then it is the same show."""
    old_id = decisions.carry_from.get(directory)
    if old_id is None or state.status != "dir":
        return {}
    old = repository.get_group(old_id, session)
    if (
        old is None
        or old.dir_ino is None
        or (old.dir_dev, old.dir_ino) != (state.dev, state.ino)
    ):
        return {}
    carried = dict(profile_id=old.profile_id, monitored=old.monitored)
    if old.identity_source == "user":
        carried.update(
            title=old.title,
            sort_title=old.sort_title,
            parsed_title=old.parsed_title,
            original_title=old.original_title,
            alternative_titles=old.alternative_titles,
            year=old.year,
            tvdb_id=old.tvdb_id,
            tmdb_id=old.tmdb_id,
            imdb_id=old.imdb_id,
            poster=old.poster,
            identity_source=old.identity_source,
            identity_state=old.identity_state,
            identity_candidates=old.identity_candidates,
        )
    return carried


_EPISODE_STATE_FIELDS = frozenset(
    (
        "group_id",
        "identity_state",
        "identity_source",
        "identify_pending",
        "season",
        "episode",
    )
)


def _index_after_file_change(row, found):
    before = identity.stored_content_stamp(row)
    after = identity.file_content_stamp(found)
    data = read_metadata(row.ffprobe_cache)
    cached = data.get("source_file")
    if cached == after:
        # A search may already have indexed the file before admission changed.
        return {}
    device_changed = before[0] is not None and before[0] != after[0]
    if (
        device_changed
        and before[2:] == after[2:]
        and (row.path == found.path or before[1] == after[1])
    ):
        # Admission accepted a remount. Only a cache tied to that admission can
        # take the new device/inode; unstamped caches will be probed on use.
        if cached == before:
            return {"ffprobe_cache": stamp_index(data, after)}
        if cached is None:
            return {}
    return INVALIDATED_FILE_INDEX


def _update_scanned_item(row, connection, *, reparse=False, found=None, **values):
    episode_identity = row.kind == "episode" and not _EPISODE_STATE_FIELDS.isdisjoint(
        values
    )
    previous_group_id = row.group_id if episode_identity else None

    def save():
        stamp_changed = found is not None and identity.stored_content_stamp(
            row
        ) != identity.file_content_stamp(found)
        if reparse or stamp_changed:
            current = repository.get_item(row.id, connection, for_update=True)
            if current is None:
                return None
            if reparse and (
                current.group_id != row.group_id
                or current.path != row.path
                or current.scene_name is not None
            ):
                return None
            if stamp_changed:
                values.update(_index_after_file_change(current, found))
        if repository.update_item(
            row.id,
            connection,
            owner_library_id=row.library_id,
            previous_group_id=previous_group_id,
            **values,
        ):
            return row.id
        return None

    if episode_identity:
        group_id = values.get("group_id", row.group_id)
        return repository.write_episode_identity(
            connection,
            group_id,
            save,
            previous_group_id=previous_group_id,
            group_key=row.group_key if reparse else None,
        )
    return save()


def _identified(library, found):
    return identify.identify_item(
        library.content_kind, found.path, found.group_key, "parsed", found.hints
    )


def _preserve_existing_titles(row, values):
    """Keep previously enriched titles when a media-server rescan keeps the same TMDB ID."""
    if (
        values.get("identity_source") == "media_server"
        and values.get("tmdb_id")
        and values.get("tmdb_id") == row.tmdb_id
    ):
        if not values.get("original_title") and row.original_title:
            values["original_title"] = row.original_title
        if not values.get("alternative_titles") and row.alternative_titles:
            values["alternative_titles"] = row.alternative_titles
    return values


def _group_of(found, group_for_dir):
    return group_for_dir.get(found.group_key) if found.group_key is not None else None


def _server_identity_changed(row, hints):
    if hints is None or row.identity_source == "user":
        return False
    expected = {key: getattr(hints, key) for key in ("imdb_id", "tmdb_id", "tvdb_id")}
    if row.kind == "episode":
        expected.update(
            episode_title=hints.title,
            original_title=hints.original_title,
            season=hints.season,
            episode=hints.episode,
        )
    elif row.kind == "movie" and identify.has_provider_id(hints):
        expected.update(
            title=hints.title,
            original_title=hints.original_title,
            year=str(hints.year) if hints.year else None,
        )
    elif row.kind == "movie" and hints.original_title:
        expected["original_title"] = hints.original_title
    elif row.kind == "sports_event":
        expected.update(event_date=hints.premiere_date)
    return any(
        value is not None and getattr(row, key) != value
        for key, value in expected.items()
    )


def _write_unchanged(
    library, decisions, group_for_dir, grouped, result, session, cancel
):
    for batch in _chunks(decisions.unchanged):
        prepared = [
            (
                row,
                found,
                _preserve_existing_titles(row, _identified(library, found))
                if _server_identity_changed(row, found.hints)
                else {},
            )
            for row, found in batch
        ]
        with source_transaction(session) as connection:
            for row, found, identified in prepared:
                values = (
                    _file_values(found)
                    if decisions.server
                    else dict(
                        last_seen_at=datetime.now(),
                        file_dev=found.dev,
                        file_ino=found.ino,
                    )
                )
                values.update(identified)
                group_id = (
                    None if decisions.conservative else _group_of(found, group_for_dir)
                )
                if grouped and group_id is not None and row.group_id != group_id:
                    values["group_id"] = group_id
                protected = identified.keys() - {"scene_name", "external_id"}
                if _update_scanned_item(
                    row, connection, found=found, protect_user=protected, **values
                ):
                    result.item_ids.append(row.id)
                    if identified:
                        result.updated += 1
                    else:
                        result.unchanged += 1
        if cancel is not None:
            cancel()
    for row, found, own_directory in decisions.alias:
        # Another path to the same file: the row stays where it is, in the group of the folder it is in.
        values = dict(last_seen_at=datetime.now())
        if decisions.server:
            values.update(
                missing_scans=0, server_missing=0, external_id=found.hints.external_id
            )
        group_id = (
            group_for_dir.get(own_directory) if own_directory is not None else None
        )
        if (
            grouped
            and not decisions.conservative
            and group_id is not None
            and row.group_id != group_id
        ):
            values["group_id"] = group_id
        if "group_id" in values:
            with source_transaction(session) as connection:
                updated = _update_scanned_item(row, connection, **values)
        else:
            updated = _update_scanned_item(row, session, **values)
        if updated:
            result.item_ids.append(row.id)
            result.unchanged += 1


def _write_repathed(
    library, decisions, group_for_dir, grouped, result, session, cancel, outer_releases
):
    repathed = decisions.repathed
    refused_groups = set()
    # Parsing and identifying are slow and hold nothing: they happen before the write lock is taken.
    prepared = []
    for row, found, handover in repathed:
        group_id = _group_of(found, group_for_dir) if grouped else None
        identified = _preserve_existing_titles(row, _identified(library, found))
        prepared.append((row, found, handover, group_id, identified))
    if decisions.server:
        local = [entry for entry in prepared if not entry[2]]
        _write_server_moves(library, local, grouped, decisions, result, session)
        prepared = [entry for entry in prepared if entry[2]]
    for batch in _chunks([entry for entry in prepared if not entry[2]]):
        with source_transaction(session) as connection:
            for row, *_ in batch:
                repository.update_item(
                    row.id,
                    connection,
                    owner_library_id=row.library_id,
                    path=f"pending:{row.id}",
                )
    for batch in _chunks(prepared):
        try:
            holders = tuple(row for row, _, handover, *_ in batch if handover)
            with _admission_transaction(
                session, decisions.foreign_guard, outer_releases, holders=holders
            ) as (connection, releases):
                moved = [
                    (
                        entry,
                        _write_final_path(
                            library, entry, grouped, decisions, connection, releases
                        ),
                    )
                    for entry in batch
                ]
        except (IntegrityError, _ForeignClaimChanged):
            # Retry each move on its own. An unsuccessful local move is recovered from its temporary path
            # on the next scan. A handover keeps the old owner and path until it succeeds.
            for entry in batch:
                try:
                    holders = (entry[0],) if entry[2] else ()
                    with _admission_transaction(
                        session,
                        decisions.foreign_guard,
                        outer_releases,
                        holders=holders,
                    ) as (connection, releases):
                        deleted = _write_final_path(
                            library, entry, grouped, decisions, connection, releases
                        )
                except (IntegrityError, _ForeignClaimChanged) as error:
                    if entry[1].path in decisions.required_paths:
                        raise _GroupedAdmissionRefused from error
                    _, found, handover, group_id, _ = entry
                    if handover and group_id is not None:
                        refused_groups.add(group_id)
                    logging.warning(
                        "BAZARR the source file could not be moved to its new path and waits for the "
                        "next scan: %s",
                        found.path,
                    )
                    result.deferred += 1
                    continue
                if deleted is not None:
                    _count_repathed(entry, result, deleted)
            if cancel is not None:
                cancel()
            continue
        for entry, deleted in moved:
            if deleted is not None:
                _count_repathed(entry, result, deleted)
        if cancel is not None:
            cancel()
    return refused_groups


def _write_server_moves(library, moves, grouped, decisions, result, session):
    if not moves:
        return
    try:
        with source_transaction(session) as connection:
            # Keep the staging paths inside one savepoint, including for swaps and chains of moves.
            for row, found, *_ in moves:
                holder = decisions.server_displaced.get(found.path)
                if holder is not None:
                    if identity.stat_file(found.path) != identity.FileStat(
                        found.dev, found.ino, found.size, found.mtime_ns
                    ):
                        raise _ForeignClaimChanged
                    if not repository.update_item(
                        holder.id,
                        connection,
                        owner_library_id=library.id,
                        path=identity.displaced_item_path(holder.id, holder.path),
                        file_dev=None,
                        file_ino=None,
                        file_size=None,
                        file_mtime_ns=None,
                        server_missing=1,
                        **INVALIDATED_FILE_INDEX,
                    ):
                        raise _ForeignClaimChanged
                if not repository.update_item(
                    row.id,
                    connection,
                    owner_library_id=library.id,
                    path=f"pending:{row.id}",
                ):
                    raise _ForeignClaimChanged
            for entry in moves:
                if (
                    _write_final_path(
                        library, entry, grouped, decisions, connection, []
                    )
                    is None
                ):
                    raise _ForeignClaimChanged
    except (IntegrityError, _ForeignClaimChanged):
        result.deferred += len(moves)
        return
    for entry in moves:
        _count_repathed(entry, result, 0)


class _ForeignClaimChanged(Exception):
    """The prior owner's mount, path or row changed before a transfer could commit."""


class _GroupedAdmissionRefused(Exception):
    """A replacement that must succeed with a group key change could not be written."""


def _delete_owned(row, connection):
    if row is None:
        return 0
    if row.kind == "episode":
        # A concurrent show correction locks the show before its episodes.
        repository.lock_show_groups(connection, (row.group_id,))
    return repository.delete_items(
        [row.id], connection, owner_library_id=row.library_id
    )


def _write_final_path(library, entry, grouped, decisions, connection, releases):
    row, found, handover, group_id, identified = entry
    values = _item_values(
        found, identified, keep_identity=row.identity_source == "user"
    )
    values["path"] = found.path
    if grouped:
        values["group_id"] = group_id
    displaced = 0
    if handover:
        # Release the occupied path only in the transaction that makes the incoming item its new owner.
        displaced = _delete_owned(
            decisions.admission_displaced.get(found.path), connection
        )
        values.update(
            source_id=library.source_id,
            library_id=library.id,
            external_id=found.hints.external_id if found.hints else None,
        )
    protected = (identified.keys() & values.keys()) - {"scene_name", "external_id"}
    updated = _update_scanned_item(
        row, connection, found=found, protect_user=protected, **values
    )
    if handover:
        if not updated:
            raise _ForeignClaimChanged
        releases.append((row, found, found.path in decisions.foreign_aliases))
    return displaced if updated else None


def _count_repathed(entry, result, deleted):
    row, found, handover, *_ = entry
    result.item_ids.append(row.id)
    result.deleted += deleted
    if handover:
        result.handed_over += 1
    else:
        result.moved += 1


def _close_foreign(holder, found, connection, releases):
    if holder is None:
        return 0
    deleted = _delete_owned(holder, connection)
    if not deleted:
        raise _ForeignClaimChanged
    releases.append((holder, found, False))
    return deleted


def _write_path_only(
    library, decisions, group_for_dir, result, session, cancel, outer_releases
):
    pending = [
        (row, found, _preserve_existing_titles(row, _identified(library, found)))
        for row, found in decisions.path_only
    ]

    def update(connection, row, found, identified):
        values = _item_values(
            found, identified, keep_identity=row.identity_source == "user"
        )
        if decisions.server and found.group_key is not None:
            values["group_id"] = _group_of(found, group_for_dir)
        protected = (identified.keys() & values.keys()) - {"scene_name", "external_id"}
        return _update_scanned_item(
            row, connection, found=found, protect_user=protected, **values
        )

    local = [
        entry for entry in pending if entry[1].path not in decisions.foreign_to_close
    ]
    for batch in _chunks(local):
        with source_transaction(session) as connection:
            for row, found, identified in batch:
                if update(connection, row, found, identified):
                    result.item_ids.append(row.id)
                    result.updated += 1
        if cancel is not None:
            cancel()

    for row, found, identified in pending:
        holder = decisions.foreign_to_close.get(found.path)
        if holder is None:
            continue
        try:
            with _admission_transaction(
                session, decisions.foreign_guard, outer_releases, holders=(holder,)
            ) as (connection, releases):
                updated = update(connection, row, found, identified)
                deleted = (
                    _close_foreign(holder, found, connection, releases)
                    if updated
                    else 0
                )
        except _ForeignClaimChanged:
            result.deferred += 1
        else:
            if updated:
                result.item_ids.append(row.id)
                result.updated += 1
                result.deleted += deleted
        if cancel is not None:
            cancel()


def _insert_new(
    library, decisions, group_for_dir, result, session, cancel, outer_releases
):
    inserted = []
    item_kind = {"movie": "movie", "series": "episode", "sports": "sports_event"}[
        library.content_kind
    ]
    for batch in _chunks(decisions.new):
        _insert_batch(
            batch,
            library,
            item_kind,
            group_for_dir,
            result,
            session,
            inserted,
            decisions,
            outer_releases,
        )
        if cancel is not None:
            cancel()
    return inserted


def _is_refused_row(error):
    """A row the database refuses on its own account: a constraint, a value it cannot bind, or (PostgreSQL) an
    index entry beyond its size limit, which the driver raises as an operational error."""
    if isinstance(error, (IntegrityError, DataError)):
        return True
    return (
        isinstance(error, OperationalError)
        and getattr(error.orig, "pgcode", None) == "54000"
    )


def _insert_batch(
    batch,
    library,
    item_kind,
    group_for_dir,
    result,
    session,
    inserted,
    decisions,
    outer_releases,
):
    """Insert a batch in one transaction. When the batch is refused as a whole (a path another row took in the
    meantime, a name the driver cannot bind), its files are tried one at a time: the ones that cannot be added
    are logged and skipped, and the rest are kept."""
    parses = []
    for found in batch:
        group_id = _group_of(found, group_for_dir) if item_kind != "movie" else None
        parses.append((found, group_id, _identified(library, found)))

    def insert(connection, releases, found, group_id, identified):
        holder = decisions.foreign_to_close.get(found.path)
        deleted = _delete_owned(
            decisions.admission_displaced.get(found.path), connection
        )

        def save():
            return repository.insert_item(
                connection,
                source_id=library.source_id,
                library_id=library.id,
                kind=item_kind,
                path=found.path,
                group_id=group_id,
                **_item_values(found, identified),
            )

        if item_kind == "episode":
            item_id = repository.write_episode_identity(connection, group_id, save)
            if item_id is None:
                raise _ForeignClaimChanged
        else:
            item_id = save()
        return item_id, deleted + _close_foreign(holder, found, connection, releases)

    try:
        holders = tuple(
            decisions.foreign_to_close[found.path]
            for found, _, _ in parses
            if found.path in decisions.foreign_to_close
        )
        with _admission_transaction(
            session, decisions.foreign_guard, outer_releases, holders=holders
        ) as (connection, releases):
            written = [
                insert(connection, releases, found, group_id, identified)
                for found, group_id, identified in parses
            ]
    except (IntegrityError, DataError, OperationalError, _ForeignClaimChanged) as error:
        if not isinstance(error, _ForeignClaimChanged) and not _is_refused_row(error):
            raise
        for found, group_id, identified in parses:
            try:
                holder = decisions.foreign_to_close.get(found.path)
                with _admission_transaction(
                    session,
                    decisions.foreign_guard,
                    outer_releases,
                    holders=(holder,) if holder is not None else (),
                ) as (connection, releases):
                    item_id, deleted = insert(
                        connection, releases, found, group_id, identified
                    )
                result.item_ids.append(item_id)
                inserted.append((item_id, found))
                result.inserted += 1
                result.deleted += deleted
            except (
                IntegrityError,
                DataError,
                OperationalError,
                _ForeignClaimChanged,
            ) as refusal:
                foreign_changed = isinstance(refusal, _ForeignClaimChanged)
                if not foreign_changed and not _is_refused_row(refusal):
                    raise
                if found.path in decisions.required_paths:
                    raise _GroupedAdmissionRefused from refusal
                if foreign_changed:
                    result.deferred += 1
                    continue
                logging.warning(
                    "BAZARR the source file could not be added and was skipped: %s",
                    found.path,
                )
                result.skipped += 1
        return
    ids, deleted = zip(*written)
    result.item_ids.extend(ids)
    inserted.extend(zip(ids, batch))
    result.inserted += len(ids)
    result.deleted += sum(deleted)


def _reparse_episode(row, session, write):
    values = identify.identify_item("series", row.path, row.group_key)
    values.pop("external_id", None)
    with write(session) as connection:
        _update_scanned_item(
            row, connection, reparse=True, only_automatic=True, **values
        )


def _identify_pending(
    source, kind, library, decisions, cancel, session, write, *, inserted=()
):
    """Apply new hints and confirm pending filename identities after the scanner commits its writes."""
    write_direct = write or nullcontext
    write_transaction = write or source_transaction
    # Hints can arrive or change while the file's size, name and mtime stay the same.
    for row, found in decisions.unchanged:
        if found.hints is None or row.identity_source == "user":
            continue
        if cancel is not None:
            cancel()
        values = _identified(library, found)
        if (
            values["identity_source"] != "media_server"
            and library.content_kind != "sports"
        ):
            values = (
                {"external_id": found.hints.external_id}
                if found.hints.external_id
                else {}
            )
        _preserve_existing_titles(row, values)
        missing_titles = (
            not values.get("original_title")
            and not row.original_title
            and not values.get("alternative_titles")
            and not row.alternative_titles
        )
        if (
            values.get("tmdb_id")
            and library.content_kind == "movie"
            and (
                (not values.get("poster") and not row.poster)
                or missing_titles
                or values.get("tmdb_id") != row.tmdb_id
            )
        ):
            enrichment = identify.tmdb_enrichment("movie", values["tmdb_id"])
            identify.merge_tmdb_enrichment(
                values,
                enrichment,
                current_title=values.get("title") or row.title,
                existing_original=row.original_title
                if values.get("tmdb_id") == row.tmdb_id
                else None,
                existing_alternatives=row.alternative_titles
                if values.get("tmdb_id") == row.tmdb_id
                else None,
            )
        if row.kind == "episode" and not _EPISODE_STATE_FIELDS.isdisjoint(values):
            current = repository.get_item(row.id, session)
            if (
                current is not None
                and current.library_id == library.id
                and current.path == found.path
            ):
                with write_transaction(session) as connection:
                    _update_scanned_item(
                        current, connection, only_automatic=True, **values
                    )
        elif values:
            with write_direct(session) as connection:
                _update_scanned_item(row, connection, only_automatic=True, **values)

    if library.content_kind == "movie":
        inserted_ids = {item_id for item_id, _ in inserted}
        for row in repository.library_items(library.id, session):
            needs_inserted_enrichment = row.id in inserted_ids and (
                not row.poster or not row.alternative_titles
            )
            missing_titles = not row.original_title and not row.alternative_titles
            if (
                row.tmdb_id
                and (needs_inserted_enrichment or missing_titles)
                and row.identity_source != "user"
            ):
                if cancel is not None:
                    cancel()
                enrichment = identify.tmdb_enrichment("movie", row.tmdb_id)
                updates = {}
                identify.merge_tmdb_enrichment(
                    updates,
                    enrichment,
                    current_title=row.title,
                    existing_original=row.original_title,
                    existing_alternatives=row.alternative_titles,
                )
                if updates:
                    with write_direct(session) as connection:
                        repository.update_item(
                            row.id,
                            connection,
                            owner_library_id=library.id,
                            only_automatic=True,
                            **updates,
                        )
        for row in repository.pending_movies(library.id, session):
            if cancel is not None:
                cancel()
            if row.identity_source == "user":
                with write_direct(session) as connection:
                    repository.update_item(
                        row.id,
                        connection,
                        owner_library_id=library.id,
                        identify_pending=0,
                    )
                continue
            values = {}
            if (
                row.scene_name is None
                and row.identity_source == "filename"
                and row.identity_state == "unmatched"
                and (row.parsed_title is None or row.year is None)
            ):
                parsed = identify.identify_item("movie", row.path)
                values = {
                    field: parsed[field]
                    for field in (
                        "title",
                        "sort_title",
                        "parsed_title",
                        "year",
                        "scene_name",
                        "identity_state",
                    )
                }
            values.update(
                identify.confirm_title(
                    values.get("parsed_title", row.parsed_title),
                    values.get("year", row.year),
                    "movie",
                )
            )
            if (
                row.parsed_title
                and row.title != row.parsed_title
                and "title" not in values
            ):
                values.update(
                    title=row.parsed_title, sort_title=row.parsed_title.lower()
                )
            if values != {"identify_pending": 1}:
                with write_direct(session) as connection:
                    repository.update_item(
                        row.id,
                        connection,
                        owner_library_id=library.id,
                        only_automatic=True,
                        **values,
                    )
        return
    if library.content_kind != "series":
        return

    for row in repository.pending_episode_parses(library.id, session):
        if cancel is not None:
            cancel()
        _reparse_episode(row, session, write_transaction)

    for group in repository.library_groups(library.id, session):
        if cancel is not None:
            cancel()
        if group.identity_source == "user":
            continue
        lookup = getattr(kind, "series_identity", None)
        hints = lookup(source, group.group_key) if lookup else None
        if identify.has_provider_id(hints):
            values = identify.group_hints(group, hints)
        elif group.identify_pending or (
            group.identity_source == "filename" and not group.parsed_title
        ):
            directory_key = getattr(kind, "groups_are_directories", True)
            if group.parsed_title and directory_key:
                values = identify.confirm_title(group.parsed_title, group.year, "show")
            else:
                paths = repository.group_episode_paths(group.id, session)
                values = identify.identify_group(
                    group.group_key, paths, directory_key=directory_key
                )
                values.pop("external_id", None)
                values.update(
                    identify.confirm_title(
                        values["parsed_title"], values["year"], "show"
                    )
                )
        else:
            values = {}
        tmdb_id = values.get("tmdb_id") or group.tmdb_id
        tmdb_changed = bool(
            values.get("tmdb_id") and values["tmdb_id"] != group.tmdb_id
        )
        missing_titles = (
            not values.get("original_title")
            and not group.original_title
            and not values.get("alternative_titles")
            and not group.alternative_titles
        )
        if tmdb_id and (
            (not values.get("poster") and not group.poster)
            or missing_titles
            or tmdb_changed
        ):
            enrichment = identify.tmdb_enrichment("show", tmdb_id)
            identify.merge_tmdb_enrichment(
                values,
                enrichment,
                current_title=values.get("title") or group.title,
                existing_original=None if tmdb_changed else group.original_title,
                existing_alternatives=None
                if tmdb_changed
                else group.alternative_titles,
            )
        if hints and hints.external_id:
            values["external_id"] = hints.external_id
        changes = {
            key: value for key, value in values.items() if getattr(group, key) != value
        }
        if changes:
            with write_transaction(session) as connection:
                repository.update_show_identity(
                    group.id,
                    connection,
                    owner_library_id=library.id,
                    only_automatic=True,
                    **changes,
                )


def _server_presence(source, kind, rows, listing, result, cancel, revision):
    """Gather presence updates on the listing's connection before taking any write locks."""
    from media_servers.item_pages import LOOKUP_SIZE

    pending = defaultdict(list)
    changes = {}
    confirmed_missing = set()
    for row in rows:
        if row.external_id is None:
            continue
        if cancel is not None:
            cancel()
        if row.path in listing.ambiguous_paths:
            changes[row.id] = dict(
                missing_scans=_SERVER_PATH_CONFLICT, server_missing=1
            )
            continue
        conflicted = row.missing_scans < 0
        if conflicted and (not listing.complete or listing.drifted):
            continue
        if row.external_id in listing.seen_external_ids:
            if not conflicted:
                changes[row.id] = dict(
                    last_seen_at=datetime.now(), missing_scans=0, server_missing=0
                )
        elif listing.complete and os.path.isabs(row.path) and os.path.isfile(row.path):
            previous = (
                _SERVER_PATH_CONFLICT - row.missing_scans
                if conflicted
                else row.missing_scans
            )
            count = min(previous + 1, 2_147_483_647)
            changes[row.id] = dict(
                missing_scans=_SERVER_PATH_CONFLICT - count if conflicted else count
            )
            if count >= 2:
                pending[row.external_id].append((row.id, conflicted))
    if pending:
        try:
            for asked, found in kind.lookup_item_ids(
                source, _chunks(sorted(pending), LOOKUP_SIZE), cancel, revision=revision
            ):
                for external_id in asked:
                    for item_id, conflicted in pending[external_id]:
                        if external_id not in found:
                            confirmed_missing.add(item_id)
                            changes[item_id]["server_missing"] = 1
                        elif conflicted:
                            changes[item_id]["missing_scans"] = _SERVER_PATH_CONFLICT
                        else:
                            changes[item_id].update(missing_scans=0, server_missing=0)
        except MediaServerError as error:
            if error.code == "configuration_changed":
                raise
            result.status = "partial"
            listing.problems.append(
                "The media server item lookup stopped before all items were checked."
            )
            result.message = "; ".join(listing.problems[:3])
    return changes, confirmed_missing


def _refresh_shadows(
    library_id, decisions, inserted, written_ids, session, context, write=None
):
    """Shadows are fully recomputed on every scan, both stages, for the files this scan saw."""
    # ``{item id: (the path to match, its stat)}``. A row reached through an alias is matched by its own path.
    seen = {
        row.id: (
            found.path,
            identity.FileStat(found.dev, found.ino, found.size, found.mtime_ns),
        )
        for row, found in decisions.unchanged
    }
    seen.update(
        {
            row.id: (
                found.path,
                identity.FileStat(found.dev, found.ino, found.size, found.mtime_ns),
            )
            for row, found, _ in decisions.repathed
        }
    )
    seen.update(
        {
            row.id: (
                found.path,
                identity.FileStat(found.dev, found.ino, found.size, found.mtime_ns),
            )
            for row, found in decisions.path_only
        }
    )
    seen.update(
        {
            row.id: (
                row.path,
                identity.FileStat(found.dev, found.ino, found.size, found.mtime_ns),
            )
            for row, found, _ in decisions.alias
        }
    )
    seen.update(
        {
            item_id: (
                found.path,
                identity.FileStat(found.dev, found.ino, found.size, found.mtime_ns),
            )
            for item_id, found in inserted
        }
    )
    seen = {item_id: file for item_id, file in seen.items() if item_id in written_ids}
    if not seen:
        return
    index = context.index()
    if index is None:
        return
    current = {
        row.id: row
        for row in repository.shadow_state(list(seen), session)
        if row.library_id == library_id and row.path == seen[row.id][0]
    }
    if not index and not any(row.arr_shadow for row in current.values()):
        return
    changes = {
        item_id: values
        for item_id, row in current.items()
        if (values := identity.shadow_changes(row, index.match(*seen[item_id])))
        is not None
    }
    if not changes:
        return
    if write is None:
        for item_id, values in changes.items():
            repository.update_item(
                item_id, session, owner_library_id=library_id, **values
            )
    else:
        with write(session) as connection:
            for item_id, values in changes.items():
                repository.update_item(
                    item_id, connection, owner_library_id=library_id, **values
                )


def run_scan(source_id, library_id=None, *, cancel=None, session=None, progress=None):
    """Scan the enabled libraries of a source, or one library. Returns the per-library results."""
    source = repository.get_source(source_id, session)
    if source is None:
        raise LookupError(f"Media source {source_id} does not exist")
    if library_id is not None:
        library = repository.get_library(library_id, session)
        if library is None or library.source_id != source_id:
            raise LookupError(
                f"Library {library_id} does not belong to media source {source_id}"
            )
        libraries = [library]
    else:
        libraries = repository.list_libraries(source_id, session)
    # A disabled source or library is not scanned, whoever asked: its items stay listed and nothing else.
    libraries = [row for row in libraries if source.enabled and row.enabled]
    if not libraries:
        return []
    # A scan of one library says nothing about the others: only a scan of the whole source stamps the source, and
    # so only that one moves its next scheduled scan.
    whole = library_id is None
    if whole:
        repository.record_source_scan(source_id, started=datetime.now(), target=session)
    results = []
    status = "ok"
    shadow_context = ShadowContext(session)
    try:
        with _cancellation_scope(cancel, source_id=source_id) as scoped_cancel:
            with _track_scan(source_id=source_id):
                for library in libraries:
                    outcome = scan_library(
                        source,
                        library,
                        cancel=scoped_cancel,
                        session=session,
                        shadow_context=shadow_context,
                        progress=progress,
                    )
                    if not outcome.library_name:
                        outcome.library_name = library.name or library.locator
                    results.append(outcome)
                    if outcome.status != "ok":
                        status = "partial"
    except BaseException as error:
        # A stop is not a failure: what was read before it was kept.
        if whole:
            repository.record_source_scan(
                source_id,
                finished=datetime.now(),
                target=session,
                status="partial" if isinstance(error, JobCancelled) else "error",
            )
        raise
    if whole:
        repository.record_source_scan(
            source_id, finished=datetime.now(), status=status, target=session
        )
    return results


def scan_media_source(
    source_id, library_id=None, job_id=None, *, retry_on_configuration_change=True
):
    """The scan as a job. Called without a job id it queues itself, so it shows in the Jobs drawer."""
    if not job_id:
        with _library_locks_guard:
            return jobs_queue.add_job_from_function(
                f"Scanning media source {_source_name(source_id)}",
                is_progress=True,
                return_existing=True,
            )
    reason = disabled_reason(source_id, library_id)
    if reason:
        jobs_queue.update_job_progress(
            job_id=job_id, progress_value="max", progress_message=reason
        )
        return None
    jobs_queue.update_job_progress(job_id=job_id, progress_message="Scanning")

    def _report_progress(message, value=None, maximum=None):
        kwargs = {"job_id": job_id, "progress_message": message}
        if value is not None:
            kwargs["progress_value"] = value
        if maximum is not None:
            kwargs["progress_max"] = maximum
        jobs_queue.update_job_progress(**kwargs)

    try:
        results = run_scan(
            source_id,
            library_id,
            cancel=lambda: jobs_queue.raise_if_cancelled(job_id),
            progress=_report_progress,
        )
    except LookupError as error:
        raise JobFailed(str(error)) from error
    if retry_on_configuration_change:
        for result in results:
            if result.retry:
                scan_media_source(
                    source_id, result.library_id, retry_on_configuration_change=False
                )
    if len(results) > 1:
        parts = [
            f"{result.library_name}: {result.message}"
            if result.library_name
            else result.message
            for result in results
            if result.message
        ]
        summary_message = ". ".join(part.rstrip(".") for part in parts)
    else:
        summary_message = ", ".join(
            result.message for result in results if result.message
        )
    statuses = {result.status for result in results}
    if "error" in statuses:
        severity = "error"
    elif statuses & {"partial", "root_missing", "unavailable"}:
        severity = "warning"
    else:
        severity = None
    jobs_queue.update_job_progress(
        job_id=job_id,
        progress_value="max",
        progress_message=summary_message or "Nothing to scan",
    )
    if severity is not None:
        set_severity = getattr(jobs_queue, "set_job_severity", None)
        if callable(set_severity):
            set_severity(job_id, severity)
    return None


def disabled_reason(source_id, library_id=None, session=None):
    """Why a source (or one of its libraries) must not be scanned, or None."""
    source = repository.get_source(source_id, session)
    if source is not None and not source.enabled:
        return f"The media source {source.name} is disabled"
    if library_id is not None:
        library = repository.get_library(library_id, session)
        if library is not None and not library.enabled:
            return "The library is disabled"
    elif source is not None and not any(
        row.enabled for row in repository.list_libraries(source_id, session)
    ):
        return f"The media source {source.name} has no enabled library"
    return None


def _source_name(source_id):
    source = repository.get_source(source_id)
    return source.name if source is not None else str(source_id)
