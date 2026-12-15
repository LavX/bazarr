# coding=utf-8

import json
import logging
import re

from app.config import settings
from .path_case import windows_path_casefold


def validate_sports_mappings(value):
    if not isinstance(value, list) or any(
        not isinstance(pair, list)
        or len(pair) != 2
        or any(
            not isinstance(prefix, str) or not prefix.strip() or "\x00" in prefix
            for prefix in pair
        )
        for pair in value
    ):
        raise ValueError(
            "path_mappings must be a list of nonempty [remote, local] path pairs"
        )
    for side in (0, 1):
        if len({pair[side].replace("\\", "/").rstrip("/") for pair in value}) != len(
            value
        ):
            raise ValueError("path_mappings must not repeat a remote or local prefix")
    return value


def usable_sports_mappings(value, source):
    """Drop the pairs that cannot be applied, and keep the ones that can.

    The Sonarr and Radarr tables have skipped just the offending pair since
    d3204863a, and the settings page persists whatever was posted: its Add
    button appends an empty pair, so a table saved mid-edit always carries one.
    Voiding the whole table for it left every sports path unmapped with nothing
    user-visible saying so.
    """
    usable = []
    seen = ({}, {})
    for pair in value if isinstance(value, list) else []:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(
                not isinstance(prefix, str) or not prefix.strip() or "\x00" in prefix
                for prefix in pair
            )
        ):
            logging.warning(
                "BAZARR ignoring an incomplete %s Sportarr path mapping row", source
            )
            continue
        keys = tuple(pair[side].replace("\\", "/").rstrip("/") for side in (0, 1))
        if any(keys[side] in seen[side] for side in (0, 1)):
            logging.warning(
                "BAZARR ignoring a duplicated %s Sportarr path mapping prefix: %s",
                source,
                keys[0],
            )
            continue
        for side in (0, 1):
            seen[side][keys[side]] = True
        usable.append(pair)
    return usable


def global_sports_mappings():
    """The Path Mappings table on the Connections page, as [remote, local] pairs.

    Stored the same way the series and movies tables are, so save_settings
    parses it into pairs and dynaconf hands back its own list types; the copy
    keeps a caller from mutating live config.
    """
    raw = [list(pair) for pair in (settings.general.path_mappings_sports or [])]
    return usable_sports_mappings(raw, "global")


def read_sports_mappings(value, inherit=True, *, fallback=None):
    """Resolve an instance's path mappings, global first then its own override.

    ``value`` is the instance's raw ``path_mappings`` column. An instance that
    sets none inherits the global table, which is the whole point of that table
    existing; one that sets its own replaces it, for the operator running a
    second Sportarr whose media is mounted somewhere else.

    ``inherit=False`` returns only what the instance itself stores. The API
    serializer needs that: the settings UI reads a present value as "this
    instance overrides", so inheriting there would show a global mapping as an
    instance override and persist it as one on the next save.
    """
    if value:
        try:
            mappings = validate_sports_mappings(json.loads(value))
        except (TypeError, ValueError):
            raise ValueError("Invalid stored Sportarr path mappings") from None
        if mappings:
            return mappings
    if not inherit:
        return []
    return global_sports_mappings() if fallback is None else fallback


def apply_sports_mapping(path, mapping, reverse=False, *, ignore_case=False):
    if path is None:
        return None
    normalized = path.replace("\\", "/")
    source, target = (1, 0) if reverse else (0, 1)
    # Most-specific prefix wins. An interior filename substring never matches.
    for pair in sorted(
        validate_sports_mappings(mapping),
        key=lambda pair: len(pair[source]),
        reverse=True,
    ):
        prefix = pair[source].replace("\\", "/").rstrip("/")
        if ignore_case:
            # Folding can change the length, so find the boundary in the original text.
            components = prefix.count("/") + 1
            original_prefix = "/".join(normalized.split("/", components)[:components])
            matches = windows_path_casefold(original_prefix) == windows_path_casefold(
                prefix
            )
        else:
            original_prefix = normalized[: len(prefix)]
            matches = original_prefix == prefix
        if not matches:
            continue
        suffix = normalized[len(original_prefix) :]
        if not suffix.rstrip("/"):
            return pair[target]
        if suffix.startswith("/"):
            result = pair[target].rstrip("/\\") + suffix
            if pair[target].startswith("\\\\") or re.match(
                r"^[a-zA-Z]:\\", pair[target]
            ):
                return result.replace("/", "\\")
            return result
    return path


def _sports_instance_mapping(arr_instance_id):
    from app.database import database, TableArrInstances, select

    if type(arr_instance_id) is not int or arr_instance_id <= 0:
        raise ValueError("A Sportarr path owner is required")
    instance = database.execute(
        select(TableArrInstances)
        .where(
            TableArrInstances.id == arr_instance_id,
            TableArrInstances.kind == "sportarr",
            TableArrInstances.enabled == 1,
        )
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if instance is None:
        raise ValueError("Enabled Sportarr path owner not found")
    return read_sports_mappings(instance.path_mappings)


def _apply_mapping(path, mapping, reverse):
    """Apply a single [remote, local] mapping list to ``path``.

    ``reverse`` swaps the direction (local->remote). Mirrors the in-class
    path_replace* loop exactly so per-instance mappings behave identically to
    the global ones; first matching pair wins.
    """
    if path is None:
        return None
    src_index, dst_index = (1, 0) if reverse else (0, 1)
    for path_mapping in mapping:
        if len(path_mapping) < 2 or path_mapping[0] == path_mapping[1]:
            continue
        if "" in path_mapping:
            continue
        if path_mapping[src_index] in path:
            path = path.replace(path_mapping[src_index], path_mapping[dst_index])
            if path.startswith("\\\\") or re.match(r"^[a-zA-Z]:\\", path):
                path = path.replace("/", "\\")
            elif path.startswith("/"):
                path = path.replace("\\", "/")
            break
    return path


def _instance_path_mapping(arr_instance_id, media_type):
    """Return the per-instance [remote, local] mapping list for ``arr_instance_id``
    (#156), or None when the instance has no path_mappings configured.

    The arr_instances ``path_mappings`` column is a JSON blob. Two shapes are
    accepted so single-purpose and split configs both work:

      * a bare list ``[[remote, local], ...]`` applied to both series + movies;
      * an object ``{"series": [...], "movies": [...]}`` (missing key => none).

    Returns None (caller falls back to the global mapping) on a missing
    instance, empty/unset column, or malformed JSON. ``media_type`` is
    'series'/'episode' or 'movie'/'movies'.
    """
    if arr_instance_id is None:
        return None
    try:
        from app.database import database
        from arr_instances.repository import ArrInstanceRepository

        row = ArrInstanceRepository(database).get(arr_instance_id)
        return (
            read_arr_mappings(row.path_mappings, media_type)
            if row is not None
            else None
        )
    except Exception:
        logging.debug(
            "BAZARR could not load per-instance path_mappings for instance %s",
            arr_instance_id,
        )
        return None


def read_arr_mappings(value, media_type):
    """Read an existing legacy instance mapping without fetching an ORM row."""
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, dict):
        key = "movies" if media_type in ("movie", "movies") else "series"
        mapping = parsed.get(key)
    else:
        mapping = parsed
    if not isinstance(mapping, list):
        return None
    return [
        m
        for m in mapping
        if isinstance(m, (list, tuple)) and len(m) >= 2 and m[0] != m[1]
    ]


class PathMappings:
    def __init__(self):
        self.path_mapping_series = []
        self.path_mapping_movies = []

    def update(self):
        self.path_mapping_series = [
            x for x in settings.general.path_mappings if x[0] != x[1]
        ]
        self.path_mapping_movies = [
            x for x in settings.general.path_mappings_movie if x[0] != x[1]
        ]

    def path_replace_instance(self, path, arr_instance_id, media_type):
        """Path-replace ``path`` using the owning instance's per-instance
        path_mappings when configured (#156), else the global mapping.

        media_type is 'series'/'episode', 'movie'/'movies' or 'sports'. This is
        the entry point to use wherever a media row carries an arr_instance_id,
        so the per-instance path_mappings column is no longer silently ignored.

        The series and movie branches degrade to the global table when the
        owner resolves to nothing. The 'sports' branch does NOT: it has no
        global fallback to degrade to, and raises ValueError for a missing,
        disabled or wrong-kind owner and for malformed stored JSON. Callers
        that turn a lookup into an HTTP answer must therefore join to an
        enabled sportarr owner first, or handle the raise, rather than
        assuming a mapping always comes back.
        """
        if media_type == "sports":
            return apply_sports_mapping(path, _sports_instance_mapping(arr_instance_id))
        mapping = _instance_path_mapping(arr_instance_id, media_type)
        if mapping is not None:
            return _apply_mapping(path, mapping, reverse=False)
        if media_type in ("movie", "movies"):
            return self.path_replace_movie(path)
        return self.path_replace(path)

    def path_replace_reverse_instance(self, path, arr_instance_id, media_type):
        """Reverse of :meth:`path_replace_instance` (local->remote)."""
        if media_type == "sports":
            return apply_sports_mapping(
                path, _sports_instance_mapping(arr_instance_id), reverse=True
            )
        mapping = _instance_path_mapping(arr_instance_id, media_type)
        if mapping is not None:
            return _apply_mapping(path, mapping, reverse=True)
        if media_type in ("movie", "movies"):
            return self.path_replace_reverse_movie(path)
        return self.path_replace_reverse(path)

    def path_replace(self, path):
        if path is None:
            return None

        for path_mapping in self.path_mapping_series:
            if path_mapping[0] == path_mapping[1]:
                continue
            if "" in path_mapping:
                continue
            if path_mapping[0] in path:
                path = path.replace(path_mapping[0], path_mapping[1])
                if path.startswith("\\\\") or re.match(r"^[a-zA-Z]:\\", path):
                    path = path.replace("/", "\\")
                elif path.startswith("/"):
                    path = path.replace("\\", "/")
                break
        return path

    def path_replace_reverse(self, path):
        if path is None:
            return None

        for path_mapping in self.path_mapping_series:
            if path_mapping[0] == path_mapping[1]:
                continue
            if "" in path_mapping:
                continue
            if path_mapping[1] in path:
                path = path.replace(path_mapping[1], path_mapping[0])
                if path.startswith("\\\\") or re.match(r"^[a-zA-Z]:\\", path):
                    path = path.replace("/", "\\")
                elif path.startswith("/"):
                    path = path.replace("\\", "/")
                break
        return path

    def path_replace_movie(self, path):
        if path is None:
            return None

        for path_mapping in self.path_mapping_movies:
            if path_mapping[0] == path_mapping[1]:
                continue
            if "" in path_mapping:
                continue
            if path_mapping[0] in path:
                path = path.replace(path_mapping[0], path_mapping[1])
                if path.startswith("\\\\") or re.match(r"^[a-zA-Z]:\\", path):
                    path = path.replace("/", "\\")
                elif path.startswith("/"):
                    path = path.replace("\\", "/")
                break
        return path

    def path_replace_reverse_movie(self, path):
        if path is None:
            return None

        for path_mapping in self.path_mapping_movies:
            if path_mapping[0] == path_mapping[1]:
                continue
            if "" in path_mapping:
                continue
            if path_mapping[1] in path:
                path = path.replace(path_mapping[1], path_mapping[0])
                if path.startswith("\\\\") or re.match(r"^[a-zA-Z]:\\", path):
                    path = path.replace("/", "\\")
                elif path.startswith("/"):
                    path = path.replace("\\", "/")
                break
        return path


# NOTE (#156): the per-instance path_mappings column is honoured via
# path_replace_instance / path_replace_reverse_instance. Sites where the owning
# arr_instance_id (or a media row carrying it) is readily in scope now use the
# per-instance variants:
#   * api/subtitles/content.py (subtitle path, video-path fallback, re-anchor lookup)
#   * subtitles/indexer/series.py + movies.py (store_subtitles resolves the
#     owner by path once, then reverses every indexed subtitle path per-instance)
#   * subtitles/processing.py (post-lookup reversed_path / reversed_subtitles_path)
#   * subtitles/upload.py (reversed_path / reversed_subtitles_path)
#   * subtitles/tools/delete.py (pr/prr bound to the owner)
#
# A few call sites deliberately REMAIN on the GLOBAL mapping because they need
# the path to LOOK UP the owner (chicken-and-egg) or no arr_instance_id is in
# scope. These are tracked, not silently ignored:
#   * subtitles/processing.py lines ~261/~282: the path-keyed media lookups
#     (TableEpisodes/TableMovies WHERE path == path_replace_reverse(path)) run
#     BEFORE the owner is known; they must use the global mapping to resolve the
#     row, after which the per-instance reverse mapping applies (above).
#   * scheduled full-scan / wanted / mass-download read paths that operate on a
#     DB-side path and call path_replace(...) before any row context; threading
#     the owner there follows when those orchestrators carry it end-to-end.
# Prefer path_replace_instance wherever an arr_instance_id is readily available.
path_mappings = PathMappings()
