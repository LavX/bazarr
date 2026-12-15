from types import SimpleNamespace
from unittest import mock

import pytest
from subliminal.video import Movie
from subliminal_patch.core import SZAsyncProviderPool, save_subtitles
from subliminal_patch.score import MAX_SCORES
from subliminal_patch.subtitle import Subtitle
from subzero.language import Language


class _ForcedTestSubtitle(Subtitle):
    provider_name = "opensubtitles"

    def __init__(
        self, language, text="1\n00:00:01,000 --> 00:00:02,000\n[music playing]\n"
    ):
        super().__init__(language, subtitle_id="forced-1")
        self.content = text.encode("utf-8")


def test_forced_subtitle_with_hi_looking_text_is_not_flagged_hi(tmp_path):
    forced_language = Language.rebuild(Language("eng"), forced=True)
    subtitle = _ForcedTestSubtitle(language=forced_language)

    saved = save_subtitles(
        str(tmp_path / "video.mkv"), [subtitle], directory=str(tmp_path)
    )

    assert len(saved) == 1
    assert saved[0].language.forced is True
    assert saved[0].language.hi is False
    assert saved[0].storage_path.endswith("video.en.forced.srt")


def test_non_forced_replacement_does_not_remove_forced_previous_file(tmp_path):
    from subtitles.download import _should_remove_superseded_subtitle

    forced = tmp_path / "video.en.forced.srt"
    normal = tmp_path / "video.en.srt"
    forced.write_text("forced", encoding="utf-8")
    normal.write_text("normal", encoding="utf-8")
    normal_sub = SimpleNamespace(language=Language("eng"), storage_path=str(normal))

    assert (
        _should_remove_superseded_subtitle(
            is_upgrade=True,
            source_upgrade=None,
            previous_path=str(forced),
            written_paths=[str(normal)],
            written_subtitles=[normal_sub],
        )
        is False
    )


def test_forced_replacement_can_remove_forced_previous_file(tmp_path):
    from subtitles.download import _should_remove_superseded_subtitle

    old_forced = tmp_path / "video.en.forced.ass"
    new_forced = tmp_path / "video.en.forced.srt"
    old_forced.write_text("old", encoding="utf-8")
    new_forced.write_text("new", encoding="utf-8")
    forced_sub = SimpleNamespace(
        language=Language.rebuild(Language("eng"), forced=True),
        storage_path=str(new_forced),
    )

    assert (
        _should_remove_superseded_subtitle(
            is_upgrade=True,
            source_upgrade=None,
            previous_path=str(old_forced),
            written_paths=[str(new_forced)],
            written_subtitles=[forced_sub],
        )
        is True
    )


def test_non_forced_replacement_still_removes_non_forced_previous_file(tmp_path):
    from subtitles.download import _should_remove_superseded_subtitle

    old_hi = tmp_path / "video.en.hi.srt"
    new_normal = tmp_path / "video.en.srt"
    old_hi.write_text("old", encoding="utf-8")
    new_normal.write_text("new", encoding="utf-8")
    normal_sub = SimpleNamespace(language=Language("eng"), storage_path=str(new_normal))

    assert (
        _should_remove_superseded_subtitle(
            is_upgrade=True,
            source_upgrade=None,
            previous_path=str(old_hi),
            written_paths=[str(new_normal)],
            written_subtitles=[normal_sub],
        )
        is True
    )


def test_upgrade_minimum_score_enforces_floor_and_strict_increment():
    from subtitles.upgrade import upgrade_minimum_score

    # Floor beats current_score + 1 when current score is below configured percentage
    assert upgrade_minimum_score(200, 360, 90, MAX_SCORES["episode"]) == 324
    # Strict + 1 beats floor when current score is already above floor
    assert upgrade_minimum_score(340, 360, 90, MAX_SCORES["episode"]) == 341
    # Strict + 1 prevents same-score replacement when current score equals floor
    assert upgrade_minimum_score(324, 360, 90, MAX_SCORES["episode"]) == 325
    # Falls back to default max score when score_out_of is None or 0
    assert upgrade_minimum_score(10, None, 70, MAX_SCORES["movie"]) == int(
        round(70 * MAX_SCORES["movie"] / 100, 0)
    )
    assert upgrade_minimum_score(None, 120, 70, MAX_SCORES["movie"]) == int(
        round(70 * 120 / 100, 0)
    )


def test_download_best_subtitles_rejects_same_score_when_upgrade_uses_strict_increment(
    monkeypatch,
):
    from subliminal_patch.score import compute_score
    from subtitles.upgrade import upgrade_minimum_score

    eng = Language("eng")
    video = Movie("/movies/Inception.2010.mkv", "Inception", year=2010)

    class _ScoredSubtitle(Subtitle):
        provider_name = "test"

        def __init__(self, language):
            super().__init__(language, subtitle_id="same-score")
            self.content = b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"

        def get_matches(self, v):
            return {"title", "year"}

    sub = _ScoredSubtitle(eng)
    pool = SZAsyncProviderPool(providers=["test"])
    monkeypatch.setattr(pool, "download_subtitle", lambda s: True)

    current_score, _ = compute_score(sub.get_matches(video), sub, video, False)
    min_score = upgrade_minimum_score(current_score, 120, 70, MAX_SCORES["movie"])
    assert min_score == current_score + 1
    downloaded = pool.download_best_subtitles(
        [sub], video, {eng}, min_score=min_score, hearing_impaired="don't prefer"
    )
    assert downloaded == []
    # Without the strict + 1 increment, a same-score subtitle would be accepted.
    assert pool.download_best_subtitles(
        [sub], video, {eng}, min_score=current_score, hearing_impaired="don't prefer"
    ) == [sub]


def test_dual_normal_and_hi_search_preserves_force_hi_for_hi_variant(monkeypatch):
    from subtitles import download

    normal = Language("eng")
    hi = Language.rebuild(Language("eng"), hi=True)
    video = mock.MagicMock()
    video.original_path = "/media/tv/Show/S01E01.mkv"

    fake_settings = mock.MagicMock()
    fake_settings.general.utf8_encode = False
    fake_settings.general.minimum_score = 0
    fake_settings.general.minimum_score_movie = 0
    fake_settings.general.use_provider_priority = False

    modes = {}

    def fake_download(videos, languages, hearing_impaired, **kwargs):
        modes[next(iter(languages))] = hearing_impaired
        return {}

    pool = mock.MagicMock()
    pool.providers = ["someprovider"]
    pool.discarded_providers = set()

    monkeypatch.setattr("subtitles.pool._update_pool", lambda *a, **kw: False)
    monkeypatch.setattr(download, "settings", fake_settings)
    monkeypatch.setattr(
        download,
        "get_profiles_list",
        lambda profile_id: {
            "originalFormat": False,
            "items": [
                {"language": "en", "hi": "False", "forced": "False"},
                {"language": "en", "hi": "True", "forced": "False"},
            ],
        },
    )
    monkeypatch.setattr(download, "_get_pool", lambda *a, **kw: pool)
    monkeypatch.setattr(download, "_get_language_obj", lambda languages: [normal, hi])
    monkeypatch.setattr(download, "_get_scores", lambda *a, **kw: (0, 100, {}))
    monkeypatch.setattr(download, "get_video", lambda *a, **kw: video)
    monkeypatch.setattr(download, "download_best_subtitles", fake_download)
    monkeypatch.setattr(download, "subliminal", mock.MagicMock())
    monkeypatch.setattr("subtitles.tools.mods.get_subzero_mods", lambda *a, **kw: [])

    list(
        download.generate_subtitles(
            "/media/tv/Show/S01E01.mkv",
            [("en", "False", "False"), ("en", "True", "False")],
            "English",
            "None",
            "Show",
            "series",
            1,
        )
    )

    assert modes[hi] == "force HI"
    assert modes[normal] == "don't prefer"


@pytest.mark.parametrize(
    ("cutoff_forced", "cutoff_hi", "expected_met"),
    [
        ("True", "False", False),  # en:hi must NOT satisfy a forced cutoff
        ("False", "False", True),  # en:hi still satisfies a normal cutoff
        ("False", "True", True),  # en:hi satisfies an explicit HI cutoff
    ],
)
def test_series_cutoff_guard_for_en_hi_vs_forced(
    monkeypatch, cutoff_forced, cutoff_hi, expected_met
):
    from subtitles.indexer import series as series_indexer

    monkeypatch.setattr(
        series_indexer,
        "get_profile_cutoff",
        lambda profile_id: [
            {"language": "en", "forced": cutoff_forced, "hi": cutoff_hi}
        ],
    )
    actual = [{"language": "en", "forced": "False", "hi": "True"}]

    assert series_indexer.profile_cutoff_met(1, "[]", actual) is expected_met


@pytest.mark.parametrize(
    ("cutoff_forced", "cutoff_hi", "expected_missing"),
    [
        ("True", "False", ["en:forced"]),  # en:hi must NOT satisfy a forced cutoff
        ("False", "False", []),  # en:hi satisfies a normal cutoff
        ("False", "True", []),  # en:hi satisfies an explicit HI cutoff
    ],
)
def test_standalone_source_cutoff_guard_for_en_hi_vs_forced(
    cutoff_forced, cutoff_hi, expected_missing
):
    from media_sources.indexer import compute_missing_subtitles

    profile = {
        "items": [
            {"language": "en", "forced": "False", "hi": "False"},
            {"language": "en", "forced": "True", "hi": "False"},
        ]
    }
    cutoff_items = [{"language": "en", "forced": cutoff_forced, "hi": cutoff_hi}]
    subtitles = [["en:hi", "/media/video.en.hi.srt", 100]]

    assert (
        compute_missing_subtitles(
            profile, cutoff_items, subtitles, use_embedded_subs=True
        )
        == expected_missing
    )


@pytest.mark.parametrize(
    ("cutoff_forced", "cutoff_hi", "expected_missing"),
    [
        ("True", "False", "['en:forced']"),
        ("False", "False", "[]"),
        ("False", "True", "[]"),
    ],
)
def test_movie_indexer_cutoff_guard_for_en_hi_vs_forced(
    monkeypatch, cutoff_forced, cutoff_hi, expected_missing
):
    from subtitles.indexer import movies as movies_indexer

    movie_row = SimpleNamespace(
        radarrId=1,
        id=1,
        subtitles="[['en:hi', '/movies/film.en.hi.srt', 100]]",
        failedAttempts="[]",
        profileId=1,
        audio_language="[]",
    )
    captured = {}

    class _FakeResult:
        def all(self):
            return [movie_row]

    def fake_execute(stmt):
        if hasattr(stmt, "_values") and stmt._values:
            for col, val in stmt._values.items():
                if getattr(col, "name", str(col)) == "missing_subtitles":
                    captured["missing_subtitles"] = getattr(val, "value", val)
        return _FakeResult()

    monkeypatch.setattr(movies_indexer.database, "execute", fake_execute)
    monkeypatch.setattr(
        movies_indexer,
        "get_profiles_list",
        lambda profile_id: {
            "items": [
                {"language": "en", "forced": "False", "hi": "False"},
                {"language": "en", "forced": "True", "hi": "False"},
            ]
        },
    )
    monkeypatch.setattr(
        movies_indexer,
        "get_profile_cutoff",
        lambda profile_id: [
            {"language": "en", "forced": cutoff_forced, "hi": cutoff_hi}
        ],
    )
    monkeypatch.setattr(
        movies_indexer, "prune_mismatches_for_media", lambda *a, **kw: None
    )
    monkeypatch.setattr(movies_indexer, "event_stream", lambda *a, **kw: None)

    movies_indexer.list_missing_subtitles_movies(no=1)

    assert captured["missing_subtitles"] == expected_missing


def test_upgrade_episodes_passes_score_out_of_floor_and_strict_increment(monkeypatch):
    from subtitles import upgrade

    rows = [
        # Below configured 90% of 360 (=324): floor 324 wins over 200 + 1
        SimpleNamespace(
            id=1,
            seriesTitle="Show",
            season=1,
            episode=1,
            title="Ep1",
            language="en",
            audio_language="[]",
            video_path="/tv/ep1.mkv",
            sceneName="None",
            score=200,
            score_out_of=360,
            sonarrEpisodeId=11,
            sonarrSeriesId=10,
            arr_instance_id=None,
            subtitles_path="/tv/ep1.en.srt",
            path="/tv/ep1.mkv",
            profileId=1,
            external_subtitles="[['en', '/tv/ep1.en.srt', 100]]",
        ),
        # At 340 > floor 324: strict 340 + 1 = 341 wins (no same-score loop)
        SimpleNamespace(
            id=2,
            seriesTitle="Show",
            season=1,
            episode=2,
            title="Ep2",
            language="en",
            audio_language="[]",
            video_path="/tv/ep2.mkv",
            sceneName="None",
            score=340,
            score_out_of=360,
            sonarrEpisodeId=12,
            sonarrSeriesId=10,
            arr_instance_id=None,
            subtitles_path="/tv/ep2.en.srt",
            path="/tv/ep2.mkv",
            profileId=1,
            external_subtitles="[['en', '/tv/ep2.en.srt', 100]]",
        ),
    ]
    recorded_min_scores = []

    monkeypatch.setattr(
        upgrade, "get_upgradable_episode_subtitles", lambda: {1: None, 2: None}
    )
    monkeypatch.setattr(upgrade.database, "execute", lambda stmt: rows)
    monkeypatch.setattr(upgrade, "_language_still_desired", lambda *a, **kw: True)
    monkeypatch.setattr(upgrade, "_is_hi_required", lambda *a, **kw: False)
    monkeypatch.setattr(upgrade, "get_audio_profile_languages", lambda *a, **kw: [])
    monkeypatch.setattr(upgrade, "_extracted_paths", lambda *a, **kw: set())
    monkeypatch.setattr(upgrade, "get_providers", lambda: ["fake"])
    monkeypatch.setattr(upgrade, "jobs_queue", mock.MagicMock())
    monkeypatch.setattr(upgrade.settings.general, "minimum_score", 90)
    monkeypatch.setattr(upgrade.path_mappings, "path_replace", lambda p: p)
    monkeypatch.setattr(
        upgrade,
        "generate_subtitles",
        lambda *a, **kw: recorded_min_scores.append(kw["forced_minimum_score"]) or [],
    )

    upgrade.upgrade_episodes_subtitles(job_id=1)

    assert recorded_min_scores == [324, 341]


def test_upgrade_movies_passes_score_out_of_floor_and_strict_increment(monkeypatch):
    from subtitles import upgrade

    rows = [
        SimpleNamespace(
            id=1,
            title="Movie1",
            language="en",
            audio_language="[]",
            video_path="/movies/m1.mkv",
            sceneName="None",
            score=60,
            score_out_of=120,
            radarrId=11,
            arr_instance_id=None,
            subtitles_path="/movies/m1.en.srt",
            path="/movies/m1.mkv",
            profileId=1,
            external_subtitles="[['en', '/movies/m1.en.srt', 100]]",
        ),
        SimpleNamespace(
            id=2,
            title="Movie2",
            language="en",
            audio_language="[]",
            video_path="/movies/m2.mkv",
            sceneName="None",
            score=100,
            score_out_of=120,
            radarrId=12,
            arr_instance_id=None,
            subtitles_path="/movies/m2.en.srt",
            path="/movies/m2.mkv",
            profileId=1,
            external_subtitles="[['en', '/movies/m2.en.srt', 100]]",
        ),
    ]
    recorded_min_scores = []

    monkeypatch.setattr(
        upgrade, "get_upgradable_movies_subtitles", lambda: {1: None, 2: None}
    )
    monkeypatch.setattr(upgrade.database, "execute", lambda stmt: rows)
    monkeypatch.setattr(upgrade, "_language_still_desired", lambda *a, **kw: True)
    monkeypatch.setattr(upgrade, "_is_hi_required", lambda *a, **kw: False)
    monkeypatch.setattr(upgrade, "get_audio_profile_languages", lambda *a, **kw: [])
    monkeypatch.setattr(upgrade, "_extracted_paths", lambda *a, **kw: set())
    monkeypatch.setattr(upgrade, "get_providers", lambda: ["fake"])
    monkeypatch.setattr(upgrade, "jobs_queue", mock.MagicMock())
    monkeypatch.setattr(upgrade.settings.general, "minimum_score_movie", 70)
    monkeypatch.setattr(upgrade.path_mappings, "path_replace_movie", lambda p: p)
    monkeypatch.setattr(
        upgrade,
        "generate_subtitles",
        lambda *a, **kw: recorded_min_scores.append(kw["forced_minimum_score"]) or [],
    )

    upgrade.upgrade_movies_subtitles(job_id=1)

    assert recorded_min_scores == [84, 101]


def test_source_upgrade_minimum_score_respects_kind_floor_and_strict_increment(
    monkeypatch,
):
    from media_sources.history import source_upgrade_minimum_score
    from app.config import settings

    monkeypatch.setattr(settings.general, "minimum_score", 90)
    monkeypatch.setattr(settings.general, "minimum_score_movie", 70)
    monkeypatch.setattr(settings.general, "minimum_score_sports", 80)

    assert source_upgrade_minimum_score("episode", 200, 360) == 324
    assert source_upgrade_minimum_score("episode", 340, 360) == 341
    assert source_upgrade_minimum_score("movie", 60, 120) == 84
    assert source_upgrade_minimum_score("movie", 95, 120) == 96
    assert source_upgrade_minimum_score("sports_event", 60, 120) == 96
    assert source_upgrade_minimum_score("sports_event", 100, 120) == 101
