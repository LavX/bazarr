# coding=utf-8
"""Local subtitle discovery, content language detection, and translation bridge for Auto Translate."""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Sequence

from charset_normalizer import detect as detect_charset
from guess_language import guess_language
import pysubs2

logger = logging.getLogger(__name__)

_SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")
_EMBEDDED_TEXT_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text"})
_MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024
_DEFAULT_SAMPLE_BYTES = 65536
_DEFAULT_MAX_CUES = 120
_MIN_DETECT_ALPHA_CHARS = 40

_TIMESTAMP_RE = re.compile(
    r"^\d{1,2}:\d{2}:\d{2}[,.]\d{2,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{2,3}"
)
_CUE_INDEX_RE = re.compile(r"^\d+$")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SDH_BRACKET_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_CREDIT_RE = re.compile(
    r"(?:https?://|www\.|opensubtitles|subdl|subtitlecat|#\s*subtitles|\bsynced\s+and\s+corrected\b)",
    re.IGNORECASE,
)
_HI_TOKENS = frozenset({"hi", "sdh", "cc"})
_FORCED_TOKENS = frozenset({"forced", "force"})
_NON_LANG_TOKENS = frozenset(
    {
        "default",
        "sdh",
        "hi",
        "cc",
        "forced",
        "force",
        "signs",
        "songs",
        "full",
        "commentary",
        "hearing",
        "impaired",
        "srt",
        "ass",
        "ssa",
        "vtt",
    }
)
_SPECIAL_TARGET_CODES = {
    ("por", "BR"): "pb",
    ("zho", "TW"): "zt",
    ("spa", "MX"): "mx",
}
_SUBRIP_STYLE_MARKER = re.compile(r"\{\\([bius])([01])\}")


@dataclass
class LocalSourceCandidate:
    """One candidate local subtitle file or embedded subtitle track."""

    kind: str  # "external" | "embedded"
    video_path: str
    source_path: str | None
    stream_index: int | None
    codec: str | None
    declared_lang: str | None
    detected_lang: str | None
    effective_lang: str | None
    hi: bool
    ext_or_codec: str
    display_name: str


def _alpha2_from_alpha3_safe(code: str | None) -> str | None:
    if not code:
        return None
    cleaned = str(code).strip().lower()
    if len(cleaned) == 2 and cleaned.isalpha():
        return cleaned
    try:
        from languages.get_languages import alpha2_from_alpha3

        mapped = alpha2_from_alpha3(cleaned)
        if mapped:
            return mapped.lower()
    except Exception:
        pass
    try:
        from subzero.language import Language

        lang = Language(cleaned[:3])
        alpha2 = getattr(lang, "alpha2", None)
        if isinstance(alpha2, str) and len(alpha2) == 2:
            return alpha2.lower()
    except Exception:
        pass
    return None


def _language_name_safe(alpha2: str | None) -> str | None:
    if not alpha2:
        return None
    try:
        from languages.get_languages import language_from_alpha2

        name = language_from_alpha2(alpha2)
        if name:
            return name
    except Exception:
        pass
    try:
        from subzero.language import Language

        name = getattr(Language.fromalpha2(alpha2[:2].lower()), "name", None)
        if name:
            return name
    except Exception:
        pass
    return alpha2.upper()


def _alpha3_from_alpha2_safe(code: str | None) -> str | None:
    if not code:
        return None
    cleaned = str(code).strip().lower()
    if len(cleaned) == 3 and cleaned.isalpha():
        return cleaned
    try:
        from languages.get_languages import alpha3_from_alpha2

        mapped = alpha3_from_alpha2(cleaned)
        if mapped:
            return mapped.lower()
    except Exception:
        pass
    try:
        from subzero.language import Language

        alpha3 = getattr(Language.fromalpha2(cleaned[:2]), "alpha3", None)
        if isinstance(alpha3, str) and len(alpha3) == 3:
            return alpha3.lower()
    except Exception:
        pass
    return cleaned


def _language_name_from_alpha3_safe(
    alpha3: str | None, fallback: str | None = None
) -> str | None:
    if alpha3:
        try:
            from languages.get_languages import language_from_alpha3

            name = language_from_alpha3(alpha3)
            if name:
                return name
        except Exception:
            pass
        try:
            from subzero.language import Language

            name = getattr(Language(alpha3[:3].lower()), "name", None)
            if name:
                return name
        except Exception:
            pass
    return _language_name_safe(fallback) or fallback


def _normalize_alpha2(code: Any) -> str | None:
    """Normalize a language tag or code to lowercase ISO 639-1 alpha-2, or None."""
    if not code or not isinstance(code, str):
        return None
    raw = code.strip().lower().replace("_", "-")
    if not raw or raw in {"unknown", "und", "none", "null", "zxx", "mul", "mis"}:
        return None
    base = raw.split("-", 1)[0]
    if base in {"pb", "pt-br"} or raw == "pt-br":
        return "pt"
    if base in {"zt", "zh-tw", "zh-hant"} or raw in {"zh-tw", "zh-hant"}:
        return "zh"
    if base == "mx":
        return "es"
    if len(base) == 2 and base.isalpha():
        return base
    if len(base) == 3 and base.isalpha():
        return _alpha2_from_alpha3_safe(base)
    return None


def _target_to_codes(target_language: Any) -> tuple[str | None, str | None, bool]:
    """Return ``(bazarr_target_code, normalized_alpha2, is_hi)`` for a subzero Language."""
    alpha3 = str(getattr(target_language, "alpha3", "") or "").lower()
    country = str(getattr(target_language, "country", "") or "").upper()
    is_hi = bool(getattr(target_language, "hi", False))
    special = _SPECIAL_TARGET_CODES.get((alpha3, country))
    alpha2 = _alpha2_from_alpha3_safe(alpha3) or _normalize_alpha2(alpha3)
    target_code = special or alpha2
    return target_code, alpha2, is_hi


def _decode_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    detected = detect_charset(raw)
    encoding = detected.get("encoding") if isinstance(detected, dict) else None
    for candidate in (encoding, "utf-8-sig", "utf-8", "cp1252", "latin-1"):
        if not candidate:
            continue
        try:
            return raw.decode(candidate, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="ignore")


def _clean_dialogue_line(line: str) -> str:
    text = _ASS_TAG_RE.sub(" ", line)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _SDH_BRACKET_RE.sub(" ", text)
    text = " ".join(text.split()).strip()
    if not text or _CREDIT_RE.search(text):
        return ""
    alpha_count = sum(1 for ch in text if ch.isalpha())
    return text if alpha_count >= 3 else ""


def extract_dialogue_sample(raw_text: str, *, max_cues: int = _DEFAULT_MAX_CUES) -> str:
    """Strip timing, markup, and SDH noise so language detection sees only dialogue."""
    if not raw_text:
        return ""
    lines_out: list[str] = []
    parsed_lines: list[str] | None = None
    try:
        subs = pysubs2.SSAFile.from_string(raw_text)
        if len(subs) > 0:
            parsed_lines = [cue.plaintext for cue in subs]
    except Exception:
        parsed_lines = None

    if parsed_lines is not None:
        for cue_text in parsed_lines:
            for part in cue_text.splitlines():
                cleaned = _clean_dialogue_line(part)
                if cleaned:
                    lines_out.append(cleaned)
                    if len(lines_out) >= max_cues:
                        return "\n".join(lines_out)
        if lines_out:
            return "\n".join(lines_out)

    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "WEBVTT" or upper.startswith(
            ("NOTE", "STYLE", "REGION", "[SCRIPT INFO]", "[V4")
        ):
            continue
        if _CUE_INDEX_RE.match(stripped) or _TIMESTAMP_RE.match(stripped):
            continue
        cleaned = _clean_dialogue_line(stripped)
        if cleaned:
            lines_out.append(cleaned)
            if len(lines_out) >= max_cues:
                break
    return "\n".join(lines_out)


def detect_subtitle_language_from_text(
    raw_text: str,
    *,
    max_cues: int = _DEFAULT_MAX_CUES,
) -> str | None:
    """Detect the ISO 639-1 alpha-2 language of raw subtitle text."""
    sample = extract_dialogue_sample(raw_text, max_cues=max_cues)
    if sum(1 for ch in sample if ch.isalpha()) < _MIN_DETECT_ALPHA_CHARS:
        return None
    try:
        guessed = guess_language(sample)
    except Exception:
        logger.debug("Language guess failed", exc_info=True)
        return None
    return _normalize_alpha2(guessed)


def detect_subtitle_language(
    source: str | os.PathLike[str],
    *,
    max_bytes: int = _DEFAULT_SAMPLE_BYTES,
    max_cues: int = _DEFAULT_MAX_CUES,
) -> str | None:
    """Read a prefix of a subtitle file and detect its dialogue language as alpha-2."""
    path = os.fspath(source)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(max_bytes)
    except OSError:
        return None
    return detect_subtitle_language_from_text(_decode_bytes(raw), max_cues=max_cues)


def _is_sync_artifact(path: str) -> bool:
    try:
        from subtitles.tools.subsync_engines import is_sync_engine_output

        return bool(is_sync_engine_output(path))
    except Exception:
        return False


def _parse_external_filename(
    filename: str,
    video_stem: str,
    *,
    inside_video_folder: bool,
) -> tuple[str | None, bool, bool]:
    """Return ``(declared_alpha2, is_hi, is_forced)`` for a sidecar file, or skip marker."""
    stem = os.path.splitext(filename)[0]
    lower_stem = stem.lower()
    lower_video_stem = video_stem.lower()

    if lower_stem.startswith(lower_video_stem):
        suffix = stem[len(video_stem) :]
        if suffix and suffix[0] not in (".", "_", "-", " "):
            if not inside_video_folder:
                return None, False, True
            tokens = [tok for tok in re.split(r"[._\-\s]+", stem) if tok]
        else:
            tokens = [tok for tok in re.split(r"[._\-\s]+", suffix) if tok]
    elif inside_video_folder:
        tokens = [tok for tok in re.split(r"[._\-\s]+", stem) if tok]
    else:
        return None, False, True

    lowered = [tok.lower() for tok in tokens]
    if any(tok.startswith("combined-") or tok == "combined" for tok in lowered):
        return None, False, True
    is_forced = any(tok in _FORCED_TOKENS for tok in lowered)
    is_hi = any(tok in _HI_TOKENS for tok in lowered)

    declared: str | None = None
    for tok in lowered:
        if tok in _NON_LANG_TOKENS or tok.isdigit():
            continue
        norm = _normalize_alpha2(tok)
        if norm is not None:
            declared = norm
    return declared, is_hi, is_forced


def _scan_external_candidates(
    video_path: str,
    target_alpha2: str | None,
    *,
    verify_source_language: bool,
) -> list[LocalSourceCandidate]:
    video_dir = os.path.dirname(video_path)
    if not video_dir or not os.path.isdir(video_dir):
        return []
    video_stem = os.path.splitext(os.path.basename(video_path))[0]

    search_dirs: list[tuple[str, bool]] = [(video_dir, False)]
    for folder in ("Subs", "Subtitles", "subs", "subtitles"):
        sub_dir = os.path.join(video_dir, folder)
        if os.path.isdir(sub_dir):
            search_dirs.append((sub_dir, False))
            per_video_dir = os.path.join(sub_dir, video_stem)
            if os.path.isdir(per_video_dir):
                search_dirs.append((per_video_dir, True))

    try:
        from utilities.helper import get_target_folder

        target_folder = get_target_folder(video_path, create=False)
    except Exception:
        target_folder = None
    if target_folder and os.path.isdir(target_folder):
        search_dirs.append((target_folder, False))
        per_video_target = os.path.join(target_folder, video_stem)
        if os.path.isdir(per_video_target):
            search_dirs.append((per_video_target, True))

    seen_paths: set[str] = set()
    candidates: list[LocalSourceCandidate] = []
    for directory, inside_video_folder in search_dirs:
        try:
            entries = sorted(os.listdir(directory))
        except OSError:
            continue
        for entry in entries:
            ext = os.path.splitext(entry)[1].lower()
            if ext not in _SUBTITLE_EXTENSIONS:
                continue
            full_path = os.path.join(directory, entry)
            real = os.path.realpath(full_path)
            if real in seen_paths or not os.path.isfile(full_path):
                continue
            seen_paths.add(real)
            try:
                size = os.path.getsize(full_path)
            except OSError:
                continue
            if size == 0 or size > _MAX_SCAN_FILE_BYTES:
                continue
            if _is_sync_artifact(full_path):
                continue

            declared_lang, is_hi, skip = _parse_external_filename(
                entry, video_stem, inside_video_folder=inside_video_folder
            )
            if skip:
                continue

            detected_lang: str | None = None
            if declared_lang is None or verify_source_language:
                detected_lang = detect_subtitle_language(full_path)
                if target_alpha2 and detected_lang == target_alpha2:
                    logger.debug(
                        "AutoTranslate skipping %s: content detected as target language %s",
                        entry,
                        target_alpha2,
                    )
                    continue

            effective_lang = detected_lang or declared_lang
            if target_alpha2 and effective_lang == target_alpha2:
                continue

            candidates.append(
                LocalSourceCandidate(
                    kind="external",
                    video_path=video_path,
                    source_path=full_path,
                    stream_index=None,
                    codec=ext.lstrip("."),
                    declared_lang=declared_lang,
                    detected_lang=detected_lang,
                    effective_lang=effective_lang,
                    hi=is_hi,
                    ext_or_codec=ext.lstrip("."),
                    display_name=entry,
                )
            )
    return candidates


def _resolve_binary(name: str, configured: str | None = None) -> str | None:
    if configured and os.path.exists(configured):
        return configured
    try:
        from utilities.binaries import get_binary

        return get_binary(name)
    except Exception:
        return None


@functools.lru_cache(maxsize=512)
def _probe_embedded_streams_cached(
    video_path: str,
    file_size: int,
    file_mtime: int,
    ffprobe_path: str,
) -> tuple[dict[str, Any], ...]:
    del file_size, file_mtime
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "s",
        "-show_entries",
        "stream=index,codec_name:stream_tags=language,title:stream_disposition=hearing_impaired,forced",
        "-of",
        "json",
        video_path,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except Exception:
        logger.debug("AutoTranslate ffprobe failed for %s", video_path, exc_info=True)
        return ()
    if proc.returncode != 0 or not proc.stdout.strip():
        return ()
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return ()
    streams = payload.get("streams")
    if not isinstance(streams, list):
        return ()
    return tuple(stream for stream in streams if isinstance(stream, dict))


def _scan_embedded_candidates(
    video_path: str,
    target_alpha2: str | None,
    *,
    included_codecs: Sequence[str] | None = None,
    ffprobe_path: str | None = None,
) -> list[LocalSourceCandidate]:
    probe_bin = _resolve_binary("ffprobe", ffprobe_path)
    if not probe_bin:
        return []
    try:
        st = os.stat(video_path)
    except OSError:
        return []

    streams = _probe_embedded_streams_cached(
        video_path, st.st_size, int(st.st_mtime), probe_bin
    )
    if not streams:
        return []

    allowed_codecs = set(_EMBEDDED_TEXT_CODECS)
    if included_codecs:
        requested = {str(c).strip().lower() for c in included_codecs if str(c).strip()}
        if requested:
            allowed_codecs &= requested

    candidates: list[LocalSourceCandidate] = []
    for ordinal, stream in enumerate(streams):
        codec = str(stream.get("codec_name") or "").strip().lower()
        if codec not in allowed_codecs:
            continue
        disposition = stream.get("disposition") or {}
        tags = stream.get("tags") or {}
        title = str(tags.get("title") or "").strip()
        if int(disposition.get("forced") or 0) == 1:
            continue
        if re.search(r"\bforced\b", title, re.IGNORECASE):
            continue

        declared_lang = _normalize_alpha2(tags.get("language"))
        if target_alpha2 and declared_lang == target_alpha2:
            continue

        is_hi = bool(int(disposition.get("hearing_impaired") or 0)) or bool(
            re.search(r"\b(sdh|hi|cc)\b", title, re.IGNORECASE)
        )
        label_lang = declared_lang or "und"
        candidates.append(
            LocalSourceCandidate(
                kind="embedded",
                video_path=video_path,
                source_path=None,
                stream_index=ordinal,
                codec=codec,
                declared_lang=declared_lang,
                detected_lang=None,
                effective_lang=declared_lang,
                hi=is_hi,
                ext_or_codec=codec,
                display_name=f"{os.path.basename(video_path)} (embedded #{ordinal}: {label_lang}, {codec})",
            )
        )
    return candidates


def discover_translation_sources(
    video_path: str,
    target_language: Any,
    *,
    source_priority: str = "external_first",
    preferred_source_languages: Sequence[str] | None = None,
    allow_any_source_language: bool = True,
    verify_source_language: bool = True,
    hi_fallback: bool = True,
    included_codecs: Sequence[str] | None = None,
    ffprobe_path: str | None = None,
) -> list[LocalSourceCandidate]:
    """Find and rank candidate local external files and embedded tracks for translation."""
    if not video_path or not os.path.isfile(video_path):
        return []

    _target_code, target_alpha2, target_hi = _target_to_codes(target_language)
    want_external = source_priority in (
        "external_first",
        "embedded_first",
        "external_only",
    )
    want_embedded = source_priority in (
        "external_first",
        "embedded_first",
        "embedded_only",
    )

    raw_candidates: list[LocalSourceCandidate] = []
    if want_external:
        raw_candidates.extend(
            _scan_external_candidates(
                video_path,
                target_alpha2,
                verify_source_language=verify_source_language,
            )
        )
    if want_embedded:
        raw_candidates.extend(
            _scan_embedded_candidates(
                video_path,
                target_alpha2,
                included_codecs=included_codecs,
                ffprobe_path=ffprobe_path,
            )
        )

    preferred: list[str] = []
    for lang in (
        preferred_source_languages if preferred_source_languages is not None else ["en"]
    ):
        norm = _normalize_alpha2(lang)
        if norm and norm not in preferred:
            preferred.append(norm)
    preferred_index = {code: idx for idx, code in enumerate(preferred)}

    filtered: list[LocalSourceCandidate] = []
    for item in raw_candidates:
        if not allow_any_source_language:
            if item.effective_lang not in preferred_index:
                continue
        if not hi_fallback and not target_hi and item.hi:
            continue
        filtered.append(item)

    codec_rank = {
        "srt": 0,
        "subrip": 0,
        "ass": 1,
        "ssa": 2,
        "webvtt": 3,
        "vtt": 3,
        "mov_text": 4,
    }

    def sort_key(item: LocalSourceCandidate) -> tuple[int, int, int, int, str]:
        if source_priority == "embedded_first":
            kind_rank = 0 if item.kind == "embedded" else 1
        else:
            kind_rank = 0 if item.kind == "external" else 1

        if item.effective_lang in preferred_index:
            lang_rank = preferred_index[item.effective_lang]
        elif item.effective_lang is not None:
            lang_rank = len(preferred_index) + 1
        else:
            lang_rank = len(preferred_index) + 2

        hi_mismatch_rank = 0 if item.hi == target_hi else 1
        fmt_rank = codec_rank.get(item.ext_or_codec, 9)
        return (kind_rank, lang_rank, hi_mismatch_rank, fmt_rank, item.display_name)

    filtered.sort(key=sort_key)
    return filtered[:3]


def _extracted_dir() -> str:
    try:
        from subtitles.tools.translate.batch import extracted_subtitles_dir

        return extracted_subtitles_dir()
    except Exception:
        import tempfile

        return os.path.join(tempfile.gettempdir(), "bazarr_autotranslate")


def _extracted_key(video_path: str) -> str:
    try:
        from subtitles.tools.translate.batch import extracted_subtitle_key

        return extracted_subtitle_key(video_path)
    except Exception:
        import hashlib

        return hashlib.sha256(video_path.encode("utf-8", errors="ignore")).hexdigest()


def extract_embedded_stream(
    video_path: str,
    stream_ordinal: int,
    *,
    ffmpeg_path: str | None = None,
    timeout: int = 600,
) -> str | None:
    """Extract subtitle stream ``0:s:<stream_ordinal>`` to cache as SRT using atomic rename."""
    ffmpeg_bin = _resolve_binary("ffmpeg", ffmpeg_path)
    if not ffmpeg_bin:
        logger.error("AutoTranslate: ffmpeg binary not found")
        return None
    cache_dir = _extracted_dir()
    os.makedirs(cache_dir, exist_ok=True)
    video_hash = _extracted_key(video_path)
    output_path = os.path.join(cache_dir, f"{video_hash}.stream{stream_ordinal}.srt")
    if os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
        return output_path

    temp_path = f"{output_path}.{uuid.uuid4().hex}.part.srt"
    cmd = [
        ffmpeg_bin,
        "-y",
        "-loglevel",
        "error",
        "-i",
        video_path,
        "-map",
        f"0:s:{stream_ordinal}",
        "-c:s",
        "srt",
        "-f",
        "srt",
        temp_path,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout)),
            check=False,
        )
        if (
            proc.returncode == 0
            and os.path.isfile(temp_path)
            and os.path.getsize(temp_path) > 0
        ):
            os.replace(temp_path, output_path)
            return output_path
        logger.warning(
            "AutoTranslate failed extracting stream %s from %s: %s",
            stream_ordinal,
            video_path,
            (proc.stderr or "").strip(),
        )
    except Exception:
        logger.warning(
            "AutoTranslate ffmpeg extraction failed for %s", video_path, exc_info=True
        )
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
    return None


def _subrip_worker_text(cue: pysubs2.SSAEvent) -> str:
    plain = cue.plaintext
    if not plain.strip():
        return plain
    styled = _SUBRIP_STYLE_MARKER.sub(
        lambda m: f"<{m.group(1)}>" if m.group(2) == "1" else f"</{m.group(1)}>",
        cue.text,
    )
    if styled == cue.text or cue.OVERRIDE_SEQUENCE.search(styled):
        return plain
    return pysubs2.SSAEvent(text=styled).plaintext


def _load_pysubs2(source_path: str) -> pysubs2.SSAFile | None:
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    if not raw:
        return None
    detected = detect_charset(raw[:_DEFAULT_SAMPLE_BYTES])
    encoding = detected.get("encoding") if isinstance(detected, dict) else None
    for candidate in (encoding, "utf-8-sig", "utf-8", "cp1252", "latin-1"):
        if not candidate:
            continue
        try:
            text = raw.decode(candidate, errors="strict")
            return pysubs2.SSAFile.from_string(text)
        except (LookupError, UnicodeDecodeError, Exception):
            continue
    try:
        return pysubs2.load(source_path)
    except Exception:
        return None


def _video_context(video: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    from subliminal.video import Episode

    if isinstance(video, Episode):
        title = getattr(video, "series", None) or getattr(video, "title", None) or ""
        season = getattr(video, "season", None)
        episode = getattr(video, "episode", None)
        ep_label = title
        if isinstance(season, int) and isinstance(episode, int):
            ep_label = f"{title} S{season:02d}E{episode:02d}"
        media = {
            "type": "episode",
            "title": ep_label
            or os.path.basename(getattr(video, "original_path", "") or ""),
            "year": getattr(video, "year", None),
            "imdb_id": getattr(video, "series_imdb_id", None)
            or getattr(video, "imdb_id", None),
        }
        history_media = {
            "media_type": "episode",
            "media_id": getattr(video, "sonarrEpisodeId", None),
            "media_title": media["title"],
            "arr_instance_id": getattr(video, "arr_instance_id", None),
        }
    else:
        title = (
            getattr(video, "title", None)
            or os.path.splitext(
                os.path.basename(getattr(video, "original_path", "") or "")
            )[0]
        )
        media = {
            "type": "movie",
            "title": title,
            "year": getattr(video, "year", None),
            "imdb_id": getattr(video, "imdb_id", None),
        }
        history_media = {
            "media_type": "movie",
            "media_id": getattr(video, "radarrId", None),
            "media_title": title,
            "arr_instance_id": getattr(video, "arr_instance_id", None),
        }
    return (
        {k: v for k, v in media.items() if v is not None},
        {k: v for k, v in history_media.items() if v is not None},
    )


def translate_candidate_to_bytes(
    candidate: LocalSourceCandidate,
    video: Any,
    target_language: Any,
    *,
    preferred_source_languages: Sequence[str] | None = None,
    allow_any_source_language: bool = True,
    verify_source_language: bool = True,
    ffmpeg_path: str | None = None,
    timeout: int = 600,
) -> tuple[bytes, str] | None:
    """Extract if needed, verify language, translate through active engine, and return SRT bytes."""
    source_path = candidate.source_path
    if candidate.kind == "embedded":
        if candidate.stream_index is None:
            return None
        source_path = extract_embedded_stream(
            candidate.video_path,
            candidate.stream_index,
            ffmpeg_path=ffmpeg_path,
            timeout=timeout,
        )
        if not source_path:
            return None

    if not source_path or not os.path.isfile(source_path):
        return None

    target_code, target_alpha2, target_hi = _target_to_codes(target_language)
    if not target_code:
        return None

    effective_lang = candidate.effective_lang
    if verify_source_language or effective_lang is None:
        detected = detect_subtitle_language(source_path)
        if detected:
            if target_alpha2 and detected == target_alpha2:
                logger.info(
                    "AutoTranslate skipping %s: detected content is already target language (%s)",
                    candidate.display_name,
                    target_alpha2,
                )
                return None
            effective_lang = detected

    if not allow_any_source_language:
        allowed = {
            norm
            for norm in (
                _normalize_alpha2(code)
                for code in (
                    preferred_source_languages
                    if preferred_source_languages is not None
                    else ["en"]
                )
            )
            if norm
        }
        if allowed and effective_lang not in allowed:
            logger.info(
                "AutoTranslate skipping %s: detected source language %s is outside allowed %s",
                candidate.display_name,
                effective_lang,
                sorted(allowed),
            )
            return None

    subs = _load_pysubs2(source_path)
    if subs is None:
        return None
    source_lines = [
        _subrip_worker_text(cue) if subs.format == "srt" else cue.plaintext
        for cue in subs
    ]
    if not any(line.strip() for line in source_lines):
        return None

    from subtitles.tools.translate.availability import runtime_active

    if runtime_active():
        result = _translate_via_runtime(
            candidate=candidate,
            source_path=source_path,
            source_lines=source_lines,
            source_lang=effective_lang,
            target_code=target_code,
            target_hi=target_hi,
            video=video,
        )
    else:
        result = _translate_via_legacy(
            source_lines=source_lines,
            source_lang=effective_lang or "en",
            target_code=target_code,
            target_hi=target_hi,
            video=video,
            source_path=source_path,
        )
    if result is None:
        return None
    translated_lines, engine_name, complete_cb, failed_cb = (*result, None)[:4]
    try:
        for cue, orig, text in zip(subs, source_lines, translated_lines):
            if text.strip() and text != orig:
                cue.text = text
        raw_srt = subs.to_string("srt")
        if complete_cb is not None:
            complete_cb()
        return raw_srt.encode("utf-8"), engine_name
    except Exception as error:
        logger.warning(
            "AutoTranslate failed serializing translated subtitle", exc_info=True
        )
        if failed_cb is not None:
            try:
                failed_cb(error)
            except Exception:
                logger.warning(
                    "AutoTranslate could not record publication failure", exc_info=True
                )
        return None


def _is_unreachable_legacy_error(error: BaseException) -> bool:
    import requests
    from deep_translator.exceptions import RequestError

    if isinstance(
        error, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
    ):
        return True
    if isinstance(error, RequestError) and str(error).startswith(
        ("Connection error", "Request timed out")
    ):
        return True
    name = type(error).__name__
    return "Connection" in name or "Timeout" in name


def _map_positioned_lines(
    answered: Any, source_lines: Sequence[str]
) -> list[str] | None:
    if not isinstance(answered, list):
        return None
    by_position = {
        item["position"]: item["line"]
        for item in answered
        if isinstance(item, dict) and isinstance(item.get("line"), str)
    }
    return [by_position.get(idx, text) for idx, text in enumerate(source_lines)]


def _build_srt_from_lines(source_lines: Sequence[str]) -> str:
    from datetime import timedelta

    import srt

    cues = [
        srt.Subtitle(
            index=idx + 1,
            start=timedelta(seconds=idx * 2),
            end=timedelta(seconds=idx * 2 + 1),
            content=line if line.strip() else " ",
        )
        for idx, line in enumerate(source_lines)
    ]
    return srt.compose(cues)


def _translate_lines_with_legacy_service(
    translator_type: str,
    *,
    source_lines: Sequence[str],
    source_lang: str,
    target_code: str,
    target_hi: bool,
    video: Any,
    source_path: str | None = None,
    engine_name: str | None = None,
    raise_on_error: bool = False,
) -> list[str] | None:
    from app.config import settings
    from subliminal.video import Episode
    from subtitles.tools.translate.services.translator_factory import TranslatorFactory

    label = engine_name or translator_type
    media_type = "episode" if isinstance(video, Episode) else "movie"
    to_lang = _alpha3_from_alpha2_safe(target_code) or target_code
    try:
        from subzero.language import Language as SubLanguage

        lang_obj: Any = SubLanguage.fromalpha2(target_code[:2].lower())
    except Exception:
        lang_obj = SimpleNamespace(alpha2=target_code)

    service = TranslatorFactory.create_translator(
        translator_type,
        source_srt_file=source_path,
        dest_srt_file=None,
        lang_obj=lang_obj,
        to_lang=to_lang,
        from_lang=source_lang,
        media_type=media_type,
        video_path=getattr(video, "original_path", None),
        orig_to_lang=target_code,
        forced=False,
        hi=target_hi,
        sonarr_series_id=None,
        sonarr_episode_id=getattr(video, "sonarrEpisodeId", None),
        radarr_id=getattr(video, "radarrId", None),
    )

    if translator_type == "lingarr":
        answered = service._translate_content(list(source_lines), job_id=None)
        mapped = _map_positioned_lines(answered, source_lines)
        if mapped is None and raise_on_error:
            raise RuntimeError(f"{label} did not return a usable translation.")
        return mapped

    if translator_type == "openrouter":
        answered = service._submit_and_poll(list(source_lines), bazarr_job_id=None)
        mapped = _map_positioned_lines(answered, source_lines)
        if mapped is None and raise_on_error:
            raise RuntimeError(f"{label} did not return a usable translation.")
        return mapped

    if translator_type == "google_translate":
        try:
            from deep_translator.exceptions import TranslationNotFound
        except Exception:  # pragma: no cover - defensive fallback
            TranslationNotFound = ()
        translated_lines: list[str] = []
        for line in source_lines:
            if not line.strip():
                translated_lines.append(line)
                continue
            try:
                translated = service._translate_text(line, job_id=None)
            except TranslationNotFound:
                translated = line
            translated_lines.append(
                translated if isinstance(translated, str) and translated else line
            )
        return translated_lines

    if translator_type == "gemini":
        import srt

        with tempfile.TemporaryDirectory(
            prefix="bazarr_autotranslate_gemini_"
        ) as tmp_dir:
            output_file = os.path.join(tmp_dir, "out.srt")
            progress_file = os.path.join(tmp_dir, ".progress")
            service.job_id = None
            service.api_keys = service._get_configured_api_keys()
            service.current_api_key = service._select_next_api_key()
            service.gemini_api_key = service.current_api_key
            service.target_language = (
                _language_name_from_alpha3_safe(to_lang, target_code) or target_code
            )
            service.source_srt_file = source_path or "autotranslate.srt"
            service.input_file = service.source_srt_file
            service.output_file = output_file
            service.progress_file = progress_file
            service.model_name = settings.translator.gemini_model
            service.batch_size = service._get_batch_size()
            service.description = ""
            service._translate_with_gemini(
                source_text=_build_srt_from_lines(source_lines)
            )
            if not os.path.isfile(output_file) or os.path.getsize(output_file) == 0:
                if raise_on_error:
                    raise RuntimeError(f"{label} did not return a usable translation.")
                return None
            with open(output_file, "r", encoding="utf-8") as handle:
                parsed = list(srt.parse(handle.read()))
            return [
                parsed[idx].content if idx < len(parsed) and line.strip() else line
                for idx, line in enumerate(source_lines)
            ]

    if hasattr(service, "_translate_content"):
        try:
            answered = service._translate_content(list(source_lines), job_id=None)
        except TypeError as exc:
            if "job_id" not in str(exc):
                raise
            answered = service._translate_content(list(source_lines))
        mapped = _map_positioned_lines(answered, source_lines)
        if mapped is None and raise_on_error:
            raise RuntimeError(f"{label} did not return a usable translation.")
        return mapped

    if raise_on_error:
        raise RuntimeError(f"{label} does not support line translation.")
    return None


def _translate_via_runtime(
    *,
    candidate: LocalSourceCandidate,
    source_path: str,
    source_lines: list[str],
    source_lang: str | None,
    target_code: str,
    target_hi: bool,
    video: Any,
) -> tuple[list[str], str, Any, Any] | None:
    from app.config import settings
    from subtitles.tools.translate.runtime.dispatch import (
        Declined,
        DispatchFailed,
        Dispatcher,
        GateClosed,
        JobSpec,
        LegacyDeclined,
        LegacyResult,
    )
    from subtitles.tools.translate.runtime.jobs import target_key

    media, history_media = _video_context(video)

    def legacy(engine, _instance):
        try:
            translated_lines = _translate_lines_with_legacy_service(
                engine.translator_type,
                source_lines=source_lines,
                source_lang=source_lang or "en",
                target_code=target_code,
                target_hi=target_hi,
                video=video,
                source_path=source_path,
                engine_name=engine.name,
                raise_on_error=True,
            )
        except Exception as error:
            if _is_unreachable_legacy_error(error):
                raise LegacyDeclined(
                    f"The {engine.name} server could not be reached."
                ) from error
            raise
        if translated_lines is None:
            raise RuntimeError(f"{engine.name} did not return a usable translation.")
        return LegacyResult(lines=translated_lines)

    source_key = f"autotranslate:{candidate.video_path}:{candidate.stream_index if candidate.kind == 'embedded' else source_path}"
    spec = JobSpec(
        source_key=source_key,
        target_key=target_key(target_code, forced=False, hi=target_hi),
        lines=list(source_lines),
        source_language=source_lang,
        target_language=target_code,
        source_name=_language_name_safe(source_lang),
        target_name=_language_name_safe(target_code),
        media=media,
        history_media=history_media,
        legacy=legacy,
    )
    try:
        outcome = Dispatcher().run(spec)
    except (GateClosed, Declined, DispatchFailed) as error:
        logger.warning(
            "AutoTranslate translation declined or failed for %s: %s",
            candidate.display_name,
            error,
        )
        return None
    except Exception:
        logger.warning(
            "AutoTranslate unexpected dispatcher failure for %s",
            candidate.display_name,
            exc_info=True,
        )
        return None
    if outcome.kind == "skipped" or not outcome.lines:
        return None
    engine_name = (
        outcome.engine_name
        or getattr(settings.translator, "translator_type", None)
        or "AI Translator"
    )
    return (
        list(outcome.lines),
        engine_name,
        outcome.complete,
        outcome.publication_failed,
    )


def _translate_via_legacy(
    *,
    source_lines: list[str],
    source_lang: str,
    target_code: str,
    target_hi: bool,
    video: Any,
    source_path: str | None = None,
) -> tuple[list[str], str, Any, Any] | None:
    from app.config import settings

    translator_type = getattr(settings.translator, "translator_type", None)
    if not translator_type or translator_type in ("None", "none", ""):
        return None
    try:
        translated_lines = _translate_lines_with_legacy_service(
            translator_type,
            source_lines=source_lines,
            source_lang=source_lang,
            target_code=target_code,
            target_hi=target_hi,
            video=video,
            source_path=source_path,
            raise_on_error=False,
        )
        if translated_lines is None:
            return None
        return translated_lines, translator_type, None, None
    except Exception:
        logger.warning("AutoTranslate legacy translation failed", exc_info=True)
        return None
