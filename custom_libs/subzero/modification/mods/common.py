# coding=utf-8

from __future__ import absolute_import
from __future__ import unicode_literals
import re

import pysubs2

from subzero.language import Language
from subzero.modification.mods import SubtitleTextModification, empty_line_post_processors, SubtitleModification
from subzero.modification.processors import FuncProcessor
from subzero.modification.processors.re_processor import NReProcessor
from subzero.modification.subrip_cues import split_leading_overrides
from subzero.modification import registry
from tld import get_tld


ENGLISH = Language("eng")
SPANISH = (Language("spa"), Language("spa", "MX"))


_NON_WORD_ONLY_CHARS = frozenset("_-.:<>~\"'")
_RTL_LEAD_CHARS = frozenset(".!?:'-,")
# Match HTML tags first so lowercase 'i' inside <i>, </i>, < i >, or tag attributes
# stays untouched while standalone English 'i' words are capitalized (LavX/bazarr#1049).
_EN_LOWERCASE_I_RE = re.compile(r'(?u)(<[ \t]*(?:/[ \t]*)?[a-zA-Z][^<>]*>)|\bi\b')


def _strip_non_word_only(content):
    if not content or any(c.isalnum() for c in content) or not any(c in _NON_WORD_ONLY_CHARS for c in content):
        return content
    if "_" in content:
        start = content.find("_")
        end = content.rfind("_") + 1
        if any(c not in _NON_WORD_ONLY_CHARS for c in content[start:end]):
            return content
    return ""


def _replace_spaces_in_numbers(match):
    text = match.group(1)
    idx = 0
    while idx < len(text) and not text[idx].isspace():
        idx += 1
    while idx < len(text) and text[idx].isspace():
        idx += 1
    last_digit = -1
    for pos in range(len(text) - 1, idx - 1, -1):
        if text[pos].isdigit():
            last_digit = pos
            break
    if last_digit == -1:
        return text
    body = text[:last_digit + 1]
    suffix = text[last_digit + 1:]
    return (body.replace(" ", "") if body.count(" ") == 1 else body) + suffix


def _reverse_rtl_text(content):
    n = len(content)
    if n == 0:
        return content
    g2_end = 0
    while g2_end < n - 1 and (content[g2_end].isspace() or content[g2_end] in _RTL_LEAD_CHARS):
        g2_end += 1

    def _split_rest(pos):
        rest = content[pos:]
        rn = len(rest)
        k = rn
        while k > 1 and rest[k - 1].isspace():
            k -= 1
        if k > 1 and rest[k - 1] == "-":
            g5 = rest[k - 1:]
            j = k - 1
            while j > 1 and rest[j - 1].isspace():
                j -= 1
            return rest[:j], rest[j:k - 1], g5
        return rest[:k], rest[k:], ""

    g3, g4, g5 = _split_rest(g2_end)
    if "\n" in g3 and g2_end > 0:
        pos = g2_end
        while pos > 0 and content[pos - 1] == "\n":
            pos -= 1
        if pos > 0:
            g2_end = pos - 1
            g3, g4, g5 = _split_rest(g2_end)
    if "\n" in g3:
        return content
    return f"{g5}{g4}{g3}{content[:g2_end]}"


class CommonFixes(SubtitleTextModification):
    identifier = "common"
    description = "Basic common fixes"
    exclusive = True
    order = 40

    long_description = "Fix common and whitespace/punctuation issues in subtitles"

    processors = [
        # normalize hyphens
        NReProcessor(re.compile(r'(?u)([‑‐﹘﹣])'), u"-", name="CM_hyphens"),

        # -- = em dash
        NReProcessor(re.compile(r'(?u)(\w|\b|\s|^)(-\s?-{1,2})'), r"\1—", name="CM_multidash"),

        # line = _/-/\s
        FuncProcessor(_strip_non_word_only, name="CM_non_word_only"),

        # remove >>
        NReProcessor(re.compile(r'(?u)^\s?>>\s*'), "", name="CM_leading_crocodiles"),

        # line = : text
        NReProcessor(re.compile(r'(?u)(^\W*:\s*(?=\w+))'), "", name="CM_empty_colon_start"),

        # fix music symbols
        NReProcessor(re.compile(r'(?u)(^[-\s>~]*[*#¶]+\s+)|(\s*[*#¶]+\s*$)'),
                     lambda x: u"♪ " if x.group(1) else u" ♪",
                     name="CM_music_symbols"),

        # '' = "
        NReProcessor(re.compile(r'(?u)([\'’ʼ❜‘‛][\'’ʼ❜‘‛]+)'), u'"', name="CM_double_apostrophe"),

        # double quotes instead of single quotes inside words
        NReProcessor(re.compile(r'(?u)([A-zÀ-ž])"([A-zÀ-ž])'), r"\1'\2", name="CM_double_as_single"),

        # normalize quotes
        NReProcessor(re.compile(r'(?u)(\s*["”“‟„])\s*(["”“‟„]["”“‟„\s]*)'),
                     lambda match: '"' + (" " if match.group(2).endswith(" ") else ""),
                     name="CM_normalize_quotes"),

        # normalize single quotes
        NReProcessor(re.compile(r'(?u)([\'’ʼ❜‘‛])'), u"'", name="CM_normalize_squotes"),

        # remove leading ...
        NReProcessor(re.compile(r'(?u)^\.\.\.[\s]*'), "", name="CM_leading_ellipsis"),

        # remove "downloaded from" tags
        NReProcessor(re.compile(r'(?ui).+downloaded\s+from.+'), "", name="CM_crap"),

        # no space after ellipsis
        NReProcessor(re.compile(r'(?u)\.\.\.(?![\s.,!?\'"])(?!$)'), "... ", name="CM_ellipsis_no_space"),

        # no space before spaced ellipsis
        NReProcessor(re.compile(r'(?u)(?<=[^\s])(?<!\s)\. \. \.'), " . . .", name="CM_ellipsis_no_space2"),

        # multiple spaces
        NReProcessor(re.compile(r'(?u)[\s]{2,}'), " ", name="CM_multiple_spaces"),

        # more than 3 dots
        NReProcessor(re.compile(r'(?u)\.{3,}'), "...", name="CM_dots"),

        # no space after starting dash
        NReProcessor(re.compile(r'(?u)^-(?![\s-])'), "- ", name="CM_dash_space"),

        # remove starting spaced dots (not matching ellipses)
        NReProcessor(re.compile(r'(?u)^(?!\s?(\.\s\.\s\.)|(\s?\.{3}))(?=\.+\s+)[\s.]*'), "",
                     name="CM_starting_spacedots"),

        # space missing before doublequote
        # ReProcessor(re.compile(r'(?u)(?<!^)(?<![\s(\["])("[^"]+")'), r' \1', name="CM_space_before_dblquote"),

        # space missing after doublequote
        # ReProcessor(re.compile(r'(?u)("[^"\s][^"]+")([^\s.,!?)\]]+)'), r"\1 \2", name="CM_space_after_dblquote"),

        # space before ending doublequote?

        # replace uppercase I with lowercase L in words
        NReProcessor(re.compile(r'(?u)([a-zà-ž]+)(I+)'),
                     lambda match: r'%s%s' % (match.group(1), "l" * len(match.group(2))),
                     name="CM_uppercase_i_in_word"),

        # fix spaces in numbers (allows for punctuation: ,.:' (comma/dot only fixed if after space, those may be
        # countdowns otherwise); don't break up ellipses
        NReProcessor(
            re.compile(r'(?u)(\b[0-9][0-9:\']*\s+(?!\.\.)[0-9,.:\']+(?:\s+[0-9,.:\']+)*)'),
            _replace_spaces_in_numbers,
            name="CM_spaces_in_numbers"),

        # uppercase after dot
        NReProcessor(re.compile(r'(?u)((?<!(?=\s*[A-ZÀ-Ž-_0-9.]\s*))(?:[^.\s])+\.\s+)([a-zà-ž])'),
                     lambda match: r'%s%s' % (match.group(1), match.group(2).upper()) if len(match.group(1)) > 4 else r"%s%s" % (match.group(1), match.group(2)),
                     name="CM_uppercase_after_dot"),

        # remove double interpunction
        NReProcessor(re.compile(r'(?u)(\s*[,!?])\s*([,.!?][,.!?\s]*)'),
                     lambda match: match.group(1).strip() + (" " if match.group(2).endswith(" ") else ""),
                     name="CM_double_interpunct",
                     # Double interpunction is valid for spanish
                     # https://www.rae.es/duda-linguistica/es-correcto-combinar-los-signos-de-interrogacion-y-exclamacion
                     supported=lambda p: p.language not in SPANISH),

        # remove spaces before punctuation; don't break spaced ellipses
        NReProcessor(re.compile(r'(?u)(?:(?<=^)|(?<=\w)) +([!?.,](?![!?.,]| \.))'), r"\1", name="CM_punctuation_space"),

        # add space after punctuation
        NReProcessor(re.compile(r'(?u)(([^\s]*)([!?.,:])([A-zÀ-ž]{2,}))'),
                     lambda match: u"%s%s %s" % (match.group(2), match.group(3), match.group(4)) if not get_tld(match.group(1), fail_silently=True, fix_protocol=True) else match.group(1),
                     name="CM_punctuation_space2"),

        # fix lowercase I in english
        NReProcessor(
            _EN_LOWERCASE_I_RE,
            lambda match: match.group(1) if match.group(1) is not None else "I",
            name="CM_EN_lowercase_i",
            supported=lambda p: p.language == ENGLISH,
        ),
    ]

    post_processors = empty_line_post_processors


class RemoveTags(SubtitleModification):
    identifier = "remove_tags"
    description = "Remove all style tags"
    exclusive = True
    modifies_whole_file = True

    long_description = "Removes all possible style tags from the subtitle, such as font, bold, color etc."

    def modify(self, content, debug=False, parent=None, **kwargs):
        for entry in parent.f:
            # Reading plaintext strips style tags; assigning it back updates entry.text with \N line breaks.
            plain_text = entry.plaintext
            entry.plaintext = plain_text


class ReverseRTL(SubtitleModification):
    identifier = "reverse_rtl"
    description = "Reverse punctuation in RTL languages"
    exclusive = True
    order = 50
    languages = [Language(l) for l in ('heb', 'ara', 'fas')]

    long_description = "Some playback devices don't properly handle right-to-left markers for punctuation. " \
                       "Physically swap punctuation. Applicable to languages: hebrew, arabic, farsi, persian"

    processors = [
        FuncProcessor(_reverse_rtl_text, name="CM_RTL_reverse")
    ]


split_upper_re = re.compile(r"([.!?♪\-]\s*)")


class FixUppercase(SubtitleModification):
    identifier = "fix_uppercase"
    description = "Fixes all-uppercase subtitles"
    modifies_whole_file = True
    exclusive = True
    order = 41
    mostly_uppercase = True
    apply_last = True

    long_description = "Some subtitles are in all-uppercase letters. This at least makes them readable."

    def capitalize(self, c):
        return u"".join([s.capitalize() for s in split_upper_re.split(c)])

    def modify(self, content, debug=False, parent=None, **kwargs):
        for entry in parent.f:
            positioning, body = split_leading_overrides(entry.text)
            if positioning:
                plain = pysubs2.SSAEvent(text=body).plaintext
                entry.text = positioning + self.capitalize(plain).replace("\n", r"\N")
            else:
                entry.plaintext = self.capitalize(entry.plaintext)


registry.register(CommonFixes)
registry.register(RemoveTags)
registry.register(ReverseRTL)
registry.register(FixUppercase)
