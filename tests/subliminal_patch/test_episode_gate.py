# coding=utf-8
"""Tests for the pre-scoring wrong-episode candidate gate."""

from __future__ import annotations

from subliminal.video import Episode, Movie
from subzero.language import Language

from subliminal_patch.core import SZProviderPool
from subliminal_patch.episode_gate import (
    episode_mismatch_reason,
    is_wrong_episode_candidate,
)
from subliminal_patch.subtitle import Subtitle


class _FakeSubtitle(Subtitle):
    def __init__(
        self,
        language,
        *,
        provider_name="opensubtitles",
        release_info=None,
        filename=None,
        matches=None,
        hash_verifiable=False,
        season=None,
        episode=None,
    ):
        super().__init__(language)
        self.provider_name = provider_name
        self.release_info = release_info
        if filename is not None:
            self.filename = filename
        self.hash_verifiable = hash_verifiable
        self._fixed_matches = set(matches or ())
        self.get_matches_called = False
        if season is not None:
            self.season = season
        if episode is not None:
            self.episode = episode

    @property
    def id(self):
        return f"{self.provider_name}:{self.release_info}"

    def get_matches(self, video):
        self.get_matches_called = True
        return set(self._fixed_matches)


def _episode(season=1, episode=3, **extra):
    video = Episode(
        name=f"/tv/Show/Season {season:02d}/Show.S{season:02d}E{episode:02d}.1080p.WEB-DL.mkv",
        series="Show",
        season=season,
        episode=episode,
        source="Web",
        resolution="1080p",
    )
    for k, v in extra.items():
        setattr(video, k, v)
    return video


def test_rejects_explicit_wrong_episode_and_wrong_season():
    video = _episode(1, 3)
    en = Language("eng")

    wrong_ep = _FakeSubtitle(en, release_info="Show.S01E04.1080p.WEB-DL-NTb")
    wrong_season = _FakeSubtitle(en, release_info="Show.S02E03.1080p.WEB-DL-NTb")
    wrong_attr = _FakeSubtitle(en, release_info="generic release", season=1, episode=5)

    assert is_wrong_episode_candidate(wrong_ep, video)
    assert is_wrong_episode_candidate(wrong_season, video)
    assert is_wrong_episode_candidate(wrong_attr, video)
    assert "S01E03" in (episode_mismatch_reason(wrong_ep, video) or "")


def test_accepts_exact_multi_episode_season_pack_and_multiline_matches():
    video = _episode(1, 3)
    en = Language("eng")

    exact = _FakeSubtitle(en, release_info="Show.S01E03.1080p.WEB-DL-NTb")
    multi_ep = _FakeSubtitle(en, release_info="Show.S01E02E03.1080p.WEB-DL")
    range_ep = _FakeSubtitle(en, release_info="Show.S01E01-E04.720p.BluRay")
    season_pack = _FakeSubtitle(en, release_info="Show.S01.1080p.BluRay")
    wrong_season_pack = _FakeSubtitle(en, release_info="Show.S02.1080p.BluRay")
    multiline_ok = _FakeSubtitle(
        en,
        release_info="Show.S01E04.WEB-DL\nShow.S01E03.1080p.WEB-DL",
    )
    multiline_bad = _FakeSubtitle(
        en,
        release_info="Show.S01E04.WEB-DL\nShow.S01E05.1080p.WEB-DL",
    )
    no_ep_info = _FakeSubtitle(en, release_info="WEB-DL.1080p-NTb")
    daily_show = _FakeSubtitle(en, release_info="The.Daily.Show.2026.03.15.720p.WEB")

    assert not is_wrong_episode_candidate(exact, video)
    assert not is_wrong_episode_candidate(multi_ep, video)
    assert not is_wrong_episode_candidate(range_ep, video)
    assert not is_wrong_episode_candidate(season_pack, video)
    assert is_wrong_episode_candidate(wrong_season_pack, video)
    assert not is_wrong_episode_candidate(multiline_ok, video)
    assert is_wrong_episode_candidate(multiline_bad, video)
    assert not is_wrong_episode_candidate(no_ep_info, video)
    assert not is_wrong_episode_candidate(daily_show, video)


def test_handles_anime_absolute_numbering_safely():
    en = Language("eng")
    # S02E02 with AniDB offset 24 -> absolute episode 26.
    anime = _episode(2, 2, series_anidb_season_episode_offset=24, series_anidb_id=999)

    abs_ok = _FakeSubtitle(en, release_info="[SubsPlease] Anime Title - 26 (1080p).mkv")
    abs_s01_ok = _FakeSubtitle(en, release_info="Anime.Title.S01E26.1080p.WEB-DL")
    std_ok = _FakeSubtitle(en, release_info="Anime.Title.S02E02.1080p.WEB-DL")
    abs_wrong = _FakeSubtitle(
        en, release_info="[SubsPlease] Anime Title - 27 (1080p).mkv"
    )
    std_wrong = _FakeSubtitle(en, release_info="Anime.Title.S02E03.1080p.WEB-DL")

    assert not is_wrong_episode_candidate(abs_ok, anime)
    assert not is_wrong_episode_candidate(abs_s01_ok, anime)
    assert not is_wrong_episode_candidate(std_ok, anime)
    assert is_wrong_episode_candidate(abs_wrong, anime)
    assert is_wrong_episode_candidate(std_wrong, anime)

    # Unrefined anime on S2+ without AniDB offset fails open for seasonless higher episode numbers
    # while still rejecting explicit wrong SxxEyy.
    unrefined_anime = _episode(2, 2, is_anime=True)
    assert not is_wrong_episode_candidate(abs_ok, unrefined_anime)
    assert is_wrong_episode_candidate(std_wrong, unrefined_anime)


def test_handles_specials_movies_sports_and_generated_providers():
    en = Language("eng")

    special = _episode(0, 2)
    assert not is_wrong_episode_candidate(
        _FakeSubtitle(en, release_info="Show.S00E02.OVA.1080p"), special
    )
    assert not is_wrong_episode_candidate(
        _FakeSubtitle(en, release_info="Show - OVA 1 (1080p)"), special
    )
    assert is_wrong_episode_candidate(
        _FakeSubtitle(en, release_info="Show.S01E02.1080p"), special
    )
    assert is_wrong_episode_candidate(
        _FakeSubtitle(en, release_info="Show.S00E05.1080p"), special
    )

    movie = Movie(name="/movies/Movie.2024.1080p.mkv", title="Movie", year=2024)
    assert not is_wrong_episode_candidate(
        _FakeSubtitle(en, release_info="Show.S01E04.1080p"), movie
    )

    sports = Episode(
        name="/sports/Formula.1.2026.Race.mkv",
        series="Formula 1",
        season=None,
        episode=None,
    )
    assert not is_wrong_episode_candidate(
        _FakeSubtitle(en, release_info="Formula.1.S01E04.1080p"), sports
    )

    ep = _episode(1, 3)
    for provider in ("whisperai", "autotranslate"):
        assert not is_wrong_episode_candidate(
            _FakeSubtitle(
                en,
                provider_name=provider,
                release_info="Show.S01E04.generated",
            ),
            ep,
        )


def test_score_subtitles_rejects_wrong_episode_before_get_matches_even_with_hash():
    video = _episode(1, 3)
    en = Language("eng")

    wrong_hashed = _FakeSubtitle(
        en,
        release_info="Show.S01E04.1080p.WEB-DL-NTb",
        matches={"hash", "series", "season", "episode"},
        hash_verifiable=False,
    )
    right_sub = _FakeSubtitle(
        en,
        release_info="Show.S01E03.1080p.WEB-DL-NTb",
        matches={"series", "season", "episode", "source", "resolution"},
    )

    rejected = []
    scored = SZProviderPool._score_subtitles(
        [wrong_hashed, right_sub],
        video,
        {en},
        "False",
        rejected_sink=rejected,
    )

    assert len(scored) == 1
    assert scored[0][0] is right_sub
    assert wrong_hashed.get_matches_called is False
    assert right_sub.get_matches_called is True
    assert len(rejected) == 1
    assert rejected[0][0] is wrong_hashed


def test_prioritized_listing_continues_past_wrong_episode_candidate(monkeypatch):
    video = _episode(1, 3)
    en = Language("eng")

    wrong_first = _FakeSubtitle(
        en,
        provider_name="first",
        release_info="Show.S01E04.1080p.WEB-DL",
        matches={"hash", "series", "season", "episode"},
        hash_verifiable=False,
    )
    right_second = _FakeSubtitle(
        en,
        provider_name="second",
        release_info="Show.S01E03.1080p.WEB-DL",
        matches={"series", "season", "episode", "source", "resolution"},
    )

    asked = []

    def fake_list(self, name, vid, langs, **kwargs):
        asked.append(name)
        return [wrong_first] if name == "first" else [right_second]

    monkeypatch.setattr(SZProviderPool, "list_subtitles_provider", fake_list)
    pool = SZProviderPool(providers=["first", "second"])
    listed, stopped_at = pool.list_subtitles_prioritized(
        video,
        {en},
        min_score=1,
        provider_order=["first", "second"],
        report_stop=True,
    )

    assert asked == ["first", "second"]
    assert stopped_at == "second"
    assert wrong_first.get_matches_called is False
    assert right_second in listed


def test_download_candidate_sink_and_release_type_mismatch_ignore_wrong_episode():
    from subtitles.mismatch import detect_release_type_mismatch

    video = _episode(1, 3)
    en = Language("eng")

    # Wrong episode for BluRay would otherwise look like a release-type mismatch for Web video.
    wrong_bluray = _FakeSubtitle(
        en,
        provider_name="opensubtitles",
        release_info="Show.S01E04.1080p.BluRay-GROUP",
        matches={"series", "season", "episode", "resolution"},
    )

    pool = SZProviderPool(providers=["opensubtitles"])
    sink = []
    downloaded = pool.download_best_subtitles(
        [wrong_bluray],
        video,
        {en},
        min_score=200,
        candidate_sink=sink,
    )

    assert downloaded == []
    assert len(sink) == 1
    assert sink[0]["rejected_reason"] == "wrong_episode"
    assert sink[0]["score"] == 0
    assert (
        detect_release_type_mismatch("Web", sink, min_score=1, media_type="series")
        is None
    )


def test_bare_numeric_release_info_fails_open():
    video = _episode(3, 1)
    for raw_id in ("0", "1", "2", "12345"):
        sub = _FakeSubtitle(Language("eng"), release_info=raw_id)
        assert episode_mismatch_reason(sub, video) is None
