from unittest import mock

from guessit.api import GuessitException
from subliminal.video import Movie
from subliminal_patch.subtitle import Subtitle
from subtitles import manual
from subzero.language import Language


class _BrokenSubtitle(Subtitle):
    provider_name = "broken"

    def __init__(self, language):
        super().__init__(language, subtitle_id="bad")
        self.content = b"1\n00:00:01,000 --> 00:00:02,000\nbad\n"

    def get_matches(self, video):
        raise GuessitException("broken.release.string", {})


class _GoodSubtitle(Subtitle):
    provider_name = "good"

    def __init__(self, language):
        super().__init__(language, subtitle_id="good")
        self.content = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"

    def get_matches(self, video):
        return {"title", "year", "source", "resolution", "release_group"}


def test_manual_search_skips_subtitle_raising_guessit_exception(monkeypatch):
    eng = Language("eng")
    video = Movie("/movies/Inception.2010.mkv", "Inception", year=2010)
    bad = _BrokenSubtitle(eng)
    good = _GoodSubtitle(eng)

    pool = mock.MagicMock()
    pool.providers = ["good"]

    monkeypatch.setattr("subtitles.pool._update_pool", lambda *a, **kw: False)
    monkeypatch.setattr(manual, "subliminal", mock.MagicMock())
    monkeypatch.setattr(manual, "_get_pool", lambda *a, **kw: pool)
    monkeypatch.setattr(manual, "get_video", lambda *a, **kw: video)
    monkeypatch.setattr(
        manual, "list_all_subtitles", lambda *a, **kw: {video: [bad, good]}
    )
    monkeypatch.setattr(
        manual,
        "get_profiles_list",
        lambda profile_id: {
            "items": [{"language": "en", "hi": "False", "forced": "False"}],
            "mustContain": [],
            "mustNotContain": [],
            "originalFormat": False,
        },
    )
    monkeypatch.setattr(manual.settings.general, "enabled_providers", ["good"])
    monkeypatch.setattr(manual.settings.general, "single_language", False)
    monkeypatch.setattr(manual.settings.general, "minimum_score_movie", 0)
    monkeypatch.setattr(manual.settings.general, "use_postprocessing", False)

    rows = manual.manual_search(
        "/movies/Inception.2010.mkv",
        1,
        ["good"],
        "None",
        "Inception",
        "movie",
        language_set={eng},
        observed=False,
    )

    assert len(rows) == 1
    assert rows[0]["provider"] == "good"
