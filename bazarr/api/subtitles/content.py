# coding=utf-8

import ast
import hashlib
import logging
import os
import re
from contextlib import nullcontext
from datetime import datetime, timedelta
from media_servers.events import publication_callback

from flask import current_app, make_response, jsonify, request
from flask_restx import Resource, Namespace
from werkzeug.utils import secure_filename

from app.database import (
    TableArrInstances,
    TableEpisodes,
    TableHistory,
    TableHistoryMovie,
    TableHistorySports,
    TableMovies,
    TableShows,
    TableSportsEvents,
    TableSportsLeagues,
    database,
    select,
)
from app.event_handler import event_stream
from app.jobs_queue import jobs_queue
from languages.get_languages import language_from_alpha2
from radarr.history import history_log_movie
from sonarr.history import history_log
from subtitles.indexer.movies import store_subtitles_movie
from subtitles.indexer.series import store_subtitles
from subtitles.processing import ProcessSubtitlesResult
from subtitles.encoding import decode_subtitle_bytes
from subtitles.new_subtitle import (
    SubtitleFileExists,
    write_new_subtitle,
    apply_subtitle_chmod as _apply_subtitle_chmod,
    write_bytes_atomically as _write_bytes_atomically,
)
from subtitles.tools.subsync_engines import (
    SubtitleDestinationChanged,
    SubtitleSourceChanged,
    regular_subtitle_version,
    subtitle_mutation,
    subtitle_write_locks,
)
from utilities.helper import get_target_folder
from utilities.path_mappings import path_mappings

from ..utils import authenticate

api_ns_subtitle_content = Namespace(
    "SubtitleContent", description="Read subtitle file content"
)

MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
SYNC_STATUS_MTIME_SKEW = timedelta(seconds=1)


def _is_safe_path(path):
    """Validate that a path doesn't contain traversal sequences."""
    # Check the raw path for traversal before any normalization
    if ".." in path.split(os.sep) or ".." in path.split("/"):
        return False
    return True


# ISO-ish language tags used by Bazarr. e.g. "en", "pt-BR", "en:hi", "en:forced",
# "en:sync-ffsubsync", "en:combined-hu", "de:combined-es-zh".
# Anchored + char-class prevents `..`, slashes, or shell metachars from reaching
# the file-system probe paths downstream.
# The base-tag half is shared with download.py's bundle language filter so a
# grammar change lands in both consumers.
LANGUAGE_BASE_TAG_FRAGMENT = r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,4})?"
_LANGUAGE_CODE_RE = re.compile(
    r"^" + LANGUAGE_BASE_TAG_FRAGMENT +
    # hi|HI, not IGNORECASE: custom languages index the uppercase HI form
    # (zh:HI, zt:HI, pb:HI) and lookups keep the exact label, but a blanket
    # case-insensitive grammar would accept variants like en:FORCED that the
    # exact DB lookup misses, sending resolution down the on-disk fallback
    # whose suffix checks are case-sensitive.
    r"(:(forced|hi|HI|"
    r"sync-(ffsubsync|autosubsync|alass|lapse)|"
    r"combined-[a-z]{2}(-[a-z]{2})?"
    # \Z, not $: $ would accept a trailing newline (en%0A in the route).
    r"))*\Z"
)


def _is_valid_language_code(code):
    return isinstance(code, str) and bool(_LANGUAGE_CODE_RE.match(code))


def _language_base(code):
    return code.split(":", 1)[0]


def _language_modifiers(code):
    return code.split(":")[1:]


def _language_modifier(code):
    modifiers = _language_modifiers(code)
    return modifiers[0] if modifiers else ""


def _request_arr_instance_id():
    return request.args.get("arr_instance_id", type=int)


# ``?source=embedded`` asks the content and download routes for the track
# inside the video instead of the file on disk (embedded_source.py).
EMBEDDED_SOURCE = "embedded"


def _request_source():
    """The ``source`` argument as sent, or None when there is none."""
    source = request.args.get("source")
    return source if isinstance(source, str) and source else None


def _request_codec():
    """The codec the row showed, as the embedded track actions already send it."""
    codec = request.args.get("codec")
    return codec.strip().lower() if isinstance(codec, str) and codec.strip() else None


def _request_subtitles_path():
    """Optional indexed subtitle path for exact-file preview disambiguation."""
    raw = request.args.get("subtitles_path")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _request_stream_index():
    """The 0-based embedded subtitle stream index the row showed, or None."""
    from subtitles.indexer.entries import normalize_stream_index

    return normalize_stream_index(request.args.get("stream_index"))


def _language_non_sync_modifiers(code):
    return sorted(
        modifier.lower()
        for modifier in _language_modifiers(code)
        if not modifier.lower().startswith("sync-")
    )


def _is_sync_output_language(code):
    return any(
        modifier.lower().startswith("sync-") for modifier in _language_modifiers(code)
    )


def _is_forced_language(code):
    return any(modifier.lower() == "forced" for modifier in _language_modifiers(code))


def _is_hi_language(code):
    return any(modifier.lower() == "hi" for modifier in _language_modifiers(code))


def _sync_engine_from_language(code):
    for modifier in _language_modifiers(code):
        if modifier.startswith("sync-"):
            return modifier.removeprefix("sync-")
    return None


SUBTITLE_EXTENSIONS = {
    ".srt",
    ".ass",
    ".ssa",
    ".sub",
    ".idx",
    ".sup",
    ".vtt",
    ".dfxp",
    ".ttml",
    ".smi",
    ".mpl",
    ".txt",
}

FORMAT_MAP = {
    ".srt": "srt",
    ".ass": "ass",
    ".ssa": "ssa",
    ".vtt": "vtt",
    ".sub": "sub",
    ".dfxp": "dfxp",
    ".ttml": "ttml",
    ".smi": "smi",
    ".mpl": "mpl",
    ".txt": "txt",
}

FORMAT_TO_EXT = {v: k for k, v in FORMAT_MAP.items()}


def _subtitle_filename(video_name, suffix, ext):
    """Compose <video name>.<language suffix><ext>.

    secure_filename over the whole composed name rewrote every space in the
    video's own filename to an underscore. External subtitles are matched by
    exact basename, so the created file no longer belonged to its video: the
    indexer never saw it, and the on-disk fallback probe looked for a name that
    was not there. Only the request-derived half is sanitised; video_name comes
    off the media row, and every caller still anchors the composed path under a
    trusted directory.
    """
    return f"{video_name}.{secure_filename(f'{suffix}{ext}')}"


def new_subtitle_filename(video_path, language, hi, forced, ext):
    """The name a new subtitle file gets, the one a download would give it.

    output_paths() names it as downloads and Extract to file do: the HI
    Extension setting (hi, cc or sdh), forced before HI, and the IETF name of
    a custom language (pb is pt-BR). A code the language table does not know,
    which only a hand-written request sends, keeps <video>.<code>[.forced|.hi].
    """
    from languages import get_languages

    # The table start-up loads; a process that never loaded it knows no code.
    table = getattr(get_languages, "languages_dict", None) or []
    if any(item["code2"] == language for item in table):
        from subtitles.tools.embedded_extract import output_paths

        return os.path.basename(
            output_paths(video_path, language, hi, forced, (ext,))[0]
        )
    video_name = os.path.splitext(os.path.basename(video_path))[0]
    suffix = language + (".forced" if forced else ".hi" if hi else "")
    return _subtitle_filename(video_name, suffix, ext)


def resolve_subtitle_path(
    media_type, media_id, language_code, arr_instance_id=None, *, subtitles_path=None
):
    """Resolve a subtitle file path from a media ID and language code.

    language_code can be like "en", "hu", "en:hi", "en:forced",
    "en:sync-ffsubsync".
    Matches against the language field in the subtitles array.

    Returns (path, metadata) on success, or (message, status_code) on failure.
    Callers discriminate via isinstance(result[1], int).
    Language is NOT returned; callers have language_code in scope.
    """
    if not _is_valid_language_code(language_code):
        return "Invalid language code", 400

    if media_type == "source":
        from media_sources.subtitle_tools import SourceToolError

        try:
            source, subtitle = _resolve_source_subtitle(
                media_id,
                language_code,
                arr_instance_id,
                subtitles_path=subtitles_path,
            )
        except SourceToolError as error:
            return str(error), error.status
        return subtitle.path, _source_metadata(source)

    metadata = {}
    if media_type == "episode":
        query = select(
            TableEpisodes.id,
            TableEpisodes.series_id,
            TableEpisodes.arr_instance_id,
            TableEpisodes.subtitles,
            TableEpisodes.path,
            TableEpisodes.sonarrSeriesId,
            TableEpisodes.sonarrEpisodeId,
            TableEpisodes.title,
        ).where(TableEpisodes.sonarrEpisodeId == media_id)
        if arr_instance_id is not None:
            query = query.where(TableEpisodes.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
        if row:
            series_query = select(
                TableShows.id, TableShows.title, TableShows.sonarrSeriesId
            )
            if row.series_id:
                series_query = series_query.where(TableShows.id == row.series_id)
            else:
                series_query = series_query.where(
                    TableShows.sonarrSeriesId == row.sonarrSeriesId
                )
                if row.arr_instance_id is not None:
                    series_query = series_query.where(
                        TableShows.arr_instance_id == row.arr_instance_id
                    )
            series_row = database.execute(series_query).first()
            metadata = {
                "mediaTitle": series_row.title if series_row else None,
                "mediaId": series_row.id if series_row else row.series_id,
                "mediaUpstreamId": row.sonarrSeriesId,
                "episodeId": row.id,
                "episodeUpstreamId": row.sonarrEpisodeId,
                "arrInstanceId": row.arr_instance_id,
                "episodeTitle": row.title,
                "mediaPath": row.path,
            }
    elif media_type == "movie":
        query = select(
            TableMovies.id,
            TableMovies.arr_instance_id,
            TableMovies.subtitles,
            TableMovies.path,
            TableMovies.title,
            TableMovies.radarrId,
        ).where(TableMovies.radarrId == media_id)
        if arr_instance_id is not None:
            query = query.where(TableMovies.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
        if row:
            metadata = {
                "mediaTitle": row.title,
                "mediaId": row.id,
                "mediaUpstreamId": row.radarrId,
                "arrInstanceId": row.arr_instance_id,
                "mediaPath": row.path,
            }
    elif media_type == "sports":
        # An event is episode-shaped: the league plays the part the show does.
        # media_id is the LOCAL event id, not an upstream one, so there is no
        # cross-instance collision to disambiguate, only ownership to enforce.
        query = (
            select(
                TableSportsEvents.id,
                TableSportsEvents.league_id,
                TableSportsEvents.arr_instance_id,
                TableSportsEvents.subtitles,
                TableSportsEvents.path,
                TableSportsEvents.sportarrEventId,
                TableSportsEvents.title,
            )
            # Joined to an ENABLED sportarr owner: callers downstream map this
            # path per instance, and that mapping refuses a disabled owner by
            # raising, which surfaces as a 500 rather than a 404.
            .join(
                TableArrInstances,
                TableSportsEvents.arr_instance_id == TableArrInstances.id,
            )
            .where(
                TableSportsEvents.id == media_id,
                TableArrInstances.kind == "sportarr",
                TableArrInstances.enabled == 1,
            )
        )
        if arr_instance_id is not None:
            query = query.where(TableSportsEvents.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
        if row:
            league_row = database.execute(
                select(
                    TableSportsLeagues.id,
                    TableSportsLeagues.title,
                    TableSportsLeagues.sportarrLeagueId,
                ).where(
                    TableSportsLeagues.id == row.league_id,
                    TableSportsLeagues.arr_instance_id == row.arr_instance_id,
                )
            ).first()
            metadata = {
                "mediaTitle": league_row.title if league_row else None,
                "mediaId": league_row.id if league_row else row.league_id,
                "mediaUpstreamId": league_row.sportarrLeagueId if league_row else None,
                "episodeId": row.id,
                "episodeUpstreamId": row.sportarrEventId,
                "arrInstanceId": row.arr_instance_id,
                "episodeTitle": row.title,
                "mediaPath": row.path,
            }
    else:
        return "Invalid media type", 400

    if not row:
        return "Media not found", 404

    raw_subtitles = row.subtitles
    if not raw_subtitles:
        return "No subtitles found for this media", 404

    try:
        subtitles_list = ast.literal_eval(raw_subtitles)
    except (ValueError, SyntaxError):
        return "Failed to parse subtitles data", 500

    if not isinstance(subtitles_list, list):
        return "Invalid subtitles data", 500

    # Build a lookup dict keyed by the DB-trusted language label. Using
    # `language_code in subtitles_by_lang` is a membership-in-constant check,
    # which CodeQL's py/path-injection query recognises as a sanitizer: the
    # retrieved path value comes from the DB-populated dict, not from any
    # comparison involving the tainted key.
    def _entry_mtime(raw_path):
        # Best-effort modified time of a DB-listed subtitle, via the trusted
        # path mapping. Returns -1 when the file can't be stat'd.
        try:
            # Through the owning instance, so a second Sportarr mounting its
            # library elsewhere does not stat a path that exists here for a
            # different server's file.
            real_path = path_mappings.path_replace_instance(
                raw_path, row.arr_instance_id, media_type
            )
            return os.path.getmtime(real_path)
        except OSError:
            return -1.0

    subtitles_by_lang = {}
    indexed_by_path = {}
    for item in subtitles_list:
        if not (
            isinstance(item, list)
            and len(item) >= 2
            and isinstance(item[1], str)
            and len(item[1]) > 0
        ):
            continue
        lang, sub_path = item[0], item[1]
        indexed_by_path[sub_path] = sub_path
        mapped_path = path_mappings.path_replace_instance(
            sub_path, row.arr_instance_id, media_type
        )
        if mapped_path:
            indexed_by_path[mapped_path] = sub_path
        existing = subtitles_by_lang.get(lang)
        if existing is None:
            subtitles_by_lang[lang] = sub_path
        elif existing != sub_path:
            # A combined output can be indexed more than once for the same
            # language when a stale file in another format lingers (e.g. a
            # positioned `.ass` left next to the current `.srt` after a format
            # change, before the combine cleanup runs). Keep the most recently
            # written file, which is the current output, rather than guessing by
            # extension.
            if _entry_mtime(sub_path) > _entry_mtime(existing):
                subtitles_by_lang[lang] = sub_path
    entry = None
    if subtitles_path:
        if subtitles_path not in indexed_by_path:
            return "Subtitle path is not indexed for this media", 403
        entry = (language_code, indexed_by_path[subtitles_path])
    elif language_code in subtitles_by_lang:
        entry = (language_code, subtitles_by_lang[language_code])

    if entry is not None:
        subtitle_path = entry[1]

        # Apply the OWNING instance's per-instance path_mappings when configured
        # (#156); falls back to the global mapping when the instance has none.
        subtitle_path = path_mappings.path_replace_instance(
            subtitle_path, row.arr_instance_id, media_type
        )
    else:
        # Language not in DB (not in the media's language profile, or indexer
        # hasn't run yet). Try to find the file on disk by constructing the
        # expected path from the video filename.
        video_path = path_mappings.path_replace_instance(
            row.path, row.arr_instance_id, media_type
        )

        video_name = os.path.splitext(os.path.basename(video_path))[0]
        video_dir = os.path.dirname(video_path)
        video_dir_real = os.path.realpath(video_dir)

        # Try common subtitle extensions. Use the CodeQL-canonical path-anchor
        # pattern inline (normpath(join(base, name)) + startswith(base + sep))
        # so the taint tracker sees the guard on the same branch as the sink.
        found = False
        lang_base = language_code.split(":")[0]  # "en:hi" -> "en"
        suffix = lang_base
        # Combined-output files use a distinct suffix scheme:
        # <basename>.<primary>.combined-<sec>[-<ter>].<ext>
        # Pick that path before the hi/forced suffixes so we generate the
        # right filename.
        # Modifiers compare lowercased: the grammar accepts the indexed
        # uppercase HI form (pb:HI), while on-disk suffixes are lowercase.
        modifiers_lower = [m.lower() for m in language_code.split(":")[1:]]
        combined_mod = next(
            (m for m in modifiers_lower if m.startswith("combined-")),
            None,
        )
        if combined_mod:
            suffix = f"{lang_base}.{combined_mod}"
        elif "hi" in modifiers_lower:
            suffix += ".hi"
        elif "forced" in modifiers_lower:
            suffix += ".forced"

        for ext in [".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi", ".mpl", ".txt"]:
            filename = _subtitle_filename(video_name, suffix, ext)
            candidate = os.path.normpath(os.path.join(video_dir_real, filename))
            if not (
                candidate == video_dir_real
                or candidate.startswith(video_dir_real + os.sep)
            ):
                continue
            if os.path.isfile(candidate):
                subtitle_path = candidate
                found = True
                break

        # Also check get_target_folder in case subtitles are in a subfolder
        if not found:
            target_folder = get_target_folder(video_path)
            if target_folder and target_folder != video_dir:
                target_folder_real = os.path.realpath(target_folder)
                for ext in [
                    ".srt",
                    ".ass",
                    ".ssa",
                    ".vtt",
                    ".sub",
                    ".smi",
                    ".mpl",
                    ".txt",
                ]:
                    filename = _subtitle_filename(video_name, suffix, ext)
                    candidate = os.path.normpath(
                        os.path.join(target_folder_real, filename)
                    )
                    if not (
                        candidate == target_folder_real
                        or candidate.startswith(target_folder_real + os.sep)
                    ):
                        continue
                    if os.path.isfile(candidate):
                        subtitle_path = candidate
                        found = True
                        break

        if not found:
            # Error string must NOT interpolate language_code: CodeQL unions
            # taint state across all return branches of this function, so any
            # tainted f-string here poisons the tuple at position 0 and
            # downstream unpacks (subtitle_path = result[0]) inherit taint
            # even though the success branch sources safe_path from dict.get.
            return "No subtitle found for requested language", 404

    if not _is_safe_path(subtitle_path):
        return "Invalid subtitle path", 400

    # Re-anchor the resolved path using a FRESH DB fetch keyed only by the
    # untainted int media_id. CodeQL's py/path-injection model sees the final
    # `safe_path` as derived from trusted DB data (int PK + row.path column),
    # with the startswith barrier on the same branch as the downstream sink.
    #
    # The dict lookup on `SUBTITLE_INDEX.get(subtitle_basename)` is the key
    # sanitizer: dict.get() with a tainted key yields a value sourced from the
    # dict population, so the return value is not flagged as user-controlled.
    subtitle_basename = os.path.basename(os.path.normpath(subtitle_path))
    if media_type == "episode":
        query = select(TableEpisodes.path, TableEpisodes.arr_instance_id).where(
            TableEpisodes.sonarrEpisodeId == media_id
        )
        if arr_instance_id is not None:
            query = query.where(TableEpisodes.arr_instance_id == arr_instance_id)
        fresh_row = database.execute(query).first()
        if not fresh_row:
            return "Media not found", 404
        trusted_media_path = path_mappings.path_replace_instance(
            fresh_row.path, fresh_row.arr_instance_id, "episode"
        )
    elif media_type == "sports":
        query = select(TableSportsEvents.path, TableSportsEvents.arr_instance_id).where(
            TableSportsEvents.id == media_id
        )
        if arr_instance_id is not None:
            query = query.where(TableSportsEvents.arr_instance_id == arr_instance_id)
        fresh_row = database.execute(query).first()
        if not fresh_row:
            return "Media not found", 404
        trusted_media_path = path_mappings.path_replace_instance(
            fresh_row.path, fresh_row.arr_instance_id, "sports"
        )
    else:
        query = select(TableMovies.path, TableMovies.arr_instance_id).where(
            TableMovies.radarrId == media_id
        )
        if arr_instance_id is not None:
            query = query.where(TableMovies.arr_instance_id == arr_instance_id)
        fresh_row = database.execute(query).first()
        if not fresh_row:
            return "Media not found", 404
        trusted_media_path = path_mappings.path_replace_instance(
            fresh_row.path, fresh_row.arr_instance_id, "movie"
        )

    trusted_media_dir = os.path.realpath(os.path.dirname(trusted_media_path))
    trusted_target_dir = get_target_folder(trusted_media_path)
    trusted_target_dir = (
        os.path.realpath(trusted_target_dir) if trusted_target_dir else None
    )

    # Build a dict of allowed full paths keyed by basename. Dict.get returns a
    # value sourced from trusted data (filesystem walk of DB-derived dirs).
    # The directory the resolved subtitle is in goes first: with a subtitle
    # folder configured, a stale file of the same name beside the video would
    # otherwise stand in for the one the lookup above selected.
    roots = (trusted_media_dir, trusted_target_dir)
    if (
        trusted_target_dir
        and os.path.realpath(os.path.dirname(subtitle_path)) == trusted_target_dir
    ):
        roots = (trusted_target_dir, trusted_media_dir)
    subtitle_index: dict[str, str] = {}
    for root in roots:
        if root and os.path.isdir(root):
            try:
                for name in os.listdir(root):
                    full = os.path.realpath(os.path.join(root, name))
                    if os.path.isfile(full) and (
                        full == root or full.startswith(root + os.sep)
                    ):
                        subtitle_index.setdefault(name, full)
            except OSError:
                continue

    safe_path = subtitle_index.get(subtitle_basename)
    if safe_path is None:
        return "Subtitle file not found on disk", 404

    # CodeQL-recognized py/path-injection sanitizer: realpath + commonpath.
    # The query's own documented autofix uses precisely this pattern.
    # startswith(base + os.sep) is NOT modeled as a sanitizer by the
    # py/path-injection query, but os.path.commonpath([path, base]) is.
    # Building the barrier at the final return site gives the caller a value
    # that CodeQL's dataflow treats as cleared, so the downstream sinks
    # (os.stat in generate_etag, tempfile.mkstemp(dir=), os.replace, os.chmod)
    # no longer inherit taint from the language_code URL param.
    resolved_subtitle_path = os.path.realpath(safe_path)
    # Accept the resolved path if it lives under the media directory OR the
    # configured (absolute/relative) subtitle folder. Both are trusted dirs
    # derived from the int media id, and combined/synced outputs are written to
    # the subtitle folder when subfolder mode is enabled. Each os.path.commonpath
    # comparison is the CodeQL-recognized py/path-injection sanitizer; gating the
    # sink on one of them passing keeps the downstream value cleared.
    try:
        common_media = os.path.commonpath([resolved_subtitle_path, trusted_media_dir])
    except ValueError:
        # Mixed drives on Windows or empty paths.
        return "Invalid subtitle path", 400
    media_ok = common_media == trusted_media_dir
    target_ok = False
    if trusted_target_dir:
        try:
            common_target = os.path.commonpath(
                [resolved_subtitle_path, trusted_target_dir]
            )
        except ValueError:
            common_target = None
        target_ok = common_target == trusted_target_dir
    # When no subtitle folder is configured (the default), trusted_target_dir is
    # None and target_ok stays False, so the media check is NOT neutralized by a
    # None==None comparison. A path under neither trusted dir is still rejected.
    if not (media_ok or target_ok):
        return "Resolved subtitle path outside media directory", 400

    ext = os.path.splitext(resolved_subtitle_path)[1].lower()
    if ext not in SUBTITLE_EXTENSIONS:
        return "File does not have a recognized subtitle extension", 400

    if not os.path.isfile(resolved_subtitle_path):
        return "Subtitle file not found on disk", 404

    # Return only path + metadata. Callers have language_code in scope; do
    # NOT include it in the returned tuple because CodeQL's py/path-injection
    # taint tracker unions taint across all tuple elements, a tainted
    # `language` in position 1 poisons position 0 (subtitle_path) on unpack
    # even when the path itself passed the commonpath barrier above.
    return resolved_subtitle_path, metadata


def _resolve_source_subtitle(
    item_id, language, arr_instance_id=None, *, subtitles_path=None
):
    from media_sources.subtitle_tools import SourceToolError, indexed_sidecar, tool_item

    if not _is_valid_language_code(language):
        raise SourceToolError("Invalid language code", 400)
    source, item = tool_item(item_id, arr_instance_id)
    if subtitles_path:
        return source, indexed_sidecar(source, item, path=subtitles_path)
    return source, indexed_sidecar(source, item, language=language)


def _source_metadata(source):
    return {
        "mediaTitle": source.group_title or source.title,
        "mediaId": source.item_id,
        "episodeId": source.item_id if source.group_id is not None else None,
        "episodeTitle": source.title if source.group_id is not None else None,
        "mediaPath": source.path,
        "sourceKind": source.kind,
        "arrInstanceId": None,
    }


def _source_etag(source, video_stamp, version):
    identity = (
        source.item_id,
        source.created_at,
        source.source_id,
        source.source_created_at,
        source.library_id,
        source.kind,
        source.path,
        video_stamp,
        version,
    )
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def _matches_source_etag(if_match, etag):
    # The editor sends a bare tag. Other clients can send the quoted GET ETag.
    if if_match in (etag, f'"{etag}"'):
        return True
    # Flask-Compress 1.25 appends the configured gzip coding to strong GET ETags.
    if current_app.config.get("COMPRESS_ALGORITHM") == "gzip":
        gzip_etag = f"{etag}:gzip"
        return if_match in (gzip_etag, f'"{gzip_etag}"')
    return False


def read_subtitle_file(path):
    """Read a subtitle file and detect its encoding.

    Returns (content_str, encoding) on success.
    Raises ValueError if the file exceeds MAX_FILE_SIZE or path is unsafe.
    """
    if not _is_safe_path(path):
        raise ValueError("Invalid subtitle path")

    file_size = os.path.getsize(path)
    if file_size > MAX_FILE_SIZE:
        raise ValueError(
            f"Subtitle file too large ({file_size} bytes, max {MAX_FILE_SIZE})"
        )

    with open(path, "rb") as f:
        return decode_subtitle_bytes(f.read())


def detect_subtitle_format(path):
    """Map a subtitle file extension to a format string."""
    ext = os.path.splitext(path)[1].lower()
    return FORMAT_MAP.get(ext, "unknown")


def generate_etag(path):
    """Generate an ETag from file mtime and size."""
    stat = os.stat(path)
    tag_input = f"{stat.st_mtime_ns}:{stat.st_size}"
    return hashlib.sha256(tag_input.encode()).hexdigest()


def _refresh_media_subtitles(media_type, media_id, metadata):
    media_path = metadata.get("mediaPath", "")
    # Use the owning instance's per-instance path_mappings when configured
    # (#156). The instance id is stored in metadata['arrInstanceId'] by both
    # resolve_subtitle_path and _get_media_metadata; falls back to global when
    # None (default/single-instance setup).
    arr_instance_id = metadata.get("arrInstanceId")
    if media_type == "episode" and media_path:
        store_subtitles(
            media_path,
            path_mappings.path_replace_instance(media_path, arr_instance_id, "episode"),
            use_cache=False,
            arr_instance_id=arr_instance_id,
        )
        event_stream(type="series", payload=metadata.get("mediaId"))
        event_stream(type="episode", payload=metadata.get("episodeId", media_id))
    elif media_type == "movie" and media_path:
        store_subtitles_movie(
            media_path,
            path_mappings.path_replace_instance(media_path, arr_instance_id, "movie"),
            use_cache=False,
            arr_instance_id=arr_instance_id,
        )
        event_stream(type="movie", payload=metadata.get("mediaId", media_id))
    elif media_type == "sports":
        # The sports indexer takes the event id and re-reads the row itself,
        # rather than a pair of paths, so there is no media_path to require.
        from subtitles.indexer.sports import store_subtitles_sports

        store_subtitles_sports(metadata.get("episodeId", media_id), arr_instance_id)
        event_stream(
            type="sports", action="update", payload=metadata.get("episodeId", media_id)
        )


def _history_paths_for_local_subtitle(media_type, subtitle_path, arr_instance_id=None):
    """The forms a local subtitle path can have in the history.

    Rows are stored through the owning instance's path mapping. Older rows were
    stored through the global one, so both forms are returned, the instance's
    first, and the two are the same when the instance has no mapping of its own.
    """
    forms = [
        path_mappings.path_replace_reverse_instance(
            subtitle_path, arr_instance_id, media_type
        )
    ]
    if media_type != "sports":
        global_form = (
            path_mappings.path_replace_reverse
            if media_type == "episode"
            else path_mappings.path_replace_reverse_movie
        )(subtitle_path)
        if global_form not in forms:
            forms.append(global_form)
    return forms


def _latest_sync_history_for_path(
    media_type, media_id, subtitle_path, arr_instance_id=None
):
    if media_type == "source":
        from media_sources.db import handle
        from media_sources.repository import History
        from media_sources.subtitle_tools import SOURCE_SUBTITLE_EDITED_ACTION

        history = History.c
        edit = History.alias("source_subtitle_edit").c
        edited_after_sync = (
            select(edit.id)
            .where(
                edit.item_id == history.item_id,
                edit.subtitles_path == history.subtitles_path,
                edit.action == SOURCE_SUBTITLE_EDITED_ACTION,
                (edit.timestamp > history.timestamp)
                | ((edit.timestamp == history.timestamp) & (edit.id > history.id)),
            )
            .exists()
        )
        return (
            handle()
            .execute(
                select(history.timestamp, edited_after_sync.label("edited_after_sync"))
                .where(
                    history.item_id == media_id,
                    history.action == 5,
                    history.subtitles_path == subtitle_path,
                )
                .order_by(history.timestamp.desc(), history.id.desc())
                .limit(1)
            )
            .first()
        )
    history_paths = _history_paths_for_local_subtitle(
        media_type, subtitle_path, arr_instance_id
    )
    if media_type == "sports":
        query = (
            select(TableHistorySports.timestamp)
            .where(TableHistorySports.event_id == media_id)
            .where(TableHistorySports.action == 5)
            .where(TableHistorySports.subtitles_path.in_(history_paths))
            .order_by(TableHistorySports.timestamp.desc())
            .limit(1)
        )
        if arr_instance_id is not None:
            query = query.where(TableHistorySports.arr_instance_id == arr_instance_id)
        return database.execute(query).first()
    if media_type == "episode":
        query = (
            select(TableHistory.timestamp)
            .where(TableHistory.sonarrEpisodeId == media_id)
            .where(TableHistory.action == 5)
            .where(TableHistory.subtitles_path.in_(history_paths))
            .order_by(TableHistory.timestamp.desc())
            .limit(1)
        )
        if arr_instance_id is not None:
            query = query.where(TableHistory.arr_instance_id == arr_instance_id)
        return database.execute(query).first()
    if media_type == "movie":
        query = (
            select(TableHistoryMovie.timestamp)
            .where(TableHistoryMovie.radarrId == media_id)
            .where(TableHistoryMovie.action == 5)
            .where(TableHistoryMovie.subtitles_path.in_(history_paths))
            .order_by(TableHistoryMovie.timestamp.desc())
            .limit(1)
        )
        if arr_instance_id is not None:
            query = query.where(TableHistoryMovie.arr_instance_id == arr_instance_id)
        return database.execute(query).first()
    return None


def _normalized_subtitle_path(path):
    return os.path.normcase(os.path.abspath(path))


def _job_targets_subtitle(job, subtitle_path):
    target_path = _normalized_subtitle_path(subtitle_path)
    kwargs = getattr(job, "kwargs", {}) or {}
    job_srt_path = kwargs.get("srt_path")
    if job_srt_path and _normalized_subtitle_path(job_srt_path) == target_path:
        return True

    job_name = getattr(job, "job_name", "") or ""
    return subtitle_path in job_name and "sync" in job_name.lower()


def _active_sync_job_for_path(subtitle_path):
    for queue in (jobs_queue.jobs_running_queue, jobs_queue.jobs_pending_queue):
        for job in list(queue):
            if _job_targets_subtitle(job, subtitle_path):
                status = getattr(job, "status", None)
                if status in ("pending", "running"):
                    return {
                        "job_id": getattr(job, "job_id", None),
                        "status": status,
                    }
    return None


def get_subtitle_sync_status(media_type, media_id, language_code, arr_instance_id=None):
    result = resolve_subtitle_path(
        media_type, media_id, language_code, arr_instance_id=arr_instance_id
    )
    if isinstance(result[1], int):
        return result[0], result[1]

    subtitle_path, metadata = result
    try:
        stat = os.stat(subtitle_path)
    except FileNotFoundError:
        return "Subtitle file or directory not found", 404

    latest_sync = _latest_sync_history_for_path(
        media_type,
        media_id,
        subtitle_path,
        # The row's own owner when the caller did not name one. Sports path
        # mappings are per instance, so reversing the path without an owner is
        # not merely unscoped, it cannot be done at all.
        arr_instance_id=arr_instance_id or metadata.get("arrInstanceId"),
    )
    last_sync_timestamp = latest_sync.timestamp if latest_sync else None
    last_modified = datetime.fromtimestamp(stat.st_mtime)
    edited_after_sync = bool(
        last_sync_timestamp
        and last_modified > last_sync_timestamp + SYNC_STATUS_MTIME_SKEW
    )
    if media_type == "source" and latest_sync:
        edited_after_sync = edited_after_sync or latest_sync.edited_after_sync
    active_job = _active_sync_job_for_path(subtitle_path)

    return {
        "synced": bool(last_sync_timestamp),
        "confirmed": bool(last_sync_timestamp)
        and not edited_after_sync
        and not active_job,
        "editedAfterSync": edited_after_sync,
        "lastModified": stat.st_mtime,
        "lastSyncTimestamp": last_sync_timestamp.isoformat()
        if last_sync_timestamp
        else None,
        "jobStatus": active_job["status"] if active_job else None,
        "jobId": active_job["job_id"] if active_job else None,
    }, 200


def _log_promoted_sync_history(
    media_type, media_id, target_language, source_language, target_path, metadata
):
    media_path = metadata.get("mediaPath")
    if not media_path:
        return

    engine = _sync_engine_from_language(source_language) or "sync engine"
    try:
        language_name = language_from_alpha2(
            _language_base(target_language)
        ) or _language_base(target_language)
    except Exception:
        language_name = _language_base(target_language)
    message = (
        f"{language_name} subtitles synchronization using {engine} "
        f"(promoted) was confirmed by user selection."
    )

    if media_type == "episode":
        result = ProcessSubtitlesResult(
            message=message,
            reversed_path=path_mappings.path_replace_reverse(media_path),
            downloaded_language_code2=_language_base(target_language),
            downloaded_provider=None,
            score=None,
            forced=_is_forced_language(target_language),
            subtitle_id=None,
            reversed_subtitles_path=path_mappings.path_replace_reverse(target_path),
            hearing_impaired=_is_hi_language(target_language),
        )
        history_log(
            action=5,
            sonarr_series_id=metadata.get("mediaUpstreamId"),
            sonarr_episode_id=metadata.get("episodeUpstreamId", media_id),
            result=result,
            arr_instance_id=metadata.get("arrInstanceId"),
        )
    elif media_type == "movie":
        result = ProcessSubtitlesResult(
            message=message,
            reversed_path=path_mappings.path_replace_reverse_movie(media_path),
            downloaded_language_code2=_language_base(target_language),
            downloaded_provider=None,
            score=None,
            forced=_is_forced_language(target_language),
            subtitle_id=None,
            reversed_subtitles_path=path_mappings.path_replace_reverse_movie(
                target_path
            ),
            hearing_impaired=_is_hi_language(target_language),
        )
        history_log_movie(
            action=5,
            radarr_id=metadata.get("mediaUpstreamId", media_id),
            result=result,
            arr_instance_id=metadata.get("arrInstanceId"),
        )
    elif media_type == "sports":
        from sportarr.history import sports_history_log

        arr_instance_id = metadata.get("arrInstanceId")
        result = ProcessSubtitlesResult(
            message=message,
            reversed_path=path_mappings.path_replace_reverse_instance(
                media_path, arr_instance_id, "sports"
            ),
            downloaded_language_code2=_language_base(target_language),
            downloaded_provider=None,
            score=None,
            forced=_is_forced_language(target_language),
            subtitle_id=None,
            reversed_subtitles_path=path_mappings.path_replace_reverse_instance(
                target_path, arr_instance_id, "sports"
            ),
            hearing_impaired=_is_hi_language(target_language),
        )
        # The event id, not an upstream one: sports history is keyed on the
        # local row the way every other sports table is.
        sports_history_log(
            5, metadata.get("episodeId", media_id), arr_instance_id, result
        )


def _get_media_metadata(media_type, media_id, arr_instance_id=None):
    """Get media metadata without requiring a subtitle to exist."""
    if media_type == "episode":
        query = select(
            TableEpisodes.id,
            TableEpisodes.series_id,
            TableEpisodes.arr_instance_id,
            TableEpisodes.path,
            TableEpisodes.sonarrSeriesId,
            TableEpisodes.sonarrEpisodeId,
            TableEpisodes.title,
        ).where(TableEpisodes.sonarrEpisodeId == media_id)
        if arr_instance_id is not None:
            query = query.where(TableEpisodes.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
        if row:
            # Mirror resolve_subtitle_path's fallback (#156): when the local
            # series_id link is NULL (transient pre-INC4 row), look the show up
            # by its upstream sonarrSeriesId scoped to the owning instance, so a
            # NULL series_id no longer drops mediaTitle/mediaId.
            series_query = select(TableShows.id, TableShows.title)
            if row.series_id:
                series_query = series_query.where(TableShows.id == row.series_id)
            else:
                series_query = series_query.where(
                    TableShows.sonarrSeriesId == row.sonarrSeriesId
                )
                if row.arr_instance_id is not None:
                    series_query = series_query.where(
                        TableShows.arr_instance_id == row.arr_instance_id
                    )
            series_row = database.execute(series_query).first()
            return {
                "mediaTitle": series_row.title if series_row else None,
                "mediaId": series_row.id if series_row else row.series_id,
                "mediaUpstreamId": row.sonarrSeriesId,
                "episodeId": row.id,
                "episodeUpstreamId": row.sonarrEpisodeId,
                "arrInstanceId": row.arr_instance_id,
                "episodeTitle": row.title,
            }
    elif media_type == "movie":
        query = select(
            TableMovies.id,
            TableMovies.arr_instance_id,
            TableMovies.title,
            TableMovies.radarrId,
        ).where(TableMovies.radarrId == media_id)
        if arr_instance_id is not None:
            query = query.where(TableMovies.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
        if row:
            return {
                "mediaTitle": row.title,
                "mediaId": row.id,
                "mediaUpstreamId": row.radarrId,
                "arrInstanceId": row.arr_instance_id,
            }
    elif media_type == "sports":
        query = (
            select(
                TableSportsEvents.id,
                TableSportsEvents.league_id,
                TableSportsEvents.arr_instance_id,
                TableSportsEvents.path,
                TableSportsEvents.sportarrEventId,
                TableSportsEvents.title,
            )
            # Joined to an ENABLED sportarr owner, the same gate
            # resolve_subtitle_path enforces. Without it this answered 200 with
            # the league title, the event title and the raw Sportarr-side path
            # for an event whose instance is disabled, past the gate every
            # other sports endpoint applies, and the follow-up create then 404d.
            .join(
                TableArrInstances,
                TableSportsEvents.arr_instance_id == TableArrInstances.id,
            )
            .where(
                TableSportsEvents.id == media_id,
                TableArrInstances.kind == "sportarr",
                TableArrInstances.enabled == 1,
            )
        )
        if arr_instance_id is not None:
            query = query.where(TableSportsEvents.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
        if row:
            league_row = database.execute(
                select(
                    TableSportsLeagues.id,
                    TableSportsLeagues.title,
                    TableSportsLeagues.sportarrLeagueId,
                ).where(
                    TableSportsLeagues.id == row.league_id,
                    TableSportsLeagues.arr_instance_id == row.arr_instance_id,
                )
            ).first()
            return {
                "mediaTitle": league_row.title if league_row else None,
                "mediaId": league_row.id if league_row else row.league_id,
                "mediaUpstreamId": league_row.sportarrLeagueId if league_row else None,
                "episodeId": row.id,
                "episodeUpstreamId": row.sportarrEventId,
                "arrInstanceId": row.arr_instance_id,
                "episodeTitle": row.title,
                "mediaPath": row.path,
            }
    return None


def _get_subtitle_content(media_type, media_id, language_code, arr_instance_id=None):
    """Shared handler for subtitle content."""
    requested_path = _request_subtitles_path()
    if media_type == "source":
        if _request_source() is not None:
            return "Source items support external subtitle content only", 400
        return _get_source_subtitle_content(
            media_id, language_code, arr_instance_id, subtitles_path=requested_path
        )
    source = _request_source()
    if source is not None:
        if source != EMBEDDED_SOURCE:
            return "Unknown subtitle source", 400
        # Imported here: embedded_source builds on this module's helpers.
        from .embedded_source import get_embedded_content

        return get_embedded_content(
            media_type,
            media_id,
            language_code,
            arr_instance_id,
            codec=_request_codec(),
            stream_index=_request_stream_index(),
        )
    result = resolve_subtitle_path(
        media_type,
        media_id,
        language_code,
        arr_instance_id=arr_instance_id,
        subtitles_path=requested_path,
    )

    # Error tuple: subtitle not found for this language
    if isinstance(result[1], int):
        # For 404 (subtitle doesn't exist), still return media metadata so the editor
        # can show the media title and start in create-new mode
        if result[1] == 404:
            metadata = _get_media_metadata(
                media_type, media_id, arr_instance_id=arr_instance_id
            )
            if metadata:
                response_data = {
                    "exists": False,
                    "content": "",
                    "encoding": "utf-8",
                    "format": "srt",
                    "language": language_code,
                    "size": 0,
                    "lastModified": 0,
                }
                response_data.update(metadata)
                return make_response(jsonify(response_data))
        return result[0], result[1]

    subtitle_path, metadata = result

    etag = generate_etag(subtitle_path)

    # ETag-based caching
    if_none_match = request.headers.get("If-None-Match")
    if if_none_match and if_none_match.strip('"') == etag:
        return "", 304

    try:
        content, encoding = read_subtitle_file(subtitle_path)
    except ValueError as e:
        return str(e), 413

    stat = os.stat(subtitle_path)
    fmt = detect_subtitle_format(subtitle_path)

    response_data = {
        "content": content,
        "encoding": encoding,
        "format": fmt,
        "language": language_code,
        "size": stat.st_size,
        "lastModified": stat.st_mtime,
    }
    response_data.update(metadata)

    response = make_response(jsonify(response_data))

    response.headers["ETag"] = f'"{etag}"'
    response.headers["X-Content-Type-Options"] = "nosniff"

    return response


def _get_source_subtitle_content(
    item_id, language, arr_instance_id, *, subtitles_path=None
):
    from media_sources.subtitle_tools import SourceSubtitleTool, SourceToolError

    try:
        source, subtitle = _resolve_source_subtitle(
            item_id, language, arr_instance_id, subtitles_path=subtitles_path
        )
        operation = SourceSubtitleTool.capture(source, subtitle)
        raw = subtitle.read(max_bytes=MAX_FILE_SIZE + 1)
    except SourceToolError as error:
        return str(error), error.status
    except (OSError, SubtitleSourceChanged):
        return "The source subtitle changed while it was being opened", 409
    if len(raw) > MAX_FILE_SIZE:
        return f"Subtitle file too large (max {MAX_FILE_SIZE} bytes)", 413
    etag = _source_etag(source, operation.video_stamp, subtitle.version)
    if request.headers.get("If-None-Match", "").strip('"') == etag:
        return "", 304
    try:
        content, encoding = decode_subtitle_bytes(raw)
    except UnicodeDecodeError:
        return "Invalid subtitle encoding", 422
    response = make_response(
        jsonify(
            {
                **_source_metadata(source),
                "content": content,
                "encoding": encoding,
                "format": detect_subtitle_format(subtitle.path),
                "language": language,
                "size": len(raw),
                "lastModified": subtitle.version[3] / 1_000_000_000,
            }
        )
    )
    response.headers["ETag"] = f'"{etag}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _save_subtitle_content(media_type, media_id, language_code, arr_instance_id=None):
    """Pin source and Sports identity before editing a subtitle."""
    requested_path = _request_subtitles_path()
    if media_type == "source":
        from media_sources.subtitle_tools import SourceSubtitleTool, SourceToolError

        if _request_source() is not None:
            return "Source items support external subtitle content only", 400
        try:
            source, subtitle = _resolve_source_subtitle(
                media_id,
                language_code,
                arr_instance_id,
                subtitles_path=requested_path,
            )
            operation = SourceSubtitleTool.capture(source, subtitle)
        except SourceToolError as error:
            return str(error), error.status
        return _save_subtitle_content_guarded(
            media_type,
            media_id,
            language_code,
            source_tool=operation,
            subtitles_path=requested_path,
        )
    if media_type != "sports":
        return _save_subtitle_content_guarded(
            media_type,
            media_id,
            language_code,
            arr_instance_id,
            subtitles_path=requested_path,
        )

    from sportarr.errors import SportsNotFound
    from sportarr.subtitles import sports_manual_operation

    if not _is_valid_language_code(language_code):
        return "Invalid language code", 400

    try:
        with sports_manual_operation(media_id, arr_instance_id) as operation:
            try:
                return _save_subtitle_content_guarded(
                    media_type,
                    media_id,
                    language_code,
                    operation[0].arr_instance_id,
                    sports_operation=operation,
                    subtitles_path=requested_path,
                )
            except (ValueError, FileNotFoundError) as exc:
                # The event existed when the edit began. Losing it or its
                # signature during this request is a publication conflict.
                return str(exc), 409
    except SportsNotFound:
        return "Media not found", 404
    except FileNotFoundError:
        return "Sports video file not found", 404
    except ValueError as exc:
        return str(exc), 409


def _save_subtitle_content_guarded(
    media_type,
    media_id,
    language_code,
    arr_instance_id=None,
    sports_operation=None,
    source_tool=None,
    subtitles_path=None,
):
    """Shared editor write with an owned publication boundary where available."""
    if source_tool is not None:
        subtitle_path, metadata = (
            source_tool.sidecar.path,
            _source_metadata(source_tool.source),
        )
    else:
        result = resolve_subtitle_path(
            media_type,
            media_id,
            language_code,
            arr_instance_id=arr_instance_id,
            subtitles_path=subtitles_path,
        )
        if isinstance(result[1], int):
            return result[0], result[1]
        subtitle_path, metadata = result

    data = request.get_json()
    if not data or "content" not in data:
        return 'Request body must include "content" field', 400

    content = data["content"]
    encoding = data.get("encoding", "utf-8")

    if not isinstance(content, str):
        return '"content" must be a string', 400

    try:
        encoded = content.encode(encoding)
    except (UnicodeEncodeError, LookupError) as e:
        return f'Failed to encode content with encoding "{encoding}": {e}', 400

    if len(encoded) > MAX_FILE_SIZE:
        return f"Content too large ({len(encoded)} bytes, max {MAX_FILE_SIZE})", 413

    if source_tool is not None:
        return _save_source_subtitle(source_tool, encoded)

    video_path = (
        sports_operation[3]
        if sports_operation is not None
        else path_mappings.path_replace_instance(
            metadata["mediaPath"],
            metadata.get("arrInstanceId", arr_instance_id),
            media_type,
        )
    )
    try:
        with subtitle_write_locks(video_path, subtitle_path):
            if not os.path.isfile(subtitle_path):
                return "Subtitle file or directory not found", 404
            if_match = request.headers.get("If-Match")
            if if_match and if_match.strip('"') != generate_etag(subtitle_path):
                return "Subtitle file has been modified since last read", 412
            with subtitle_mutation(video_path, subtitle_path):
                with (
                    sports_operation[2](output_path=subtitle_path)
                    if sports_operation is not None
                    else nullcontext()
                ):
                    _write_bytes_atomically(subtitle_path, encoded)
                    publication_callback(
                        media_type, video_path, "edit", metadata.get("arrInstanceId")
                    )(subtitle_path)
                    _apply_subtitle_chmod(subtitle_path)
            new_etag = generate_etag(subtitle_path)
    except FileNotFoundError:
        if sports_operation is not None:
            return "Sports file changed. Please try again.", 409
        return "Subtitle file or directory not found", 404
    except PermissionError:
        return "Permission denied when writing subtitle file", 409
    except OSError as e:
        if e.errno == 28:  # ENOSPC
            return "No space left on device", 507
        raise

    # Best effort: the bytes are on disk and published. A reindex that cannot
    # run (the sports indexer raises a bare OSError on a probe failure or its
    # analysis timeout) must not answer 500 for a write that succeeded, or the
    # retry would come back 409 against the file this request just created.
    try:
        _refresh_media_subtitles(media_type, media_id, metadata)
    except Exception:
        logging.exception(
            "BAZARR could not reindex %s %s after writing its subtitle",
            media_type,
            media_id,
        )
    response = make_response("", 204)
    response.headers["ETag"] = f'"{new_etag}"'
    return response


def _save_source_subtitle(operation, encoded):
    from media_sources.indexer import index_and_notify_item
    from media_sources.subtitle_tools import log_source_edit

    source, subtitle = operation.source, operation.sidecar
    if_match = request.headers.get("If-Match")
    try:
        with subtitle_write_locks(source.path, subtitle.path):
            if if_match is not None and (
                not _matches_source_etag(
                    if_match,
                    _source_etag(source, operation.video_stamp, subtitle.version),
                )
                or regular_subtitle_version(subtitle.path) != subtitle.version
            ):
                return "Subtitle file has been modified since last read", 412
            new_etag = _source_etag(
                source, operation.video_stamp, operation.write(encoded, "edit")
            )
    except (FileNotFoundError, SubtitleSourceChanged, SubtitleDestinationChanged):
        return "The source subtitle changed. Open it again before saving.", 409
    except PermissionError:
        return "Permission denied when writing subtitle file", 409
    except OSError as error:
        if error.errno == 28:  # ENOSPC
            return "No space left on device", 507
        raise

    log_source_edit(source, subtitle.path, subtitle.language, "Subtitle edited.")
    index_and_notify_item(source)
    response = make_response("", 204)
    response.headers["ETag"] = f'"{new_etag}"'
    return response


def promote_sync_subtitle(
    media_type, media_id, target_language, source_language, arr_instance_id=None
):
    """Pin Sports identity before resolving any path for the promotion.

    The PUT and create routes already publish inside ``sports_manual_operation``;
    this one wrote through the generic flow, so a reconciliation that replaced
    or moved the recording between path resolution and the write landed the
    bytes on the stale target and then reindexed and logged history against the
    event as it now is.
    """
    if media_type != "sports":
        return _promote_sync_subtitle_guarded(
            media_type, media_id, target_language, source_language, arr_instance_id
        )

    from sportarr.errors import SportsNotFound
    from sportarr.subtitles import sports_manual_operation

    try:
        with sports_manual_operation(media_id, arr_instance_id) as operation:
            try:
                return _promote_sync_subtitle_guarded(
                    media_type,
                    media_id,
                    target_language,
                    source_language,
                    operation[0].arr_instance_id,
                    sports_operation=operation,
                )
            except (ValueError, FileNotFoundError) as exc:
                # The event existed when the promotion began. Losing it or its
                # signature during this request is a publication conflict.
                return str(exc), 409
    except SportsNotFound:
        return "Media not found", 404
    except FileNotFoundError:
        return "Sports video file not found", 404
    except ValueError as exc:
        return str(exc), 409


def _promote_sync_subtitle_guarded(
    media_type,
    media_id,
    target_language,
    source_language,
    arr_instance_id=None,
    sports_operation=None,
):
    """Overwrite a base subtitle with one generated by a sync engine."""
    if not source_language or not isinstance(source_language, str):
        return 'Request body must include "sourceLanguage"', 400
    if not _is_valid_language_code(target_language) or not _is_valid_language_code(
        source_language
    ):
        return "Invalid language code", 400
    if _is_sync_output_language(target_language):
        return "Target language must be the original subtitle", 400
    if not _is_sync_output_language(source_language):
        return "Source language must be a generated sync output", 400
    if _language_base(target_language) != _language_base(source_language):
        return "Source and target languages do not match", 400
    if _language_non_sync_modifiers(target_language) != _language_non_sync_modifiers(
        source_language
    ):
        return "Source and target language variants do not match", 400

    if media_type == "source":
        return _promote_source_sync(
            media_id, target_language, source_language, arr_instance_id
        )

    source_result = resolve_subtitle_path(
        media_type,
        media_id,
        source_language,
        arr_instance_id=arr_instance_id,
    )
    if isinstance(source_result[1], int):
        return source_result[0], source_result[1]
    target_result = resolve_subtitle_path(
        media_type,
        media_id,
        target_language,
        arr_instance_id=arr_instance_id,
    )
    if isinstance(target_result[1], int):
        return target_result[0], target_result[1]

    source_path, _ = source_result
    target_path, metadata = target_result

    if os.path.realpath(source_path) == os.path.realpath(target_path):
        return "Source and target subtitles are the same file", 400

    video_path = (
        sports_operation[3]
        if sports_operation is not None
        else path_mappings.path_replace_instance(
            metadata["mediaPath"],
            metadata.get("arrInstanceId", arr_instance_id),
            media_type,
        )
    )
    try:
        with subtitle_write_locks(video_path, source_path, target_path):
            file_size = os.path.getsize(source_path)
            if file_size > MAX_FILE_SIZE:
                return (
                    f"Subtitle file too large ({file_size} bytes, max {MAX_FILE_SIZE})",
                    413,
                )
            if not os.path.isfile(target_path):
                return "Subtitle file or directory not found", 404
            with open(source_path, "rb") as source_file:
                data = source_file.read()
            with subtitle_mutation(video_path, target_path):
                with (
                    sports_operation[2](output_path=target_path)
                    if sports_operation is not None
                    else nullcontext()
                ):
                    _write_bytes_atomically(target_path, data)
                    publication_callback(
                        media_type, video_path, "sync", metadata.get("arrInstanceId")
                    )(target_path)
                    _apply_subtitle_chmod(target_path)
    except FileNotFoundError:
        if sports_operation is not None:
            return "Sports file changed. Please try again.", 409
        return "Subtitle file or directory not found", 404
    except PermissionError:
        return "Permission denied when writing subtitle file", 409
    except OSError as e:
        if e.errno == 28:  # ENOSPC
            return "No space left on device", 507
        raise

    try:
        # Best effort, for the reason the editor write states: history below
        # records the promotion in a finally, so raising here reported failure
        # for a promotion that had already been written and logged.
        _refresh_media_subtitles(media_type, media_id, metadata)
    except Exception:
        logging.exception(
            "BAZARR could not reindex %s %s after promoting its subtitle",
            media_type,
            media_id,
        )
    finally:
        _log_promoted_sync_history(
            media_type=media_type,
            media_id=media_id,
            target_language=target_language,
            source_language=source_language,
            target_path=target_path,
            metadata=metadata,
        )

    return {
        "sourceLanguage": source_language,
        "targetLanguage": target_language,
        "targetPath": target_path,
    }, 200


def _promote_source_sync(item_id, target_language, source_language, arr_instance_id):
    from media_sources.indexer import index_and_notify_item
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        SourceToolError,
        indexed_sidecar,
        log_source_edit,
        tool_item,
    )

    try:
        source, item = tool_item(item_id, arr_instance_id)
        candidate = indexed_sidecar(source, item, language=source_language)
        subtitle = indexed_sidecar(source, item, language=target_language)
        if candidate.path == subtitle.path:
            return "Source and target subtitles are the same file", 400
        operation = SourceSubtitleTool.capture(source, subtitle, candidate)
        aligned = candidate.read(max_bytes=MAX_FILE_SIZE + 1)
        if len(aligned) > MAX_FILE_SIZE:
            return f"Subtitle file too large (max {MAX_FILE_SIZE} bytes)", 413
        operation.write(aligned, "sync")
    except SourceToolError as error:
        return str(error), error.status
    except (FileNotFoundError, SubtitleSourceChanged, SubtitleDestinationChanged):
        return "The source subtitle changed while promoting the sync output.", 409
    except PermissionError:
        return "Permission denied when writing subtitle file", 409
    except OSError as error:
        if error.errno == 28:
            return "No space left on device", 507
        raise
    engine = _sync_engine_from_language(source_language) or "sync engine"
    log_source_edit(
        source,
        subtitle.path,
        target_language,
        f"Synchronized subtitle from {engine} was promoted.",
        action=5,
    )
    index_and_notify_item(source)
    return {
        "sourceLanguage": source_language,
        "targetLanguage": target_language,
        "targetPath": subtitle.path,
    }, 200


def _promote_sync_subtitle_content(
    media_type, media_id, language_code, arr_instance_id=None
):
    data = request.get_json()
    if not data:
        return "Request body must be JSON", 400
    return promote_sync_subtitle(
        media_type=media_type,
        media_id=media_id,
        target_language=language_code,
        source_language=data.get("sourceLanguage"),
        arr_instance_id=arr_instance_id,
    )


@api_ns_subtitle_content.route(
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/content"
)
class EpisodeSubtitleContent(Resource):
    @authenticate
    def get(self, sonarrEpisodeId, language):
        return _get_subtitle_content(
            "episode",
            sonarrEpisodeId,
            language,
            arr_instance_id=_request_arr_instance_id(),
        )

    @authenticate
    def put(self, sonarrEpisodeId, language):
        return _save_subtitle_content(
            "episode",
            sonarrEpisodeId,
            language,
            arr_instance_id=_request_arr_instance_id(),
        )


@api_ns_subtitle_content.route(
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/promote"
)
class EpisodeSubtitlePromote(Resource):
    @authenticate
    def post(self, sonarrEpisodeId, language):
        return _promote_sync_subtitle_content(
            "episode",
            sonarrEpisodeId,
            language,
            arr_instance_id=_request_arr_instance_id(),
        )


@api_ns_subtitle_content.route(
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/sync-status"
)
class EpisodeSubtitleSyncStatus(Resource):
    @authenticate
    def get(self, sonarrEpisodeId, language):
        response, status_code = get_subtitle_sync_status(
            "episode",
            sonarrEpisodeId,
            language,
            arr_instance_id=_request_arr_instance_id(),
        )
        if status_code != 200:
            return response, status_code
        return jsonify(response)


@api_ns_subtitle_content.route("movies/<int:radarrId>/subtitles/<language>/content")
class MovieSubtitleContent(Resource):
    @authenticate
    def get(self, radarrId, language):
        return _get_subtitle_content(
            "movie", radarrId, language, arr_instance_id=_request_arr_instance_id()
        )

    @authenticate
    def put(self, radarrId, language):
        return _save_subtitle_content(
            "movie", radarrId, language, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route("movies/<int:radarrId>/subtitles/<language>/promote")
class MovieSubtitlePromote(Resource):
    @authenticate
    def post(self, radarrId, language):
        return _promote_sync_subtitle_content(
            "movie", radarrId, language, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route("movies/<int:radarrId>/subtitles/<language>/sync-status")
class MovieSubtitleSyncStatus(Resource):
    @authenticate
    def get(self, radarrId, language):
        response, status_code = get_subtitle_sync_status(
            "movie", radarrId, language, arr_instance_id=_request_arr_instance_id()
        )
        if status_code != 200:
            return response, status_code
        return jsonify(response)


def _create_subtitle(media_type, media_id, arr_instance_id=None):
    """Pin Sports identity before resolving the destination for a new subtitle."""
    if media_type != "sports":
        return _create_subtitle_guarded(media_type, media_id, arr_instance_id)

    from sportarr.errors import SportsNotFound
    from sportarr.subtitles import sports_manual_operation

    try:
        with sports_manual_operation(media_id, arr_instance_id) as operation:
            try:
                return _create_subtitle_guarded(
                    media_type,
                    media_id,
                    operation[0].arr_instance_id,
                    sports_operation=operation,
                )
            except (ValueError, FileNotFoundError) as exc:
                return str(exc), 409
    except SportsNotFound:
        return "Media not found", 404
    except FileNotFoundError:
        return "Sports video file not found", 404
    except ValueError as exc:
        return str(exc), 409


def _create_subtitle_guarded(
    media_type, media_id, arr_instance_id=None, sports_operation=None
):
    """Shared handler for creating a new subtitle file."""
    data = request.get_json()
    if not data:
        return "Request body must be JSON", 400

    content = data.get("content")
    language = data.get("language")
    fmt = data.get("format")

    if not content or not isinstance(content, str):
        return '"content" is required and must be a string', 400
    import re

    if (
        not language
        or not isinstance(language, str)
        or not re.match(r"^[a-zA-Z]{2,3}$", language)
    ):
        return (
            '"language" is required and must be a 2-3 letter code (e.g., en, hu, jpn)',
            400,
        )
    if not fmt or not isinstance(fmt, str):
        return '"format" is required and must be a string', 400

    ext = FORMAT_TO_EXT.get(fmt)
    if not ext:
        return f"Unsupported format: {fmt}", 400

    forced = bool(data.get("forced", False))
    hi = bool(data.get("hi", False))

    # Only a JSON true replaces a file: the editor sends it after the user
    # confirmed the overwrite dialog, and a string "false" must not count.
    overwrite = data.get("overwrite") is True

    if forced and hi:
        return "A subtitle cannot be both forced and HI", 400

    # Look up the media to get the video file path. An upstream id can exist in
    # more than one instance, so an unscoped create must not guess: with
    # overwrite that guess would replace another instance's subtitle.
    if media_type == "episode":
        query = select(
            TableEpisodes.id, TableEpisodes.path, TableEpisodes.arr_instance_id
        ).where(TableEpisodes.sonarrEpisodeId == media_id)
        if arr_instance_id is not None:
            query = query.where(TableEpisodes.arr_instance_id == arr_instance_id)
            row = database.execute(query).first()
        else:
            rows = database.execute(query.limit(2)).all()
            if len(rows) > 1:
                return "Media id is ambiguous across instances", 400
            row = rows[0] if rows else None
    elif media_type == "movie":
        query = select(
            TableMovies.id, TableMovies.path, TableMovies.arr_instance_id
        ).where(TableMovies.radarrId == media_id)
        if arr_instance_id is not None:
            query = query.where(TableMovies.arr_instance_id == arr_instance_id)
            row = database.execute(query).first()
        else:
            rows = database.execute(query.limit(2)).all()
            if len(rows) > 1:
                return "Media id is ambiguous across instances", 400
            row = rows[0] if rows else None
    elif media_type == "sports":
        query = (
            select(
                TableSportsEvents.id,
                TableSportsEvents.path,
                TableSportsEvents.arr_instance_id,
            )
            .join(
                TableArrInstances,
                TableSportsEvents.arr_instance_id == TableArrInstances.id,
            )
            .where(
                TableSportsEvents.id == media_id,
                TableArrInstances.kind == "sportarr",
                TableArrInstances.enabled == 1,
            )
        )
        if arr_instance_id is not None:
            query = query.where(TableSportsEvents.arr_instance_id == arr_instance_id)
        row = database.execute(query).first()
    else:
        return "Invalid media type", 400

    if not row:
        return "Media not found", 404

    # Apply the owning instance's per-instance path_mappings when configured
    # (#156); falls back to the global mapping when the instance has none.
    # Always the row's own owner, never the request's: sports mappings are per
    # instance, so a caller that omitted arr_instance_id would otherwise get no
    # mapping at all, and every re-index below now gets the correct owner too.
    arr_instance_id = row.arr_instance_id
    video_path = (
        sports_operation[3]
        if sports_operation is not None
        else path_mappings.path_replace_instance(row.path, arr_instance_id, media_type)
    )

    # Build the subtitle filename, the one a download would get. `language`
    # was already validated against r'^[a-zA-Z]{2,3}$' above, `ext` comes from
    # the FORMAT_TO_EXT whitelist, `hi`/`forced` are booleans, so the name
    # cannot contain path separators: a known language is spelled by the
    # language table, and _subtitle_filename runs `secure_filename` over any
    # other code. Neither touches `video_name`, which comes off the media row
    # and must keep its spaces to stay matchable. The normpath containment
    # below anchors the result.
    subtitle_filename = new_subtitle_filename(video_path, language, hi, forced, ext)

    # Determine target directory
    target_folder = get_target_folder(video_path)
    if target_folder is None:
        target_folder = os.path.dirname(video_path)

    # CodeQL's canonical py/path-injection sanitizer: normpath(join(base,name))
    # plus startswith(base + sep) barrier. target_folder is already the trusted
    # base derived from the DB-stored media path.
    target_folder_real = os.path.realpath(target_folder)
    subtitle_path = os.path.normpath(
        os.path.join(target_folder_real, subtitle_filename)
    )
    if not (
        subtitle_path == target_folder_real
        or subtitle_path.startswith(target_folder_real + os.sep)
    ):
        return "Invalid subtitle path", 400

    # Encode content
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_FILE_SIZE:
        return f"Content too large ({len(encoded)} bytes, max {MAX_FILE_SIZE})", 413

    # Check and create under the same mutation lock as replacements. A
    # confirmed overwrite replaces exactly this file; `replaced` is filled by
    # the write with whether the file was there under its own lock, so the
    # success code follows the state the write saw, not a check taken before
    # it: a file that appeared or vanished in the gap cannot mislabel it.
    replaced = []
    try:
        write_new_subtitle(
            video_path,
            [(subtitle_path, encoded)],
            media_type,
            arr_instance_id,
            publication_guard=sports_operation[2]
            if sports_operation is not None
            else None,
            replace=overwrite,
            replaced=replaced,
        )
    except SubtitleFileExists:
        return "Subtitle file already exists", 409
    except FileNotFoundError:
        if sports_operation is not None:
            return "Sports file changed. Please try again.", 409
        return "Target directory not found", 404
    except PermissionError:
        return "Permission denied when writing subtitle file", 409
    except OSError as e:
        if e.errno == 28:  # ENOSPC
            return "No space left on device", 507
        raise

    # Force re-scan subtitles from disk using the media (video) path. Best
    # effort, for the reason the editor write and the promotion state: the file
    # is created and published by here, and the sports indexer raises a bare
    # OSError on a probe failure or its analysis timeout, which would answer
    # 500 for a creation that succeeded and leave the retry to answer 409
    # against the file this request just wrote.
    try:
        if media_type == "episode":
            store_subtitles(
                row.path, video_path, use_cache=False, arr_instance_id=arr_instance_id
            )
            event_stream(type="episode", payload=row.id)
        elif media_type == "sports":
            from subtitles.indexer.sports import store_subtitles_sports

            store_subtitles_sports(row.id, arr_instance_id)
            event_stream(type="sports", action="update", payload=row.id)
        else:
            store_subtitles_movie(
                row.path, video_path, use_cache=False, arr_instance_id=arr_instance_id
            )
            event_stream(type="movie", payload=row.id)
    except Exception:
        logging.exception(
            "BAZARR could not reindex %s %s after creating its subtitle",
            media_type,
            row.id,
        )

    # Build language with modifiers
    language_with_modifiers = language
    if hi:
        language_with_modifiers += ":hi"
    elif forced:
        language_with_modifiers += ":forced"

    return (
        {"path": subtitle_path, "language": language_with_modifiers},
        200 if replaced and replaced[0] else 201,
    )


@api_ns_subtitle_content.route("episodes/<int:sonarrEpisodeId>/subtitles")
class EpisodeSubtitleCreate(Resource):
    @authenticate
    def post(self, sonarrEpisodeId):
        return _create_subtitle(
            "episode", sonarrEpisodeId, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route("movies/<int:radarrId>/subtitles")
class MovieSubtitleCreate(Resource):
    @authenticate
    def post(self, radarrId):
        return _create_subtitle(
            "movie", radarrId, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route(
    "sports/events/<int:eventId>/subtitles/<language>/content"
)
class SportsEventSubtitleContent(Resource):
    @authenticate
    def get(self, eventId, language):
        return _get_subtitle_content(
            "sports", eventId, language, arr_instance_id=_request_arr_instance_id()
        )

    @authenticate
    def put(self, eventId, language):
        return _save_subtitle_content(
            "sports", eventId, language, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route(
    "sports/events/<int:eventId>/subtitles/<language>/promote"
)
class SportsEventSubtitlePromote(Resource):
    @authenticate
    def post(self, eventId, language):
        return _promote_sync_subtitle_content(
            "sports", eventId, language, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route(
    "sports/events/<int:eventId>/subtitles/<language>/sync-status"
)
class SportsEventSubtitleSyncStatus(Resource):
    @authenticate
    def get(self, eventId, language):
        response, status_code = get_subtitle_sync_status(
            "sports", eventId, language, arr_instance_id=_request_arr_instance_id()
        )
        if status_code != 200:
            return response, status_code
        return jsonify(response)


# Not 'sports/events/<id>/subtitles': that path is the indexer's POST, and a
# second Resource on it silently shadows the first.
@api_ns_subtitle_content.route("sports/events/<int:eventId>/subtitles/create")
class SportsEventSubtitleCreate(Resource):
    @authenticate
    def post(self, eventId):
        return _create_subtitle(
            "sports", eventId, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route(
    "sources/items/<int:item_id>/subtitles/<language>/content"
)
class SourceSubtitleContent(Resource):
    @authenticate
    def get(self, item_id, language):
        return _get_subtitle_content(
            "source", item_id, language, arr_instance_id=_request_arr_instance_id()
        )

    @authenticate
    def put(self, item_id, language):
        return _save_subtitle_content(
            "source", item_id, language, arr_instance_id=_request_arr_instance_id()
        )


@api_ns_subtitle_content.route(
    "sources/items/<int:item_id>/subtitles/<language>/sync-status"
)
class SourceSubtitleSyncStatus(Resource):
    @authenticate
    def get(self, item_id, language):
        response, status = get_subtitle_sync_status(
            "source", item_id, language, _request_arr_instance_id()
        )
        return jsonify(response) if status == 200 else (response, status)


@api_ns_subtitle_content.route(
    "sources/items/<int:item_id>/subtitles/<language>/promote"
)
class SourceSubtitlePromote(Resource):
    @authenticate
    def post(self, item_id, language):
        return _promote_sync_subtitle_content(
            "source", item_id, language, arr_instance_id=_request_arr_instance_id()
        )
