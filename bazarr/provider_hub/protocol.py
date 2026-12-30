# coding=utf-8
from __future__ import annotations

import base64
import hashlib
import logging
import lzma
import os
import re
import stat
import struct
import zipfile
import zlib

from typing import Any

import rarfile
from subzero.language import Language
from subliminal.video import Episode, Movie
from subliminal_patch.core import SUBTITLE_EXTENSIONS
from subliminal_patch.exceptions import SubtitleCandidateRejected
from subliminal_patch.subtitle import Subtitle

logger = logging.getLogger(__name__)

# What counts as a subtitle member of a provider archive. There is exactly one such
# list in the codebase and this is a reference to it, not a copy: the hub used to
# accept five of the eight and reject the MicroDVD .txt members several ex-Yugoslav
# providers ship, throttling the provider on every attempt. Ambiguity in .txt is
# handled by the selector (see utils.AMBIGUOUS_SUBTITLE_EXTENSIONS), not by
# narrowing the list here.
ARCHIVE_MEMBER_EXTENSIONS = SUBTITLE_EXTENSIONS


class WorkerProtocolError(ValueError):
    """Raised when a provider worker response violates the V1 ABI."""


class HubWorkerSubtitle(Subtitle):
    provider_name = "providerhub"
    hash_verifiable = False
    hearing_impaired_verifiable = False
    # Served through the distribution hub. Under forced hearing-impaired or
    # forced-subtitle requests, the host keeps this candidate only when the
    # worker explicitly flags it accordingly (see custom_libs/subliminal_patch/core.py).
    hub_proxy = True

    def __init__(
        self,
        provider_name: str,
        source_provider: str,
        worker_id: str,
        language,
        provider_payload: dict[str, Any],
        **kwargs,
    ):
        super().__init__(language, worker_id, **kwargs)
        self.provider_name = provider_name
        self.source_provider = source_provider
        self.worker_id = str(worker_id)
        self.provider_payload = provider_payload
        self.score = None
        self.score_without_hash = None
        self.score_out_of = None
        self.ai_translated = False
        self.machine_translated = False
        self._host_video_ownership: dict[str, Any] | None = None

    # The worker sends a lean set of identifier matches, so the download scorer
    # must recompute against the video instead of reusing it: see get_matches.
    matches_need_video = True

    @property
    def id(self):
        return f"{self.source_provider}:{self.worker_id}"

    @property
    def numeric_id(self):
        return self.worker_id

    def get_matches(self, video):
        # The worker sends a lean match set (self.matches); the release-info matches are
        # computed here, in the host, against the real video. Derive from a frozen base so
        # repeat calls are idempotent, then PERSIST the augmented set back onto self.matches.
        # download_best_subtitles reuses the cached subtitle.matches instead of re-calling
        # get_matches, so without this write it would score hub subtitles on the lean set
        # only - under-scoring them and disagreeing with the listing phase that scores via
        # get_matches (which mis-fires the 'language satisfied' early-exit).
        base = getattr(self, "_worker_matches", None)
        if base is None:
            base = set(self.matches or set())
            self._worker_matches = base
        matches = set(base)
        release_info = getattr(self, "release_info", None)
        if release_info:
            try:
                from subliminal_patch.providers.utils import update_matches

                update_matches(matches, video, release_info)
            except Exception:
                logger.debug(
                    "provider_hub: release-based match update failed", exc_info=True
                )
        # Cache an independent copy, NOT the returned object: compute_score mutates the
        # set it is handed in place (adds hearing_impaired and equivalent matches), and
        # the caller passes our return value straight to it. Sharing the object would
        # leak those scoring-only mutations into the download-phase cache (e.g. bypassing
        # a force-HI skip). The cache is the release-augmented, pre-scoring set.
        self.matches = set(matches)
        return matches


def language_to_payload(language) -> dict[str, Any]:
    if isinstance(language, str):
        # Stream refiners put ISO 639-3 codes in Video.audio_languages.
        language = Language(language)
    return {
        "alpha3": getattr(language, "alpha3", None),
        "alpha2": getattr(language, "alpha2", None),
        "country_alpha2": getattr(getattr(language, "country", None), "alpha2", None),
        "script": str(getattr(language, "script", "") or "") or None,
        "basename": getattr(language, "basename", None),
        "ietf": getattr(language, "ietf", None),
        "hi": bool(
            getattr(language, "hi", False)
            or getattr(language, "hearing_impaired", False)
        ),
        "forced": bool(getattr(language, "forced", False)),
    }


def language_from_payload(payload: dict[str, Any]):
    if not isinstance(payload, dict):
        raise WorkerProtocolError("language payload must be an object")

    alpha3 = payload.get("alpha3")
    if not alpha3:
        raise WorkerProtocolError("language.alpha3 is required")

    country = payload.get("country_alpha2")
    script = payload.get("script")
    kwargs = {
        "hi": payload.get("hi") is True,
        "forced": payload.get("forced") is True,
    }
    if isinstance(script, str) and re.fullmatch(r"[A-Za-z]{4}", script):
        kwargs["script"] = script.title()
    try:
        return Language(str(alpha3), country, **kwargs)
    except (ValueError, TypeError) as error:
        raise WorkerProtocolError(f"unsupported candidate language: {error}") from error


def video_to_payload(video) -> dict[str, Any]:
    is_episode = isinstance(video, Episode)
    is_movie = isinstance(video, Movie)
    return {
        "kind": "episode"
        if is_episode
        else "movie"
        if is_movie
        else video.__class__.__name__.lower(),
        "name": getattr(video, "name", None),
        "original_path": getattr(video, "original_path", None),
        "original_name": getattr(video, "original_name", None),
        "title": getattr(video, "title", None),
        "alternative_titles": list(getattr(video, "alternative_titles", []) or []),
        "series": getattr(video, "series", None),
        "alternative_series": list(getattr(video, "alternative_series", []) or []),
        "episode_title": getattr(video, "episode_title", None),
        "year": getattr(video, "year", None),
        "season": getattr(video, "season", None),
        "episode": getattr(video, "episode", None),
        "absolute_episode": getattr(video, "absolute_episode", None),
        "source": getattr(video, "source", None),
        "release_group": getattr(video, "release_group", None),
        "resolution": getattr(video, "resolution", None),
        "streaming_service": getattr(video, "streaming_service", None),
        "video_codec": getattr(video, "video_codec", None),
        "audio_codec": getattr(video, "audio_codec", None),
        "fps": getattr(video, "fps", None),
        "duration": getattr(video, "duration", None),
        "size": getattr(video, "size", None),
        "hashes": dict(getattr(video, "hashes", {}) or {}),
        "imdb_id": getattr(video, "imdb_id", None),
        "series_imdb_id": getattr(video, "series_imdb_id", None),
        "tmdb_id": getattr(video, "tmdb_id", None),
        "series_tmdb_id": getattr(video, "series_tmdb_id", None),
        "tvdb_id": getattr(video, "tvdb_id", None),
        "series_tvdb_id": getattr(video, "series_tvdb_id", None),
        "anilist_id": getattr(video, "anilist_id", None),
        "series_anidb_id": getattr(video, "series_anidb_id", None),
        "series_anidb_series_id": getattr(video, "series_anidb_series_id", None),
        "series_anidb_episode_id": getattr(video, "series_anidb_episode_id", None),
        "series_anidb_episode_no": getattr(video, "series_anidb_episode_no", None),
        "series_anidb_season_episode_offset": getattr(
            video, "series_anidb_season_episode_offset", None
        ),
        "info_url": getattr(video, "info_url", None),
        "edition": getattr(video, "edition", None),
        "other": list(getattr(video, "other", []) or []),
        "subtitle_languages": [
            language_to_payload(item)
            for item in getattr(video, "subtitle_languages", []) or []
        ],
        "audio_languages": [
            language_to_payload(item)
            for item in getattr(video, "audio_languages", []) or []
        ],
        "media_ids": {
            "radarrId": getattr(video, "radarrId", None),
            "sonarrSeriesId": getattr(video, "sonarrSeriesId", None),
            "sonarrEpisodeId": getattr(video, "sonarrEpisodeId", None),
        },
    }


# Display metadata is worker-controlled and cosmetic. It must never replace the
# attributes the host derives from the validated payload: language is a babelfish
# Language (a plain string crashes every .alpha3/.basename access in the pool),
# matches is a set, scores are numbers, and worker_id/provider_payload are the
# candidate's identity. id/numeric_id are read-only properties, so an unguarded
# setattr raises and discards the provider's entire result set.
_RESERVED_DISPLAY_ATTRS = frozenset(
    {
        "language",
        # Host scoring policy, not something a worker gets to set: sending False
        # would put the release-scoring bug back for that plugin alone, silently.
        "matches_need_video",
        "language_type",
        "id",
        "numeric_id",
        "provider_name",
        "source_provider",
        "worker_id",
        "provider_payload",
        "matches",
        # The scorer's input, not a label. With matches_need_video on, get_matches
        # recomputes source, resolution and release group from this on every
        # priority-disabled listing, so a tidier display string here would discard
        # exactly the matches that separate one candidate from another. Plugins put
        # their cosmetic label in display["release"].
        "release_info",
        "content",
        "pack_data",
        "storage_path",
        "subtitle_path",
        "score",
        "score_without_hash",
        "score_out_of",
        "hearing_impaired",
        "foreign_only",
        "hash_verifiable",
        "hearing_impaired_verifiable",
        "ai_translated",
        "machine_translated",
        # Class marker the forced hearing-impaired gate reads. A worker display of
        # {"hub_proxy": false} would shadow it on the instance and skip the gate.
        "hub_proxy",
        # Host-owned media and routing context: a worker must never forge these
        # through display metadata.
        "arr_instance_id",
        "source_context",
        "sports_context",
        "radarrId",
        "sonarrSeriesId",
        "sonarrEpisodeId",
    }
)


def candidate_from_worker(
    provider_name: str, payload: dict[str, Any]
) -> HubWorkerSubtitle:
    if not isinstance(payload, dict):
        raise WorkerProtocolError("candidate payload must be an object")

    language = language_from_payload(payload.get("language", {}))
    provider_payload = payload.get("provider_payload")
    if not isinstance(provider_payload, dict):
        raise WorkerProtocolError("candidate.provider_payload is required")

    source_provider = str(
        payload.get("provider") or provider_payload.get("provider") or provider_name
    )
    worker_id = str(payload.get("id") or "")
    if not worker_id:
        raise WorkerProtocolError("candidate.id is required")

    subtitle = HubWorkerSubtitle(
        provider_name=provider_name,
        source_provider=source_provider,
        worker_id=worker_id,
        language=language,
        provider_payload=provider_payload,
        hearing_impaired=payload.get("hearing_impaired", getattr(language, "hi", False))
        is True,
        page_link=payload.get("page_link"),
    )
    subtitle.release_info = payload.get("release_info")
    subtitle.filename = payload.get("filename")
    subtitle.uploader = payload.get("uploader")
    subtitle.matches = set(payload.get("matches") or [])
    subtitle.score = payload.get("score")
    subtitle.score_without_hash = payload.get("score_without_hash")
    subtitle.score_out_of = payload.get("score_out_of")
    subtitle.hash_verifiable = bool(payload.get("hash_verifiable", False))
    subtitle.hearing_impaired_verifiable = (
        payload.get("hearing_impaired_verifiable") is True
    )
    subtitle.ai_translated = payload.get("ai_translated") is True
    display = payload.get("display") or {}
    if "machine_translated" in payload:
        subtitle.machine_translated = payload.get("machine_translated") is True
    elif isinstance(display, dict) and "machine_translated" in display:
        subtitle.machine_translated = display.get("machine_translated") is True
    else:
        subtitle.machine_translated = False

    # Preserve reported facts separately from the legacy flags, whose defaults
    # collapse missing information to false. These stay inside the host.
    reported_language = payload.get("language", {})
    forced = reported_language.get("forced")
    hi = payload.get("hearing_impaired", reported_language.get("hi"))
    subtitle._reported_forced = forced if type(forced) is bool else None
    subtitle._reported_hearing_impaired = hi if type(hi) is bool else None

    if isinstance(display, dict):
        for key, value in display.items():
            if (
                not isinstance(key, str)
                or key.startswith("_")
                or key in _RESERVED_DISPLAY_ATTRS
            ):
                logger.debug(
                    "provider_hub: ignoring reserved display key %r from %s",
                    key,
                    provider_name,
                )
                continue
            setattr(subtitle, key, value)

    return subtitle


# Every extension ARCHIVE_MEMBER_EXTENSIONS admits maps to a pysubs2 format
# identifier. An extension missing here resolves to nothing and the caller falls
# back to "srt", which writes the member's bytes into a file claiming to be SubRip.
_SUBTITLE_FORMATS = {
    "srt": "srt",
    "ass": "ass",
    "ssa": "ass",
    "vtt": "vtt",
    "sub": "microdvd",
    "smi": "sami",
    "mpl": "mpl2",
    # A .txt member is whatever the uploader put in it: MicroDVD on the ex-Yugoslav
    # providers, TMP elsewhere. The extension is only the fallback; the content
    # decides. See _format_from_member.
    "txt": "tmp",
}

# Extensions whose format the name does not settle, so the bytes are sniffed instead.
_AMBIGUOUS_FORMAT_EXTENSIONS = frozenset({"txt"})


def _sniffed_format(content: bytes | None) -> str | None:
    """The subtitle format pysubs2 reads out of ``content``, or None.

    Best effort by design: an undetectable member falls back to its extension
    rather than failing the download.
    """
    if not content:
        return None
    try:
        from pysubs2.formats import autodetect_format

        return autodetect_format(content.decode("utf-8", "replace"))
    except Exception:
        return None


def _format_from_member(name: str | None, content: bytes | None = None) -> str | None:
    if not name or "." not in name:
        return None
    extension = name.rsplit(".", 1)[-1].lower()
    if extension in _AMBIGUOUS_FORMAT_EXTENSIONS:
        sniffed = _sniffed_format(content)
        if sniffed:
            return sniffed
    return _SUBTITLE_FORMATS.get(extension)


def worker_download_to_content(
    subtitle: HubWorkerSubtitle, payload: dict[str, Any], select_member_cb=None
) -> bool:
    if not isinstance(payload, dict):
        raise WorkerProtocolError("download must return an object")
    if payload.get("empty"):
        subtitle.content = b""
        return True

    archive_b64 = payload.get("archive_b64")
    if isinstance(archive_b64, str):
        return _worker_archive_to_content(
            subtitle, payload, archive_b64, select_member_cb=select_member_cb
        )

    content_b64 = payload.get("content_b64")
    if not isinstance(content_b64, str):
        raise WorkerProtocolError(
            "download.content_b64 or download.archive_b64 is required"
        )

    content = base64.b64decode(content_b64.encode("ascii"), validate=True)
    expected_hash = payload.get("content_sha256")
    if expected_hash:
        actual = hashlib.sha256(content).hexdigest()
        if actual != str(expected_hash).lower():
            raise WorkerProtocolError("download.content_sha256 mismatch")

    subtitle.content = content
    subtitle.format = payload.get("format") or getattr(subtitle, "format", "srt")
    subtitle.encoding = payload.get("encoding") or getattr(subtitle, "encoding", None)
    return True


# Hard caps so a worker, or the untrusted site it fetched the archive from, cannot OOM
# the host with a decompression bomb or an oversized response. Real subtitle archives
# are a few KB; these limits are deliberately generous.
_MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
_MAX_MEMBER_BYTES = 16 * 1024 * 1024
_MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024
# Real subtitle archives hold a handful of files; cap the member count so a 32 MB zip
# packed with hundreds of thousands of zero-byte entries cannot DoS the host (the byte
# caps above never trip on empty members). Mirrors service.py's _LOCAL_PACKAGE_MAX_MEMBERS.
_MAX_ARCHIVE_MEMBERS = 5000


def _corrupt_archive_errors() -> tuple[type[Exception], ...]:
    """Archive parsing and extraction errors that mean one bad payload, not a broken provider."""
    errors: list[type[Exception]] = [
        rarfile.Error,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        lzma.LZMAError,
        struct.error,
        EOFError,
    ]
    try:
        import py7zr.exceptions

        errors.append(py7zr.exceptions.ArchiveError)
    except Exception:  # pragma: no cover - py7zr is a declared host dependency
        pass
    return tuple(errors)


def _guard_archive_members(archive, subtitle: HubWorkerSubtitle | None = None) -> None:
    """Reject unsafe or oversized third-party archive entries before extraction."""
    try:
        infos = archive.infolist()
    except _corrupt_archive_errors():
        raise
    except Exception:  # pragma: no cover - exotic archive objects
        return
    # Cap the entry count before the O(N) scan below (and the later namelist()/extract):
    # an archive can stay under the byte caps while carrying a pathological member count.
    if len(infos) > _MAX_ARCHIVE_MEMBERS:
        logger.warning(
            "provider_hub: rejecting archive with too many members (%d) for %s",
            len(infos),
            getattr(subtitle, "provider_name", ""),
        )
        raise _archive_rejection(
            subtitle,
            archive,
            "Archive contains too many members",
            include_members=False,
        )
    total = 0
    for info in infos:
        is_link = getattr(info, "is_symlink", False)
        if callable(is_link):
            is_link = is_link()
        if is_link or stat.S_ISLNK(getattr(info, "external_attr", 0) >> 16):
            logger.warning(
                "provider_hub: rejecting archive containing a symbolic link for %s",
                getattr(subtitle, "provider_name", ""),
            )
            raise _archive_rejection(
                subtitle,
                archive,
                "Archive contains a symbolic link",
            )
        # zip/rar expose file_size; py7zr exposes uncompressed.
        size = int(
            getattr(info, "file_size", 0) or getattr(info, "uncompressed", 0) or 0
        )
        if size > _MAX_MEMBER_BYTES:
            logger.warning(
                "provider_hub: rejecting archive with oversized member (%d bytes) for %s",
                size,
                getattr(subtitle, "provider_name", ""),
            )
            raise _archive_rejection(
                subtitle,
                archive,
                "Archive member exceeds the size limit",
            )
        total += size
        if total > _MAX_ARCHIVE_TOTAL_BYTES:
            logger.warning(
                "provider_hub: rejecting archive exceeding decompressed size limit (%d bytes) for %s",
                total,
                getattr(subtitle, "provider_name", ""),
            )
            raise _archive_rejection(
                subtitle,
                archive,
                "Archive decompresses past the size limit",
            )
    disk_extracted = isinstance(archive, _SevenZipArchive)
    for name in archive.namelist():
        if not isinstance(name, str) or not name:
            logger.warning(
                "provider_hub: rejecting archive with invalid member name for %s",
                getattr(subtitle, "provider_name", ""),
            )
            raise _archive_rejection(
                subtitle,
                archive,
                "Archive member must be a non-empty string",
            )
        if _is_unsafe_archive_member_name(name, disk_extracted=disk_extracted):
            logger.warning(
                "provider_hub: rejecting archive with unsafe member path for %s",
                getattr(subtitle, "provider_name", ""),
            )
            raise _archive_rejection(
                subtitle,
                archive,
                "Archive member has an unsafe path",
            )


def _is_unsafe_archive_member_name(name: str, *, disk_extracted: bool = False) -> bool:
    normalized = name.replace("\\", "/")
    return bool(
        normalized.startswith("/")
        or ".." in normalized.split("/")
        or re.match(r"^[A-Za-z]:", normalized)
        or "\0" in normalized
        or (disk_extracted and ":" in normalized)
    )


def _validate_archive_member_name(name, disk_extracted=False):
    if not isinstance(name, str) or not name:
        raise WorkerProtocolError("archive member must be a non-empty string")
    if _is_unsafe_archive_member_name(name, disk_extracted=disk_extracted):
        raise WorkerProtocolError("archive member has an unsafe path")


def _archive_rejection(subtitle, archive, reason, *, include_members: bool = True):
    """Describe ordinary mismatch without retaining paths, URLs or archive bytes."""

    def safe_label(value, limit):
        return re.sub(r"[^a-zA-Z0-9_. ()-]", "_", str(value or ""))[:limit]

    members = []
    if archive is not None and include_members:
        try:
            raw_names = archive.namelist()[:8]
        except Exception:
            raw_names = []
        for name in raw_names:
            basename = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
            basename = basename.split("?", 1)[0].split("#", 1)[0]
            members.append(safe_label(basename, 80))
    identifier = str(getattr(subtitle, "worker_id", ""))
    language = getattr(subtitle, "language", None)
    archive_name = type(archive).__name__ if archive is not None else "None"
    return SubtitleCandidateRejected(
        f"{reason}; provider={safe_label(getattr(subtitle, 'provider_name', ''), 48)} "
        f"result_sha256={hashlib.sha256(identifier.encode()).hexdigest()[:16]} "
        f"season={safe_label(getattr(subtitle, 'season', None), 12)} "
        f"episode={safe_label(getattr(subtitle, 'episode', None), 12)} "
        f"language={safe_label(getattr(language, 'basename', None), 24)} "
        f"archive={archive_name} members={members!r}"
    )


def _list_archive_members(archive):
    """Member names offered to the worker for language selection.

    Deliberately the same call the selector uses, so the list a plugin pins from and
    the list the picker chooses from can never disagree about a given archive.
    Extraction guards (_guard_archive_members) still apply on read.
    """
    from subliminal_patch.providers.utils import list_subtitle_members

    return list_subtitle_members(archive, ARCHIVE_MEMBER_EXTENSIONS)


def _is_safe_extracted_file(full_path: str, safe_root: str) -> bool:
    """Reject anything that is not a regular file inside the extraction directory.

    An archive member is attacker-controlled: a hostile provider can ship a symlink
    named like a subtitle and pointed at any file this process can read. os.walk()
    does not descend into symlinked directories, but a symlinked file still shows up
    in ``files`` and opening it reads the link target, so the subtitle Bazarr writes
    next to the video would be the host's own config.
    """
    if os.path.islink(full_path):
        logger.warning(
            "provider_hub: skipping symlink member in archive: %s", full_path
        )
        return False

    real_path = os.path.realpath(full_path)
    if real_path != safe_root and not real_path.startswith(safe_root + os.sep):
        logger.warning(
            "provider_hub: skipping archive member escaping the temp directory: %s",
            full_path,
        )
        return False

    if not os.path.isfile(real_path):
        logger.warning(
            "provider_hub: skipping non-regular archive member: %s", full_path
        )
        return False

    return True


_SEVEN_ZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
_ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


class _SevenZipArchive:
    """A minimal zip/rar-like view over py7zr so get_subtitle_from_archive and the bomb
    guard work on 7z archives unchanged. py7zr (a bazarr host dependency) extracts to
    disk, so read() extracts one member into a temp dir and returns its bytes."""

    def __init__(self, data: bytes):
        self._data = data

    def _open(self):
        import io as _io

        import py7zr

        return py7zr.SevenZipFile(_io.BytesIO(self._data))

    def namelist(self):
        with self._open() as archive:
            return archive.getnames()

    def infolist(self):
        with self._open() as archive:
            return archive.list()

    def read(self, name: str) -> bytes:
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            safe_root = os.path.realpath(tmp)
            with self._open() as archive:
                archive.extract(path=tmp, targets=[name])
            # py7zr preserves the archived file's mode, which can drop the owner read
            # bit; make directories traversable and files readable before reading.
            for root, dirs, files in os.walk(tmp):
                for directory in dirs:
                    try:
                        os.chmod(os.path.join(root, directory), 0o700)
                    except OSError:  # pragma: no cover
                        pass
                for filename in files:
                    path = os.path.join(root, filename)
                    if not _is_safe_extracted_file(path, safe_root):
                        continue
                    try:
                        os.chmod(path, 0o600)
                    except OSError:  # pragma: no cover
                        pass
                    with open(path, "rb") as handle:
                        return handle.read()
        raise WorkerProtocolError(
            f"download.archive_b64 7z member could not be read: {name}"
        )


def _seven_zip_archive(raw: bytes):
    if not raw.startswith(_SEVEN_ZIP_MAGIC):
        return None
    try:
        import py7zr  # noqa: F401
    except Exception:  # pragma: no cover - py7zr is a declared host dependency
        return None
    return _SevenZipArchive(raw)


def _numbered_episode_members(archive, season, episode, *, forced):
    """Use the archive selector's episode numbers within a single named season."""
    from guessit import guessit
    from subliminal_patch.providers.utils import _contains_number

    if type(season) is not int or type(episode) is not int:
        return []
    matching = []
    for name in _list_archive_members(archive):
        if not forced and os.path.splitext(name.lower())[0].endswith("forced"):
            continue
        guessed = guessit(name, options={"type": "episode"})
        if guessed.get("season") == season and _contains_number(
            guessed.get("episode"), episode
        ):
            matching.append(name)
    return matching


def _extract_archive_content(
    subtitle: HubWorkerSubtitle,
    payload: dict[str, Any],
    archive,
    select_member_cb=None,
) -> tuple[bytes, str]:
    from subliminal.subtitle import fix_line_ending
    from subliminal_patch.providers.utils import get_subtitle_from_archive

    for flag in ("select_member", "first_subtitle"):
        if flag in payload and not isinstance(payload[flag], bool):
            raise WorkerProtocolError(f"download.{flag} must be a boolean")
    episode = payload.get("episode")
    episodes = episode if isinstance(episode, (list, tuple)) else [episode]
    if any(
        value is not None and (type(value) is not int or value < 0)
        for value in episodes
    ):
        raise WorkerProtocolError("download.episode must contain non-negative integers")
    season = payload.get("season")
    if season is not None and (type(season) is not int or season < 0):
        raise WorkerProtocolError("download.season must be a non-negative integer")
    member = payload.get("member")
    if member is not None:
        _validate_archive_member_name(
            member, disk_extracted=isinstance(archive, _SevenZipArchive)
        )
    _guard_archive_members(archive, subtitle=subtitle)
    context = getattr(subtitle, "_requested_archive_context", None)
    forced = bool(getattr(getattr(subtitle, "language", None), "forced", False))
    strict_members = None
    if context and context.get("strict_numbering"):
        strict_members = _numbered_episode_members(
            archive, context.get("season"), context.get("episode"), forced=forced
        )

    def _require_unambiguous(selected_member):
        if strict_members is not None and strict_members.count(selected_member) != 1:
            raise _archive_rejection(
                subtitle,
                archive,
                "No unambiguous member for the selected episode numbering",
            )

    def _episode_pick():
        if strict_members is not None:
            if len(strict_members) != 1:
                raise _archive_rejection(
                    subtitle,
                    archive,
                    "No unambiguous member for the selected episode numbering",
                )
            chosen = strict_members[0]
            return fix_line_ending(archive.read(chosen)), chosen
        if context is None:
            context_season = getattr(subtitle, "season", None)
            if context_season is None:
                context_season = season
            picked_episode = payload.get("episode")
            if isinstance(picked_episode, (list, tuple)):
                picked_episode = picked_episode[0] if picked_episode else None
        else:
            # An absent requested number is intentional, including movie searches.
            context_season = context.get("season")
            requested_episodes = (
                context.get("episode"),
                context.get("absolute_episode"),
            )
            picked_episode = (
                tuple(
                    value
                    for value in requested_episodes
                    if type(value) is int and value >= 0
                )
                or None
            )
        picked = get_subtitle_from_archive(
            archive,
            forced=forced,
            episode=picked_episode,
            season=context_season,
            episode_title=payload.get("episode_title"),
            get_first_subtitle=bool(payload.get("first_subtitle")),
            extensions=ARCHIVE_MEMBER_EXTENSIONS,
            match_episode_context=True,
            log_member_names=False,
        )
        if picked is None:
            raise _archive_rejection(subtitle, archive, "No usable subtitle member")
        return picked, payload.get("filename") or ""

    if member is not None:
        if member not in set(archive.namelist()):
            raise _archive_rejection(
                subtitle, archive, "Pinned subtitle member is absent"
            )
        _require_unambiguous(member)
        return fix_line_ending(archive.read(member)), member

    if payload.get("select_member"):
        # Host lists the members; the worker language-pins one (tri-state pin/defer/reject).
        # This is the only way to language-select rar/7z, which the stdlib-only worker
        # cannot list. "defer" => episode pick; "reject" => skip this candidate.
        if select_member_cb is None:
            raise WorkerProtocolError("download.select_member requires a selector")
        if strict_members == []:
            raise _archive_rejection(
                subtitle,
                archive,
                "No unambiguous member for the selected episode numbering",
            )
        offered_members = tuple(
            _list_archive_members(archive) if strict_members is None else strict_members
        )
        result = select_member_cb(list(offered_members))
        if not isinstance(result, dict):
            raise WorkerProtocolError("select_archive_member must return an object")
        decision = result.get("decision")
        if decision in ("defer", "reject") and result.get("member") is not None:
            raise WorkerProtocolError(
                "select_archive_member may only name a member when pinning"
            )
        if decision == "pin":
            chosen = result.get("member")
            if not isinstance(chosen, str):
                raise WorkerProtocolError(
                    "select_archive_member pinned member must be a string"
                )
            _validate_archive_member_name(
                chosen, disk_extracted=isinstance(archive, _SevenZipArchive)
            )
            _require_unambiguous(chosen)
            if chosen not in offered_members:
                raise WorkerProtocolError(
                    "select_archive_member pinned a member outside the offered subtitles"
                )
            return fix_line_ending(archive.read(chosen)), chosen
        if decision == "defer":
            return _episode_pick()
        if decision == "reject":
            raise _archive_rejection(subtitle, archive, "No matching subtitle language")
        raise WorkerProtocolError("select_archive_member returned an invalid decision")

    return _episode_pick()


def _worker_archive_to_content(
    subtitle: HubWorkerSubtitle,
    payload: dict[str, Any],
    archive_b64: str,
    select_member_cb=None,
) -> bool:
    """Extract a subtitle from an archive the worker handed back.

    The worker returns the raw zip/rar bytes and, when it chose one during search,
    the member name. Bazarr extracts with its own rarfile/zipfile stack, so provider
    bundles never carry an archive binary (no py7zz), and the encoding is left to
    Subtitle.normalize() rather than being guessed inside the worker.
    """
    from subliminal_patch.providers.utils import get_archive_from_bytes

    if len(archive_b64) > _MAX_ARCHIVE_BYTES * 4 // 3 + 16:
        raise WorkerProtocolError(
            "download.archive_b64 exceeds the maximum archive size"
        )
    raw = base64.b64decode(archive_b64.encode("ascii"), validate=True)
    if len(raw) > _MAX_ARCHIVE_BYTES:
        raise WorkerProtocolError(
            "download.archive_b64 exceeds the maximum archive size"
        )
    expected_hash = payload.get("archive_sha256")
    if expected_hash:
        if hashlib.sha256(raw).hexdigest() != str(expected_hash).lower():
            raise WorkerProtocolError("download.archive_sha256 mismatch")

    corrupt_errors = _corrupt_archive_errors()
    try:
        archive = get_archive_from_bytes(raw)
    except corrupt_errors as error:
        logger.warning(
            "provider_hub: could not open archive for %s: %r",
            getattr(subtitle, "provider_name", ""),
            error,
        )
        raise _archive_rejection(
            subtitle, None, "Unreadable or corrupt subtitle archive"
        ) from error
    if archive is None:
        archive = _seven_zip_archive(raw)
    if archive is None:
        if raw.startswith(_ZIP_MAGIC_PREFIXES):
            logger.warning(
                "provider_hub: could not open corrupt zip archive for %s",
                getattr(subtitle, "provider_name", ""),
            )
            raise _archive_rejection(
                subtitle, None, "Unreadable or corrupt subtitle archive"
            )
        raise WorkerProtocolError(
            "download.archive_b64 is not a zip, rar, or 7z archive"
        )
    try:
        content, chosen = _extract_archive_content(
            subtitle, payload, archive, select_member_cb=select_member_cb
        )
    except corrupt_errors as error:
        logger.warning(
            "provider_hub: could not extract archive for %s: %r",
            getattr(subtitle, "provider_name", ""),
            error,
        )
        raise _archive_rejection(
            subtitle, archive, "Unreadable or corrupt subtitle archive"
        ) from error

    subtitle.content = content
    # Prefer what the member actually is over a worker-supplied format: the worker's
    # format can be stale or wrong (e.g. an SRT member labeled "vtt"), which would
    # otherwise save SRT bytes to a .vtt file. The episode picker does not report
    # which member it chose, so when the name is unknown the bytes decide. Fall back
    # to the worker format, then the existing one.
    subtitle.format = (
        _format_from_member(chosen, content)
        or _sniffed_format(content)
        or payload.get("format")
        or getattr(subtitle, "format", "srt")
    )
    # Clear any encoding carried over from search (e.g. via the display attribute splat)
    # so Subtitle.normalize()/chardet detects it from the extracted bytes, the same as
    # native subliminal providers; do not let a stale or worker-supplied guess pin it.
    subtitle.encoding = None
    subtitle._guessed_encoding = None
    return True
