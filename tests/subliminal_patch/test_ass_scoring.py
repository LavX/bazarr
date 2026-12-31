# coding=utf-8
"""Unit tests for opt-in ASS-first scoring preference in ComputeScore."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for p in (os.path.join(ROOT, "bazarr"), os.path.join(ROOT, "custom_libs")):
    if p not in sys.path:
        sys.path.insert(0, p)

from subliminal.video import Episode  # noqa: E402
from subliminal_patch.score import ComputeScore, MAX_SCORES  # noqa: E402
from subtitles.anime_tracks import (  # noqa: E402
    PREFER_ASS_BONUS_PERCENT,
    compute_anime_score_modifier,
)


def _make_episode(series="Frieren", season=1, episode=1):
    ep = Episode(
        name=f"/anime/{series}/S{season:02d}E{episode:02d}.mkv",
        series=series,
        season=season,
        episodes=episode,
    )
    ep.year = 2023
    return ep


def _make_sub(fmt="srt", filename="ep01.srt", release_info="", provider="jimaku"):
    return SimpleNamespace(
        format=fmt,
        filename=filename,
        release_info=release_info,
        provider_name=provider,
        hash_verifiable=False,
        ai_translated=False,
        language=SimpleNamespace(forced=False, hi=False),
    )


def test_default_profile_has_zero_scoring_change():
    video = _make_episode()
    matches = {"series", "year", "season", "episode"}
    ass_sub = _make_sub(fmt="ass", filename="ep01.ass")
    srt_sub = _make_sub(fmt="srt", filename="ep01.srt")

    scorer = ComputeScore()
    scorer.modifier = None
    scorer.ai_translated_penalty = None
    scorer.format_preference = lambda sub: compute_anime_score_modifier(
        sub,
        {
            "prefer_ass": False,
            "ignore_signs_only_tracks": False,
            "avoid_dubtitles": False,
        },
    )

    ass_score, _ = scorer(matches.copy(), ass_sub, video)
    srt_score, _ = scorer(matches.copy(), srt_sub, video)
    assert ass_score == srt_score


def test_prefer_ass_outranks_equivalent_srt_with_bounded_bonus():
    video = _make_episode()
    matches = {"series", "year", "season", "episode"}
    ass_sub = _make_sub(fmt="ass", filename="ep01.ass")
    srt_sub = _make_sub(fmt="srt", filename="ep01.srt")

    scorer = ComputeScore()
    scorer.modifier = None
    scorer.ai_translated_penalty = None
    scorer.format_preference = lambda sub: compute_anime_score_modifier(
        sub,
        {
            "prefer_ass": True,
            "ignore_signs_only_tracks": False,
            "avoid_dubtitles": False,
        },
    )

    ass_score, _ = scorer(matches.copy(), ass_sub, video)
    srt_score, _ = scorer(matches.copy(), srt_sub, video)
    expected_delta = round(PREFER_ASS_BONUS_PERCENT * MAX_SCORES["episode"] / 100)
    assert ass_score - srt_score == expected_delta
    assert ass_score <= MAX_SCORES["episode"]


def test_signs_only_and_dubtitle_candidates_penalized_when_opted_in():
    video = _make_episode()
    matches = {"series", "year", "season", "episode"}
    full_ass = _make_sub(
        fmt="ass", filename="ep01.ass", release_info="[SubsPlease] Ep01 Full.ass"
    )
    signs_ass = _make_sub(
        fmt="ass", filename="ep01.signs.ass", release_info="Signs & Songs.ass"
    )
    dub_srt = _make_sub(
        fmt="srt", filename="ep01.dubtitles.srt", release_info="English (Dubtitles)"
    )

    prefs = {
        "prefer_ass": True,
        "ignore_signs_only_tracks": True,
        "avoid_dubtitles": True,
    }
    scorer = ComputeScore()
    scorer.modifier = None
    scorer.ai_translated_penalty = None
    scorer.format_preference = lambda sub: compute_anime_score_modifier(sub, prefs)

    full_score, _ = scorer(matches.copy(), full_ass, video)
    signs_score, _ = scorer(matches.copy(), signs_ass, video)
    dub_score, _ = scorer(matches.copy(), dub_srt, video)
    assert full_score > signs_score
    assert full_score > dub_score
