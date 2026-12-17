from guessit.api import GuessitException
from subliminal.video import Movie
from subliminal_patch.core import (
    ProviderSearchResult,
    SZAsyncProviderPool,
    SZProviderPool,
)
from subliminal_patch.core_persistent import list_all_subtitles
from subliminal_patch.subtitle import Subtitle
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
        self.matches_called = 0

    def get_matches(self, video):
        self.matches_called += 1
        return {"title", "year", "source", "resolution", "release_group"}


def _movie():
    return Movie("/movies/Inception.2010.mkv", "Inception", year=2010)


def test_priority_listing_skips_subtitle_raising_guessit_exception(monkeypatch):
    eng = Language("eng")
    video = _movie()
    bad = _BrokenSubtitle(eng)
    good = _GoodSubtitle(eng)

    pool = SZAsyncProviderPool(providers=["first", "second"])
    monkeypatch.setattr(
        SZProviderPool,
        "list_subtitles_provider",
        lambda self, name, v, langs, **kw: [bad, good] if name == "first" else [],
    )

    listed, stopped_at = pool.list_subtitles_prioritized(
        video, {eng}, min_score=1, exhaustive=False, report_stop=True
    )

    assert good in listed
    assert good.matches_called == 1
    assert stopped_at == "first"


def test_download_best_subtitles_skips_subtitle_raising_guessit_exception(monkeypatch):
    eng = Language("eng")
    video = _movie()
    bad = _BrokenSubtitle(eng)
    good = _GoodSubtitle(eng)

    pool = SZAsyncProviderPool(providers=["good"])
    monkeypatch.setattr(pool, "download_subtitle", lambda sub: True)

    downloaded = pool.download_best_subtitles(
        [bad, good], video, {eng}, min_score=1, hearing_impaired="don't prefer"
    )

    assert downloaded == [good]
    assert good.matches_called == 1


def test_persistent_list_with_outcomes_skips_guessit_exception(monkeypatch):
    eng = Language("eng")
    video = _movie()
    bad = _BrokenSubtitle(eng)
    good = _GoodSubtitle(eng)

    pool = SZAsyncProviderPool(providers=["first"])
    monkeypatch.setattr(
        SZProviderPool,
        "list_subtitles_provider",
        lambda self, name, v, langs, **kw: ProviderSearchResult(
            name, subtitles=[bad, good], status="ok"
        ),
    )
    outcomes = []

    result = list_all_subtitles(
        [video], {eng}, pool, min_score=1, on_outcome=outcomes.append
    )

    assert good in result[video]
    assert good.matches_called == 1
    assert len(outcomes) == 1
