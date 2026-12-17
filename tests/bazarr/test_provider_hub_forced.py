# coding=utf-8
"""Tests for Provider Hub forced-subtitle routing and strict host enforcement."""

from types import SimpleNamespace
from unittest import mock

import pytest
from subliminal.video import Movie
from subliminal_patch import extensions
from subliminal_patch.core import SZProviderPool
from subliminal_patch.subtitle import Subtitle as PatchedSubtitle
from subzero.language import Language


class _FakeForcedWorker:
    """In-memory worker double capturing search payloads and returning canned candidates."""

    def __init__(self, candidates):
        self.candidates = list(candidates)
        self.requests = []

    def request(self, op, payload, timeout=None, **_kwargs):
        self.requests.append((op, payload))
        return SimpleNamespace(
            payload={"candidates": list(self.candidates)},
            events=[],
            status_generation=None,
            status_configuration_generation=None,
        )

    def stop(self):
        return None


def _hub_manifest(provider_id="subdl", languages=None):
    import hashlib

    content = b"class FakeProvider: pass\n"
    sha = hashlib.sha256(content).hexdigest()
    bundle = hashlib.sha256(
        b"provider.py\0" + str(len(content)).encode("ascii") + b"\0" + content + b"\0"
    ).hexdigest()
    return {
        "schema_version": 1,
        "provider_id": provider_id,
        "name": f"{provider_id.title()} Hub Provider",
        "version": "1.0.0",
        "api_version": "bazarr.provider-hub.v1",
        "entry_module": "provider",
        "entry_class": "FakeProvider",
        "config_schema": {"type": "object", "properties": {}},
        "secret_fields": [],
        "supported_media": ["movie", "episode"],
        "languages": list(languages or ["deu", "eng"]),
        "files": {"provider.py": sha},
        "bundle_sha256": bundle,
        "source": {
            "type": "github",
            "repo": "owner/repo",
            "ref": "main",
            "commit": "b" * 40,
            "catalog_url": "https://github.com/owner/repo/blob/main/catalog.json",
            "trusted": False,
        },
        "dependencies": {"python": ">=3.12", "requirements": []},
    }


_UNSET = object()


def _candidate(
    lang="deu",
    *,
    provider="subdl",
    worker_id="sub-1",
    forced=False,
    hi=False,
    hearing_impaired=None,
    matches=None,
    display=None,
    raw_forced=_UNSET,
    omit_forced=False,
):
    from provider_hub.protocol import language_to_payload

    language_payload = language_to_payload(Language(lang, forced=forced, hi=hi))
    if omit_forced:
        language_payload.pop("forced", None)
    elif raw_forced is not _UNSET:
        language_payload["forced"] = raw_forced

    item = {
        "provider": provider,
        "id": worker_id,
        "language": language_payload,
        "release_info": "Example.Movie.2024.1080p.WEB-DL-GRP",
        "matches": list(matches if matches is not None else ["title", "year"]),
        "provider_payload": {
            "provider": provider,
            "schema": 1,
            "data": {"file_id": worker_id},
        },
    }
    if hearing_impaired is not None:
        item["hearing_impaired"] = hearing_impaired
    if display is not None:
        item["display"] = display
    return item


def _make_hub_pool(
    monkeypatch,
    candidates,
    *,
    provider_id="subdl",
    manifest_languages=None,
    listed_languages=None,
    language_equals=None,
    language_hook=None,
):
    from provider_hub.manifest import validate_manifest
    from provider_hub.registry import _make_provider_class

    worker = _FakeForcedWorker(candidates)
    manifest = validate_manifest(
        _hub_manifest(provider_id=provider_id, languages=manifest_languages),
        built_in_provider_ids=set(),
    )
    provider_class = _make_provider_class(manifest, worker_client=worker)
    if listed_languages is not None:
        provider_class.languages = set(listed_languages)
    monkeypatch.setitem(extensions.provider_registry, provider_id, provider_class)
    pool = SZProviderPool(
        providers=[provider_id],
        language_equals=language_equals,
        language_hook=language_hook,
    )
    pool.initialized_providers[provider_id] = provider_class()
    return pool, worker


def _movie():
    movie = Movie(
        "/media/Example.Movie.2024.1080p.WEB-DL-GRP.mkv", "Example Movie", year=2024
    )
    movie.fps = None
    return movie


def test_forced_request_routes_to_hub_provider_and_preserves_forced_flag(monkeypatch):
    from provider_hub.protocol import language_to_payload

    pool, worker = _make_hub_pool(
        monkeypatch,
        [_candidate("deu", forced=True, worker_id="de-forced-1")],
        provider_id="subdl",
        manifest_languages=["deu", "eng"],
    )
    movie = _movie()
    requested = {Language("deu", forced=True)}

    listed = pool.list_subtitles_provider("subdl", movie, requested)

    assert len(worker.requests) == 1
    assert worker.requests[0][0] == "search"
    assert worker.requests[0][1]["languages"] == [
        language_to_payload(Language("deu", forced=True))
    ]
    assert [sub.id for sub in listed] == ["subdl:de-forced-1"]
    assert listed[0].language == Language("deu", forced=True)
    assert listed[0]._reported_forced is True

    pool.download_subtitle = lambda subtitle: True
    downloaded = pool.download_best_subtitles(listed, movie, requested)
    assert [sub.id for sub in downloaded] == ["subdl:de-forced-1"]


def test_forced_request_skips_hub_provider_without_base_language(monkeypatch):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [],
        provider_id="subsource",
        manifest_languages=["eng"],
    )
    movie = _movie()

    result = pool.list_subtitles_provider(
        "subsource", movie, {Language("deu", forced=True)}, detailed=True
    )

    assert (result.status, result.reason) == ("skipped", "unsupported_language")
    assert worker.requests == []


def test_mixed_regular_and_forced_request_sends_both_variants_to_hub_worker(
    monkeypatch,
):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [
            _candidate("deu", forced=False, worker_id="de-regular"),
            _candidate("deu", forced=True, worker_id="de-forced"),
        ],
        provider_id="subdl",
        manifest_languages=["deu", "eng"],
    )
    movie = _movie()
    requested = {Language("deu"), Language("deu", forced=True)}

    listed = pool.list_subtitles_provider("subdl", movie, requested)

    sent = {
        (item["alpha3"], item["hi"], item["forced"])
        for item in worker.requests[0][1]["languages"]
    }
    assert sent == {("deu", False, False), ("deu", False, True)}

    pool.download_subtitle = lambda subtitle: True
    downloaded = pool.download_best_subtitles(listed, movie, requested)
    assert {sub.id for sub in downloaded} == {"subdl:de-regular", "subdl:de-forced"}


def test_forced_and_hi_combined_request_preserves_forced_and_respects_hi_rules(
    monkeypatch,
):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [
            _candidate(
                "deu",
                forced=True,
                hi=False,
                hearing_impaired=False,
                worker_id="forced-non-hi",
            ),
            _candidate(
                "deu",
                forced=False,
                hi=True,
                hearing_impaired=True,
                worker_id="regular-hi",
            ),
            _candidate(
                "deu",
                forced=True,
                hi=True,
                hearing_impaired=True,
                worker_id="forced-hi",
            ),
        ],
        provider_id="subdl",
        manifest_languages=["deu"],
    )
    movie = _movie()
    requested = {Language("deu", forced=True, hi=True)}

    listed = pool.list_subtitles_provider("subdl", movie, requested)

    from provider_hub.protocol import language_to_payload

    assert worker.requests[0][1]["languages"] == [
        language_to_payload(Language("deu", forced=True))
    ]

    pool.download_subtitle = lambda subtitle: True
    downloaded = pool.download_best_subtitles(
        listed, movie, requested, hearing_impaired="force HI"
    )
    assert [sub.id for sub in downloaded] == ["subdl:forced-hi"]


def test_forced_and_hi_combined_keeps_hi_when_hub_explicitly_lists_hi_variant(
    monkeypatch,
):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [
            _candidate(
                "deu",
                forced=True,
                hi=True,
                hearing_impaired=True,
                worker_id="forced-hi",
            )
        ],
        provider_id="subdl",
        manifest_languages=["deu"],
        listed_languages={Language("deu"), Language("deu", hi=True)},
    )
    movie = _movie()

    pool.list_subtitles_provider(
        "subdl", movie, {Language("deu", forced=True, hi=True)}
    )

    sent = worker.requests[0][1]["languages"]
    assert len(sent) == 1
    assert (sent[0]["alpha3"], sent[0]["hi"], sent[0]["forced"]) == ("deu", True, True)


def test_forced_and_hi_combined_matches_explicitly_listed_forced_variant(monkeypatch):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [
            _candidate(
                "deu", forced=True, hi=True, hearing_impaired=True, worker_id="f-hi"
            )
        ],
        provider_id="subdl",
        manifest_languages=["deu"],
        listed_languages={Language("deu"), Language("deu", forced=True)},
    )
    movie = _movie()

    pool.list_subtitles_provider(
        "subdl", movie, {Language("deu", forced=True, hi=True)}
    )

    sent = worker.requests[0][1]["languages"]
    assert len(sent) == 1
    assert (sent[0]["alpha3"], sent[0]["hi"], sent[0]["forced"]) == ("deu", False, True)


def test_excluded_language_still_excludes_forced_request_for_hub_provider(monkeypatch):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [_candidate("eng", forced=True, worker_id="en-forced")],
        provider_id="subdl",
        manifest_languages=["deu", "eng"],
        language_hook=lambda _provider: {Language("deu")},
    )
    movie = _movie()

    skipped = pool.list_subtitles_provider(
        "subdl", movie, {Language("deu", forced=True)}, detailed=True
    )
    assert (skipped.status, skipped.reason) == ("skipped", "excluded_language")
    assert worker.requests == []

    listed = pool.list_subtitles_provider(
        "subdl", movie, {Language("deu", forced=True), Language("eng", forced=True)}
    )
    assert [sub.id for sub in listed] == ["subdl:en-forced"]
    assert [
        (item["alpha3"], item["forced"]) for item in worker.requests[0][1]["languages"]
    ] == [("eng", True)]


def test_lang_equals_preserves_forced_in_request_and_update_subtitle(monkeypatch):
    pool, worker = _make_hub_pool(
        monkeypatch,
        [
            _candidate("spa", forced=False, worker_id="es-regular"),
            _candidate("spa", forced=True, worker_id="es-forced"),
        ],
        provider_id="subdl",
        manifest_languages=["spa"],
        language_equals=[(Language("spa"), Language("spa", "MX"))],
    )
    movie = _movie()
    requested_forced = {Language("spa", "MX", forced=True)}

    listed = pool.list_subtitles_provider("subdl", movie, requested_forced)

    assert [
        (item["alpha3"], item["forced"]) for item in worker.requests[0][1]["languages"]
    ] == [("spa", True)]
    by_id = {sub.id: sub for sub in listed}
    assert by_id["subdl:es-regular"].language == Language("spa", "MX", forced=False)
    assert by_id["subdl:es-forced"].language == Language("spa", "MX", forced=True)
    assert by_id["subdl:es-forced"]._reported_forced is True

    pool.download_subtitle = lambda subtitle: True
    downloaded = pool.download_best_subtitles(listed, movie, requested_forced)
    assert [sub.id for sub in downloaded] == ["subdl:es-forced"]


def test_lang_equals_preserves_forced_and_hi_on_update_subtitle():
    from subliminal_patch.core import _LanguageEquals

    equals = _LanguageEquals([(Language("spa"), Language("spa", "MX"))])
    sub_forced_hi = SimpleNamespace(language=Language("spa", forced=True, hi=True))
    equals.update_subtitle(sub_forced_hi)
    assert sub_forced_hi.language == Language("spa", "MX", forced=True, hi=True)

    explicit = _LanguageEquals([(Language("spa", forced=True), Language("spa", "MX"))])
    sub_plain = SimpleNamespace(language=Language("spa"))
    explicit.update_subtitle(sub_plain)
    assert sub_plain.language == Language("spa")

    sub_forced = SimpleNamespace(language=Language("spa", forced=True))
    explicit.update_subtitle(sub_forced)
    assert sub_forced.language == Language("spa", "MX", forced=False)


def test_forced_only_search_rejects_regular_non_forced_hub_candidate(monkeypatch):
    pool, _worker = _make_hub_pool(
        monkeypatch,
        [_candidate("deu", provider="subsource", forced=False, worker_id="de-regular")],
        provider_id="subsource",
        manifest_languages=["deu"],
    )
    movie = _movie()
    requested = {Language("deu", forced=True)}
    listed = pool.list_subtitles_provider("subsource", movie, requested)

    downloads = []
    pool.download_subtitle = lambda subtitle: downloads.append(subtitle.id) or True

    downloaded = pool.download_best_subtitles(listed, movie, requested)

    assert [sub.id for sub in listed] == ["subsource:de-regular"]
    assert downloaded == []
    assert downloads == []


def test_non_forced_only_search_rejects_forced_hub_candidate(monkeypatch):
    pool, _worker = _make_hub_pool(
        monkeypatch,
        [_candidate("deu", forced=True, worker_id="de-forced")],
        provider_id="subdl",
        manifest_languages=["deu"],
    )
    movie = _movie()
    requested = {Language("deu")}
    listed = pool.list_subtitles_provider("subdl", movie, requested)

    downloads = []
    pool.download_subtitle = lambda subtitle: downloads.append(subtitle.id) or True

    assert pool.download_best_subtitles(listed, movie, requested) == []

    # Even if language.forced is mutated back to False, _reported_forced=True still blocks it.
    listed[0].language = Language("deu", forced=False)
    assert pool.download_best_subtitles(listed, movie, requested) == []
    assert downloads == []


@pytest.mark.parametrize(
    "malformed", ["true", "false", 1, 0, [], {}, None, "__missing__"]
)
def test_forced_only_search_rejects_malformed_or_missing_worker_forced_flag(
    monkeypatch, malformed
):
    from provider_hub.protocol import language_from_payload

    candidate_payload = _candidate(
        "deu",
        worker_id="de-bad",
        omit_forced=(malformed == "__missing__"),
        raw_forced=_UNSET if malformed == "__missing__" else malformed,
        display={"hub_proxy": False, "_reported_forced": True},
    )
    assert language_from_payload(candidate_payload["language"]).forced is False

    pool, _worker = _make_hub_pool(
        monkeypatch,
        [candidate_payload],
        provider_id="subdl",
        manifest_languages=["deu"],
    )
    movie = _movie()
    requested = {Language("deu", forced=True)}
    listed = pool.list_subtitles_provider("subdl", movie, requested)

    assert listed[0].hub_proxy is True
    assert listed[0]._reported_forced is None

    pool.download_subtitle = lambda subtitle: True
    assert pool.download_best_subtitles(listed, movie, requested) == []

    # Even if language.forced is mutated to True, missing/non-bool _reported_forced rejects it.
    listed[0].language = Language("deu", forced=True)
    assert pool.download_best_subtitles(listed, movie, requested) == []


def test_forced_only_search_rejects_whisper_and_autotranslate_fallbacks(monkeypatch):
    from subtitles import whisper as whisper_mod

    pool, _worker = _make_hub_pool(
        monkeypatch,
        [_candidate("deu", forced=False, provider="whisperai", worker_id="whisper-1")],
        provider_id="whisperai",
        manifest_languages=["deu"],
    )
    movie = _movie()
    requested = {Language("deu", forced=True)}
    whisper_listed = pool.list_subtitles_provider("whisperai", movie, requested)

    auto_sub = _candidate(
        "deu", forced=False, provider="autotranslate", worker_id="auto-1"
    )
    from provider_hub.protocol import candidate_from_worker

    auto_listed = [candidate_from_worker("autotranslate", auto_sub)]
    downloads = []
    pool.download_subtitle = lambda subtitle: downloads.append(subtitle.id) or True

    out_deferred = pool.download_best_subtitles(
        auto_listed + whisper_listed,
        movie,
        requested,
        fallback_allowed=True,
        defer_fallback_providers=True,
    )
    out_fallback = pool.download_fallback_subtitles(whisper_listed, movie, requested)

    assert out_deferred == []
    assert out_fallback == []
    assert downloads == []

    called = []
    monkeypatch.setattr(
        whisper_mod,
        "transcribe_via_plugin",
        lambda *args, **kwargs: called.append(args) or [],
    )
    assert (
        whisper_mod.whisper_fallback_subtitle(movie, Language("deu", forced=True)) == []
    )
    assert called == []


def test_prioritized_listing_does_not_stop_early_on_non_forced_candidate(monkeypatch):
    from provider_hub.manifest import validate_manifest
    from provider_hub.registry import _make_provider_class

    worker_first = _FakeForcedWorker(
        [_candidate("deu", forced=False, provider="subdl", worker_id="regular-high")]
    )
    worker_second = _FakeForcedWorker(
        [_candidate("deu", forced=True, provider="subsource", worker_id="forced-hit")]
    )

    for pid, worker in (("subdl", worker_first), ("subsource", worker_second)):
        manifest = validate_manifest(
            _hub_manifest(provider_id=pid, languages=["deu"]),
            built_in_provider_ids=set(),
        )
        cls = _make_provider_class(manifest, worker_client=worker)
        monkeypatch.setitem(extensions.provider_registry, pid, cls)

    pool = SZProviderPool(providers=["subdl", "subsource"])
    movie = _movie()
    requested = {Language("deu", forced=True)}

    listed, stopped_at = pool.list_subtitles_prioritized(
        movie, requested, min_score=1, exhaustive=False, report_stop=True
    )

    assert len(worker_first.requests) == 1
    assert len(worker_second.requests) == 1
    assert stopped_at == "subsource"
    assert [sub.id for sub in listed] == ["subdl:regular-high", "subsource:forced-hit"]

    pool.download_subtitle = lambda subtitle: True
    downloaded = pool.download_best_subtitles(listed, movie, requested, min_score=1)
    assert [sub.id for sub in downloaded] == ["subsource:forced-hit"]


def test_manual_search_enforces_strict_forced_filtering(monkeypatch):
    from provider_hub.protocol import candidate_from_worker
    from subtitles import manual

    movie = _movie()
    regular = candidate_from_worker(
        "subdl", _candidate("deu", forced=False, worker_id="regular")
    )
    hi_sub = candidate_from_worker(
        "subdl",
        _candidate("deu", forced=False, hi=True, hearing_impaired=True, worker_id="hi"),
    )
    forced_ok = candidate_from_worker(
        "subdl", _candidate("deu", forced=True, worker_id="forced-ok")
    )
    forced_unverified = candidate_from_worker(
        "subdl", _candidate("deu", forced=False, worker_id="forced-unverified")
    )
    forced_unverified.language = Language("deu", forced=True)
    reported_forced_mutated = candidate_from_worker(
        "subdl", _candidate("deu", forced=True, worker_id="reported-forced-mutated")
    )
    reported_forced_mutated.language = Language("deu", forced=False)

    all_candidates = [
        regular,
        hi_sub,
        forced_ok,
        forced_unverified,
        reported_forced_mutated,
    ]
    pool = mock.MagicMock()
    pool.providers = ["subdl"]

    monkeypatch.setattr("subtitles.pool._update_pool", lambda *a, **kw: False)
    monkeypatch.setattr(manual, "subliminal", mock.MagicMock())
    monkeypatch.setattr(manual, "_get_pool", lambda *a, **kw: pool)
    monkeypatch.setattr(manual, "get_video", lambda *a, **kw: movie)
    monkeypatch.setattr(
        manual, "list_all_subtitles", lambda *a, **kw: {movie: list(all_candidates)}
    )
    monkeypatch.setattr(manual.settings.general, "minimum_score_movie", 0)

    forced_rows = manual.manual_search(
        movie.name,
        1,
        ["subdl"],
        "None",
        "Example Movie",
        "movie",
        language_set={Language("deu", forced=True)},
        observed=False,
    )
    assert len(forced_rows) == 1
    assert forced_rows[0]["forced"] == "True"
    assert forced_rows[0]["language"] == "de"

    normal_rows = manual.manual_search(
        movie.name,
        1,
        ["subdl"],
        "None",
        "Example Movie",
        "movie",
        language_set={Language("deu")},
        observed=False,
    )
    assert len(normal_rows) == 2
    assert {row["hearing_impaired"] for row in normal_rows} == {"False", "True"}
    assert all(row["forced"] == "False" for row in normal_rows)


def test_wanted_forced_provider_supports_and_serves_hub_forced(monkeypatch):
    from provider_hub.protocol import candidate_from_worker
    from subtitles.wanted import forced as wanted_forced

    pool, _worker = _make_hub_pool(
        monkeypatch,
        [],
        provider_id="subdl",
        manifest_languages=["deu", "spa"],
        language_equals=[(Language("spa"), Language("spa", "MX"))],
    )
    movie = _movie()

    assert wanted_forced._provider_supports(
        pool, "subdl", movie, Language("deu", forced=True)
    )
    assert wanted_forced._provider_supports(
        pool, "subdl", movie, Language("spa", "MX", forced=True)
    )
    assert not wanted_forced._provider_supports(
        pool, "subdl", movie, Language("fra", forced=True)
    )

    good = candidate_from_worker(
        "subdl", _candidate("deu", forced=True, worker_id="good")
    )
    bad = candidate_from_worker(
        "subdl", _candidate("deu", forced=False, worker_id="bad")
    )
    bad.language = Language("deu", forced=True)

    assert wanted_forced._serves(good, Language("deu", forced=True)) is True
    assert wanted_forced._serves(bad, Language("deu", forced=True)) is False
    assert wanted_forced._serves(good, Language("deu")) is False


def test_native_provider_without_forced_variant_remains_skipped(monkeypatch):
    calls = []

    class FakeNativeSubtitle(PatchedSubtitle):
        provider_name = "fakenative"

        def get_matches(self, video):
            return {"title", "year"}

    class FakeNativeProvider:
        languages = {Language("deu")}

        @classmethod
        def check(cls, video):
            return True

        def list_subtitles(self, video, languages):
            calls.append(languages)
            return []

    monkeypatch.setitem(extensions.provider_registry, "fakenative", FakeNativeProvider)
    pool = SZProviderPool(providers=["fakenative"])
    pool.initialized_providers["fakenative"] = FakeNativeProvider()
    movie = _movie()

    result = pool.list_subtitles_provider(
        "fakenative", movie, {Language("deu", forced=True)}, detailed=True
    )
    assert (result.status, result.reason) == ("skipped", "unsupported_language")
    assert calls == []

    # Scoring still enforces strict forced/non-forced match for native subtitles.
    regular = FakeNativeSubtitle(Language("deu"), subtitle_id="n-regular")
    forced_sub = FakeNativeSubtitle(
        Language("deu", forced=True), subtitle_id="n-forced"
    )
    pool.download_subtitle = lambda subtitle: True

    assert pool.download_best_subtitles(
        [regular, forced_sub], movie, {Language("deu", forced=True)}
    ) == [forced_sub]
    assert pool.download_best_subtitles(
        [regular, forced_sub], movie, {Language("deu")}
    ) == [regular]
