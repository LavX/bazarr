# coding=utf-8
from __future__ import absolute_import
from __future__ import unicode_literals
import re

from subzero.language import Language
from subzero.modification.markup import LINE_BREAK
from subzero.modification.mods import (
    SubtitleTextModification,
    empty_line_post_processors,
    TAG,
)
from subzero.modification.exc import EmptyEntryError
from subzero.modification.processors.re_processor import NReProcessor
from subzero.modification import registry


JAPANESE = Language("jpn")


class FullBracketEntryProcessor(NReProcessor):
    def process(self, content, debug=False, **kwargs):
        entry = kwargs.get("entry")
        if entry:
            rep_content = super(FullBracketEntryProcessor, self).process(
                entry, debug=debug, **kwargs
            )
            if not rep_content.strip():
                raise EmptyEntryError()
        return content


class CapsCueProcessor(NReProcessor):
    def process(self, content, debug=False, protect_caps_dialogue=False, **kwargs):
        # When only alignment could be understood, keep ambiguous caps speech
        # on the newly exposed first line. Standalone cues still use the HI rule.
        if protect_caps_dialogue and len(content.split()) > 1:
            return content
        return super(CapsCueProcessor, self).process(content, debug=debug, **kwargs)


# Any alphanumeric content (letters incl. non-Latin/CJK, or digits) marks a line
# as real content rather than pure decoration.
_HI_CONTENT_RE = re.compile(r"[^\W_]", re.UNICODE)
_MUSIC_SYMBOL_RE = re.compile(r"[*#¶♫♪]")
_LYRIC_NOTES = frozenset("¶♫♪")
_LEGACY_LYRIC_MARKS = frozenset("*#")
_LYRIC_START_RE = re.compile(r"^[-\s>~]*([¶♫♪]+|[*#](?=\s))")
_LYRIC_END_RE = re.compile(r"([¶♫♪]|(?<=\s)[*#])[)\]]?$")
_BRACKET_SPAN = r"(?:-[ \t]*)?(?:\[[^\[\]]+\]|\([^()]+\))"
_BRACKET_GAP = rf"(?:[ \t]|{re.escape(LINE_BREAK)})*"
_BRACKETED_CUE_RE = re.compile(
    rf"{_BRACKET_GAP}{_BRACKET_SPAN}(?:{_BRACKET_GAP}{_BRACKET_SPAN})*{_BRACKET_GAP}"
)
# SSA/ASS override tags ({\i1}, {\an8}, {\c&H..&}, ...) carry letters/digits that
# must not be mistaken for lyric content when testing a line.
_OVERRIDE_TAG_RE = re.compile(r"\{[^}]*\}")


def is_bracketed_cue(entry):
    return _BRACKETED_CUE_RE.fullmatch(entry) is not None


def _lyric_boundaries(line):
    line = line.strip()
    # On a marker-only line there are no words to separate from the markers.
    if line and not _MUSIC_SYMBOL_RE.sub("", line).strip():
        return line[0], line[-1]
    start = _LYRIC_START_RE.match(line)
    end = _LYRIC_END_RE.search(line)
    return (start.group(1)[-1] if start else None, end.group(1)[-1] if end else None)


def _spanning_lyric_mark(lines):
    if any(line is None for line in lines):
        return None
    opening, first_end = _lyric_boundaries(lines[0])
    last_start, closing = _lyric_boundaries(lines[-1])
    if (
        opening is not None
        and opening == closing
        and first_end is None
        and last_start is None
        and _HI_CONTENT_RE.search(lines[0]) is not None
        and _HI_CONTENT_RE.search(lines[-1]) is not None
        and not any(any(_lyric_boundaries(line)) for line in lines[1:-1])
    ):
        return opening
    return None


def spanning_lyric_entry(visible_lines, source_entry, alignment):
    mark = _spanning_lyric_mark(visible_lines)
    if mark in _LYRIC_NOTES:
        return LINE_BREAK.join(visible_lines)
    if mark in _LEGACY_LYRIC_MARKS:
        # Verify the same delimiters in the source. Only visible text can
        # establish that they surround words and no independent lyric lines.
        source_lines = source_entry.removeprefix(alignment).split(LINE_BREAK)
        if _lyric_boundaries(source_lines[0]) == (mark, None) and _lyric_boundaries(
            source_lines[-1]
        ) == (None, mark):
            return source_entry
    return None


_MUSIC_LEAD_CHARS = frozenset("->~")


def _music_sub(entry):
    if not entry or not _MUSIC_SYMBOL_RE.search(entry):
        return entry
    n = len(entry)
    music_chars = _LYRIC_NOTES | _LEGACY_LYRIC_MARKS

    # Single O(n) pass for Branch 1 line starts and Branch 2 line-end candidates.
    b1_starts = []
    b2_candidates = []
    last_non_ws = -1
    i = 0
    while i < n:
        if entry[i] == "\n":
            k = last_non_ws + 1
            if k >= 2 and entry[k - 1] in music_chars:
                b2_candidates.append((i, k - 1))
        if i == 0 or entry[i - 1] == "\n":
            run_starts = [i]
            j = i
            while j < n and (entry[j] in _MUSIC_LEAD_CHARS or entry[j].isspace()):
                if entry[j] == "\n":
                    k = last_non_ws + 1
                    if k >= 2 and entry[k - 1] in music_chars:
                        b2_candidates.append((j, k - 1))
                    if j + 1 < n:
                        run_starts.append(j + 1)
                if not entry[j].isspace():
                    last_non_ws = j
                j += 1
            if j < n and entry[j] in music_chars and j + 1 < n:
                b1_starts.extend(run_starts)
            if j < n:
                if not entry[j].isspace():
                    last_non_ws = j
                i = j + 1
            else:
                i = n
            continue
        if not entry[i].isspace():
            last_non_ws = i
        i += 1
    k = last_non_ws + 1
    if k >= 2 and entry[k - 1] in music_chars:
        b2_candidates.append((n, k - 1))

    b3_end = -1
    b3_note_idx = -1
    for pos in range(n - 1, 1, -1):
        if entry[pos] in (")", "]") and entry[pos - 1] in music_chars:
            b3_end = pos + 1
            b3_note_idx = pos - 1
            break
    out = []
    pos = 0
    b1_idx = 0
    while pos < n:
        while b1_idx < len(b1_starts) and b1_starts[b1_idx] < pos:
            b1_idx += 1
        if b1_idx < len(b1_starts) and b1_starts[b1_idx] == pos:
            break
        matched_b2 = -1
        for le, note_idx in reversed(b2_candidates):
            if note_idx >= pos + 1:
                matched_b2 = le
                break
        if matched_b2 != -1:
            pos = matched_b2
            continue
        if b3_end != -1 and b3_note_idx >= pos + 1:
            pos = b3_end
            continue
        if b1_idx < len(b1_starts):
            out.append(entry[pos : b1_starts[b1_idx]])
            break
        out.append(entry[pos:])
        break
    return "".join(out)


def _music_fullmatch(entry):
    if not entry or not _MUSIC_SYMBOL_RE.search(entry):
        return False
    n = len(entry)
    music_chars = _LYRIC_NOTES | _LEGACY_LYRIC_MARKS
    j = 0
    while j < n and (entry[j] in _MUSIC_LEAD_CHARS or entry[j].isspace()):
        j += 1
    if j < n and entry[j] in music_chars and j + 1 < n:
        return True
    k = n
    while k > 0 and entry[k - 1].isspace():
        k -= 1
    if k >= 2 and entry[k - 1] in music_chars:
        return True
    return n >= 3 and entry[-1] in (")", "]") and entry[-2] in music_chars


class MusicEntryProcessor(NReProcessor):
    """Removes music-note lines (the HI_music processor), unless the mod was asked
    to keep them via the keep_lyrics arg (remove_HI(keep_lyrics=1)).

    Song lyrics are legitimate subtitle content; the default Remove HI behaviour
    strips them along with the music notes. When keep_lyrics is set, this
    processor only touches lines that actually bear a music symbol (its normal
    scope): such a line is preserved if it carries any alphanumeric content
    (letters -- incl. non-Latin such as CJK -- or numbers, e.g. a count-in like
    "1 2 3 4") and dropped only if it is purely symbols/punctuation decoration.
    Lines without a music symbol are returned untouched, so unrelated content
    (numbers, punctuation) is never collateral. A sung lyric and a descriptive
    cue (e.g. "MUSIC", "ominous music") both have words and cannot be told apart
    reliably, so the cue text is kept too: the point of the option is to never
    drop a real lyric. Bracket-wrapped lines (e.g. "[music]") are descriptions by
    subtitle convention and are removed earlier by HI_brackets.
    See https://github.com/LavX/bazarr/issues/225
    """

    def process(
        self,
        content,
        debug=False,
        keep_lyrics=None,
        line_scoped=False,
        entry=None,
        **kwargs,
    ):
        if keep_lyrics:
            text = content or ""
            # Only music-note lines are in this processor's scope; leave anything
            # else (it would not match the HI_music regex anyway) untouched.
            if not _MUSIC_SYMBOL_RE.search(text):
                return content
            # Decide per line (not via the entry-wide regex) so a symbol-only
            # line in a multi-line cue does not drag the lyric line with it:
            # keep music-note lines with alphanumeric content, drop pure
            # symbol/punctuation decoration. Strip override tags first so their
            # letters/digits (e.g. {\i1}) are not counted as content.
            stripped = _OVERRIDE_TAG_RE.sub("", text)
            return content if _HI_CONTENT_RE.search(stripped) else ""
        if entry is None:
            return content
        if line_scoped:
            opening, closing = _lyric_boundaries(entry)
            marked = opening in _LYRIC_NOTES or closing in _LYRIC_NOTES
            # Use visible text only to decide whether to remove the whole line.
            if marked and (
                self.pattern.fullmatch(entry)
                if self.pattern is not None
                else _music_fullmatch(entry)
            ):
                return ""
            return content
        if self.pattern is None:
            ret = _music_sub(entry)
            if not ret:
                raise EmptyEntryError()
            if ret != entry:
                return ret
            return content
        return super(MusicEntryProcessor, self).process(
            content, debug=debug, entry=entry, **kwargs
        )


class HearingImpaired(SubtitleTextModification):
    identifier = "remove_HI"
    description = "Remove Hearing Impaired tags"
    exclusive = True
    order = 20

    long_description = "Removes tags, text and characters from subtitles that are meant for hearing impaired people"

    processors = [
        # full bracket entry, single or multiline; starting with brackets and ending with brackets, with only spaces,
        # dashes, tags or line breaks between brackets (so that dialogue between two brackets is kept)
        FullBracketEntryProcessor(
            re.compile(
                r"(?sux)^-?%(t)s%(b)s(?:(?:[\s-]|\\N|{\\[iusb][0-1]})*%(b)s)*%(t)s$"
                % {"t": TAG, "b": r"(?:\[[^\[\]]{4,}\]|\([^()]{4,}\))"}
            ),
            "",
            name="HI_brackets_full",
        ),
        # uppercase text before colon (at least 3 uppercase chars); at start or after a sentence,
        # possibly with a dash in front; ignore anything ending with a quote
        NReProcessor(
            re.compile(
                r"(?u)(?:(?<=^)|(?<=[.\-!?\"\'])\s)([\s\->~]*(?=[A-ZÀ-Ž&+]\s*[A-ZÀ-Ž&+]\s*[A-ZÀ-Ž&+])"
                r"[A-zÀ-ž-_0-9\s\"\'&+()\[\],:]+:(?![\"\'’ʼ❜‘‛”“‟„])(?:\s+|$))(?![0-9])"
            ),
            "",
            name="HI_before_colon_caps",
        ),
        # any text before colon (at least 3 chars); at start or after a sentence,
        # possibly with a dash in front; try not breaking actual sentences with a colon at the end by not matching if
        # a space is inside the text; ignore anything ending with a quote
        NReProcessor(
            re.compile(
                r"(?u)(?:(?<=^)|(?<=[.\-!?\"]))([\s\->~]*((?=[A-zÀ-ž&+]\s*[A-zÀ-ž&+]\s*[A-zÀ-ž&+])"
                r"[A-zÀ-ž-_0-9\s\"\'&+()\[\]]+:)(?![\"’ʼ❜‘‛”“‟„])\s*)(?![0-9]|//)"
            ),
            lambda match: (
                match.group(1)
                if (match.group(2).count(" ") > 0 or match.group(1).count("-") > 0)
                else ""
                if not match.group(1).startswith(" ")
                else " "
            ),
            name="HI_before_colon_noncaps",
        ),
        # brackets (only remove if at least 3 chars in brackets, allow numbers and spaces inside brackets)
        NReProcessor(
            re.compile(
                r'(?sux)-?%(t)s["\']*\[(?=[^\[\]]{3,})[A-Za-zÀ-ž0-9\s\'".:\-_&+]+[)\]]["\']*[\s:]*%(t)s'
                % {"t": TAG}
            ),
            "",
            name="HI_brackets",
        ),
        # NReProcessor(re.compile(r'(?sux)-?%(t)s[([]%(t)s(?=[A-zÀ-ž"\'.]{3,})[^([)\]]+%(t)s$' % {"t": TAG}),
        #             "", name="HI_bracket_open_start"),
        # NReProcessor(re.compile(r'(?sux)-?%(t)s(?=[A-zÀ-ž"\'.]{3,})[^([)\]]+[)\]][\s:]*%(t)s' % {"t": TAG}), "",
        #             name="HI_bracket_open_end"),
        # text before colon (and possible dash in front), max 11 chars after the first whitespace (if any)
        # NReProcessor(re.compile(r'(?u)(^[A-z\-\'"_]+[\w\s]{0,11}:[^0-9{2}][\s]*)'), "", name="HI_before_colon"),
        # starting text before colon (at least 3 chars)
        # NReProcessor(re.compile(r'(?u)(\b|^)([\s-]*(?=[A-zÀ-ž-_0-9"\']{3,})[A-zÀ-ž-_0-9"\']+:\s*)'), "",
        #             name="HI_before_colon"),
        # text in brackets at start, after optional dash, before colon or at end of line
        # fixme: may be too aggressive
        # NReProcessor(re.compile(r'(?um)(^-?\s?[([][A-zÀ-ž-_\s]{3,}[)\]](?:(?=$)|:\s*))'), "",
        #             name="HI_brackets_special"),
        # all caps line (at least 4 consecutive uppercase chars,only remove if line matches common HI cues, otherwise keep)
        CapsCueProcessor(
            re.compile(r"(?u)(^[A-ZÀ-Ž\-_\s&+]+$)"),
            lambda m: (
                ""
                if any(
                    cue in m.group(1)
                    for cue in [
                        "LAUGH",
                        "APPLAU",
                        "CHEER",
                        "MUSIC",
                        "GASP",
                        "SIGHS",
                        "GROAN",
                        "COUGH",
                        "SCREAM",
                        "SHOUT",
                        "WHISPER",
                        "PHONE",
                        "DOOR",
                        "KNOCK",
                        "FOOTSTEP",
                        "THUNDER",
                        "EXPLOSION",
                        "GUNSHOT",
                        "SIREN",
                    ]
                )
                else m.group(1)
            ),
            name="HI_all_caps",
            supported=lambda p: not p.mostly_uppercase,
        ),
        # remove MAN:
        NReProcessor(re.compile(r"(?suxi)(\b(?:WO)MAN:\s*)"), "", name="HI_remove_man"),
        # dash in front
        # NReProcessor(re.compile(r'(?u)^\s*-\s*'), "", name="HI_starting_dash"),
        # all caps at start before new sentence
        CapsCueProcessor(
            re.compile(r"(?u)^(?=[A-ZÀ-Ž]{4,})[A-ZÀ-Ž-_\s]+\s([A-ZÀ-Ž][a-zà-ž].+)"),
            r"\1",
            name="HI_starting_upper_then_sentence",
            supported=lambda p: not p.mostly_uppercase,
        ),
        # remove normal and Japanese parentheses only for Japanese subtitles
        NReProcessor(
            re.compile(r"(?u)（.+）|\(.+\)"),
            "",
            name="JP_parentheses",
            # https://en.wikipedia.org/wiki/Japanese_punctuation#Parentheses
            supported=lambda p: p.language == JAPANESE,
        ),
    ]

    post_processors = empty_line_post_processors
    last_processors = [
        # remove music symbols
        NReProcessor(
            re.compile(
                r"(?u)(^%(t)s[*#¶♫♪\s]*%(t)s[*#¶♫♪\s]+%(t)s[*#¶♫♪\s]*%(t)s$)"
                % {"t": TAG}
            ),
            "",
            name="HI_music_symbols_only",
        ),
        # remove music entries (song lyrics); skipped when keep_lyrics is set
        MusicEntryProcessor(None, "", name="HI_music", entry=True),
    ]


registry.register(HearingImpaired)
