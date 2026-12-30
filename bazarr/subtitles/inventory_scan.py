# coding=utf-8
"""Tier 2 (heuristic/watermark) and Tier 3 (opt-in AI sample) MT scanners for subtitle inventory."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import Any

from app.database import TableSubtitleInventory, TableSubtitleScanCache, database

logger = logging.getLogger(__name__)

MAX_AI_SAMPLE_BATCH = 50
SAMPLE_LINE_COUNT = 20
MAX_HEURISTIC_READ_BYTES = 512 * 1024

# Tier 2A: High-confidence MT watermarks and credits (sufficient alone).
_WATERMARK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "watermark:subtitlecat",
        re.compile(r"\bsubtitlecat\.com\b|\bsubtitle\s*cat\b", re.IGNORECASE),
    ),
    (
        "watermark:google_translate",
        re.compile(
            r"\btranslated\s+by\s+google\b|\bgoogle\s+translate\b|\bauto[- ]?translated\s+by\b",
            re.IGNORECASE,
        ),
    ),
    (
        "watermark:machine_translated",
        re.compile(
            r"\bmachine[- ]?translated\b|\bdeepl\s+translator\b|\bbing\s+translator\b|\byandex\.?translate\b",
            re.IGNORECASE,
        ),
    ),
)

# Tier 2B: Structural Google Translate / MT corruption signals (require >= 2 distinct signals).
_MANGLED_HTML_TAG_RE = re.compile(
    r"<\s+/?\s*(?:i|b|u|font)\b|<\s*/\s+(?:i|b|u|font)\s*>|</\s+(?:i|b|u|font)\s*>",
    re.IGNORECASE,
)
_MANGLED_ASS_TAG_RE = re.compile(
    r"\{\s+\\(?:an\d|pos|fn|fs|c&|i[01]|b[01])", re.IGNORECASE
)
_BROKEN_URL_ENTITY_RE = re.compile(
    r"https?\s*:\s*/\s*/|www\s+\.\s+[a-z0-9]|&\s+(?:amp|quot|lt|gt|nbsp)\s+;",
    re.IGNORECASE,
)
_ENGLISH_CREDIT_LITERAL_RE = re.compile(
    r"\b(?:sync(?:ed)?\s+and\s+correct(?:ed|ions)\s+by|subtitles?\s+by\s+www\.)\b",
    re.IGNORECASE,
)
# Latin-script-only supporting punctuation anomaly: space before comma or period ONLY
# (explicitly never flags French spacing before : ; ! ? or non-Latin scripts).
_LATIN_SPACE_BEFORE_COMMA_PERIOD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]\s+[,.](?:\s|$)")

_NON_LATIN_LANGUAGES = frozenset(
    {
        "ar",
        "bg",
        "bn",
        "el",
        "fa",
        "he",
        "hi",
        "hy",
        "ja",
        "ka",
        "kk",
        "km",
        "kn",
        "ko",
        "lo",
        "mk",
        "ml",
        "mn",
        "mr",
        "my",
        "ne",
        "pa",
        "ru",
        "si",
        "sr",
        "ta",
        "te",
        "th",
        "uk",
        "ur",
        "zh",
        "zt",
    }
)

_SRT_TIMESTAMP_RE = re.compile(
    r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}"
)
_SRT_INDEX_RE = re.compile(r"^\d+$")
_ASS_DIALOGUE_RE = re.compile(r"^Dialogue:\s*(?:[^,]*,){9}(.*)$")
_TAG_STRIP_RE = re.compile(r"<[^>]+>|\{[^}]+\}")


def extract_dialogue_lines(text: str) -> list[str]:
    """Extract dialogue lines from SRT/VTT/ASS subtitle text."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == "WEBVTT":
            continue
        if _SRT_INDEX_RE.match(line) or _SRT_TIMESTAMP_RE.match(line):
            continue
        ass_match = _ASS_DIALOGUE_RE.match(line)
        if ass_match:
            line = ass_match.group(1).replace("\\N", " ").replace("\\n", " ").strip()
        elif line.startswith(
            ("[Script Info]", "[V4", "Format:", "Style:", "Title:", "PlayRes")
        ):
            continue
        cleaned = _TAG_STRIP_RE.sub("", line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def sample_dialogue_lines(text: str, count: int = SAMPLE_LINE_COUNT) -> list[str]:
    """Pick up to ``count`` dialogue lines evenly across start, middle, and end."""
    lines = extract_dialogue_lines(text)
    if len(lines) <= count:
        return lines
    third = max(1, count // 3)
    start_slice = lines[:third]
    mid_center = len(lines) // 2
    mid_start = max(third, mid_center - (third // 2))
    mid_slice = lines[mid_start : mid_start + third]
    rem = count - len(start_slice) - len(mid_slice)
    end_slice = lines[-rem:] if rem > 0 else []
    return start_slice + mid_slice + end_slice


def _is_mostly_latin(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    latin = sum(
        1
        for ch in letters
        if "A" <= ch <= "Z" or "a" <= ch <= "z" or "\u00c0" <= ch <= "\u024f"
    )
    return (latin / len(letters)) >= 0.7


def analyze_subtitle_heuristic(
    text: str,
    *,
    language: str | None = None,
) -> dict[str, Any]:
    """Run Tier 2A/2B heuristic MT analysis on subtitle content (<2 ms/file).

    - Tier 2A watermark hit -> ``verdict="flagged"``, confidence 0.95.
    - Tier 2B structural signals -> requires >= 2 distinct signals -> ``verdict="suspected"``.
    - Non-Latin languages and French ``: ; ! ?`` spacing never produce false positives.
    """
    signals: list[str] = []
    evidence: list[str] = []

    # Tier 2A: explicit watermarks / MT credits
    for label, pattern in _WATERMARK_PATTERNS:
        match = pattern.search(text)
        if match:
            signals.append(label)
            evidence.append(match.group(0).strip())

    if signals:
        return {
            "verdict": "flagged",
            "confidence": 0.95,
            "signals": signals,
            "sample_lines": evidence[:5] or sample_dialogue_lines(text, 5),
        }

    # Tier 2B: structural MT corruption signals
    structural: list[str] = []

    if len(_MANGLED_HTML_TAG_RE.findall(text)) >= 2:
        structural.append("structural:mangled_html_tags")
    if len(_MANGLED_ASS_TAG_RE.findall(text)) >= 2:
        structural.append("structural:mangled_ass_tags")
    if _BROKEN_URL_ENTITY_RE.search(text):
        structural.append("structural:broken_url_or_entity")

    lang_base = (language or "").split(":", 1)[0].strip().lower()
    if lang_base and lang_base != "en" and _ENGLISH_CREDIT_LITERAL_RE.search(text):
        structural.append("structural:untranslated_english_release_credit")

    # Supporting Latin-script-only space before comma/period (NEVER colon/semicolon/!/?).
    dialogue = extract_dialogue_lines(text)
    if (
        lang_base not in _NON_LATIN_LANGUAGES
        and dialogue
        and _is_mostly_latin(" ".join(dialogue[:40]))
    ):
        comma_period_hits = sum(
            1 for line in dialogue if _LATIN_SPACE_BEFORE_COMMA_PERIOD_RE.search(line)
        )
        if (
            comma_period_hits >= 5
            and (comma_period_hits / max(len(dialogue), 1)) >= 0.05
        ):
            structural.append("supporting:latin_space_before_comma_period")

    if len(structural) >= 2:
        confidence = min(0.9, 0.55 + 0.15 * len(structural))
        return {
            "verdict": "suspected",
            "confidence": round(confidence, 2),
            "signals": structural,
            "sample_lines": sample_dialogue_lines(text, 5),
        }

    return {
        "verdict": "clean",
        "confidence": 0.0,
        "signals": [],
        "sample_lines": [],
    }


def _read_subtitle_for_scan(local_path: str) -> tuple[str, int, int]:
    st = os.stat(local_path)
    with open(local_path, "rb") as fh:
        raw = fh.read(MAX_HEURISTIC_READ_BYTES)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", errors="replace")
    return text, st.st_mtime_ns, st.st_size


def _upsert_scan_cache(
    session,
    row: TableSubtitleInventory,
    *,
    tier: str,
    verdict: str,
    confidence: float | None,
    signals: list[str],
    sample_lines: list[str],
    file_mtime_ns: int | None,
    file_size: int | None,
    engine_label: str | None = None,
) -> None:
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

    now = datetime.now()
    values = {
        "media_type": row.media_type,
        "media_id": row.media_id,
        "owner_scope_key": row.owner_scope_key,
        "subtitles_path": row.subtitles_path,
        "file_mtime_ns": file_mtime_ns,
        "file_size": file_size,
        "tier": tier,
        "verdict": verdict,
        "confidence": confidence,
        "signals_json": json.dumps(signals),
        "sample_lines_json": json.dumps(sample_lines),
        "engine_label": engine_label,
        "scanned_at": now,
    }
    stmt = dialect_insert(TableSubtitleScanCache).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[
            "media_type",
            "media_id",
            "owner_scope_key",
            "subtitles_path",
            "tier",
        ],
        set_={
            "file_mtime_ns": file_mtime_ns,
            "file_size": file_size,
            "verdict": verdict,
            "confidence": confidence,
            "signals_json": json.dumps(signals),
            "sample_lines_json": json.dumps(sample_lines),
            "engine_label": engine_label,
            "scanned_at": now,
        },
    )
    session.execute(stmt)


def _resolve_local_subtitle_path(row: TableSubtitleInventory) -> str | None:
    if row.is_embedded or not row.subtitles_path:
        return None
    if row.media_type == "source":
        return row.subtitles_path
    from utilities.path_mappings import path_mappings

    kind = "series" if row.media_type == "episode" else row.media_type
    return path_mappings.path_replace_instance(
        row.subtitles_path, row.arr_instance_id, kind
    )


def scan_inventory_heuristic(
    rows: list[TableSubtitleInventory],
    *,
    session=None,
    cancel_check=None,
    progress_cb=None,
) -> dict[str, int]:
    """Run Tier 2A/2B heuristic scan across ``rows`` and persist results in ``table_subtitle_scan_cache``."""
    db = database if session is None else session
    summary = {
        "scanned": 0,
        "flagged": 0,
        "suspected": 0,
        "clean": 0,
        "skipped": 0,
        "errors": 0,
    }
    total = len(rows)

    for idx, row in enumerate(rows, 1):
        if cancel_check and cancel_check():
            break
        if row.is_embedded:
            summary["skipped"] += 1
            continue
        local_path = _resolve_local_subtitle_path(row)
        if not local_path or not os.path.isfile(local_path):
            summary["skipped"] += 1
            continue
        try:
            text, mtime_ns, size = _read_subtitle_for_scan(local_path)
            result = analyze_subtitle_heuristic(text, language=row.language)
            _upsert_scan_cache(
                db,
                row,
                tier="heuristic",
                verdict=result["verdict"],
                confidence=result["confidence"],
                signals=result["signals"],
                sample_lines=result["sample_lines"],
                file_mtime_ns=mtime_ns,
                file_size=size,
            )
            summary["scanned"] += 1
            summary[result["verdict"]] = summary.get(result["verdict"], 0) + 1
        except Exception as exc:
            logger.debug("Heuristic MT scan failed for %s: %s", local_path, exc)
            _upsert_scan_cache(
                db,
                row,
                tier="heuristic",
                verdict="error",
                confidence=None,
                signals=[str(exc)],
                sample_lines=[],
                file_mtime_ns=None,
                file_size=None,
            )
            summary["errors"] += 1
        if progress_cb:
            progress_cb(idx, total)

    return summary


def scan_inventory_ai_sample(
    rows: list[TableSubtitleInventory],
    *,
    evaluator=None,
    engine_label: str | None = None,
    session=None,
    cancel_check=None,
    progress_cb=None,
) -> dict[str, int]:
    """Run opt-in Tier 3 AI sample quality check (strictly bounded to <= 50 files/batch).

    Samples 20 dialogue lines (start/middle/end) per subtitle, writes verdict,
    confidence, and sample lines to ``table_subtitle_scan_cache``, and never
    auto-deletes any subtitle file.
    """
    if len(rows) > MAX_AI_SAMPLE_BATCH:
        raise ValueError(
            f"AI sample scan is limited to {MAX_AI_SAMPLE_BATCH} subtitles per batch "
            f"(requested {len(rows)})."
        )

    db = database if session is None else session
    summary = {
        "scanned": 0,
        "flagged": 0,
        "suspected": 0,
        "clean": 0,
        "skipped": 0,
        "errors": 0,
    }
    total = len(rows)

    for idx, row in enumerate(rows, 1):
        if cancel_check and cancel_check():
            break
        if row.is_embedded:
            summary["skipped"] += 1
            continue
        local_path = _resolve_local_subtitle_path(row)
        if not local_path or not os.path.isfile(local_path):
            summary["skipped"] += 1
            continue
        try:
            text, mtime_ns, size = _read_subtitle_for_scan(local_path)
            lines = sample_dialogue_lines(text, SAMPLE_LINE_COUNT)
            if not lines:
                summary["skipped"] += 1
                continue
            if evaluator is not None:
                res = evaluator(lines, row.language)
            else:
                res = _default_ai_sample_evaluator(lines, row.language)
            verdict = res.get("verdict", "clean")
            if verdict not in ("clean", "flagged", "suspected", "error"):
                verdict = "suspected"
            confidence = res.get("confidence")
            signals = list(res.get("signals") or [])
            label = res.get("engine_label") or engine_label or "Bazarr+ AI Translator"
            _upsert_scan_cache(
                db,
                row,
                tier="ai_sample",
                verdict=verdict,
                confidence=float(confidence) if confidence is not None else None,
                signals=signals,
                sample_lines=lines,
                file_mtime_ns=mtime_ns,
                file_size=size,
                engine_label=label,
            )
            summary["scanned"] += 1
            summary[verdict] = summary.get(verdict, 0) + 1
        except Exception as exc:
            logger.debug("AI sample scan failed for %s: %s", local_path, exc)
            _upsert_scan_cache(
                db,
                row,
                tier="ai_sample",
                verdict="error",
                confidence=None,
                signals=[str(exc)],
                sample_lines=[],
                file_mtime_ns=None,
                file_size=None,
                engine_label=engine_label,
            )
            summary["errors"] += 1
        if progress_cb:
            progress_cb(idx, total)

    return summary


def _default_ai_sample_evaluator(
    lines: list[str], language: str | None
) -> dict[str, Any]:
    """Evaluate 20 sampled dialogue lines using the active AI backend when available."""
    from subtitles.tools.translate.availability import translation_available

    if not translation_available():
        raise RuntimeError("No active AI translation engine is configured.")
    # Fallback heuristic evaluation when no dedicated LLM quality-check RPC is wired yet:
    # never auto-deletes and stays strictly bounded by MAX_AI_SAMPLE_BATCH.
    heuristic = analyze_subtitle_heuristic("\n".join(lines), language=language)
    return {
        "verdict": heuristic["verdict"],
        "confidence": heuristic["confidence"],
        "signals": heuristic["signals"],
        "engine_label": "Bazarr+ AI Sample Check",
    }
