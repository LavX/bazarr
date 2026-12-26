# coding=utf-8
from __future__ import annotations

from types import SimpleNamespace

import pysubs2
from subliminal_patch.core import Episode, Movie, SZAsyncProviderPool
from subliminal_patch.core_persistent import download_best_subtitles
from subliminal_patch.extensions import provider_registry
from subliminal_patch.providers import Provider
from subliminal_patch.subtitle import Subtitle as PatchSubtitle
from subzero.language import Language

from subtitles.processing import process_subtitle
from subtitles.tools.translate import availability
from subtitles.tools.translate.provider_support import (
    LocalSourceCandidate,
    _probe_embedded_streams_cached,
    detect_subtitle_language,
    discover_translation_sources,
    extract_dialogue_sample,
    translate_candidate_to_bytes,
)

ENGLISH_SRT = """1
00:00:01,000 --> 00:00:04,000
<i>[DOOR CREAKS]</i>
Hello my friend, what are we going to do tonight with this plan?

2
00:00:05,000 --> 00:00:08,500
(SIGHS) We should check every single doorway before the rain starts falling.
"""

HUNGARIAN_SRT = """1
00:00:01,000 --> 00:00:04,000
Szervusz barátom, mit fogunk csinálni ma este ezzel a tervvel?

2
00:00:05,000 --> 00:00:08,500
Minden egyes ajtót ellenőriznünk kell, mielőtt elkezd esni az eső odakint.
"""

SPANISH_SRT = """1
00:00:01,000 --> 00:00:04,000
Hola amigo mío, ¿qué vamos a hacer esta noche con nuestro plan?

2
00:00:05,000 --> 00:00:08,500
Deberíamos revisar cada puerta antes de que empiece a llover afuera.
"""


def _write_srt(path, content):
    path.write_text(content, encoding="utf-8")
    return path


def _make_episode(video_path):
    return Episode(
        name=str(video_path),
        series="The Test Show",
        season=1,
        episode=2,
        title="Pilot",
    )


def _clear_probe_cache():
    _probe_embedded_streams_cached.cache_clear()


# --------------------------------------------------------------------------- language detector


def test_language_detector_handles_clean_tags_and_mislabeled_files(tmp_path):
    en_path = _write_srt(tmp_path / "show.s01e01.srt", ENGLISH_SRT)
    hu_mislabeled = _write_srt(tmp_path / "show.s01e01.en.srt", HUNGARIAN_SRT)
    es_path = _write_srt(tmp_path / "show.s01e01.es.srt", SPANISH_SRT)
    video_path = tmp_path / "show.s01e01.mkv"
    video_path.write_bytes(b"video")

    sample = extract_dialogue_sample(ENGLISH_SRT)
    assert "DOOR CREAKS" not in sample
    assert "SIGHS" not in sample
    assert "-->" not in sample
    assert detect_subtitle_language(en_path) == "en"
    assert detect_subtitle_language(hu_mislabeled) == "hu"
    assert detect_subtitle_language(es_path) == "es"

    # Mislabeled show.s01e01.en.srt (actually Hungarian) is skipped when targeting Hungarian;
    # unlabeled show.s01e01.srt (detected English) and show.s01e01.es.srt remain, English ranked first.
    sources = discover_translation_sources(
        str(video_path),
        Language("hun"),
        verify_source_language=True,
        ffprobe_path="/nonexistent-ffprobe",
    )
    assert [src.display_name for src in sources] == [
        "show.s01e01.srt",
        "show.s01e01.es.srt",
    ]
    assert sources[0].effective_lang == "en"
    assert sources[1].effective_lang == "es"


# --------------------------------------------------------------------------- source discovery & ranking


def test_source_discovery_priority_preferences_and_exclusions(tmp_path, monkeypatch):
    _clear_probe_cache()
    video_path = tmp_path / "Show.S01E02.mkv"
    video_path.write_bytes(b"video")

    _write_srt(tmp_path / "Show.S01E02.en.srt", ENGLISH_SRT)
    _write_srt(tmp_path / "Show.S01E02.es.srt", SPANISH_SRT)
    _write_srt(tmp_path / "Show.S01E02.en.hi.srt", ENGLISH_SRT)
    _write_srt(tmp_path / "Show.S01E02.en.forced.srt", ENGLISH_SRT)
    _write_srt(tmp_path / "Show.S01E02.en.combined-hu.srt", ENGLISH_SRT)
    sync_path = _write_srt(tmp_path / "Show.S01E02.de.srt", ENGLISH_SRT)

    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._is_sync_artifact",
        lambda p: str(p) == str(sync_path),
    )

    fake_streams = (
        {
            "index": 2,
            "codec_name": "subrip",
            "tags": {"language": "eng"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        },
        {
            "index": 3,
            "codec_name": "ass",
            "tags": {"language": "spa"},
            "disposition": {"forced": 0, "hearing_impaired": 0},
        },
        {
            "index": 4,
            "codec_name": "subrip",
            "tags": {"language": "eng"},
            "disposition": {"forced": 1, "hearing_impaired": 0},
        },
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._probe_embedded_streams_cached",
        lambda *args: fake_streams,
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._resolve_binary",
        lambda name, configured=None: (
            "/usr/bin/ffprobe" if name == "ffprobe" else configured
        ),
    )

    ext_first = discover_translation_sources(
        str(video_path),
        Language("hun"),
        source_priority="external_first",
        preferred_source_languages=["es", "en"],
        hi_fallback=False,
    )
    assert [c.display_name for c in ext_first] == [
        "Show.S01E02.es.srt",
        "Show.S01E02.en.srt",
        ext_first[2].display_name,
    ]
    assert ext_first[2].kind == "embedded"
    assert all(
        "forced" not in c.display_name and "combined" not in c.display_name
        for c in ext_first
    )
    assert all(not c.hi for c in ext_first)

    emb_first = discover_translation_sources(
        str(video_path),
        Language("hun"),
        source_priority="embedded_first",
        preferred_source_languages=["en"],
        hi_fallback=False,
    )
    assert emb_first[0].kind == "embedded"
    assert emb_first[0].effective_lang == "en"

    only_es = discover_translation_sources(
        str(video_path),
        Language("hun"),
        source_priority="external_only",
        preferred_source_languages=["es"],
        allow_any_source_language=False,
    )
    assert [c.display_name for c in only_es] == ["Show.S01E02.es.srt"]

    emb_only = discover_translation_sources(
        str(video_path),
        Language("hun"),
        source_priority="embedded_only",
        preferred_source_languages=["en"],
        allow_any_source_language=False,
    )
    assert len(emb_only) == 1
    assert emb_only[0].kind == "embedded"
    assert emb_only[0].stream_index == 0


# --------------------------------------------------------------------------- priority waterfall integration


class _FakeAutoTranslateSubtitle(PatchSubtitle):
    provider_name = "autotranslate"
    hash_verifiable = False
    hearing_impaired_verifiable = True

    def __init__(self, target_language, candidate, video):
        super().__init__(
            target_language,
            hearing_impaired=bool(getattr(target_language, "hi", False)),
            page_link=getattr(video, "original_path", None),
        )
        self.candidate = candidate
        self.video = video
        self.target_language = target_language
        self.ai_translated = True
        self.uploader = "Bazarr+ Auto Translate"
        self.matches = {"hash"}

    def get_matches(self, video):
        matches = {"hash"}
        if self.language.hi:
            matches.add("hearing_impaired")
        return matches

    @property
    def id(self):
        if self.candidate.kind == "embedded":
            return f"autotranslate:embedded:{self.candidate.video_path}:{self.candidate.stream_index}:{self.language}"
        return f"autotranslate:file:{self.candidate.source_path}:{self.language}"


class _FakeAutoTranslateProvider(Provider):
    provider_name = "autotranslate"
    languages = {Language("hun"), Language("eng")}
    video_types = (Episode, Movie)
    subtitle_class = _FakeAutoTranslateSubtitle

    def __init__(self, ffprobe_path=None, ffmpeg_path=None, **_kwargs):
        self.ffprobe_path = ffprobe_path
        self.ffmpeg_path = ffmpeg_path

    def initialize(self):
        return True

    def terminate(self):
        return True

    def list_subtitles(self, video, languages):
        video_path = getattr(video, "original_path", None)
        if not video_path:
            return []
        avail = availability.translation_available()
        if not avail.available:
            return []
        results = []
        for lang in languages:
            if getattr(lang, "forced", False):
                continue
            candidates = discover_translation_sources(
                video_path,
                lang,
                ffprobe_path=self.ffprobe_path,
            )
            results.extend(
                _FakeAutoTranslateSubtitle(lang, c, video) for c in candidates
            )
        return results

    def download_subtitle(self, subtitle):
        from subtitles.tools.translate import provider_support

        outcome = provider_support.translate_candidate_to_bytes(
            subtitle.candidate,
            subtitle.video,
            subtitle.target_language,
            ffmpeg_path=self.ffmpeg_path,
        )
        if outcome is None:
            return
        srt_bytes, engine_name = outcome
        subtitle.content = srt_bytes
        subtitle.ai_translated = True
        subtitle.encoding = "utf-8"
        if engine_name:
            subtitle.uploader = f"Bazarr+ Auto Translate ({engine_name})"


class _FakeFallbackSub(PatchSubtitle):
    provider_name = "subtitlecat"

    def __init__(self, language, video):
        super().__init__(language, subtitle_id="1", page_link=video.original_path)
        self.release_info = "Show.S01E02"
        self.matches = {"series", "season", "episode"}

    def get_matches(self, video):
        return set(self.matches)

    @property
    def id(self):
        return "subtitlecat:1"


def test_priority_waterfall_stops_before_subtitlecat_when_autotranslate_succeeds(
    tmp_path, monkeypatch
):
    _clear_probe_cache()
    video_path = tmp_path / "Show.S01E02.mkv"
    video_path.write_bytes(b"video")
    _write_srt(tmp_path / "Show.S01E02.en.srt", ENGLISH_SRT)
    video = _make_episode(video_path)

    listed_calls = []

    class _FakeSubtitlecatProvider(Provider):
        provider_name = "subtitlecat"
        languages = {Language("hun")}
        video_types = (Episode, Movie)
        subtitle_class = _FakeFallbackSub

        def initialize(self):
            return True

        def terminate(self):
            return True

        def list_subtitles(self, vid, langs):
            listed_calls.append((vid.original_path, langs))
            return [_FakeFallbackSub(Language("hun"), vid)]

        def download_subtitle(self, subtitle):
            subtitle.content = b"1\n00:00:01,000 --> 00:00:02,000\ncrap\n"

    monkeypatch.setitem(
        provider_registry._providers, "autotranslate", _FakeAutoTranslateProvider
    )
    monkeypatch.setitem(
        provider_registry._providers, "subtitlecat", _FakeSubtitlecatProvider
    )
    monkeypatch.setattr(
        availability,
        "translation_available",
        lambda *args, **kwargs: availability.TranslationAvailability(True, ""),
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.translate_candidate_to_bytes",
        lambda candidate, vid, lang, **kw: (
            HUNGARIAN_SRT.encode("utf-8"),
            "Test Engine",
        ),
    )

    pool = SZAsyncProviderPool(
        providers=["autotranslate", "subtitlecat"],
        provider_configs={"autotranslate": {"ffprobe_path": "/nonexistent-ffprobe"}},
    )
    try:
        downloaded = download_best_subtitles(
            {video},
            {Language("hun")},
            pool,
            min_score=60,
            use_provider_priority=True,
        )
    finally:
        pool.terminate()

    subs = downloaded[video]
    assert len(subs) == 1
    assert isinstance(subs[0], _FakeAutoTranslateSubtitle)
    assert subs[0].provider_name == "autotranslate"
    assert subs[0].ai_translated is True
    assert subs[0].uploader == "Bazarr+ Auto Translate (Test Engine)"
    assert listed_calls == [], (
        "subtitlecat must never be queried when autotranslate succeeds"
    )


def test_priority_waterfall_falls_through_to_subtitlecat_when_no_local_source_or_und_is_target(
    tmp_path, monkeypatch
):
    _clear_probe_cache()
    video_path = tmp_path / "Show.S01E02.mkv"
    video_path.write_bytes(b"video")
    video = _make_episode(video_path)

    listed_calls = []

    class _FakeSubtitlecatProvider(Provider):
        provider_name = "subtitlecat"
        languages = {Language("hun")}
        video_types = (Episode, Movie)
        subtitle_class = _FakeFallbackSub

        def initialize(self):
            return True

        def terminate(self):
            return True

        def list_subtitles(self, vid, langs):
            listed_calls.append((vid.original_path, langs))
            return [_FakeFallbackSub(Language("hun"), vid)]

        def download_subtitle(self, subtitle):
            subtitle.content = HUNGARIAN_SRT.encode("utf-8")

    monkeypatch.setitem(
        provider_registry._providers, "autotranslate", _FakeAutoTranslateProvider
    )
    monkeypatch.setitem(
        provider_registry._providers, "subtitlecat", _FakeSubtitlecatProvider
    )
    monkeypatch.setattr(
        availability,
        "translation_available",
        lambda *args, **kwargs: availability.TranslationAvailability(True, ""),
    )

    # Case 1: und embedded track turns out after extraction to already be Hungarian -> autotranslate yields,
    # and waterfall continues to subtitlecat.
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._probe_embedded_streams_cached",
        lambda *args: (
            {
                "index": 2,
                "codec_name": "subrip",
                "tags": {"language": "und"},
                "disposition": {"forced": 0, "hearing_impaired": 0},
            },
        ),
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._resolve_binary",
        lambda name, configured=None: (
            "/usr/bin/ffprobe" if name == "ffprobe" else "/usr/bin/ffmpeg"
        ),
    )
    extracted_hu = _write_srt(tmp_path / "extracted_und_hu.srt", HUNGARIAN_SRT)
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.extract_embedded_stream",
        lambda *args, **kwargs: str(extracted_hu),
    )
    dispatched = []
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._translate_via_runtime",
        lambda **kwargs: dispatched.append(kwargs) or (["x", "y"], "Engine", None),
    )

    pool = SZAsyncProviderPool(
        providers=["autotranslate", "subtitlecat"],
        provider_configs={"autotranslate": {}},
    )
    try:
        downloaded = download_best_subtitles(
            {video},
            {Language("hun")},
            pool,
            min_score=60,
            use_provider_priority=True,
        )
    finally:
        pool.terminate()

    assert dispatched == []
    assert len(listed_calls) == 1
    assert downloaded[video][0].provider_name == "subtitlecat"

    # Case 2: translation gate closed -> autotranslate returns empty immediately and subtitlecat serves.
    listed_calls.clear()
    _write_srt(tmp_path / "Show.S01E02.en.srt", ENGLISH_SRT)
    monkeypatch.setattr(
        availability,
        "translation_available",
        lambda *args, **kwargs: availability.TranslationAvailability(
            False, "No engine"
        ),
    )
    pool2 = SZAsyncProviderPool(
        providers=["autotranslate", "subtitlecat"],
        provider_configs={"autotranslate": {}},
    )
    try:
        downloaded2 = download_best_subtitles(
            {video},
            {Language("hun")},
            pool2,
            min_score=60,
            use_provider_priority=True,
        )
    finally:
        pool2.terminate()

    assert len(listed_calls) == 1
    assert downloaded2[video][0].provider_name == "subtitlecat"


# --------------------------------------------------------------------------- embedded post-extraction verification


def test_embedded_post_extraction_language_check(tmp_path, monkeypatch):
    video_path = tmp_path / "Movie (2024).mkv"
    video_path.write_bytes(b"video")
    movie = Movie(name=str(video_path), title="Movie", year=2024)

    candidate = LocalSourceCandidate(
        kind="embedded",
        video_path=str(video_path),
        source_path=None,
        stream_index=0,
        codec="subrip",
        declared_lang=None,
        detected_lang=None,
        effective_lang=None,
        hi=False,
        ext_or_codec="subrip",
        display_name="Movie (2024).mkv (embedded #0: und, subrip)",
    )

    en_extracted = _write_srt(tmp_path / "en_extracted.srt", ENGLISH_SRT)
    hu_extracted = _write_srt(tmp_path / "hu_extracted.srt", HUNGARIAN_SRT)

    # First: und track actually contains Hungarian -> must abort before dispatching translation
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.extract_embedded_stream",
        lambda *args, **kwargs: str(hu_extracted),
    )
    called = []
    monkeypatch.setattr(
        "subtitles.tools.translate.availability.runtime_active",
        lambda: True,
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support._translate_via_runtime",
        lambda **kwargs: (
            called.append(kwargs["source_lang"])
            or (["Szia barátom", "Nézzük meg"], "Mock AI", None)
        ),
    )

    assert (
        translate_candidate_to_bytes(
            candidate,
            movie,
            Language("hun"),
            verify_source_language=True,
        )
        is None
    )
    assert called == []

    # Second: und track contains English -> translates and returns UTF-8 SRT bytes
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.extract_embedded_stream",
        lambda *args, **kwargs: str(en_extracted),
    )
    res = translate_candidate_to_bytes(
        candidate,
        movie,
        Language("hun"),
        verify_source_language=True,
    )
    assert res is not None
    raw_bytes, engine_name = res
    assert engine_name == "Mock AI"
    assert called == ["en"]
    parsed = pysubs2.SSAFile.from_string(raw_bytes.decode("utf-8"))
    assert [cue.plaintext for cue in parsed] == ["Szia barátom", "Nézzük meg"]


# --------------------------------------------------------------------------- safety loop guard


def test_process_subtitle_does_not_retrigger_auto_translation_for_autotranslate(
    tmp_path, monkeypatch
):
    video_path = tmp_path / "Movie.2024.mkv"
    video_path.write_bytes(b"video")
    sub_path = _write_srt(tmp_path / "Movie.2024.hu.srt", HUNGARIAN_SRT)

    sub = _FakeAutoTranslateSubtitle(
        Language("hun"),
        LocalSourceCandidate(
            kind="external",
            video_path=str(video_path),
            source_path=str(tmp_path / "Movie.2024.en.srt"),
            stream_index=None,
            codec="srt",
            declared_lang="en",
            detected_lang="en",
            effective_lang="en",
            hi=False,
            ext_or_codec="srt",
            display_name="Movie.2024.en.srt",
        ),
        Movie(name=str(video_path), title="Movie", year=2024),
    )
    sub.storage_path = str(sub_path)
    sub.score = 120

    retriggered = []
    monkeypatch.setattr(
        "subtitles.processing._trigger_auto_translation",
        lambda *a, **kw: retriggered.append((a, kw)),
    )
    monkeypatch.setattr("subtitles.processing._trigger_combine", lambda *a, **kw: None)
    monkeypatch.setattr("subtitles.processing._defaul_sync_checker", lambda _s: False)
    monkeypatch.setattr("subtitles.processing.event_stream", lambda *a, **kw: None)
    monkeypatch.setattr("subtitles.processing.notify_radarr", lambda *a, **kw: None)
    monkeypatch.setattr(
        "subtitles.processing.client_for_instance", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "subtitles.processing.call_external_webhook", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "subtitles.processing.plex_set_movie_added_date_now", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "subtitles.processing.path_mappings.path_replace_reverse_instance",
        lambda p, *a, **kw: p,
    )
    monkeypatch.setattr(
        "subtitles.processing.database.execute",
        lambda *a, **kw: SimpleNamespace(
            first=lambda: SimpleNamespace(
                radarrId=7, tmdbId=10, imdbId="tt1", arr_instance_id=None
            )
        ),
    )
    monkeypatch.setattr(
        "subtitles.processing._postprocessing_config",
        lambda *a, **kw: (False, "", False, 0),
    )
    monkeypatch.setattr(
        "subtitles.processing._get_download_code3",
        lambda _s: "hun",
    )
    monkeypatch.setattr(
        "subtitles.processing.language_from_alpha3",
        lambda c: "Hungarian",
    )
    monkeypatch.setattr(
        "subtitles.processing.alpha2_from_alpha3",
        lambda c: "hu",
    )
    monkeypatch.setattr(
        "subtitles.processing.alpha2_from_language",
        lambda c: "en",
    )
    monkeypatch.setattr(
        "subtitles.processing.alpha3_from_language",
        lambda c: "eng",
    )
    monkeypatch.setattr("subtitles.processing._get_not_matched", lambda *a, **kw: [])

    result = process_subtitle(
        sub,
        "movie",
        "English",
        str(video_path),
        120,
        auto_translate=True,
    )
    assert result is not None
    assert result.provider == "autotranslate"
    assert result.ai_translated is True
    assert retriggered == []


def test_serialization_failure_records_publication_failed_and_skips_complete(
    tmp_path, monkeypatch
):
    from subtitles.tools.translate import provider_support

    sub_path = tmp_path / "Movie.2024.en.srt"
    sub_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello world\n", encoding="utf-8"
    )
    video_path = tmp_path / "Movie.2024.mkv"
    video_path.write_bytes(b"")
    candidate = provider_support.LocalSourceCandidate(
        kind="external",
        video_path=str(video_path),
        source_path=str(sub_path),
        stream_index=None,
        codec="srt",
        declared_lang="en",
        detected_lang="en",
        effective_lang="en",
        hi=False,
        ext_or_codec="srt",
        display_name="Movie.2024.en.srt",
    )

    events = []
    monkeypatch.setattr(
        "subtitles.tools.translate.availability.runtime_active", lambda: True
    )
    monkeypatch.setattr(
        provider_support,
        "_translate_via_runtime",
        lambda **_kw: (
            ["Helló világ"],
            "AI Translator",
            lambda: events.append("complete"),
            lambda err: events.append(("failed", type(err).__name__)),
        ),
    )

    loaded = provider_support._load_pysubs2(str(sub_path))
    assert loaded is not None

    def fail_to_string(*_a, **_kw):
        raise ValueError("broken srt")

    monkeypatch.setattr(loaded, "to_string", fail_to_string)
    monkeypatch.setattr(provider_support, "_load_pysubs2", lambda _path: loaded)

    result = provider_support.translate_candidate_to_bytes(
        candidate,
        Movie(name=str(video_path), title="Movie", year=2024),
        Language("hun"),
        verify_source_language=False,
    )
    assert result is None
    assert events == [("failed", "ValueError")]


def test_autotranslate_preserves_ass_positioning_and_simultaneous_cues(
    tmp_path, monkeypatch
):
    r"""LavX/bazarr#1041: Auto Translate preserves {\an8}/{\pos(...)} and inline italics."""
    import pysubs2
    from subtitles.tools.translate import provider_support

    sub_path = tmp_path / "Movie.2024.en.srt"
    sub_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}SIGN AT TOP\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
        "3\n00:00:03,000 --> 00:00:04,000\n{\\an8}<i>Narrator</i>\n\n"
        "4\n00:00:05,000 --> 00:00:06,000\n{\\pos(320,50)}Positioned\n",
        encoding="utf-8",
    )
    video_path = tmp_path / "Movie.2024.mkv"
    video_path.write_bytes(b"")
    candidate = provider_support.LocalSourceCandidate(
        kind="external",
        video_path=str(video_path),
        source_path=str(sub_path),
        stream_index=None,
        codec="srt",
        declared_lang="en",
        detected_lang="en",
        effective_lang="en",
        hi=False,
        ext_or_codec="srt",
        display_name="Movie.2024.en.srt",
    )
    seen_source_lines = []
    monkeypatch.setattr(
        "subtitles.tools.translate.availability.runtime_active", lambda: True
    )

    def fake_runtime(**kw):
        seen_source_lines.extend(kw["source_lines"])
        return (
            [f"[hu] {line}" for line in kw["source_lines"]],
            "AI Translator",
            None,
            None,
        )

    monkeypatch.setattr(provider_support, "_translate_via_runtime", fake_runtime)

    result = provider_support.translate_candidate_to_bytes(
        candidate,
        Movie(name=str(video_path), title="Movie", year=2024),
        Language("hun"),
        verify_source_language=False,
    )
    assert result is not None
    raw_bytes, engine_name = result
    assert engine_name == "AI Translator"
    assert seen_source_lines == [
        "SIGN AT TOP",
        "Hello there.",
        "<i>Narrator</i>",
        "Positioned",
    ]
    parsed = pysubs2.SSAFile.from_string(raw_bytes.decode("utf-8"), keep_html_tags=True)
    assert [cue.text for cue in parsed] == [
        r"{\an8}[hu] SIGN AT TOP",
        "[hu] Hello there.",
        r"{\an8}[hu] <i>Narrator</i>",
        r"{\pos(320,50)}[hu] Positioned",
    ]
    assert (parsed[0].start, parsed[0].end) == (parsed[1].start, parsed[1].end)


def test_scan_external_candidates_includes_configured_subfolder(tmp_path, monkeypatch):
    from app.config import settings
    from subtitles.tools.translate import provider_support

    video_dir = tmp_path / "media"
    video_dir.mkdir()
    video_path = video_dir / "Movie.2024.mkv"
    video_path.write_bytes(b"")

    rel_dir = video_dir / "custom_subs"
    rel_dir.mkdir()
    rel_sub = rel_dir / "Movie.2024.en.srt"
    rel_sub.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nRelative subtitle line.\n", encoding="utf-8"
    )

    monkeypatch.setattr(settings.general, "subfolder", "relative")
    monkeypatch.setattr(settings.general, "subfolder_custom", "custom_subs")
    rel_candidates = provider_support._scan_external_candidates(
        str(video_path),
        "hu",
        verify_source_language=False,
    )
    assert [c.source_path for c in rel_candidates] == [str(rel_sub)]

    abs_dir = tmp_path / "central_subs"
    abs_dir.mkdir()
    abs_sub = abs_dir / "Movie.2024.fr.srt"
    abs_sub.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nSous-titre francais.\n", encoding="utf-8"
    )

    monkeypatch.setattr(settings.general, "subfolder", "absolute")
    monkeypatch.setattr(settings.general, "subfolder_custom", str(abs_dir))
    abs_candidates = provider_support._scan_external_candidates(
        str(video_path),
        "hu",
        verify_source_language=False,
    )
    assert [c.source_path for c in abs_candidates] == [str(abs_sub)]


def test_legacy_translation_adapters_dispatch_to_actual_service_methods(
    tmp_path, monkeypatch
):
    from app.config import settings
    from subtitles.tools.translate import provider_support

    sub_path = tmp_path / "Movie.2024.en.srt"
    sub_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n\n2\n00:00:03,000 --> 00:00:04,000\nWorld\n",
        encoding="utf-8",
    )
    video_path = tmp_path / "Movie.2024.mkv"
    video_path.write_bytes(b"")
    video = Movie(name=str(video_path), title="Movie", year=2024)
    lines = ["Hello", "World"]
    calls = []

    class FakeLingarr:
        def _translate_content(self, lines_list, job_id):
            calls.append(("lingarr", list(lines_list), job_id))
            return [{"position": 0, "line": "Szia"}, {"position": 1, "line": "Világ"}]

    class FakeOpenRouter:
        def _submit_and_poll(self, lines_list, bazarr_job_id=None):
            calls.append(("openrouter", list(lines_list), bazarr_job_id))
            return [
                {"position": 0, "line": "Szia OR"},
                {"position": 1, "line": "Világ OR"},
            ]

    class FakeGoogle:
        def _translate_text(self, text, job_id):
            calls.append(("google_translate", text, job_id))
            return f"HU:{text}"

    class FakeGemini:
        def _get_configured_api_keys(self):
            return ["k1"]

        def _select_next_api_key(self):
            return "k1"

        def _get_batch_size(self):
            return 25

        def _translate_with_gemini(self, source_text=None):
            calls.append(
                ("gemini", bool(source_text), self.input_file, self.output_file)
            )
            with open(self.output_file, "w", encoding="utf-8") as handle:
                handle.write(
                    "1\n00:00:01,000 --> 00:00:02,000\nSzia Gemini\n\n"
                    "2\n00:00:03,000 --> 00:00:04,000\nVilág Gemini\n"
                )

    services = {
        "lingarr": FakeLingarr(),
        "openrouter": FakeOpenRouter(),
        "google_translate": FakeGoogle(),
        "gemini": FakeGemini(),
    }
    monkeypatch.setattr(
        "subtitles.tools.translate.services.translator_factory.TranslatorFactory.create_translator",
        lambda translator_type, **_kw: services[translator_type],
    )

    for backend, expected in (
        ("lingarr", ["Szia", "Világ"]),
        ("openrouter", ["Szia OR", "Világ OR"]),
        ("google_translate", ["HU:Hello", "HU:World"]),
        ("gemini", ["Szia Gemini", "Világ Gemini"]),
    ):
        monkeypatch.setattr(settings.translator, "translator_type", backend)
        monkeypatch.setattr(settings.translator, "gemini_model", "gemini-2.5-flash")
        out = provider_support._translate_via_legacy(
            source_lines=lines,
            source_lang="en",
            target_code="hu",
            target_hi=False,
            video=video,
            source_path=str(sub_path),
        )
        assert out == (expected, backend, None, None)

    assert ("lingarr", lines, None) in calls
    assert ("openrouter", lines, None) in calls
    assert ("google_translate", "Hello", None) in calls
    assert ("google_translate", "World", None) in calls
    assert any(item[0] == "gemini" and item[1] is True for item in calls)

    # Runtime legacy callback must invoke the exact same Lingarr signature (job_id=None).
    runtime_captured = {}

    class FakeDispatcher:
        def run(self, spec):
            res = spec.legacy(
                SimpleNamespace(translator_type="lingarr", name="Lingarr"),
                SimpleNamespace(),
            )
            runtime_captured["lines"] = res.lines
            return SimpleNamespace(
                kind="translated",
                lines=res.lines,
                engine_name="Lingarr",
                complete=None,
                publication_failed=None,
            )

    monkeypatch.setattr(
        "subtitles.tools.translate.runtime.dispatch.Dispatcher", FakeDispatcher
    )
    candidate = provider_support.LocalSourceCandidate(
        kind="external",
        video_path=str(video_path),
        source_path=str(sub_path),
        stream_index=None,
        codec="srt",
        declared_lang="en",
        detected_lang="en",
        effective_lang="en",
        hi=False,
        ext_or_codec="srt",
        display_name="Movie.2024.en.srt",
    )
    rt_out = provider_support._translate_via_runtime(
        candidate=candidate,
        source_path=str(sub_path),
        source_lines=lines,
        source_lang="en",
        target_code="hu",
        target_hi=False,
        video=video,
    )
    assert rt_out == (["Szia", "Világ"], "Lingarr", None, None)
    assert runtime_captured["lines"] == ["Szia", "Világ"]


# --------------------------------------------------------------------------- host.translation.v1 RPC & migration


def test_host_translation_handler_availability_discover_and_translate(
    tmp_path, monkeypatch
):
    import base64
    import threading
    import pytest
    from provider_hub import capabilities

    video_path = tmp_path / "Show.S01E02.mkv"
    video_path.write_bytes(b"video")
    srt_path = _write_srt(tmp_path / "Show.S01E02.en.srt", ENGLISH_SRT)

    active_state = {"active": True}
    monkeypatch.setattr(
        capabilities,
        "live_active",
        lambda pid: pid == "autotranslate" and active_state["active"],
    )

    installation = SimpleNamespace(
        provider_id="autotranslate",
        manifest={"host_translation": True},
        trusted=False,
    )
    handler = capabilities.host_call_handlers(installation)[
        capabilities.HOST_TRANSLATION
    ]

    # 1. availability
    monkeypatch.setattr(
        availability,
        "translation_available",
        lambda: availability.TranslationAvailability(True, ""),
    )
    assert handler({"op": "availability"}, 15.0, threading.Event()) == {
        "available": True,
        "reason": None,
    }

    monkeypatch.setattr(
        availability,
        "translation_available",
        lambda: availability.TranslationAvailability(
            False, "No translator is configured"
        ),
    )
    assert handler({"op": "availability"}, 15.0, threading.Event()) == {
        "available": False,
        "reason": "No translator is configured",
    }

    # 2. discover_sources
    discovered = handler(
        {
            "op": "discover_sources",
            "video_path": str(video_path),
            "target_language": {"alpha3": "hun", "hi": False, "forced": False},
            "source_priority": "external_first",
            "preferred_source_languages": ["en"],
            "allow_any_source_language": True,
            "verify_source_language": True,
            "hi_fallback": True,
            "included_codecs": [],
            "ffprobe_path": "/nonexistent-ffprobe",
        },
        20.0,
        threading.Event(),
    )
    assert len(discovered["candidates"]) == 1
    candidate_desc = discovered["candidates"][0]
    assert candidate_desc["kind"] == "external"
    assert candidate_desc["video_path"] == str(video_path)
    assert candidate_desc["source_path"] == str(srt_path)
    assert candidate_desc["effective_lang"] == "en"
    assert candidate_desc["display_name"] == "Show.S01E02.en.srt"

    # 3. translate_candidate (verifies Episode reconstruction, timeout clamping, and base64 payload)
    captured_call = {}

    def fake_translate(candidate, video, target_lang, **kwargs):
        from subliminal.video import Episode as SubEpisode

        captured_call["candidate"] = candidate
        captured_call["video"] = video
        captured_call["is_episode"] = isinstance(video, SubEpisode)
        captured_call["target_lang"] = target_lang
        captured_call["kwargs"] = kwargs
        return HUNGARIAN_SRT.encode("utf-8"), "OpenRouter"

    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.translate_candidate_to_bytes",
        fake_translate,
    )
    translated = handler(
        {
            "op": "translate_candidate",
            "candidate": candidate_desc,
            "video": {
                "kind": "episode",
                "original_path": str(video_path),
                "title": "Pilot",
                "series": "The Test Show",
                "year": 2024,
                "season": 1,
                "episode": 2,
                "imdb_id": "tt111",
                "series_imdb_id": "tt000",
                "tmdb_id": 42,
                "tvdb_id": 99,
            },
            "target_language": {"alpha3": "hun", "hi": False, "forced": False},
            "preferred_source_languages": ["en"],
            "allow_any_source_language": True,
            "verify_source_language": True,
            "ffmpeg_path": "/usr/bin/ffmpeg",
            "timeout": 900,
        },
        12.5,
        threading.Event(),
    )
    assert captured_call["is_episode"] is True
    assert captured_call["video"].series == "The Test Show"
    assert captured_call["video"].season == 1
    assert captured_call["video"].episode == 2
    assert captured_call["video"].series_imdb_id == "tt000"
    # Worker-supplied binary paths must be ignored so host resolves host-managed ffmpeg.
    assert captured_call["kwargs"]["ffmpeg_path"] is None
    assert captured_call["kwargs"]["timeout"] == 12.5
    assert translated["engine_name"] == "OpenRouter"
    assert base64.b64decode(translated["srt_b64"]) == HUNGARIAN_SRT.encode("utf-8")

    # 4. outcome is None -> {"empty": True}
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.translate_candidate_to_bytes",
        lambda *a, **kw: None,
    )
    empty_res = handler(
        {
            "op": "translate_candidate",
            "candidate": candidate_desc,
            "video": {"original_path": str(video_path)},
            "target_language": {"alpha3": "hun", "hi": False, "forced": False},
        },
        10.0,
        threading.Event(),
    )
    assert empty_res == {"empty": True}

    # 5. Mid-session deactivation denies subsequent calls
    active_state["active"] = False
    with pytest.raises(capabilities.HostTranslationCallError) as exc_info:
        handler({"op": "availability"}, 10.0, threading.Event())
    assert exc_info.value.code == "denied"


def test_host_translation_handler_rejects_invalid_paths_and_inputs(
    tmp_path, monkeypatch
):
    import threading
    import pytest
    from provider_hub import capabilities

    monkeypatch.setattr(capabilities, "live_active", lambda pid: pid == "autotranslate")
    installation = SimpleNamespace(
        provider_id="autotranslate",
        manifest={"requires": ["host.translation.v1"]},
        trusted=False,
    )
    handler = capabilities.host_call_handlers(installation)[
        capabilities.HOST_TRANSLATION
    ]

    existing_video = tmp_path / "movie.mkv"
    existing_video.write_bytes(b"video")

    # Missing/nonexistent/directory video_path rejected
    for bad_path in (
        "",
        "/does/not/exist/video.mkv",
        str(tmp_path),
        "bad\x00path.mkv",
        None,
        123,
    ):
        with pytest.raises(capabilities.HostTranslationCallError) as exc_info:
            handler(
                {
                    "op": "discover_sources",
                    "video_path": bad_path,
                    "target_language": {"alpha3": "hun"},
                },
                10.0,
                threading.Event(),
            )
        assert exc_info.value.code == "invalid"

    # Invalid target_language rejected
    with pytest.raises(capabilities.HostTranslationCallError) as exc_info:
        handler(
            {
                "op": "discover_sources",
                "video_path": str(existing_video),
                "target_language": {"alpha3": "zzz"},
            },
            10.0,
            threading.Event(),
        )
    assert exc_info.value.code == "invalid"

    # Nonexistent candidate source_path rejected on translate_candidate
    with pytest.raises(capabilities.HostTranslationCallError) as exc_info:
        handler(
            {
                "op": "translate_candidate",
                "candidate": {
                    "kind": "external",
                    "video_path": str(existing_video),
                    "source_path": str(tmp_path / "missing.en.srt"),
                },
                "target_language": {"alpha3": "hun"},
            },
            10.0,
            threading.Event(),
        )
    assert exc_info.value.code == "invalid"

    # Unsupported op rejected
    with pytest.raises(capabilities.HostTranslationCallError) as exc_info:
        handler({"op": "unknown_op"}, 10.0, threading.Event())
    assert exc_info.value.code == "unsupported"


def test_autotranslate_migration_allowlist_and_settings_idempotency():
    from provider_hub.migration import (
        MIGRATED_BUILT_IN_PROVIDER_IDS,
        OFFICIAL_CATALOG_PROVIDER_IDS,
        can_shadow_built_in_provider,
        migrate_autotranslate_settings,
    )

    assert "autotranslate" in MIGRATED_BUILT_IN_PROVIDER_IDS
    assert "autotranslate" in OFFICIAL_CATALOG_PROVIDER_IDS
    assert can_shadow_built_in_provider("autotranslate", trusted=True) is True
    assert can_shadow_built_in_provider("autotranslate", trusted=False) is False

    state = {
        "installations": {
            "autotranslate": {
                "provider_id": "autotranslate",
                "state": "active",
                "config": {},
            }
        }
    }
    legacy_settings = {
        "autotranslate": {
            "source_priority": "embedded_first",
            "preferred_source_languages": ["es", "en"],
            "allow_any_source_language": False,
            "verify_source_language": False,
            "hi_fallback": False,
            "included_codecs": ["subrip", "ass"],
            "timeout": 900,
        }
    }

    assert migrate_autotranslate_settings(state, legacy_settings) is True
    expected_config = {
        "source_priority": "embedded_first",
        "preferred_source_languages": "es,en",
        "allow_any_source_language": False,
        "verify_source_language": False,
        "hi_fallback": False,
        "included_codecs": "subrip,ass",
        "timeout": 900,
    }
    assert state["installations"]["autotranslate"]["config"] == expected_config

    # Re-running migration is idempotent and preserves existing plugin config overrides
    state["installations"]["autotranslate"]["config"]["timeout"] = 1200
    legacy_settings["autotranslate"]["timeout"] = 300
    assert migrate_autotranslate_settings(state, legacy_settings) is False
    assert state["installations"]["autotranslate"]["config"]["timeout"] == 1200


def test_autotranslate_install_activation_and_startup_migrate_settings(
    tmp_path, monkeypatch
):
    from pathlib import Path
    import sys

    from app import config
    from plugin_platform_helpers import provider_manifest_v2
    from provider_hub import registry, service, startup, state, state_store
    from provider_hub.kinds import subtitle_provider
    from provider_hub.manifest import validate_manifest

    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()
    raw_bytes = b"class ExampleProvider: pass\n"
    manifest = provider_manifest_v2(
        "autotranslate",
        requires=["host.translation.v1"],
        file_payloads={"provider.py": raw_bytes},
    )

    monkeypatch.setenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", "true")
    monkeypatch.setattr(state, "provider_hub_dir", lambda: hub_dir)
    monkeypatch.setattr(state, "state_file", lambda: hub_dir / "state.json")
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "remove_settings_section", lambda *_a: None)
    monkeypatch.setattr(config.settings.general, "enabled_providers", ["autotranslate"])
    monkeypatch.setattr(config.settings.general, "disabled_providers", [])
    monkeypatch.setattr(
        config.settings.general, "provider_priorities", {"autotranslate": 10}
    )
    monkeypatch.setattr(
        config.settings.autotranslate, "source_priority", "embedded_first"
    )
    monkeypatch.setattr(
        config.settings.autotranslate, "preferred_source_languages", ["es", "en"]
    )
    monkeypatch.setattr(
        config.settings.autotranslate, "allow_any_source_language", False
    )
    monkeypatch.setattr(config.settings.autotranslate, "verify_source_language", False)
    monkeypatch.setattr(config.settings.autotranslate, "hi_fallback", False)
    monkeypatch.setattr(
        config.settings.autotranslate, "included_codecs", ["subrip", "ass"]
    )
    monkeypatch.setattr(config.settings.autotranslate, "timeout", 900)
    monkeypatch.setattr(
        subtitle_provider, "set_bazarr_provider_enabled", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(service, "_smoke_validate_worker", lambda *_a, **_kw: None)

    def install_environment(self, *_a, **_kw):
        env_path = hub_dir / "envs" / "autotranslate"
        interp = env_path / "bin" / "python"
        interp.parent.mkdir(parents=True, exist_ok=True)
        interp.touch()
        return env_path

    monkeypatch.setattr(service.PluginEnvironment, "install", install_environment)
    monkeypatch.setattr(
        service, "validated_interpreter", lambda path, **_kw: Path(sys.executable)
    )
    monkeypatch.setattr(registry, "register_provider_class", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        registry, "register_active_provider_classes", lambda *_a, **_kw: []
    )
    monkeypatch.setattr(
        "provider_hub.managed_services.start_managed_services", lambda: []
    )

    validated = validate_manifest(manifest, built_in_provider_ids=set())
    staged_bundle = hub_dir / "bundles" / "autotranslate" / "1.0.0" / ("a" * 40)
    staged_bundle.mkdir(parents=True, exist_ok=True)
    (staged_bundle / "provider.py").write_bytes(raw_bytes)

    def _stage_bundle(_validated, _deadline):
        return staged_bundle

    try:
        # 1. Staging/install migrates legacy settings into installation config.
        service._stage_validated(
            validated,
            True,
            "catalog",
            "official",
            _stage_bundle,
            catalog_list="plugins",
        )
        stored_config = state.load_state()["installations"]["autotranslate"]["config"]
        assert stored_config == {
            "source_priority": "embedded_first",
            "preferred_source_languages": "es,en",
            "allow_any_source_language": False,
            "verify_source_language": False,
            "hi_fallback": False,
            "included_codecs": "subrip,ass",
            "timeout": 900,
        }

        # 2. Activation backfills missing keys without overwriting existing values.
        def remove_one_and_override_timeout(doc: dict) -> None:
            cfg = doc["installations"]["autotranslate"]["config"]
            cfg["timeout"] = 1200
            cfg.pop("hi_fallback", None)

        state.mutate_state(remove_one_and_override_timeout)
        monkeypatch.setattr(config.settings.autotranslate, "timeout", 300)
        activation = service.activate_release("autotranslate")
        assert activation.activated is True
        stored_config = state.load_state()["installations"]["autotranslate"]["config"]
        assert stored_config["timeout"] == 1200
        assert stored_config["hi_fallback"] is False

        # 3. Startup migrates missing keys for already-active installations idempotently.
        def drop_verify_key(doc: dict) -> None:
            doc["installations"]["autotranslate"]["config"].pop(
                "verify_source_language", None
            )

        state.mutate_state(drop_verify_key)
        assert startup.start_after_migrations() is True
        stored_config = state.load_state()["installations"]["autotranslate"]["config"]
        assert stored_config["verify_source_language"] is False
        assert stored_config["timeout"] == 1200
    finally:
        state_store.reset()
