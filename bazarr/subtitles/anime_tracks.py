# coding=utf-8
"""Pure anime subtitle format, signs/songs-only, and dubtitle heuristics.

Every rule in this module is strictly opt-in per Language Profile
(``prefer_ass``, ``ignore_signs_only_tracks``, ``avoid_dubtitles`` all default
to ``False``), leaving non-anime libraries untouched.
"""

from __future__ import annotations

import os
import re
from typing import Any, Mapping

ASS_EXTENSIONS = frozenset({".ass", ".ssa"})
ASS_FORMATS = frozenset({"ass", "ssa"})

# Bounded score modifier percentages applied via ComputeScore.format_preference
# when the active Language Profile opts into anime scoring preferences.
PREFER_ASS_BONUS_PERCENT = 10
SIGNS_ONLY_PENALTY_PERCENT = 30
DUBTITLE_PENALTY_PERCENT = 30

# Signs/songs-only content thresholds for downloaded ASS/SSA candidates.
_MIN_EPISODE_DURATION_SECONDS = 300
_SIGNS_ONLY_RATIO_THRESHOLD = 0.85
_MAX_NON_SIGN_DIALOGUE_LINES = 30

_SIGNS_METADATA_RE = re.compile(
    r"(?:"
    r"\bsigns?\s*(?:&|and|/|\+|,)\s*songs?\b"
    r"|\bsongs?\s*(?:&|and|/|\+|,)\s*signs?\b"
    r"|\bsigns?\s*only\b"
    r"|\bsongs?\s*only\b"
    r"|\bforced\s*signs?\b"
    r"|\bsigns?\s*track\b"
    r"|\bs\s*&\s*s\b"
    r"|\bop\s*/\s*ed\b"
    r"|\btypesetting\s*only\b"
    r")",
    re.IGNORECASE,
)

_EXACT_SIGNS_TITLE_RE = re.compile(
    r"^\s*(?:signs?|songs?|signs?\s*(?:&|and|/|\+)\s*songs?|s&s|op/ed|forced\s*signs?)\s*$",
    re.IGNORECASE,
)

_DUBTITLE_METADATA_RE = re.compile(
    r"(?:"
    r"\bdubtitles?\b"
    r"|\bdub\s*cc\b"
    r"|\bsdh\s*dub\b"
    r"|\bdub\s*sdh\b"
    r"|\benglish\s*\(\s*dub\s*\)"
    r"|\benglish\s+dub\b"
    r"|\beng\s+dub\b"
    r"|\bdubbed\s+(?:sub|subs|subtitles?|captions?|cc)\b"
    r")",
    re.IGNORECASE,
)

_EXACT_DUBTITLE_TITLE_RE = re.compile(
    r"^\s*(?:dub|dubtitles?|english\s*\(\s*dub\s*\)|dub\s*cc)\s*$",
    re.IGNORECASE,
)

_ASS_SIGN_STYLE_RE = re.compile(
    r"(?:^|[^a-z])(?:signs?|songs?|op|ed|opening|ending|karaoke|title|caption|insert|lyric|typeset|note)(?:$|[^a-z])",
    re.IGNORECASE,
)

_ASS_POSITION_TAG_RE = re.compile(r"\\(?:pos|move|org)\s*\(", re.IGNORECASE)


def is_ass_path(path: str | None) -> bool:
    """Return True if *path* has an `.ass` or `.ssa` extension."""
    if not path or not isinstance(path, str):
        return False
    _, ext = os.path.splitext(path.strip().lower())
    return ext in ASS_EXTENSIONS


def is_ass_subtitle(subtitle: Any) -> bool:
    """Return True if a subliminal subtitle candidate is `.ass` or `.ssa`."""
    if subtitle is None:
        return False
    fmt = getattr(subtitle, "format", None)
    if isinstance(fmt, str) and fmt.strip().lower().lstrip(".") in ASS_FORMATS:
        return True
    for attr in ("filename", "storage_path", "page_link"):
        val = getattr(subtitle, attr, None)
        if isinstance(val, str) and is_ass_path(val):
            return True
    release_info = getattr(subtitle, "release_info", None)
    if isinstance(release_info, str):
        for line in release_info.splitlines():
            token = line.strip().lower()
            if token.endswith(".ass") or token.endswith(".ssa"):
                return True
    return False


def classify_track_metadata(
    *,
    title: str | None = None,
    filename: str | None = None,
    release_info: str | None = None,
    forced: bool = False,
) -> dict[str, bool]:
    """Classify embedded track titles or candidate metadata for signs-only and dubtitle cues.

    Inspects ONLY track titles, subtitle filenames, and release tags (never series/movie
    titles) so shows containing words like "Signs" or "Song" do not false-positive.
    """
    is_signs = False
    is_dubtitle = False

    if isinstance(title, str) and title.strip():
        t_clean = title.strip()
        if not forced and (
            _EXACT_SIGNS_TITLE_RE.match(t_clean) or _SIGNS_METADATA_RE.search(t_clean)
        ):
            is_signs = True
        if _EXACT_DUBTITLE_TITLE_RE.match(t_clean) or _DUBTITLE_METADATA_RE.search(
            t_clean
        ):
            is_dubtitle = True

    for raw in (filename, release_info):
        if not isinstance(raw, str) or not raw.strip():
            continue
        if not forced and _SIGNS_METADATA_RE.search(raw):
            is_signs = True
        if _DUBTITLE_METADATA_RE.search(raw):
            is_dubtitle = True

    return {"is_signs_only": is_signs, "is_dubtitle": is_dubtitle}


def classify_subtitle_candidate(
    subtitle: Any, *, forced: bool = False
) -> dict[str, bool]:
    """Inspect a subliminal subtitle candidate's metadata without reading series title."""
    if subtitle is None:
        return {"is_signs_only": False, "is_dubtitle": False}
    return classify_track_metadata(
        title=getattr(subtitle, "title", None),
        filename=getattr(subtitle, "filename", None),
        release_info=getattr(subtitle, "release_info", None),
        forced=bool(
            forced or getattr(getattr(subtitle, "language", None), "forced", False)
        ),
    )


def _decode_text_fail_open(content: bytes | str | None) -> str | None:
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if not isinstance(content, (bytes, bytearray)):
        return None
    for encoding in ("utf-8-sig", "utf-8", "utf-16", "latin-1"):
        try:
            return bytes(content).decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def is_signs_only_content(
    content: bytes | str | None,
    ext: str | None,
    *,
    duration_seconds: float | None = None,
) -> bool:
    """Lightweight ASS/SSA content heuristic to detect signs/songs-only tracks.

    Fails open (returns ``False``) for non-ASS formats, short clips (< 5 min),
    or unparseable input so ambiguous subtitles are never silently discarded.
    """
    if not content:
        return False
    norm_ext = (ext or "").strip().lower()
    if norm_ext and not norm_ext.startswith("."):
        norm_ext = "." + norm_ext
    if norm_ext not in ASS_EXTENSIONS:
        return False
    if (
        duration_seconds is not None
        and duration_seconds < _MIN_EPISODE_DURATION_SECONDS
    ):
        return False

    text = _decode_text_fail_open(content)
    if not text:
        return False

    in_events = False
    style_idx = 3
    text_idx = 9
    total_dialogue = 0
    sign_dialogue = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue
        low = line.lower()
        if low.startswith("format:"):
            cols = [c.strip().lower() for c in line.split(":", 1)[1].split(",")]
            if "style" in cols:
                style_idx = cols.index("style")
            if "text" in cols:
                text_idx = cols.index("text")
            continue
        if not low.startswith("dialogue:"):
            continue
        body = line.split(":", 1)[1]
        parts = body.split(",", text_idx)
        if len(parts) <= max(style_idx, text_idx):
            continue
        style_name = parts[style_idx].strip()
        cue_text = parts[text_idx].strip()
        if not cue_text:
            continue
        total_dialogue += 1
        if _ASS_POSITION_TAG_RE.search(cue_text) or (
            style_name and _ASS_SIGN_STYLE_RE.search(style_name)
        ):
            sign_dialogue += 1

    if total_dialogue == 0:
        return False
    non_sign = total_dialogue - sign_dialogue
    return (
        sign_dialogue / total_dialogue >= _SIGNS_ONLY_RATIO_THRESHOLD
        and non_sign < _MAX_NON_SIGN_DIALOGUE_LINES
    )


def compute_anime_score_modifier(
    subtitle: Any,
    anime_prefs: Mapping[str, bool] | None,
    *,
    target_forced: bool = False,
) -> int:
    """Return bounded signed percentage-point score adjustment for opt-in anime prefs."""
    if not anime_prefs:
        return 0
    prefer_ass = bool(anime_prefs.get("prefer_ass"))
    ignore_signs = bool(anime_prefs.get("ignore_signs_only_tracks"))
    avoid_dub = bool(anime_prefs.get("avoid_dubtitles"))
    if not (prefer_ass or ignore_signs or avoid_dub):
        return 0

    delta = 0
    if prefer_ass and is_ass_subtitle(subtitle):
        delta += PREFER_ASS_BONUS_PERCENT

    if ignore_signs or avoid_dub:
        flags = classify_subtitle_candidate(subtitle, forced=target_forced)
        if ignore_signs and not target_forced and flags["is_signs_only"]:
            delta -= SIGNS_ONLY_PENALTY_PERCENT
        if avoid_dub and flags["is_dubtitle"]:
            delta -= DUBTITLE_PENALTY_PERCENT

    return max(-100, min(100, delta))


def is_effective_ass_output(
    subtitle: Any, *, use_original_format: bool | None = None
) -> bool:
    """Return True if *subtitle* will actually be saved as `.ass` or `.ssa`.

    When ``original_format`` is disabled on a profile, ``Subtitle.is_valid()``
    converts ASS/SSA candidates to SRT before saving, so ``is_ass_subtitle()``
    (which checks source filenames and release metadata) would over-report ASS.
    """
    if subtitle is None:
        return False
    effective_original = (
        use_original_format
        if use_original_format is not None
        else getattr(subtitle, "use_original_format", None)
    )
    if effective_original is False:
        return False
    fmt = getattr(subtitle, "format", None)
    if isinstance(fmt, str) and fmt.strip():
        return fmt.strip().lower().lstrip(".") in ASS_FORMATS
    return is_ass_subtitle(subtitle)


def check_anime_candidate_guard(
    subtitle: Any,
    anime_prefs: Mapping[str, bool] | None,
    *,
    is_upgrade: bool = False,
    existing_subtitle_path: str | None = None,
    target_forced: bool = False,
    duration_seconds: float | None = None,
    downloaded: bool = True,
    use_original_format: bool | None = None,
) -> str | None:
    """Return a rejection reason string if opt-in anime profile guards block *subtitle*."""
    if not anime_prefs:
        return None
    prefer_ass = bool(anime_prefs.get("prefer_ass"))
    ignore_signs = bool(anime_prefs.get("ignore_signs_only_tracks"))
    avoid_dub = bool(anime_prefs.get("avoid_dubtitles"))
    if not (prefer_ass or ignore_signs or avoid_dub):
        return None

    flags = classify_subtitle_candidate(subtitle, forced=target_forced)
    if avoid_dub and flags["is_dubtitle"]:
        return "dubtitle_rejected"

    if ignore_signs and not target_forced:
        if flags["is_signs_only"]:
            return "signs_only_metadata"
        if downloaded:
            # Inspect raw pre-conversion bytes when original_format=False
            # caused Subtitle.is_valid() to convert ASS/SSA into SRT.
            raw_content = getattr(subtitle, "_og_content", None)
            if raw_content is None:
                raw_content = getattr(subtitle, "content", None)
            raw_fmt = getattr(subtitle, "_og_format", None) or getattr(
                subtitle, "format", None
            )
            if not raw_fmt and is_ass_subtitle(subtitle):
                raw_fmt = "ass"
            if raw_content and is_signs_only_content(
                raw_content, raw_fmt, duration_seconds=duration_seconds
            ):
                return "signs_only_content"

    if (
        is_upgrade
        and prefer_ass
        and existing_subtitle_path
        and is_ass_path(existing_subtitle_path)
    ):
        effective_original = (
            use_original_format
            if use_original_format is not None
            else getattr(subtitle, "use_original_format", None)
        )
        # Pre-download, only reject if original_format is off (guaranteed SRT output).
        # Otherwise defer format verification until after download/is_valid() sets format.
        will_downgrade = (
            effective_original is False
            if not downloaded
            else not is_effective_ass_output(
                subtitle, use_original_format=use_original_format
            )
        )
        if will_downgrade:
            existing_is_signs = False
            try:
                if os.path.isfile(existing_subtitle_path):
                    with open(existing_subtitle_path, "rb") as fh:
                        raw_existing = fh.read(2 * 1024 * 1024)
                    existing_is_signs = is_signs_only_content(
                        raw_existing,
                        os.path.splitext(existing_subtitle_path)[1],
                        duration_seconds=duration_seconds,
                    )
            except OSError:
                existing_is_signs = False
            if not existing_is_signs:
                return "prefer_ass_no_downgrade"

    return None
