import pytest
import subliminal
import subliminal_patch
from subzero.language import Language


EXPECTED_PROVIDER_NAMES = [
    "autotranslate",
]

# Vanilla upstream 2.7.1 entry points. podnapisi stays on this list even though
# Bazarr retired its own podnapisi wrapper: upstream still ships and registers
# the provider, and this list exists to prove Bazarr does not mutate upstream's
# registry. Bazarr's own registry is EXPECTED_PROVIDER_NAMES above, and
# podnapisi is deliberately absent from it.
EXPECTED_SUBLIMINAL_PROVIDER_NAMES = [
    "addic7ed",
    "bsplayer",
    "gestdown",
    "napiprojekt",
    "opensubtitles",
    "opensubtitlescom",
    "opensubtitlescomvip",
    "opensubtitlesvip",
    "podnapisi",
    "subtis",
    "subtitulamos",
    "tvsubtitles",
]


def test_subliminal_version_is_rebased_to_271():
    assert subliminal.__version__ == "2.7.1"


def test_subliminal_patch_monkey_patches_core_surface():
    assert subliminal.subtitle.Subtitle is subliminal_patch.subtitle.Subtitle
    assert subliminal.subtitle.guess_matches is subliminal_patch.subtitle.guess_matches

    assert subliminal.scan_video is subliminal_patch.core.scan_video
    assert subliminal.core.scan_video is subliminal_patch.core.scan_video
    assert subliminal.save_subtitles is subliminal_patch.core.save_subtitles
    assert subliminal.core.save_subtitles is subliminal_patch.core.save_subtitles
    assert subliminal.refine is subliminal_patch.core.refine
    assert subliminal.core.refine is subliminal_patch.core.refine
    assert subliminal.list_all_subtitles is subliminal_patch.core.list_all_subtitles
    assert (
        subliminal.core.list_all_subtitles is subliminal_patch.core.list_all_subtitles
    )
    assert (
        subliminal.download_best_subtitles
        is subliminal_patch.core.download_best_subtitles
    )
    assert (
        subliminal.core.download_best_subtitles
        is subliminal_patch.core.download_best_subtitles
    )
    assert (
        subliminal.core.search_external_subtitles
        is subliminal_patch.core.search_external_subtitles
    )

    assert subliminal.video.Video is subliminal_patch.video.Video
    assert subliminal.Video is subliminal_patch.video.Video
    assert issubclass(subliminal.video.Episode, subliminal_patch.video.Video)
    assert issubclass(subliminal.video.Movie, subliminal_patch.video.Video)


def test_provider_registry_keeps_current_provider_ids():
    from subliminal_patch.extensions import provider_registry

    assert sorted(provider_registry.names()) == EXPECTED_PROVIDER_NAMES


def test_provider_registry_uses_patch_provider_classes():
    from subliminal_patch.extensions import provider_registry

    for provider_name in provider_registry.names():
        provider = provider_registry[provider_name]

        assert provider.__module__.startswith("subliminal_patch.providers."), (
            provider_name
        )


def test_provider_registry_languages_use_subzero_language_objects():
    from subliminal_patch.extensions import provider_registry

    for provider_name in provider_registry.names():
        provider = provider_registry[provider_name]
        provider_languages = getattr(provider, "languages", None)

        if provider_languages is None:
            continue

        assert all(isinstance(language, Language) for language in provider_languages), (
            provider_name
        )


def test_provider_registry_subtitle_classes_use_patch_subtitle_base():
    from subliminal_patch.extensions import provider_registry

    for provider_name in provider_registry.names():
        provider = provider_registry[provider_name]
        subtitle_class = getattr(provider, "subtitle_class", None)

        if subtitle_class is None:
            continue

        assert issubclass(subtitle_class, subliminal_patch.subtitle.Subtitle), (
            provider_name
        )


def test_subliminal_provider_manager_stays_vanilla_upstream_27():
    assert (
        sorted(subliminal.provider_manager.names())
        == EXPECTED_SUBLIMINAL_PROVIDER_NAMES
    )


def test_video_compatibility_surface_survives_rebase():
    assert ".strm" in subliminal.video.VIDEO_EXTENSIONS

    video = subliminal.video.Episode(
        "Show.S01E02.mkv",
        series="Show",
        season=1,
        episode=2,
        absolute_episode=12,
        subtitle_languages={Language("eng")},
        edition="Director's Cut",
        other="Proper",
    )

    assert video.episode == 2
    assert video.episodes == [2]
    assert video.absolute_episode == 12
    assert Language("eng") in video.subtitle_languages
    assert video.edition == "Director's Cut"
    assert video.other == "Proper"

    video.episode = 3
    assert video.episodes == [3]

    movie = subliminal.video.Movie(
        "Movie.2024.mkv",
        title="Movie",
        anilist_id=123,
        subtitle_languages={Language("spa")},
    )

    assert movie.anilist_id == 123
    assert Language("spa") in movie.subtitle_languages


def test_video_subtitle_languages_remains_mutable_for_subzero_updates():
    video = subliminal.video.Episode(
        "Show.S01E02.mkv",
        series="Show",
        season=1,
        episode=2,
    )

    video.subtitle_languages.add(Language("eng"))
    video.subtitle_languages.update({Language("spa")})

    assert video.subtitle_languages == {Language("eng"), Language("spa")}

    video.subtitle_languages = {Language("hun")}

    assert video.subtitle_languages == {Language("hun")}


def test_provider_pool_keeps_configured_priority_order_for_early_stop(monkeypatch):
    from subliminal_patch.core import SZProviderPool

    class FakeSubtitle:
        id = "preferred-english"
        language = Language("eng")
        provider_name = "preferred"

        def get_matches(self, video):
            return {"series", "season", "episode", "title"}

    calls = []

    def fake_list_subtitles_provider(self, provider, video, languages, **kwargs):
        calls.append(provider)
        return [FakeSubtitle()] if provider == "preferred" else []

    monkeypatch.setattr(
        SZProviderPool, "list_subtitles_provider", fake_list_subtitles_provider
    )

    video = subliminal.video.Episode(
        "Show.S01E02.mkv", series="Show", season=1, episode=2
    )
    pool = SZProviderPool(providers=["preferred", "fallback"])
    subtitles = pool.list_subtitles_prioritized(
        video,
        {Language("eng")},
        min_score=1,
        compute_score=lambda matches, subtitle, video, hearing_impaired: (1, None),
    )

    assert calls == ["preferred"]
    assert len(subtitles) == 1


def test_provider_pool_continues_after_wrong_language_or_low_score(monkeypatch):
    from subliminal_patch.core import SZProviderPool

    class FakeSubtitle:
        def __init__(self, subtitle_id, language):
            self.id = subtitle_id
            self.language = language
            self.provider_name = subtitle_id

        def get_matches(self, video):
            return {"series", "season", "episode", "title"}

    calls = []

    def fake_list_subtitles_provider(self, provider, video, languages, **kwargs):
        calls.append(provider)
        if provider == "wrong-language":
            return [FakeSubtitle("wrong-language", Language("spa"))]
        if provider == "low-score":
            return [FakeSubtitle("low-score", Language("eng"))]
        return [FakeSubtitle("fallback", Language("eng"))]

    def fake_score(matches, subtitle, video, hearing_impaired):
        return (0 if subtitle.id == "low-score" else 1, None)

    monkeypatch.setattr(
        SZProviderPool, "list_subtitles_provider", fake_list_subtitles_provider
    )

    video = subliminal.video.Episode(
        "Show.S01E02.mkv", series="Show", season=1, episode=2
    )
    pool = SZProviderPool(providers=["wrong-language", "low-score", "fallback"])
    subtitles = pool.list_subtitles_prioritized(
        video,
        {Language("eng")},
        min_score=1,
        compute_score=fake_score,
    )

    assert calls == ["wrong-language", "low-score", "fallback"]
    assert [subtitle.id for subtitle in subtitles] == [
        "wrong-language",
        "low-score",
        "fallback",
    ]


def test_provider_pool_continues_until_all_requested_languages_are_satisfied(
    monkeypatch,
):
    from subliminal_patch.core import SZProviderPool

    class FakeSubtitle:
        def __init__(self, subtitle_id, language):
            self.id = subtitle_id
            self.language = language
            self.provider_name = subtitle_id

        def get_matches(self, video):
            return {"series", "season", "episode", "title"}

    calls = []

    def fake_list_subtitles_provider(self, provider, video, languages, **kwargs):
        calls.append(provider)
        if provider == "english":
            return [FakeSubtitle("english", Language("eng"))]
        return [FakeSubtitle("spanish", Language("spa"))]

    monkeypatch.setattr(
        SZProviderPool, "list_subtitles_provider", fake_list_subtitles_provider
    )

    video = subliminal.video.Episode(
        "Show.S01E02.mkv", series="Show", season=1, episode=2
    )
    pool = SZProviderPool(providers=["english", "spanish"])
    subtitles = pool.list_subtitles_prioritized(
        video,
        {Language("eng"), Language("spa")},
        min_score=1,
        compute_score=lambda matches, subtitle, video, hearing_impaired: (1, None),
    )

    assert calls == ["english", "spanish"]
    assert [subtitle.id for subtitle in subtitles] == ["english", "spanish"]


def test_provider_pool_update_treats_priority_reorder_as_update():
    from subliminal_patch.core import SZProviderPool

    pool = SZProviderPool(providers=["first", "second"])

    updated = pool.update(
        providers=["second", "first"],
        provider_configs={},
        blacklist=[],
        ban_list={"must_contain": [], "must_not_contain": []},
    )

    assert updated is True
    assert pool.providers == ["second", "first"]


def test_cache_key_mangler_uses_fixed_size_sha1_keys():
    from subliminal.cache import sha1_key_mangler

    key = sha1_key_mangler("x" * 500)

    assert len(key) == 40
    assert key == sha1_key_mangler(("x" * 500).encode("utf-8"))


def test_patched_subtitle_accepts_upstream_26_constructor_shape():
    subtitle = subliminal_patch.subtitle.Subtitle(
        Language("eng"),
        "provider-id",
        hearing_impaired=True,
        page_link="https://example.test/subtitle",
        subtitle_format="ass",
        fps=23.976,
    )

    assert subtitle.subtitle_id == "provider-id"
    assert subtitle.hearing_impaired is True
    assert subtitle.page_link == "https://example.test/subtitle"
    assert subtitle.subtitle_format == "ass"
    assert subtitle.fps == 23.976


# hearing_impaired and foreign_only are True, False or None on compat subtitles.
# None means the provider did not say, so it must stay distinct from False.
@pytest.mark.parametrize(
    "hearing_impaired, foreign_only, expected_hi, expected_fo, expected_category",
    [
        (None, None, None, None, "NARRATIVE"),
        (False, False, False, False, "NARRATIVE"),
        (False, None, False, False, "NARRATIVE"),
        (True, None, True, False, "HEARING_IMPAIRED"),
        (None, True, False, True, "FOREIGN_ONLY"),
    ],
)
def test_compat_subtitle_keeps_hearing_impaired_and_foreign_only_tri_state(
    hearing_impaired, foreign_only, expected_hi, expected_fo, expected_category
):
    subtitle = subliminal_patch.subtitle.Subtitle(
        Language("eng"),
        "provider-id",
        hearing_impaired=hearing_impaired,
        foreign_only=foreign_only,
    )

    assert subtitle.hearing_impaired is expected_hi
    assert subtitle.foreign_only is expected_fo
    # The 2.7 category that upstream reads. Unknown flags read as narrative.
    assert subtitle.category.name == expected_category


def test_default_subtitle_is_neither_hearing_impaired_nor_foreign_only():
    subtitle = subliminal_patch.subtitle.Subtitle(Language("eng"), "id")

    assert subtitle.hearing_impaired is False
    assert subtitle.foreign_only is False


def test_subliminal_subtitle_module_exposes_the_compat_language_type():
    from subliminal_patch.subtitle import LanguageType

    assert subliminal.subtitle.LanguageType is LanguageType


@pytest.mark.parametrize(
    "payload",
    [
        # Protocol 2 pickle of subliminal 2.6's LanguageType.NORMAL, written by hand
        # so that 2.6 is not needed: GLOBAL subliminal.subtitle.LanguageType, the
        # value 'normal', TUPLE1, REDUCE, STOP. It has the opcodes of the protocol 2
        # output of Enum.__reduce_ex__, without that output's memo entries.
        pytest.param(
            b"\x80\x02csubliminal.subtitle\nLanguageType\nX\x06\x00\x00\x00normal\x85R.",
            id="protocol-2",
        ),
        # Protocol 5 pickle of the same member, as fcache writes it on Python 3.14
        # (pickle.dumps with no protocol argument). Generated once from a stub
        # LanguageType whose __module__ is 'subliminal.subtitle' and whose NORMAL
        # value is 'normal', so it uses STACK_GLOBAL and memo frames.
        pytest.param(
            b"\x80\x05\x955\x00\x00\x00\x00\x00\x00\x00\x8c\x13subliminal.subtitle\x94\x8c\x0cLanguageType\x94\x93\x94\x8c\x06normal\x94\x85\x94R\x94.",
            id="protocol-5",
        ),
    ],
)
def test_cache_pickle_written_under_subliminal_26_loads_as_the_compat_enum(payload):
    import pickle
    from subliminal_patch.subtitle import LanguageType

    assert pickle.loads(payload) is LanguageType.NORMAL


def test_compat_download_applies_no_upstream_category_filter_to_a_scored_candidate(
    monkeypatch,
):
    # Bazarr sorts and filters candidates itself. In subliminal 2.7 the category
    # filter is applied in ProviderPool.download_best_subtitles through
    # filter_and_sort_categories. The compat SZProviderPool.download_best_subtitles
    # never calls super(), so that path must stay unreached while a real candidate
    # is scored and downloaded through the pool.
    from test_core_persistent import _Candidate, _Waterfall

    calls = []

    def record(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    monkeypatch.setattr(subliminal.core.ProviderPool, "download_best_subtitles", record)
    monkeypatch.setattr(subliminal.core, "filter_and_sort_categories", record)

    fake = _Waterfall(monkeypatch, {"a": [_Candidate("a", "a1")]})
    sink = []

    assert fake.search(candidate_sink=sink) == ["a1"]
    assert len(sink) == 1
    assert sink[0]["provider_name"] == "a"
    assert sink[0]["downloaded"] is True
    assert calls == []
