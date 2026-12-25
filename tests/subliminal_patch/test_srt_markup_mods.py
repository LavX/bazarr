# coding=utf-8
"""Standalone subliminal_patch/subzero tests for SRT positioning and italic tags.

Covers LavX/bazarr#1045 (subtitle mods preserving ASS positioning overrides on SRT
cues while Remove Style Tags still strips them) and LavX/bazarr#1049 (Common Fixes
leaving HTML italic tags lowercase while capitalizing standalone English 'i').
"""

import os

import pysubs2
import pytest

from subliminal_patch import Subtitle
from subzero.language import Language


@pytest.mark.parametrize(
    "mods, expected_sign, expected_italic, expected_pos, expected_an1",
    [
        (
            ["common"],
            r"{\an8}SIGN AT TOP",
            r"{\an8}<i>Narrator on top</i>",
            r"{\pos(320,50)}Positioned sign 😀",
            r"{\an1}Bottom left",
        ),
        (
            ["OCR_fixes"],
            r"{\an8}SIGN AT TOP",
            r"{\an8}<i>Narrator on top</i>",
            r"{\pos(320,50)}Positioned sign 😀",
            r"{\an1}Bottom left",
        ),
        (
            ["remove_HI"],
            r"{\an8}SIGN AT TOP",
            r"{\an8}<i>Narrator on top</i>",
            r"{\pos(320,50)}Positioned sign 😀",
            r"{\an1}Bottom left",
        ),
        (
            ["color(name=yellow)"],
            r'{\an8}<font color="#FFFF00">SIGN AT TOP</font>',
            r'{\an8}<font color="#FFFF00"><i>Narrator on top</i></font>',
            r'{\pos(320,50)}<font color="#FFFF00">Positioned sign 😀</font>',
            r'{\an1}<font color="#FFFF00">Bottom left</font>',
        ),
        (
            ["emoji"],
            r"{\an8}SIGN AT TOP",
            r"{\an8}<i>Narrator on top</i>",
            r"{\pos(320,50)}Positioned sign",
            r"{\an1}Bottom left",
        ),
        (
            ["OCR_fixes", "common", "remove_HI"],
            r"{\an8}SIGN AT TOP",
            r"{\an8}<i>Narrator on top</i>",
            r"{\pos(320,50)}Positioned sign 😀",
            r"{\an1}Bottom left",
        ),
    ],
)
def test_srt_mods_preserve_ass_positioning_overrides(
    languages, mods, expected_sign, expected_italic, expected_pos, expected_an1
):
    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}SIGN AT TOP\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\n{\\an8}<i>Narrator on top</i>\n\n"
        "4\n00:00:07,000 --> 00:00:08,000\n{\\pos(320,50)}Positioned sign 😀\n\n"
        "5\n00:00:09,000 --> 00:00:10,000\n{\\an1}Bottom left\n"
    )
    sub = Subtitle(languages["en"], mods=mods, original_format=True)
    sub.content = srt.encode("utf-8")
    assert sub.is_valid()
    modified = sub.get_modified_content(format="srt")
    assert modified is not None
    parsed = pysubs2.SSAFile.from_string(modified.decode("utf-8"), keep_html_tags=True)
    assert [cue.text for cue in parsed] == [
        expected_sign,
        (
            '<font color="#FFFF00">Hello there.</font>'
            if mods == ["color(name=yellow)"]
            else "Hello there."
        ),
        expected_italic,
        expected_pos,
        expected_an1,
    ]
    assert (parsed[0].start, parsed[0].end) == (parsed[1].start, parsed[1].end)


def test_fix_uppercase_preserves_an8_positioning(languages):
    cues = [
        f"{idx}\n00:00:{idx:02d},000 --> 00:00:{idx:02d},500\n"
        f"{'{\\an8}' if idx == 1 else ''}WE ARE GOING NOW THE PLAN IS ON\n"
        for idx in range(1, 12)
    ]
    sub = Subtitle(languages["en"], mods=["fix_uppercase"], original_format=True)
    sub.content = "\n".join(cues).encode("utf-8")
    assert sub.is_valid()
    modified = sub.get_modified_content(format="srt")
    assert modified is not None
    parsed = pysubs2.SSAFile.from_string(modified.decode("utf-8"), keep_html_tags=True)
    assert parsed[0].text == r"{\an8}We are going now the plan is on"
    assert parsed[1].text == "We are going now the plan is on"


def test_reverse_rtl_preserves_an8_positioning():
    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}...שלום\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\n...בוקר טוב\n"
    )
    sub = Subtitle(Language("heb"), mods=["reverse_rtl"], original_format=True)
    sub.content = srt.encode("utf-8")
    assert sub.is_valid()
    modified = sub.get_modified_content(format="srt")
    assert modified is not None
    parsed = pysubs2.SSAFile.from_string(modified.decode("utf-8"), keep_html_tags=True)
    assert [cue.text for cue in parsed] == [r"{\an8}שלום...", "בוקר טוב..."]


def test_remove_tags_still_strips_ass_positioning_overrides(languages):
    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}SIGN AT TOP\n\n"
        "2\n00:00:05,000 --> 00:00:06,000\n{\\an8}<i>Narrator on top</i>\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\n{\\pos(320,50)}Positioned\n"
    )
    sub = Subtitle(languages["en"], mods=["remove_tags"], original_format=True)
    sub.content = srt.encode("utf-8")
    assert sub.is_valid()
    modified = sub.get_modified_content(format="srt")
    assert modified is not None
    parsed = pysubs2.SSAFile.from_string(modified.decode("utf-8"), keep_html_tags=True)
    assert [cue.text for cue in parsed] == [
        "SIGN AT TOP",
        "Narrator on top",
        "Positioned",
    ]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("<i>Narrator on top</i>", "<i>Narrator on top</i>"),
        ("<i>i think so</i>", "<i>I think so</i>"),
        ("and i said i'm in", "and I said I'm in"),
        ("< i >i think< / i >", "< i >I think< / i >"),
        ('<i class="italic">i think</i>', '<i class="italic">I think</i>'),
        ("1 < 2 and i think 3 > 2", "1 < 2 and I think 3 > 2"),
        (r"{\an8}<i>i think so</i>", r"{\an8}<i>I think so</i>"),
    ],
)
def test_common_fixes_lowercase_i_leaves_html_tags_lowercase(languages, raw, expected):
    srt = f"1\n00:00:01,000 --> 00:00:02,000\n{raw}\n"
    sub = Subtitle(languages["en"], mods=["common"], original_format=True)
    sub.content = srt.encode("utf-8")
    assert sub.is_valid()
    modified = sub.get_modified_content(format="srt")
    assert modified is not None
    parsed = pysubs2.SSAFile.from_string(modified.decode("utf-8"), keep_html_tags=True)
    assert [cue.text for cue in parsed] == [expected]


def test_non_srt_ass_format_untouched_by_subrip_helper(languages, data):
    with open(os.path.join(data, "subs.ass"), "rb") as f:
        raw = f.read()
    sub = Subtitle(languages["en"], mods=["common"], original_format=True)
    sub.content = raw
    assert sub.is_valid()
    assert sub.format == "ass"
    modified = sub.get_modified_content(format=sub.format)
    assert modified is not None
    assert b"[Script Info]" in modified
