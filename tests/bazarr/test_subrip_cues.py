# coding=utf-8
"""Unit tests for shared SubRip cue override preservation (LavX/bazarr#1041, LavX/bazarr#1045)."""

from __future__ import annotations


import pysubs2
import pytest

from subtitles.tools.translate.core import subrip_cues
from subzero.modification import subrip_cues as subzero_subrip_cues


def test_core_module_reexports_shared_subzero_helper():
    assert (
        subrip_cues.split_leading_overrides
        is subzero_subrip_cues.split_leading_overrides
    )
    assert subrip_cues.worker_text is subzero_subrip_cues.worker_text
    assert subrip_cues.translated_cue_text is subzero_subrip_cues.translated_cue_text
    assert subrip_cues.to_subrip is subzero_subrip_cues.to_subrip
    assert subrip_cues.save_subrip is subzero_subrip_cues.save_subrip


@pytest.mark.parametrize(
    "raw, expected_positioning, expected_body",
    [
        ("Hello", "", "Hello"),
        (r"{\an8}Sign", r"{\an8}", "Sign"),
        (r"{\an8}{\pos(320,50)}Sign", r"{\an8}{\pos(320,50)}", "Sign"),
        (r"{\an8}{\i1}Sign{\i0}", r"{\an8}", r"{\i1}Sign{\i0}"),
        (r"{\i1}{\an8}Sign{\i0}", r"{\an8}", r"{\i1}Sign{\i0}"),
        (r"{\an8\i1}Sign{\i0}", r"{\an8}", r"{\i1}Sign{\i0}"),
        (r"{\an8\pos(320,50)}Sign", r"{\an8\pos(320,50)}", "Sign"),
        (r"{\t(\i1)}Sign", r"{\t(\i1)}", "Sign"),
        (r"{\i1}Italic{\i0}", "", r"{\i1}Italic{\i0}"),
        (r"{\r}Reset", "", r"{\r}Reset"),
        ("{laughs} Hello", "", "{laughs} Hello"),
        (r"{\an8}<i>Sign</i>", r"{\an8}", "<i>Sign</i>"),
    ],
)
def test_split_leading_overrides(raw, expected_positioning, expected_body):
    assert subrip_cues.split_leading_overrides(raw) == (
        expected_positioning,
        expected_body,
    )


@pytest.mark.parametrize(
    "raw, expected",
    [
        (r"{\an8}Sign", "Sign"),
        (r"{\an8}{\i1}Sign{\i0}", "<i>Sign</i>"),
        (r"{\an8\i1}Sign{\i0}", "<i>Sign</i>"),
        (r"{\an8}{\b1}{\u1}Title{\u0}{\b0}", "<b><u>Title</u></b>"),
        (r"{\an8}{\i1}Two{\r} ordinary.", "Two ordinary."),
        (r"{\an8}   ", "   "),
        (r"{\an8}Line 1\NLine 2", "Line 1\nLine 2"),
    ],
)
def test_worker_text_strips_positioning_and_keeps_srt_styling(raw, expected):
    assert subrip_cues.worker_text(pysubs2.SSAEvent(text=raw)) == expected


def test_translated_cue_text_restores_positioning_without_duplication():
    assert (
        subrip_cues.translated_cue_text(r"{\an8}{\i1}Sign{\i0}", "<i>Schild</i>")
        == r"{\an8}<i>Schild</i>"
    )
    assert (
        subrip_cues.translated_cue_text(r"{\an8}Sign", r"{\an8}Schild")
        == r"{\an8}Schild"
    )
    assert subrip_cues.translated_cue_text("Plain", "Übersetzt") == "Übersetzt"


def test_to_subrip_and_save_subrip_preserve_positioning_and_simultaneous_cues(tmp_path):
    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}SIGN AT TOP\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
        "3\n00:00:03,000 --> 00:00:04,000\n{\\an8}<i>Narrator on top</i>\n\n"
        "4\n00:00:05,000 --> 00:00:06,000\n{\\pos(320,50)}<i>Two{\\r} ordinary.\n"
    )
    subs = pysubs2.SSAFile.from_string(srt)
    rendered = subrip_cues.to_subrip(subs)
    parsed = pysubs2.SSAFile.from_string(rendered, keep_html_tags=True)
    assert [cue.text for cue in parsed] == [
        r"{\an8}SIGN AT TOP",
        "Hello there.",
        r"{\an8}<i>Narrator on top</i>",
        r"{\pos(320,50)}<i>Two</i> ordinary.",
    ]
    assert [(cue.start, cue.end) for cue in parsed] == [
        (cue.start, cue.end) for cue in subs
    ]

    out_path = tmp_path / "roundtrip.srt"
    subrip_cues.save_subrip(subs, str(out_path))
    assert out_path.read_text(encoding="utf-8") == rendered
    # subs in memory is left unchanged after save_subrip.
    assert subs[0].text == r"{\an8}SIGN AT TOP"
    assert subs[2].text == r"{\an8}{\i1}Narrator on top{\i0}"


def test_to_subrip_placeholders_never_collide_with_adversarial_cue_text():
    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}Top sign\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\nLiteral \ue0000\ue001 and \ue00099\ue001\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\nBAZARRSRTOV X0Z sentinel text\n"
    )
    subs = pysubs2.SSAFile.from_string(srt)
    rendered = subrip_cues.to_subrip(subs)
    parsed = pysubs2.SSAFile.from_string(rendered, keep_html_tags=True)
    assert [cue.text for cue in parsed] == [
        r"{\an8}Top sign",
        "Literal \ue0000\ue001 and \ue00099\ue001",
        "BAZARRSRTOV X0Z sentinel text",
    ]


def test_save_subrip_restores_cue_text_if_save_fails(tmp_path, monkeypatch):
    subs = pysubs2.SSAFile.from_string(
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}Top sign\n"
    )
    monkeypatch.setattr(
        subs, "save", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(OSError, match="disk full"):
        subrip_cues.save_subrip(subs, str(tmp_path / "out.srt"))
    assert subs[0].text == r"{\an8}Top sign"
