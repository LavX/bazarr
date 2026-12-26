# coding=utf-8
"""SubRip cue override preservation for translation and subtitle modifications.

pysubs2 reads SRT styling (``<i>``, ``<b>``, ``<u>``, ``<s>``) as SSA overrides and
keeps any other SSA override a cue carries, such as ``{\\an8}`` or ``{\\pos(x,y)}``,
which places signs, captions, and speaker lines away from the bottom dialogue area.
Its SubRip writer then drops every override it cannot turn back into SRT styling,
so both translation (LavX/bazarr#1041) and subtitle modifications (LavX/bazarr#1045)
lose that positioning unless it is held across serialization.
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager

import pysubs2

# A standalone SRT styling marker as pysubs2 reads it from <i>, <b>, <u>, or <s>.
SUBRIP_STYLE_MARKER = re.compile(r"\{\\([bius])([01])\}")
# Styling or reset tags inside an override block that belong with cue text, not positioning.
_STYLE_OR_RESET_TAG = re.compile(r"^\\(?:[bius][01]|r)$")
_LEADING_OVERRIDES = re.compile(r"^(?:\{\\[^}]*\})+")
_OVERRIDE_BLOCK = re.compile(r"\{\\[^}]*\}")


def _style_tag(match: re.Match[str]) -> str:
    tag, enabled = match.groups()
    return f"<{tag}>" if enabled == "1" else f"</{tag}>"


def _split_override_block(block: str) -> tuple[str, str]:
    """Split one ``{\\...}`` block into ``(non_styling, styling)`` blocks.

    Keeps combined positioning blocks intact (for example ``{\\an8\\pos(320,50)}``),
    while separating SRT styling markers (``\\i1``, ``\\b1``, ``\\u1``, ``\\s1``, ``\\r``)
    if they share a block with positioning (for example ``{\\an8\\i1}``).
    """
    inner = block[1:-1]
    tags: list[str] = []
    start = 0
    depth = 0
    for idx, ch in enumerate(inner):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "\\" and depth == 0 and idx > start:
            tags.append(inner[start:idx])
            start = idx
    if start < len(inner):
        tags.append(inner[start:])

    kept_parts: list[str] = []
    style_parts: list[str] = []
    for tag in tags:
        if _STYLE_OR_RESET_TAG.fullmatch(tag):
            style_parts.append(tag)
        else:
            kept_parts.append(tag)

    kept = "{" + "".join(kept_parts) + "}" if kept_parts else ""
    styling = "".join("{" + part + "}" for part in style_parts)
    return kept, styling


def split_leading_overrides(text: str) -> tuple[str, str]:
    """Split leading non-styling ASS override tags from the rest of a cue.

    ``"{\\an8}{\\i1}Sign{\\i0}"`` gives ``("{\\an8}", "{\\i1}Sign{\\i0}")``.
    SRT styling markers stay with the text so translation workers see them as
    ``<i>``-style tags and pysubs2 still converts them back on write.
    """
    match = _LEADING_OVERRIDES.match(text)
    if not match:
        return "", text
    kept_blocks: list[str] = []
    style_blocks: list[str] = []
    for block in _OVERRIDE_BLOCK.findall(match.group(0)):
        kept, styling = _split_override_block(block)
        if kept:
            kept_blocks.append(kept)
        if styling:
            style_blocks.append(styling)
    return "".join(kept_blocks), "".join(style_blocks) + text[match.end() :]


def worker_text(cue: pysubs2.SSAEvent) -> str:
    """Return SRT cue text for a translator worker.

    Splits leading non-styling overrides first so SRT styling tags like ``<i>``
    still convert to HTML for the worker while positioning stays out of the prompt.
    """
    _, body = split_leading_overrides(cue.text)
    event = cue if body == cue.text else pysubs2.SSAEvent(text=body)
    plain = event.plaintext
    if not plain.strip():
        return plain
    # Convert only standalone styling markers for the worker, keeping the
    # original cue intact for an untranslated fallback.
    styled = SUBRIP_STYLE_MARKER.sub(_style_tag, event.text)
    if styled == event.text or event.OVERRIDE_SEQUENCE.search(styled):
        return plain
    return pysubs2.SSAEvent(text=styled).plaintext


def translated_cue_text(original: str, translated: str) -> str:
    """Prepend the original cue's leading non-styling overrides to ``translated``."""
    positioning, _ = split_leading_overrides(original)
    if not positioning or translated.startswith(positioning):
        return translated
    return positioning + translated


def _make_placeholder_prefix(subs: pysubs2.SSAFile) -> str:
    """Generate a pure-ASCII sentinel prefix guaranteed absent from ``subs``."""
    while True:
        prefix = f"BAZARRSRTOV{uuid.uuid4().hex}"
        if not any(prefix in cue.text for cue in subs):
            return prefix


@contextmanager
def _positioning_held(subs: pysubs2.SSAFile):
    """Hold each cue's leading non-styling overrides while pysubs2 writes SRT.

    Yields ``(kept, pattern)`` and always restores every cue's text on exit so
    ``subs`` is left unchanged.
    """
    prefix: str | None = None
    kept: list[str] = []
    originals: list[tuple[pysubs2.SSAEvent, str]] = []
    for cue in subs:
        positioning, body = split_leading_overrides(cue.text)
        if positioning:
            if prefix is None:
                prefix = _make_placeholder_prefix(subs)
            originals.append((cue, cue.text))
            cue.text = f"{prefix}X{len(kept)}Z{body}"
            kept.append(positioning)
    pattern = re.compile(rf"{prefix}X(\d+)Z") if prefix is not None else None
    try:
        yield kept, pattern
    finally:
        for cue, text in originals:
            cue.text = text


def _release(written: str, kept: list[str], pattern: re.Pattern[str] | None) -> str:
    if not kept or pattern is None:
        return written
    return pattern.sub(lambda match: kept[int(match.group(1))], written)


def to_subrip(subs: pysubs2.SSAFile, **kwargs) -> str:
    """Serialize an SRT-sourced file as SRT while preserving leading non-styling overrides."""
    with _positioning_held(subs) as (kept, pattern):
        written = subs.to_string("srt", **kwargs)
    return _release(written, kept, pattern)


def save_subrip(subs: pysubs2.SSAFile, path: str, **kwargs) -> None:
    """Save an SRT-sourced file via ``subs.save`` while preserving leading non-styling overrides."""
    with _positioning_held(subs) as (kept, pattern):
        subs.save(path, **kwargs)
    if kept:
        encoding = kwargs.get("encoding", "utf-8")
        with open(path, encoding=encoding, newline="") as handle:
            written = handle.read()
        with open(path, "w", encoding=encoding, newline="") as handle:
            handle.write(_release(written, kept, pattern))
