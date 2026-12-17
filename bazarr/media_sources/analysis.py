# coding=utf-8
"""Local stream analysis and the cache owned by a source item."""

import logging
import os
import pickle
from contextlib import contextmanager
from contextvars import ContextVar
from stat import S_ISREG

from app.config import settings
from compat.local_subs import _path_under_any_root
from utilities import video_analyzer
from utilities.binaries import BinaryNotFound

from . import repository
from .identity import FileStat, file_content_stamp, stored_content_stamp, unsigned
from .kinds import get_kind
from .kinds.folder import is_video_file


UNKNOWN_STREAM_COLUMNS = dict(
    ffprobe_cache=None,
    audio_language=None,
    audio_codec=None,
    video_codec=None,
    resolution=None,
)
_search_probe_failures = ContextVar("source_search_probe_failures", default=None)


@contextmanager
def source_search_probes(item_id):
    """Remember failed media probes across the sidecar reindexes of one search."""
    token = _search_probe_failures.set((item_id, set()))
    try:
        yield
    finally:
        _search_probe_failures.reset(token)


def read_metadata(blob):
    if blob is not None:
        try:
            data = pickle.loads(blob)
        except (
            AttributeError,
            ImportError,
            TypeError,
            ValueError,
            EOFError,
            pickle.UnpicklingError,
        ):
            return {}
        if isinstance(data, dict):
            return data
    return {}


def _content_stamp(stat):
    return file_content_stamp(
        FileStat(
            unsigned(stat.st_dev), unsigned(stat.st_ino), stat.st_size, stat.st_mtime_ns
        )
    )


def local_content_stamp(path):
    """Identify the video by device, inode, size and modification time."""
    stat = local_stat(path)
    return None if stat is None else _content_stamp(stat)


def indexed_local_content_stamp(item):
    """Return the current file stamp only when the saved index describes it."""
    stat = local_stat(item.path)
    if stat is None or not index_matches_file(item, stat, allow_external_only=True):
        return None
    return _content_stamp(stat)


def stamp_index(data, stamp):
    return pickle.dumps(data | {"source_file": stamp}, pickle.HIGHEST_PROTOCOL)


def _supports_stream_probe(item):
    # The shared Arr parser can resolve these pointers to URLs. Sources probe local containers only.
    return not item.path.lower().endswith(".strm")


def index_matches_file(item, stat, *, allow_external_only=False):
    """Check the stored index, requiring streams for supported files unless using the sidecar fallback."""
    if not allow_external_only and _supports_stream_probe(item):
        return bool(
            cached_metadata(item, stat).get(settings.general.embedded_subtitles_parser)
        )
    if item.ffprobe_cache is not None:
        # An external-only index can describe a replacement that the scanner has yet to admit.
        return bool(cached_metadata(item, stat))
    return _matches_admission(item, stat)


def _matches_admission(item, stat):
    admitted = stored_content_stamp(item)
    return all(
        recorded is None or recorded == actual
        for recorded, actual in zip(admitted, _content_stamp(stat))
    )


def failed_probe_values(item, stat):
    """Record the file of a new external-only listing when it differs from the admitted file."""
    stamp = _content_stamp(stat)
    if not _matches_admission(item, stat):
        return UNKNOWN_STREAM_COLUMNS | {"ffprobe_cache": stamp_index({}, stamp)}
    if read_metadata(item.ffprobe_cache).get("source_file") not in (None, stamp):
        return UNKNOWN_STREAM_COLUMNS
    return {}


def cached_metadata(item, stat):
    data = read_metadata(item.ffprobe_cache)
    return data if data.get("source_file") == _content_stamp(stat) else {}


def _probe_path(item, stamp, target):
    source = repository.get_source(item.source_id, target)
    if source is None:
        return None
    if not is_video_file(item.path):
        return None
    library = repository.get_library(item.library_id, target)
    if library is None:
        return None
    roots = repository.get_roots(item.library_id, target)
    if source.kind == "folder":
        if get_kind(source.kind).validate_library(source, library):
            return None
        # A folder library has one root, stored with the same path as its locator.
        roots = [root for root in roots if root.local_path == library.locator]
    if not roots:
        return None
    real_roots = [os.path.realpath(root.local_path) for root in roots]
    path = os.path.realpath(item.path, strict=True)
    # Pass the checked path to the parser. A resolved .strm would let it read a URL.
    if (
        not is_video_file(path)
        or path.lower().endswith(".strm")
        or not _path_under_any_root(path, real_roots)
    ):
        return None
    resolved_stat = os.stat(path)
    if not S_ISREG(resolved_stat.st_mode) or _content_stamp(resolved_stat) != stamp:
        return None
    return path


def probe_item(item, stat, *, target=None):
    """Return cached or newly parsed streams, with a blob only when a probe succeeded."""
    cached = cached_metadata(item, stat)
    parser = settings.general.embedded_subtitles_parser
    if cached.get(parser):
        return cached, None
    if not _supports_stream_probe(item):
        return cached, None
    scope = _search_probe_failures.get()
    failures = scope[1] if scope is not None and scope[0] == item.id else None
    stamp = _content_stamp(stat)
    attempt = (parser, stamp)
    if failures is not None and attempt in failures:
        return cached, None
    try:
        path = _probe_path(item, stamp, target)
        data = (
            video_analyzer.parse_video_metadata(path, stat.st_size, use_cache=False)
            if path
            else None
        )
    except PermissionError as error:
        video_analyzer.record_permission_error(item.path, error.strerror or str(error))
        logging.warning(
            "BAZARR cannot analyze source file %s: %s. Check file permissions and the user and group Bazarr+ runs as.",
            item.path,
            error.strerror or error,
        )
        data = None
    except (OSError, BinaryNotFound):
        logging.warning(
            "BAZARR could not analyze the source file %s", item.path, exc_info=True
        )
        data = None
    if not data or not data.get(parser):
        if failures is not None:
            failures.add(attempt)
        return cached, None
    return data, stamp_index(data, stamp)


def local_stat(path):
    try:
        return os.stat(path)
    except PermissionError as error:
        video_analyzer.record_permission_error(path, error.strerror or str(error))
        return None
    except OSError:
        return None


def streams(data):
    return data.get("ffprobe") or data.get("mediainfo") or {}
