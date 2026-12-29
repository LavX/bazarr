# coding=utf-8

import errno
import logging
import math
import os
import re
import stat
import shutil
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass, field
from contextlib import contextmanager, ExitStack, nullcontext
from pathlib import Path
from threading import Lock, RLock
from weakref import WeakValueDictionary


_subtitle_write_locks = WeakValueDictionary()
_subtitle_write_locks_guard = Lock()


class _SubtitleWriteState:
    def __init__(self):
        self.lock = RLock()
        self.revisions = {}

    def __enter__(self):
        self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()

    def changed(self, path):
        key = os.path.normcase(os.path.realpath(path))
        self.revisions[key] = self.revisions.get(key, 0) + 1

    def revision(self, path):
        return self.revisions.setdefault(os.path.normcase(os.path.realpath(path)), 0)


# What chmod answers where the filesystem, not the caller, decides permissions:
# ZFS or other NFSv4 ACL datasets with aclmode=restricted (EPERM even for the
# file's owner), and SMB, 9p/drvfs (Docker Desktop on Windows) or FUSE mounts.
_CHMOD_UNSUPPORTED = frozenset(
    code
    for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)


def apply_mode_best_effort(path, mode):
    """Give ``path`` the permission bits ``mode`` where the filesystem allows it.

    A mode that is already in place is left alone, without a chmod call. Where
    the filesystem refuses chmod because it manages permissions itself, the file
    keeps the permissions the filesystem gave it (an inherited ACL or a mount's
    fixed mode) and False is returned, so a replacement is not refused over a
    mode it could never set. Any other error is raised. Returns True when
    ``path`` has ``mode`` afterwards.
    """
    target_mode = stat.S_IMODE(mode)
    if stat.S_IMODE(os.stat(path).st_mode) == target_mode:
        return True
    try:
        os.chmod(path, target_mode)
        return True
    except OSError as error:
        if error.errno not in _CHMOD_UNSUPPORTED:
            raise
        logging.debug(
            "BAZARR could not set mode %o on %s (%s); it keeps the permissions "
            "its filesystem gave it",
            target_mode,
            path,
            error.strerror,
        )
        return False


def copy_mode_best_effort(source, path):
    """Copy permission bits from ``source`` to ``path``, with ``apply_mode_best_effort`` tolerance."""
    return apply_mode_best_effort(path, stat.S_IMODE(os.stat(source).st_mode))


def subtitle_write_lock(video_path, subtitle_directory):
    """Coordinate one media destination, including its subtitle language variants.

    The saver can change HI tags and format extensions. The target directory and
    video stem identify their shared destination without predicting those names.
    Weak references release idle locks once all participating operations finish.
    """
    key = (
        os.path.normcase(os.path.realpath(subtitle_directory)),
        os.path.normcase(os.path.splitext(os.path.basename(video_path))[0]),
    )
    with _subtitle_write_locks_guard:
        lock = _subtitle_write_locks.get(key)
        if lock is None:
            lock = _SubtitleWriteState()
            _subtitle_write_locks[key] = lock
        return lock


def _subtitle_file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def subtitle_source_version(path):
    """Identify the saved file a queued upload sync is allowed to replace."""
    try:
        return _subtitle_file_version(os.stat(path))
    except OSError:
        return None


def regular_subtitle_version(path, *, strict=False):
    """Identify an ordinary file, optionally reporting metadata read failures."""
    try:
        entry = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        if strict:
            raise
        return None
    return _subtitle_file_version(entry) if stat.S_ISREG(entry.st_mode) else None


def _replace_subtitle_file(staged_path, destination, *, capture_version):
    """Install a staged file and optionally attest the revision of that entry."""
    staged = regular_subtitle_version(staged_path) if capture_version else None
    os.replace(staged_path, destination)
    if staged is not None:
        written = regular_subtitle_version(destination)
        # Rename can change ctime. Verify the installed entry matches the staged file.
        if written is not None and written[:4] == staged[:4]:
            return written
    return None


@contextmanager
def open_regular_subtitle(path, expected_version, *, strict_metadata=False):
    """Open the same ordinary file the caller approved, without waiting on a stream."""
    if (
        expected_version is None
        or regular_subtitle_version(path, strict=strict_metadata) != expected_version
    ):
        raise SubtitleSourceChanged(
            "The subtitle input is no longer an approved regular file"
        )
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or _subtitle_file_version(opened) != expected_version
            or regular_subtitle_version(path, strict=strict_metadata)
            != expected_version
        ):
            raise SubtitleSourceChanged(
                "The subtitle input changed before it was opened"
            )
        with open(descriptor, "rb", closefd=False) as handle:
            yield handle
    finally:
        os.close(descriptor)


def read_regular_subtitle(
    path, expected_version, *, max_bytes=None, strict_metadata=False
):
    """Read the same ordinary file the caller approved."""
    with open_regular_subtitle(
        path, expected_version, strict_metadata=strict_metadata
    ) as handle:
        return handle.read() if max_bytes is None else handle.read(max_bytes)


class SubtitlePublication:
    """Hold a media coordinator while a sync watches exact destinations."""

    def __init__(
        self,
        video_path,
        source_path,
        source_version,
        ownership_index=None,
        *,
        regular_source=False,
    ):
        self.state = subtitle_write_lock(video_path, os.path.dirname(source_path))
        self.source_path = source_path
        self.source_version = source_version
        self._read_source_version = (
            regular_subtitle_version if regular_source else subtitle_source_version
        )
        with self.state:
            self.source_revision = self.state.revision(source_path)
            # Every destination below is a sibling of the source, so asking about
            # the source's directory answers for all of them. A preview owns its
            # workspace outright and needs no media owner; library sources still
            # have to prove one, and this branch cannot be reached from a media
            # folder, so nothing else is relaxed.
            self.preview = is_preview_destination(source_path)
            self.owns_destinations = self.preview or sync_output_owner_is_unique(
                video_path, source_path, ownership_index=ownership_index
            )
            self.destinations = {
                str(path): (self.state.revision(path), subtitle_source_version(path))
                for path in (
                    engine_output_path(source_path, engine) for engine in SYNC_ENGINES
                )
            }

    def source_unchanged(self):
        return (
            self.state is not None
            and self.source_version is not None
            and self.state.revision(self.source_path) == self.source_revision
            and self._read_source_version(self.source_path) == self.source_version
        )

    def destination_owned(self, path):
        return self.owns_destinations and not os.path.islink(path)

    def destination_unchanged(self, path, *, version=None):
        """Compare the original destination with an observed version or the file on disk."""
        expected = self.destinations.get(str(path))
        return (
            self.state is not None
            and self.destination_owned(path)
            and expected is not None
            and expected
            == (
                self.state.revision(path),
                subtitle_source_version(path) if version is None else version,
            )
        )

    def release(self):
        self.state = None


def source_is_unchanged(path, version):
    if isinstance(version, SubtitlePublication):
        return version.source_unchanged()
    return subtitle_source_version(path) == version


def release_subtitle_publication(version):
    if isinstance(version, SubtitlePublication):
        version.release()


def release_unqueued_subtitle_publication(version, queue):
    if not isinstance(version, SubtitlePublication):
        return
    # Duplicate submission can pass the very same snapshot as the queued job.
    # Its coordinator belongs to that job until the running call finishes.
    with queue._queue_lock:
        if any(
            job.kwargs.get("source_version") is version
            for job in (*queue.jobs_pending_queue, *queue.jobs_running_queue)
        ):
            return
    release_subtitle_publication(version)


@contextmanager
def subtitle_write_locks(video_path, *paths, cancel=None):
    """Acquire participating subtitle directories in stable order."""
    directories = sorted(
        {
            os.path.normcase(os.path.realpath(os.path.dirname(path)))
            for path in (video_path, *paths)
        }
    )
    with ExitStack() as stack:
        states = {}
        for directory in directories:
            state = subtitle_write_lock(video_path, directory)
            if cancel is None:
                # Store the entered value. A substituted lock, like a test
                # double, can be a generator context manager whose __enter__
                # yields a different object than the raw call returned.
                states[directory] = stack.enter_context(state)
            else:
                # The cancellable branch cannot go through __enter__: it needs
                # a timed acquire so a stop request is honoured while waiting,
                # and the context-manager protocol has no way to ask for one.
                # A substituted lock therefore has to expose the same .lock and
                # .revision surface the real state does; a generator double
                # works on the branch above and not on this one.
                while not cancel.is_set():
                    if state.lock.acquire(timeout=0.05):
                        stack.callback(state.lock.release)
                        break
                if cancel.is_set():
                    raise ValueError("Subtitle indexing stopped")
                states[directory] = state
        yield states


@contextmanager
def subtitle_mutation(
    video_path, *paths, invalidate_outputs=True, ownership_index=None
):
    """Coordinate exact local writes and invalidate pending publications.

    Network and engine work stays outside. Indexers share this coordinator for
    their external-file scan and database update.
    """
    with subtitle_write_locks(video_path, *paths) as states:
        versions = {path: subtitle_source_version(path) for path in paths}
        try:
            yield
        finally:
            for path, version in versions.items():
                if subtitle_source_version(path) != version:
                    directory = os.path.normcase(
                        os.path.realpath(os.path.dirname(path))
                    )
                    states[directory].changed(path)
                    if invalidate_outputs:
                        if ownership_index is None:
                            quarantine_sync_outputs_after_mutation(video_path, path)
                        else:
                            quarantine_sync_outputs_after_mutation(
                                video_path, path, ownership_index
                            )


@contextmanager
def staged_subtitle_write(
    video_path,
    destination,
    before_publish=None,
    allow_empty=False,
    source_paths=(),
    after_publish=None,
    on_publish=None,
    publication_guard=None,
    cancel=None,
    expected_versions=(),
    after_write=None,
    ownership_index=None,
    rollback_new_on_guard_error=False,
    invalidate_outputs=True,
    *,
    mode=None,
    on_version=None,
):
    """Compute privately, then publish only while source and destination are current."""
    with subtitle_write_locks(
        video_path,
        destination,
        *source_paths,
        **({} if cancel is None else {"cancel": cancel}),
    ) as states:
        validate_subtitle_versions(expected_versions)

        def version(path):
            directory = os.path.normcase(os.path.realpath(os.path.dirname(path)))
            return (states[directory].revision(path), subtitle_source_version(path))

        destination_version = version(destination)
        source_versions = {path: version(path) for path in source_paths}
    temporary = os.path.join(
        os.path.dirname(destination),
        f".bazarr-write-{uuid.uuid4().hex}{Path(destination).suffix}",
    )
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    os.close(fd)
    try:
        yield temporary
        if (
            allow_empty
            and os.path.isfile(temporary)
            and os.path.getsize(temporary) == 0
        ):
            return
        if not os.path.isfile(temporary) or os.path.getsize(temporary) == 0:
            raise OSError("Subtitle writer did not produce a nonempty file")
        with subtitle_write_locks(
            video_path,
            destination,
            *source_paths,
            **({} if cancel is None else {"cancel": cancel}),
        ):
            with subtitle_mutation(
                video_path,
                destination,
                invalidate_outputs=invalidate_outputs,
                **(
                    {"ownership_index": ownership_index}
                    if ownership_index is not None
                    else {}
                ),
            ):
                installed = None
                try:
                    with (
                        publication_guard()
                        if publication_guard is not None
                        else nullcontext()
                    ):
                        validate_subtitle_versions(expected_versions)
                        if before_publish:
                            before_publish()
                        if destination_version != version(destination):
                            raise SubtitleDestinationChanged(
                                "Subtitle changed during processing"
                            )
                        if any(
                            expected[1] is None or expected != version(path)
                            for path, expected in source_versions.items()
                        ):
                            raise SubtitleSourceChanged(
                                "Source subtitle changed during processing"
                            )
                        if mode is not None:
                            apply_mode_best_effort(temporary, mode)
                        elif os.path.isfile(destination):
                            copy_mode_best_effort(destination, temporary)
                        written = _replace_subtitle_file(
                            temporary,
                            destination,
                            capture_version=rollback_new_on_guard_error
                            or on_version is not None,
                        )
                        if rollback_new_on_guard_error:
                            installed = written
                        if written is not None and on_version is not None:
                            on_version(written)
                        _report_subtitle_publication(on_publish, destination)
                        if after_publish:
                            after_publish()
                except BaseException:
                    if (
                        installed is not None
                        and regular_subtitle_version(destination) == installed
                    ):
                        try:
                            os.replace(destination, temporary)
                        except OSError:
                            logging.exception(
                                "BAZARR could not roll back the new subtitle %s",
                                destination,
                            )
                    raise
            # Mutation revisions are settled. This still holds the coordinator,
            # but the optional publication writer transaction has ended.
            if after_write:
                after_write()
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _report_subtitle_publication(callback, path):
    if callback:
        try:
            callback(str(path))
        except Exception:
            logging.warning("BAZARR subtitle publication notification failed")


@dataclass(frozen=True)
class SubtitleFileSnapshot:
    path: str
    revision: int
    version: tuple | None
    state: object = field(compare=False, repr=False)


def capture_subtitle_versions(video_path, paths, cancel=None):
    """Retain immutable file versions and their coordinators across queue waits."""
    with subtitle_write_locks(video_path, *paths, cancel=cancel) as states:
        return tuple(
            SubtitleFileSnapshot(
                path,
                states[
                    os.path.normcase(os.path.realpath(os.path.dirname(path)))
                ].revision(path),
                subtitle_source_version(path),
                states[os.path.normcase(os.path.realpath(os.path.dirname(path)))],
            )
            for path in paths
        )


def validate_subtitle_versions(snapshots, *, strict_metadata=False):
    for snapshot in snapshots:
        if (
            os.path.islink(snapshot.path)
            or snapshot.state.revision(snapshot.path) != snapshot.revision
            or (
                regular_subtitle_version(snapshot.path, strict=True)
                if strict_metadata
                else subtitle_source_version(snapshot.path)
            )
            != snapshot.version
        ):
            raise SubtitleSourceChanged("Queued subtitle input or destination changed")


def write_subtitle_file(
    video_path,
    destination,
    content,
    written_paths=None,
    on_publish=None,
    publication_guard=None,
    after_write=None,
    ownership_index=None,
    rollback_new_on_guard_error=False,
    invalidate_outputs=True,
    *,
    mode=None,
    capture_version=False,
    on_version=None,
):
    """Write one saver output atomically and optionally capture its published file version."""
    version = None

    def record_version(written):
        nonlocal version
        version = written
        if on_version is not None:
            on_version(written)

    with staged_subtitle_write(
        video_path,
        destination,
        on_publish=on_publish,
        publication_guard=publication_guard,
        after_write=after_write,
        invalidate_outputs=invalidate_outputs,
        rollback_new_on_guard_error=rollback_new_on_guard_error,
        mode=mode,
        on_version=record_version
        if capture_version or on_version is not None
        else None,
        after_publish=(lambda: written_paths.append(destination))
        if written_paths is not None
        else None,
        **({"ownership_index": ownership_index} if ownership_index is not None else {}),
    ) as temporary:
        with open(temporary, "wb") as handle:
            handle.write(content)
    return version


# The subtitle editor aligns content that is not a library subtitle yet: its source
# and every engine output are throwaway files the user still has to save explicitly
# before anything reaches the library. Those runs get a directory of their own so
# their destinations have an owner without borrowing the video's, which is what the
# editor's default keep-all alignment needs and what its temporary file name, on its
# own, can never prove.
PREVIEW_WORKSPACE_PREFIX = "bazarr-sync-preview-"

_preview_workspaces = set()
_preview_workspaces_guard = Lock()


def _preview_workspace_key(path):
    return os.path.normcase(os.path.realpath(str(path)))


def create_preview_workspace():
    """Open a private directory whose generated subtitle names belong to one run."""
    directory = tempfile.mkdtemp(prefix=PREVIEW_WORKSPACE_PREFIX)
    with _preview_workspaces_guard:
        _preview_workspaces.add(_preview_workspace_key(directory))
    return directory


def discard_preview_workspace(directory):
    """Drop a preview workspace and whatever the run left inside it.

    Only a directory this process opened is removed. An unrecognized path is
    left alone: the cleanup timer outlives the run, and a stale or forged value
    must never turn into a recursive delete of a real folder.
    """
    if not directory:
        return
    key = _preview_workspace_key(directory)
    with _preview_workspaces_guard:
        recognized = key in _preview_workspaces
        _preview_workspaces.discard(key)
    if recognized:
        shutil.rmtree(directory, ignore_errors=True)


def is_preview_destination(path):
    """Answer whether a destination sits in a preview namespace we opened.

    Recognition is by the directories create_preview_workspace() actually made,
    not by their names: the answer decides whether a write skips library
    ownership validation, and a name prefix is a guess anything on disk can
    imitate. Nothing under a media folder can ever match.
    """
    with _preview_workspaces_guard:
        return _preview_workspace_key(os.path.dirname(str(path))) in _preview_workspaces


def _normalized_media_stem(path):
    return unicodedata.normalize(
        "NFC", os.path.splitext(os.path.basename(path))[0].lower()
    )


def _subtitle_path_claims(path, destination, *, stems=None, resolve=None):
    """Pair one media name with its own sidecar destinations."""
    stem = _normalized_media_stem(path)
    if stems is not None and stem not in stems:
        return
    if resolve is None:

        def resolve(folder):
            return os.path.normcase(os.path.realpath(folder))

    mode, custom = destination
    parent = os.path.dirname(path)
    folders = {parent}
    if custom and mode in ("absolute", "relative"):
        folders.add(custom if mode == "absolute" else os.path.join(parent, custom))
    for folder in folders:
        yield resolve(folder), stem, path


def _subtitle_owner_claims(path, canonical, destination, *, stems=None, resolve=None):
    """Track admitted and resolved names when checking for competing owners."""
    for media_path in {os.fspath(path), canonical}:
        yield from _subtitle_path_claims(
            media_path, destination, stems=stems, resolve=resolve
        )


class SyncOutputOwnerIndex:
    """Lazily map library owners once for one sequential subtitle scan.

    Only indexers share this snapshot. File mutations and queued publications
    use fresh ownership checks so a completed scan cannot authorize a later write.
    """

    def __init__(self):
        self._loaded = False
        self._owners = {}

    @staticmethod
    def _registry_rows(target=None, *, snapshot_mappings=False):
        from app.database import (
            database,
            select,
            TableEpisodes,
            TableMovies,
            TableSportsEvents,
            TableArrInstances,
        )

        connection = database if target is None else target
        rows = []
        for table, media_type in (
            (TableEpisodes, "episode"),
            (TableMovies, "movie"),
            (TableSportsEvents, "sports"),
        ):
            query = select(
                table.path, table.arr_instance_id, TableArrInstances.path_mappings
            )
            if media_type == "sports":
                query = query.join(
                    TableArrInstances, table.arr_instance_id == TableArrInstances.id
                ).where(TableArrInstances.kind == "sportarr")
            else:
                query = query.outerjoin(
                    TableArrInstances, table.arr_instance_id == TableArrInstances.id
                )
            rows.append(
                (media_type, tuple(connection.execute(query.order_by(table.id)).all()))
            )
        return tuple(rows)

    @staticmethod
    def _mapped_registry_paths(registry_rows, mappings=None):
        from utilities.path_mappings import path_mappings
        from utilities.path_mappings import (
            _apply_mapping,
            apply_sports_mapping,
            read_arr_mappings,
            read_sports_mappings,
        )

        sports_fallback = (
            [list(pair) for pair in mappings[2]] if mappings is not None else None
        )
        for media_type, rows in registry_rows:
            for row in rows:
                if not row.path:
                    continue
                # Disabled sports owners retain physical files. They still reserve
                # shared outputs, without authorizing any operation on those rows.
                if media_type == "sports":
                    mapped_path = apply_sports_mapping(
                        row.path,
                        read_sports_mappings(
                            row.path_mappings, fallback=sports_fallback
                        ),
                    )
                elif mappings is not None:
                    instance_mapping = read_arr_mappings(row.path_mappings, media_type)
                    fallback = mappings[0 if media_type == "episode" else 1]
                    mapped_path = _apply_mapping(
                        row.path,
                        fallback if instance_mapping is None else instance_mapping,
                        reverse=False,
                    )
                else:
                    mapped_path = path_mappings.path_replace_instance(
                        row.path, row.arr_instance_id, media_type
                    )
                yield mapped_path

    @staticmethod
    def _map_registry_rows(registry_rows, *, mappings=None, destination=None):
        if destination is None:
            destination = SyncOutputOwnerIndex.subtitle_destination()
        owners = {}
        for path in SyncOutputOwnerIndex._mapped_registry_paths(
            registry_rows, mappings
        ):
            SyncOutputOwnerIndex._record_owner(owners, path, destination)
        return owners

    @staticmethod
    def _record_owner(owners, path, destination):
        canonical = os.path.normcase(os.path.realpath(path))
        for directory, stem, _ in _subtitle_owner_claims(path, canonical, destination):
            owners.setdefault((directory, stem), set()).add(canonical)

    @staticmethod
    def _load_owners():
        return SyncOutputOwnerIndex._map_registry_rows(
            SyncOutputOwnerIndex._registry_rows()
        )

    @staticmethod
    def subtitle_destination():
        from app.config import settings
        from utilities.helper import get_subtitle_destination_folder

        return settings.general.subfolder, get_subtitle_destination_folder()

    def folder_is_shared(self, directory):
        return False

    def conflicting_stems(self, video, subtitle_path):
        return {_normalized_media_stem(video), _normalized_media_stem(subtitle_path)}

    def matching_stems(
        self, video_path, directory, subtitle_path, destination, *, resolve=None
    ):
        subtitle_stem = _normalized_media_stem(subtitle_path)
        stems = set()
        # Resolved names reserve conflicts. Only the selected admitted name can authorize a write.
        for folder, media_stem, media_path in _subtitle_path_claims(
            video_path, destination, resolve=resolve
        ):
            if folder == directory and (
                subtitle_stem == media_stem
                or subtitle_stem.startswith(media_stem + ".")
            ):
                stems.update(self.conflicting_stems(media_path, subtitle_path))
        return stems

    def is_unique(self, video, directory, conflicting_stems):
        if not self._loaded:
            # A failed build leaves an empty index, never a partial ownership
            # claim or repeated full-library retries during the same scan.
            self._loaded = True
            self._owners = self._load_owners()
        owned = False
        expected_owner = {video}
        for stem in conflicting_stems:
            owners = self._owners.get((directory, stem))
            if owners:
                if owners != expected_owner:
                    return False
                owned = True
        return owned


def _media_parent_folders(video_path, canonical):
    return {
        os.path.normcase(os.path.realpath(os.path.dirname(video_path))),
        os.path.dirname(canonical),
    }


def _local_video_stems_are_clear(
    video_path, video, directory, conflicting_stems, destination
):
    from subliminal_patch.core import VIDEO_EXTENSIONS

    for media_directory in _media_parent_folders(video_path, video):
        with os.scandir(media_directory) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(VIDEO_EXTENSIONS):
                    continue
                if entry.is_symlink():
                    if entry.is_dir():
                        continue
                elif _normalized_media_stem(
                    entry.name
                ) not in conflicting_stems or not entry.is_file(follow_symlinks=False):
                    continue
                # A symlink's resolved name may match even when its own name does not.
                other = os.path.normcase(os.path.realpath(entry.path))
                if other != video and any(
                    folder == directory and stem in conflicting_stems
                    for folder, stem, _ in _subtitle_owner_claims(
                        entry.path, other, destination
                    )
                ):
                    return False
    return True


def _clear_local_owner_stems(
    video_path, canonical, directory, subtitle_path, ownership_index
):
    from subliminal_patch.core import VIDEO_EXTENSIONS

    if not str(video_path).lower().endswith(VIDEO_EXTENSIONS) or not os.path.isfile(
        video_path
    ):
        return set()
    destination = ownership_index.subtitle_destination()
    stems = ownership_index.matching_stems(
        video_path, directory, subtitle_path, destination
    )
    if stems and _local_video_stems_are_clear(
        video_path, canonical, directory, stems, destination
    ):
        return stems
    return set()


def local_subtitle_owner_is_clear(video_path, subtitle_path, ownership_index=None):
    """Recheck relevant on-disk siblings with the same claims used by the registry."""
    canonical = os.path.normcase(os.path.realpath(video_path))
    directory = os.path.normcase(os.path.realpath(os.path.dirname(subtitle_path)))
    try:
        owners = (
            ownership_index if ownership_index is not None else SyncOutputOwnerIndex()
        )
        return bool(
            _clear_local_owner_stems(
                video_path, canonical, directory, subtitle_path, owners
            )
        )
    except OSError:
        return False


def local_subtitle_ownership_is_current(video_path, subtitle_paths, ownership_index):
    """Recheck the source media directories before an upgrade changes its files."""
    return all(
        local_subtitle_owner_is_clear(video_path, path, ownership_index)
        for path in subtitle_paths
    )


def sync_output_owner_is_unique(video_path, source_path, ownership_index=None):
    """Prove ownership before moving or replacing an exact generated variant."""
    video = os.path.normcase(os.path.realpath(video_path))
    directory = os.path.normcase(os.path.realpath(os.path.dirname(source_path)))
    owners = ownership_index if ownership_index is not None else SyncOutputOwnerIndex()
    try:
        conflicting_stems = _clear_local_owner_stems(
            video_path, video, directory, source_path, owners
        )
        if not conflicting_stems:
            return False
        if directory in _media_parent_folders(
            video_path, video
        ) and not owners.folder_is_shared(directory):
            return True

        # Separate media directories can share a custom subtitle folder. Keep
        # all mapped owners, amortizing that lookup only within an explicit scan.
        return owners.is_unique(video, directory, conflicting_stems)
    except Exception as error:
        if getattr(owners, "propagate_errors", False):
            raise
        if not isinstance(error, (OSError, ValueError)):
            logging.exception("BAZARR unable to verify generated subtitle ownership")
        return False


def plan_sync_output_cleanup(
    video_path, source_path, ownership_index=None, *, include_combined=False
):
    """Find and version the exact generated siblings while discovery is allowed."""
    from subtitles.tools.combine.naming import parse_combined_filename

    if is_sync_engine_output(source_path):
        return ()
    candidates = {}
    for engine in SYNC_ENGINES:
        output = engine_output_path(source_path, engine)
        if (version := regular_subtitle_version(output)) is not None:
            candidates[output] = version
    if not candidates or not sync_output_owner_is_unique(
        video_path, source_path, ownership_index=ownership_index
    ):
        return ()

    stem, extension = os.path.splitext(source_path)
    if include_combined and parse_combined_filename(
        stem + ".ass" if extension.lower() == ".ssa" else source_path
    ):
        # These exact constructed variants are deliberately absent from the
        # language index, which cannot represent both modifiers in one entry.
        return tuple(
            (output, version)
            for output, version in candidates.items()
            if sync_output_owner_is_unique(
                video_path, output, ownership_index=ownership_index
            )
        )

    from subtitles.indexer.utils import add_sync_engine_outputs

    directory = os.path.dirname(source_path)
    try:
        owned = add_sync_engine_outputs(
            directory, {}, video_path=video_path, ownership_index=ownership_index
        )
    except OSError:
        # A write-only shared folder can still accept a proven primary write.
        # Without a listing, do not move any of its existing files.
        return ()
    return tuple(
        (output, version)
        for output, version in candidates.items()
        if output.name in owned
    )


def quarantine_sync_outputs(
    video_path,
    source_path,
    ownership_index=None,
    *,
    prepared=None,
    output_is_current=None,
):
    """Preserve proven generated siblings under names no subtitle scan accepts."""
    directory = os.path.dirname(source_path)
    with subtitle_write_lock(video_path, directory) as state:
        outputs = (
            plan_sync_output_cleanup(video_path, source_path, ownership_index)
            if prepared is None
            else prepared
        )
        for output, version in outputs:
            fd, quarantine = tempfile.mkstemp(
                prefix=f".bazarr-sync-obsolete-{output.name[:40]}-",
                suffix=".bak",
                dir=directory,
            )
            os.close(fd)
            try:
                if (
                    (output_is_current is not None and not output_is_current(output))
                    or not local_subtitle_owner_is_clear(
                        video_path, output, ownership_index
                    )
                    or regular_subtitle_version(output) != version
                ):
                    os.unlink(quarantine)
                    continue
                os.replace(output, quarantine)
            except BaseException:
                if os.path.exists(quarantine):
                    os.unlink(quarantine)
                raise
            state.changed(output)


def quarantine_sync_outputs_after_mutation(
    video_path,
    source_path,
    ownership_index=None,
    *,
    prepared=None,
    output_is_current=None,
):
    """Report cleanup failure separately from an already completed file change."""
    try:
        quarantine_sync_outputs(
            video_path,
            source_path,
            ownership_index,
            prepared=prepared,
            output_is_current=output_is_current,
        )
    except OSError as exc:
        logging.error(
            "BAZARR subtitle change completed for %s, but obsolete generated subtitle cleanup failed (%s). "
            "Previous generated files may remain available.",
            source_path,
            type(exc).__name__,
        )


class SubtitleSourceChanged(Exception):
    """The upload was replaced or deleted while its sync was queued or running."""


class SubtitleDestinationChanged(Exception):
    """A user changed or deleted this engine's destination after enqueueing."""


SYNC_ENGINES = ("ffsubsync", "autosubsync", "alass", "lapse")
SYNC_ENGINE_OUTPUT_MARKERS = tuple(f".{engine}." for engine in SYNC_ENGINES)
SYNC_ENGINE_LANGUAGE_MODIFIERS = tuple(f"sync-{engine}" for engine in SYNC_ENGINES)
DEFAULT_ENABLED_ENGINES = ["ffsubsync", "autosubsync", "alass"]
OUTPUT_MODE_OVERWRITE = "overwrite"
OUTPUT_MODE_KEEP_ALL = "keep_all"
SUPPORTED_OUTPUT_MODES = (OUTPUT_MODE_OVERWRITE, OUTPUT_MODE_KEEP_ALL)
FAILURE_THRESHOLD = 3

# Handed to ffsubsync in place of the user's maximum offset so it searches without a
# window. ffsubsync masks out-of-window candidates in MaxScoreAligner.transform, i.e.
# after the full correlation is computed, so a window never saves work: it only hides
# the alignment the engine would otherwise have chosen, and makes it return the best
# in-window candidate instead. A day is beyond any real audio/subtitle offset, so the
# mask is a no-op while still exercising ffsubsync's normal (non-None) code path.
UNCONSTRAINED_MAX_OFFSET_SECONDS = 86400.0

RESULT_SUCCESS = "success"
RESULT_FAILED = "failed"
RESULT_SKIPPED = "skipped"

# Why an engine produced no output. This is reporting vocabulary: every code here is
# rendered into a sentence for the user in subtitles/sync.py, so the four ways a run
# can come back empty stay distinguishable without opening System > Logs.
#
#   generated_source  the source subtitle is itself a generated sync output
#   output_exists     a current output for this engine was already on disk
#   missing_engine    the executable or Python package is absent
#   engine_unavailable an optional remote engine service could not be reached
#   failure_threshold the engine was skipped after repeated failures on this file
#   engine_declined   the engine ran to completion and rejected its own result
#   result_rejected   the engine returned a result Bazarr refused to accept
#   engine_failed     the engine errored out
#   no_usable_engine  every enabled engine needs a CPU feature this machine lacks
REASON_GENERATED_SOURCE = "generated_source"
REASON_OUTPUT_EXISTS = "output_exists"
REASON_MISSING_ENGINE = "missing_engine"
REASON_ENGINE_UNAVAILABLE = "engine_unavailable"
REASON_FAILURE_THRESHOLD = "failure_threshold"
REASON_ENGINE_DECLINED = "engine_declined"
REASON_RESULT_REJECTED = "result_rejected"
REASON_ENGINE_FAILED = "engine_failed"
REASON_SOURCE_CHANGED = "source_changed"
REASON_DESTINATION_CHANGED = "destination_changed"
REASON_DESTINATION_AMBIGUOUS = "destination_ambiguous"
REASON_NO_USABLE_ENGINE = "no_usable_engine"

ENGINE_LABELS = {
    "ffsubsync": "FFsubsync",
    "autosubsync": "Autosubsync",
    "alass": "ALASS",
    "lapse": "LAPSE",
}


class MissingSyncEngineError(RuntimeError):
    def __init__(self, engine, message):
        super().__init__(message)
        self.engine = engine


class SyncEngineUnavailableError(MissingSyncEngineError):
    """An optional sync engine service is configured but currently unreachable."""


class SyncResultRejectedError(RuntimeError):
    """An engine produced an output the host refuses to accept."""

    def __init__(self, engine, message):
        super().__init__(message)
        self.engine = engine


class SyncEngineDeclinedError(RuntimeError):
    """An engine ran to completion and rejected its own result.

    Distinct from a crash: nothing went wrong, the engine simply could not align this
    file and said so. autosubsync does this routinely, its ``synchronize`` returns
    False when its own quality check fails. Reporting that as a failure with a
    traceback tells the user to go fix an installation that is not broken.
    """

    def __init__(self, engine, message):
        super().__init__(message)
        self.engine = engine


def acceptance_limit_seconds(max_offset_seconds):
    """Normalize the configured maximum offset into a positive float, or None.

    None means "no limit": an unset, unparsable or non-positive setting must not
    silently reject every alignment.
    """
    if max_offset_seconds is None:
        return None
    try:
        limit = float(max_offset_seconds)
    except (TypeError, ValueError):
        return None
    # Not abs(): a negative value is one of the non-positive ones this contract
    # calls "no limit", and the sync API takes an arbitrary integer, not just
    # the settings page's choices.
    return limit if limit > 0 else None


def validate_engine_result(engine, raw_result, max_offset_seconds):
    """Accept or reject what an engine returned.

    Raises SyncEngineDeclinedError when the engine rejected its own result, and
    SyncResultRejectedError when Bazarr overrules an engine that claimed success.

    The engines search without an offset window, so the configured maximum is applied
    here, on the host, as an acceptance threshold. Two things get rejected:

    1. A run the engine itself reports as unsuccessful. ffsubsync writes an output file
       even then (an anti-correlated alignment, or the untouched subtitles when it
       declines to shift them), so "a non-empty file exists" is not evidence of a sync.
    2. An alignment whose absolute offset is larger than the configured maximum.

    ffsubsync, autosubsync, lapse, and alass are all held to the maximum offset
    (alass via measured before/after cue timings and stdout diagnostics). An
    engine may also report ``output_rejected_reason`` when its output file is
    collapsed or corrupted (for example cues clamped to 00:00:00,000), which is
    rejected regardless of whether a maximum offset is configured.
    """
    if not isinstance(raw_result, dict):
        return

    for key in ("sync_was_successful", "success"):
        if key in raw_result and not raw_result[key]:
            # The engine's verdict on its own output, which is a decline rather
            # than a rejection: routine, and it must not count towards the
            # consecutive-failure quarantine that would skip the engine next time.
            raise SyncEngineDeclinedError(
                engine, f"{engine} reported the synchronization as unsuccessful."
            )

    output_rejected_reason = raw_result.get("output_rejected_reason")
    if output_rejected_reason:
        raise SyncResultRejectedError(engine, str(output_rejected_reason))

    limit = acceptance_limit_seconds(max_offset_seconds)
    if limit is None:
        return

    offset_seconds = raw_result.get("offset_seconds")
    if offset_seconds is not None:
        try:
            offset_value = float(offset_seconds)
        except (TypeError, ValueError):
            offset_value = None
        if (
            offset_value is not None
            and math.isfinite(offset_value)
            and abs(offset_value) > limit
        ):
            raise SyncResultRejectedError(
                engine,
                f"{engine} aligned the subtitles by {abs(offset_value):.3f} seconds, "
                f"more than the {limit:g} second maximum offset.",
            )

    p90_offset_seconds = raw_result.get("p90_offset_seconds")
    if p90_offset_seconds is not None:
        try:
            p90_value = float(p90_offset_seconds)
        except (TypeError, ValueError):
            p90_value = None
        if (
            p90_value is not None
            and math.isfinite(p90_value)
            and abs(p90_value) > limit
        ):
            raise SyncResultRejectedError(
                engine,
                f"{engine} shifted subtitle segments by up to {abs(p90_value):.3f} seconds, "
                f"more than the {limit:g} second maximum offset.",
            )


@dataclass
class SyncEngineResult:
    engine: str
    status: str
    output_path: str = None
    generated_path: str = None
    reason: str = None
    message: str = None
    raw_result: object = None

    @property
    def success(self):
        return self.status == RESULT_SUCCESS

    @property
    def failed(self):
        return self.status == RESULT_FAILED

    @property
    def skipped(self):
        return self.status == RESULT_SKIPPED

    def as_dict(self):
        return {
            "engine": self.engine,
            "status": self.status,
            "output_path": self.output_path,
            "generated_path": self.generated_path,
            "reason": self.reason,
            "message": self.message,
        }


@dataclass
class SyncRunResult:
    source_path: str
    output_mode: str
    results: list = field(default_factory=list)

    @property
    def success(self):
        return bool(self.successful_results)

    @property
    def successful_results(self):
        return [item for item in self.results if item.success]

    @property
    def failed_results(self):
        return [item for item in self.results if item.failed]

    @property
    def skipped_results(self):
        return [item for item in self.results if item.skipped]

    @property
    def first_success(self):
        successes = self.successful_results
        return successes[0] if successes else None

    def as_dict(self):
        return {
            "source_path": self.source_path,
            "output_mode": self.output_mode,
            "success": self.success,
            "results": [item.as_dict() for item in self.results],
        }


class InMemorySubsyncFailureStore:
    def __init__(self, failure_threshold=FAILURE_THRESHOLD):
        self.failure_threshold = failure_threshold
        self._failures = {}

    @staticmethod
    def _key(subtitle_path, engine):
        return os.path.normcase(os.path.abspath(subtitle_path)), engine

    def failure_count(self, subtitle_path, engine):
        return self._failures.get(self._key(subtitle_path, engine), 0)

    def should_skip(self, subtitle_path, engine):
        return self.failure_count(subtitle_path, engine) >= self.failure_threshold

    def record_success(self, subtitle_path, engine):
        self._failures.pop(self._key(subtitle_path, engine), None)

    def reset(self, subtitle_path=None, engine=None):
        if subtitle_path is None and engine is None:
            self._failures.clear()
            return
        for key in list(self._failures):
            subtitle_matches = (
                subtitle_path is None or key[0] == self._key(subtitle_path, key[1])[0]
            )
            engine_matches = engine is None or key[1] == engine
            if subtitle_matches and engine_matches:
                self._failures.pop(key, None)

    def record_failure(self, subtitle_path, engine, message=None):
        key = self._key(subtitle_path, engine)
        self._failures[key] = self._failures.get(key, 0) + 1
        return self._failures[key]


class DatabaseSubsyncFailureStore:
    def __init__(self, failure_threshold=FAILURE_THRESHOLD):
        self.failure_threshold = failure_threshold

    @staticmethod
    def _subtitle_key(subtitle_path):
        return os.path.normcase(os.path.abspath(subtitle_path))

    def _row(self, subtitle_path, engine):
        from app.database import TableSubsyncEngineFailure, database, select

        return database.execute(
            select(TableSubsyncEngineFailure)
            .where(
                TableSubsyncEngineFailure.subtitle_path
                == self._subtitle_key(subtitle_path)
            )
            .where(TableSubsyncEngineFailure.engine == engine)
        ).first()

    def failure_count(self, subtitle_path, engine):
        row = self._row(subtitle_path, engine)
        return row[0].consecutive_failures if row else 0

    def should_skip(self, subtitle_path, engine):
        row = self._row(subtitle_path, engine)
        if not row:
            return False
        failure = row[0]
        return (
            bool(failure.is_skipped)
            or failure.consecutive_failures >= self.failure_threshold
        )

    def record_success(self, subtitle_path, engine):
        from app.database import TableSubsyncEngineFailure, database, delete

        database.execute(
            delete(TableSubsyncEngineFailure)
            .where(
                TableSubsyncEngineFailure.subtitle_path
                == self._subtitle_key(subtitle_path)
            )
            .where(TableSubsyncEngineFailure.engine == engine)
        )

    def reset(self, subtitle_path=None, engine=None):
        from app.database import TableSubsyncEngineFailure, database, delete

        stmt = delete(TableSubsyncEngineFailure)
        if subtitle_path is not None:
            stmt = stmt.where(
                TableSubsyncEngineFailure.subtitle_path
                == self._subtitle_key(subtitle_path)
            )
        if engine is not None:
            stmt = stmt.where(TableSubsyncEngineFailure.engine == engine)
        database.execute(stmt)

    def record_failure(self, subtitle_path, engine, message=None):
        from datetime import datetime

        from app.database import TableSubsyncEngineFailure, database, insert, update

        subtitle_key = self._subtitle_key(subtitle_path)
        row = self._row(subtitle_path, engine)
        now = datetime.now()
        if row:
            failure = row[0]
            count = (failure.consecutive_failures or 0) + 1
            database.execute(
                update(TableSubsyncEngineFailure)
                .where(TableSubsyncEngineFailure.id == failure.id)
                .values(
                    consecutive_failures=count,
                    is_skipped=count >= self.failure_threshold,
                    last_error=message,
                    updated_at=now,
                )
            )
            return count

        database.execute(
            insert(TableSubsyncEngineFailure).values(
                subtitle_path=subtitle_key,
                engine=engine,
                consecutive_failures=1,
                is_skipped=False,
                last_error=message,
                created_at=now,
                updated_at=now,
            )
        )
        return 1


def normalize_output_mode(output_mode):
    if output_mode in SUPPORTED_OUTPUT_MODES:
        return output_mode
    return OUTPUT_MODE_OVERWRITE


def normalize_enabled_engines(enabled_engines):
    if enabled_engines is None:
        return list(DEFAULT_ENABLED_ENGINES)
    if isinstance(enabled_engines, str):
        enabled_engines = [
            item.strip() for item in enabled_engines.split(",") if item.strip()
        ]
    seen = set()
    ordered = []
    for engine in enabled_engines or []:
        if engine in SYNC_ENGINES and engine not in seen:
            seen.add(engine)
            ordered.append(engine)
    return ordered


def engine_output_path(srt_path, engine):
    path = Path(srt_path)
    if engine not in SYNC_ENGINES:
        raise ValueError(f"Unsupported sync engine: {engine}")
    suffix = path.suffix or ".srt"
    return path.with_name(f"{path.stem}.{engine}{suffix}")


def temporary_engine_output_path(srt_path, engine):
    path = Path(srt_path)
    suffix = path.suffix or ".srt"
    fd, temp_path = tempfile.mkstemp(
        prefix=f".bazarr-sync-{engine}-", suffix=suffix, dir=str(path.parent)
    )
    os.close(fd)
    os.unlink(temp_path)
    return Path(temp_path)


def sync_engine_from_output_path(path):
    filename = os.path.basename(str(path)).lower()
    stem, extension = os.path.splitext(filename)
    if not extension:
        return None

    parts = stem.split(".")
    if len(parts) < 2:
        return None

    engine = parts[-1]
    return engine if engine in SYNC_ENGINES else None


def is_sync_engine_output(path):
    return sync_engine_from_output_path(path) is not None


def is_sync_stream_reference(reference):
    return (
        isinstance(reference, str)
        and re.fullmatch(r"[as]:[0-9]+", reference) is not None
    )


def is_sync_engine_language_key(language):
    if not isinstance(language, str):
        return False

    modifiers = language.split(":")[1:]
    return any(
        modifier.lower() in SYNC_ENGINE_LANGUAGE_MODIFIERS for modifier in modifiers
    )


class SubsyncEngineRunner:
    def __init__(
        self,
        failure_store=None,
        failure_threshold=FAILURE_THRESHOLD,
        measure_only=False,
    ):
        # A check asks about many files, and an engine that cannot tell is an ordinary answer there.
        self.refusal_log_level = logging.DEBUG if measure_only else logging.WARNING
        self.failure_store = failure_store or DatabaseSubsyncFailureStore(
            failure_threshold=failure_threshold
        )
        self.failure_threshold = failure_threshold

    def _existing_keep_all_output_is_current(self, srt_path, output_path, engine):
        if self.failure_store.failure_count(srt_path, engine) > 0:
            return False

        try:
            source_stat = Path(srt_path).stat()
            output_stat = output_path.stat()
        except OSError:
            return False

        return (
            output_stat.st_size > 0
            and output_stat.st_mtime_ns >= source_stat.st_mtime_ns
        )

    def run(
        self,
        srt_path,
        output_mode,
        enabled_engines,
        execute_engine,
        force_sync=False,
        source_version=None,
        before_publish=None,
        publication_lock=None,
        after_publish=None,
        on_publish=None,
        publication_guard=None,
        path_publication_guard=None,
        destination_guard=None,
        *,
        before_overwrite=None,
        on_overwrite_version=None,
    ):
        output_mode = normalize_output_mode(output_mode)
        result = self.result = SyncRunResult(
            source_path=srt_path, output_mode=output_mode
        )

        if is_sync_engine_output(srt_path):
            result.results.append(
                SyncEngineResult(
                    engine="all",
                    status=RESULT_SKIPPED,
                    reason=REASON_GENERATED_SOURCE,
                    message="Generated sync output is not used as a source subtitle.",
                )
            )
            return result

        for engine in normalize_enabled_engines(enabled_engines):
            if source_version is not None and not source_is_unchanged(
                srt_path, source_version
            ):
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SKIPPED,
                        reason=REASON_SOURCE_CHANGED,
                        message="The uploaded subtitle was replaced or deleted.",
                    )
                )
                break
            final_engine_output_path = engine_output_path(srt_path, engine)
            output_path = temporary_engine_output_path(srt_path, engine)

            if (
                output_mode == OUTPUT_MODE_KEEP_ALL
                and isinstance(source_version, SubtitlePublication)
                and not source_version.destination_unchanged(final_engine_output_path)
            ):
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SKIPPED,
                        reason=(
                            REASON_DESTINATION_CHANGED
                            if source_version.destination_owned(
                                final_engine_output_path
                            )
                            else REASON_DESTINATION_AMBIGUOUS
                        ),
                        message="The synchronized subtitle destination changed or its owner is ambiguous.",
                    )
                )
                continue

            if self.failure_store.should_skip(srt_path, engine) and not force_sync:
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SKIPPED,
                        output_path=str(final_engine_output_path),
                        reason=REASON_FAILURE_THRESHOLD,
                        message=f"{engine} skipped after {self.failure_threshold} consecutive failures.",
                    )
                )
                continue

            if (
                output_mode == OUTPUT_MODE_KEEP_ALL
                and final_engine_output_path.is_file()
                and not force_sync
            ):
                if self._existing_keep_all_output_is_current(
                    srt_path, final_engine_output_path, engine
                ):
                    result.results.append(
                        SyncEngineResult(
                            engine=engine,
                            status=RESULT_SKIPPED,
                            output_path=str(final_engine_output_path),
                            reason=REASON_OUTPUT_EXISTS,
                            message="Generated sync output already exists.",
                        )
                    )
                    continue

            try:
                if output_path.is_file():
                    output_path.unlink()

                raw_result = execute_engine(engine, output_path)
                if not output_path.is_file():
                    raise RuntimeError(
                        f"{engine} did not create a synced subtitle file."
                    )
                if output_path.stat().st_size == 0:
                    raise RuntimeError(
                        f"{engine} created an empty synced subtitle file."
                    )

                generated_path = str(output_path)
                final_output_path = output_path
                destination = (
                    srt_path
                    if output_mode == OUTPUT_MODE_OVERWRITE
                    else final_engine_output_path
                )
                written = None
                with publication_lock or nullcontext() as state:
                    if path_publication_guard is not None:
                        guard = path_publication_guard(str(destination))
                    else:
                        guard = (
                            publication_guard()
                            if publication_guard is not None
                            else nullcontext()
                        )
                    with (
                        guard,
                        (
                            destination_guard(destination)
                            if destination_guard is not None
                            else nullcontext()
                        ),
                    ):
                        if before_publish:
                            before_publish()
                        if source_version is not None and not source_is_unchanged(
                            srt_path, source_version
                        ):
                            raise SubtitleSourceChanged()
                        if (
                            output_mode == OUTPUT_MODE_KEEP_ALL
                            and isinstance(source_version, SubtitlePublication)
                            and not source_version.destination_unchanged(
                                final_engine_output_path
                            )
                        ):
                            raise SubtitleDestinationChanged()
                        if output_mode == OUTPUT_MODE_OVERWRITE:
                            if before_overwrite is not None:
                                before_overwrite(output_path)
                            written = _replace_subtitle_file(
                                str(output_path),
                                srt_path,
                                capture_version=on_overwrite_version is not None,
                            )
                            final_output_path = Path(srt_path)
                            generated_path = None
                        else:
                            os.replace(str(output_path), str(final_engine_output_path))
                            final_output_path = final_engine_output_path
                            generated_path = str(final_engine_output_path)
                        _report_subtitle_publication(on_publish, final_output_path)
                        if hasattr(state, "changed"):
                            state.changed(final_output_path)
                    if (
                        output_mode == OUTPUT_MODE_OVERWRITE
                        and on_overwrite_version is not None
                    ):
                        on_overwrite_version(written)
                    if after_publish:
                        after_publish()

                self.failure_store.record_success(srt_path, engine)
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SUCCESS,
                        output_path=str(final_output_path),
                        generated_path=generated_path,
                        raw_result=raw_result,
                    )
                )

                if output_mode == OUTPUT_MODE_OVERWRITE:
                    break

            except SubtitleSourceChanged:
                if output_path.is_file():
                    output_path.unlink()
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SKIPPED,
                        reason=REASON_SOURCE_CHANGED,
                        message="The uploaded subtitle was replaced or deleted.",
                    )
                )
                break
            except SubtitleDestinationChanged:
                if output_path.is_file():
                    output_path.unlink()
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SKIPPED,
                        reason=(
                            REASON_DESTINATION_CHANGED
                            if isinstance(source_version, SubtitlePublication)
                            and source_version.destination_owned(
                                final_engine_output_path
                            )
                            else REASON_DESTINATION_AMBIGUOUS
                        ),
                        message="The synchronized subtitle destination changed or its owner is ambiguous.",
                    )
                )
                continue
            except MissingSyncEngineError as exc:
                logging.warning("BAZARR %s sync engine skipped: %s", engine, exc)
                reason = (
                    REASON_ENGINE_UNAVAILABLE
                    if isinstance(exc, SyncEngineUnavailableError)
                    else REASON_MISSING_ENGINE
                )
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_SKIPPED,
                        output_path=str(final_engine_output_path),
                        reason=reason,
                        message=str(exc),
                    )
                )
            except SyncEngineDeclinedError as exc:
                # The engine ran and rejected its own result. Nothing is broken, so
                # this is logged as a plain warning: a traceback here reads like a
                # crash and sends users hunting for a missing dependency.
                logging.log(
                    self.refusal_log_level,
                    "BAZARR %s declined its own sync result for %s: %s",
                    engine,
                    srt_path,
                    exc,
                )
                # No strike: the engine works, this file is simply one it could
                # not align, and three of those would otherwise quarantine it for
                # this subtitle even after the reference or the settings change.
                self._discard_engine_output(
                    srt_path, engine, output_path, exc, record=False
                )
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_FAILED,
                        output_path=str(final_engine_output_path),
                        reason=REASON_ENGINE_DECLINED,
                        message=str(exc),
                    )
                )

            except SyncResultRejectedError as exc:
                # The engine reported success but Bazarr refused the result, so the
                # engine is not at fault either. Same reasoning as above.
                logging.log(
                    self.refusal_log_level,
                    "BAZARR rejected the %s sync result for %s: %s",
                    engine,
                    srt_path,
                    exc,
                )
                self._discard_engine_output(srt_path, engine, output_path, exc)
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_FAILED,
                        output_path=str(final_engine_output_path),
                        reason=REASON_RESULT_REJECTED,
                        message=str(exc),
                    )
                )

            except Exception as exc:
                from app.jobs_queue import JobCancelled

                if isinstance(exc, JobCancelled):
                    self._discard_engine_output(
                        srt_path, engine, output_path, exc, record=False
                    )
                    raise
                logging.exception(
                    "BAZARR %s sync engine failed for %s", engine, srt_path
                )
                self._discard_engine_output(srt_path, engine, output_path, exc)
                result.results.append(
                    SyncEngineResult(
                        engine=engine,
                        status=RESULT_FAILED,
                        output_path=str(final_engine_output_path),
                        reason=REASON_ENGINE_FAILED,
                        message=str(exc),
                    )
                )

        return result

    def _discard_engine_output(self, srt_path, engine, output_path, exc, record=True):
        """Drop whatever the engine left behind, and usually count it against it.

        Shared by every outcome that produced no usable output: none of them may
        leave a half-written file next to the subtitle. A crash and a rejection
        cost the engine a strike towards the failure threshold. A decline does
        not: the engine ran correctly and said this file is one it cannot align,
        which is routine, and quarantining it for that would skip it later even
        after the reference or the sync settings change.
        """
        if output_path.is_file():
            output_path.unlink()
        if record:
            self.failure_store.record_failure(srt_path, engine, str(exc)[:500])
