# coding=utf-8
"""Tests for bounded, rate-limit-safe multi-title fallback in provider_hub (LavX/bazarr#1057)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from subliminal.exceptions import AuthenticationError, ServiceUnavailable
from subliminal.video import Episode, Movie
from subliminal_patch.core import ProviderCallInterruptedError
from subliminal_patch.exceptions import TooManyRequests
from subliminal_patch.score import compute_score
from subzero.language import Language

from provider_hub.registry import (
    MAX_ALT_TITLE_FALLBACKS,
    HubProxyProvider,
    SdkHubProxyProvider,
)
from provider_hub.worker import WorkerError, WorkerResult


def _candidate(
    worker_id: str,
    *,
    release_info: str = "Infernal.Affairs.2002.1080p.BluRay.x264-GRP",
    language: str = "zho",
    matches: list[str] | None = None,
    provider: str = "example",
):
    lang = Language(language)
    return {
        "id": worker_id,
        "provider": provider,
        "language": {
            "alpha3": lang.alpha3,
            "alpha2": getattr(lang, "alpha2", None),
            "country_alpha2": None,
            "script": None,
            "basename": lang.basename,
            "ietf": getattr(lang, "ietf", None),
            "hi": False,
            "forced": False,
        },
        "release_info": release_info,
        "matches": list(matches or []),
        "provider_payload": {"subtitle_id": worker_id, "provider": provider},
    }


def _make_schema1_provider(
    provider_name: str = "example",
    *,
    raw_manifest: dict | None = None,
    worker_client=None,
):
    manifest = SimpleNamespace(
        provider_id=provider_name,
        schema_version=1,
        raw=dict(raw_manifest or {}),
        bundle_sha256="a" * 64,
        source_repo="LavX/bazarr-provider-catalog",
    )
    cls = type(
        f"{provider_name.title()}TestHubProvider",
        (HubProxyProvider,),
        {
            "provider_name": provider_name,
            "manifest": manifest,
            "worker_client": worker_client,
        },
    )
    return cls(worker_client=worker_client)


def _make_schema2_provider(
    provider_name: str = "example_sdk",
    *,
    raw_manifest: dict | None = None,
):
    manifest = SimpleNamespace(
        provider_id=provider_name,
        schema_version=2,
        raw=dict(raw_manifest or {"permissions": ["network"]}),
        bundle_sha256="b" * 64,
        source_repo="LavX/bazarr-provider-catalog",
        secret_fields=(),
    )
    cls = type(
        f"{provider_name.title()}TestSdkProvider",
        (SdkHubProxyProvider,),
        {
            "provider_name": provider_name,
            "manifest": manifest,
        },
    )
    return cls()


class FakeWorker:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []

    def request(self, op, payload, timeout=None, **options):
        self.calls.append((op, payload))
        return self.handler(op, payload)

    def stop(self):
        pass


def _ok_result(payload: dict) -> WorkerResult:
    return WorkerResult(ok=True, payload=payload, events=[])


def _localized_movie():
    movie = Movie(
        "/media/无间道.2002.1080p.BluRay.x264-GRP.mkv",
        "无间道",
        year=2002,
        imdb_id="tt0338564",
    )
    movie.tmdb_id = 10775
    movie.resolution = "1080p"
    movie.source = "Blu-ray"
    movie.release_group = "GRP"
    movie.alternative_titles = ["無間道", "Infernal Affairs", "Mou gaan dou"]
    movie.source_context = SimpleNamespace(item_id=77, kind="movie")
    return movie


def _localized_episode():
    episode = Episode(
        "/media/绝命毒师/S01E01.1080p.WEB-DL.mkv",
        "绝命毒师",
        1,
        1,
        title="试播集",
        year=2008,
        series_imdb_id="tt0903747",
    )
    episode.series_tmdb_id = 1396
    episode.series_tvdb_id = 81189
    episode.alternative_series = ["絕命毒師", "Breaking Bad", "Breaking Bad DE"]
    episode.source_context = SimpleNamespace(item_id=88, kind="episode")
    return episode


def test_zero_result_primary_falls_back_to_latin_title_dedups_and_binds_to_original_video():
    movie = _localized_movie()
    downloaded_payloads = []

    def handler(op, payload):
        if op == "download":
            downloaded_payloads.append(payload["provider_payload"])
            return _ok_result(
                {
                    "content_b64": "MQowMDowMDowMSwwMDAgLS0+IDAwOjAwOjAyLDAwMApIZWxsbwo=",
                    "format": "srt",
                }
            )
        title = payload["video"]["title"]
        if title == "无间道":
            return _ok_result({"candidates": []})
        if title == "Infernal Affairs":
            return _ok_result(
                {
                    "candidates": [
                        _candidate("sub-101"),
                        _candidate("sub-101"),  # duplicate must be removed
                        _candidate("sub-102"),
                    ]
                }
            )
        raise AssertionError(f"Unexpected search title: {title}")

    worker = FakeWorker(handler)
    provider = _make_schema1_provider("example", worker_client=worker)

    subtitles = provider.list_subtitles(movie, {Language("zho")})
    assert [sub.worker_id for sub in subtitles] == ["sub-101", "sub-102"]

    # Primary was tried first, then Latin alternative "Infernal Affairs", and stopped on hit.
    assert [call[1]["video"]["title"] for call in worker.calls] == [
        "无间道",
        "Infernal Affairs",
    ]
    fallback_video = worker.calls[1][1]["video"]
    assert fallback_video["imdb_id"] == "tt0338564"
    assert fallback_video["tmdb_id"] == 10775
    assert fallback_video["year"] == 2002
    assert "无间道" in fallback_video["alternative_titles"]
    assert "Infernal Affairs" not in fallback_video["alternative_titles"]

    # Original video must remain completely unmodified.
    assert movie.title == "无间道"
    assert movie.alternative_titles == ["無間道", "Infernal Affairs", "Mou gaan dou"]

    # Returned subtitles stay bound to original video for scoring and downloading.
    sub = subtitles[0]
    assert sub.source_context is movie.source_context
    matches = sub.get_matches(movie)
    assert {"title", "year", "resolution", "source", "release_group"} <= matches
    score, *_ = compute_score(matches, sub, movie, "don't prefer")
    assert score > 0

    assert provider.download_subtitle(sub) is True
    assert downloaded_payloads == [{"subtitle_id": "sub-101", "provider": "example"}]
    assert b"Hello" in sub.content


def test_episode_fallback_swaps_series_only_and_preserves_episode_fields():
    episode = _localized_episode()

    def handler(op, payload):
        if payload["video"]["series"] == "绝命毒师":
            return _ok_result({"candidates": []})
        if payload["video"]["series"] == "Breaking Bad":
            return _ok_result(
                {
                    "candidates": [
                        _candidate(
                            "ep-1",
                            release_info="Breaking.Bad.S01E01.1080p.WEB-DL.mkv",
                        )
                    ]
                }
            )
        raise AssertionError(f"Unexpected series: {payload['video']['series']}")

    worker = FakeWorker(handler)
    provider = _make_schema1_provider("example", worker_client=worker)

    subtitles = provider.list_subtitles(episode, {Language("zho")})
    assert [sub.worker_id for sub in subtitles] == ["ep-1"]
    assert [call[1]["video"]["series"] for call in worker.calls] == [
        "绝命毒师",
        "Breaking Bad",
    ]
    fb_video = worker.calls[1][1]["video"]
    assert fb_video["title"] == "试播集"
    assert fb_video["season"] == 1
    assert fb_video["episode"] == 1
    assert fb_video["series_imdb_id"] == "tt0903747"
    assert fb_video["series_tmdb_id"] == 1396
    assert fb_video["series_tvdb_id"] == 81189
    assert "绝命毒师" in fb_video["alternative_series"]
    assert subtitles[0]._requested_archive_context == {
        "season": 1,
        "episode": 1,
        "absolute_episode": None,
    }
    assert "series" in subtitles[0].get_matches(episode)


def test_no_fallback_when_primary_returns_results():
    movie = _localized_movie()
    worker = FakeWorker(
        lambda op, payload: _ok_result({"candidates": [_candidate("p-1")]})
    )
    provider = _make_schema1_provider("example", worker_client=worker)

    subtitles = provider.list_subtitles(movie, {Language("zho")})
    assert [sub.worker_id for sub in subtitles] == ["p-1"]
    assert len(worker.calls) == 1
    assert worker.calls[0][1]["video"]["title"] == "无间道"


@pytest.mark.parametrize(
    "error",
    [
        TooManyRequests("429"),
        AuthenticationError("bad creds"),
        ServiceUnavailable("503"),
        WorkerError("boom"),
        ProviderCallInterruptedError("example"),
    ],
)
def test_no_fallback_when_primary_raises_error(error):
    movie = _localized_movie()

    def handler(op, payload):
        raise error

    worker = FakeWorker(handler)
    provider = _make_schema1_provider("example", worker_client=worker)

    with pytest.raises(type(error)):
        provider.list_subtitles(movie, {Language("zho")})
    assert len(worker.calls) == 1


@pytest.mark.parametrize(
    "error",
    [TooManyRequests("429 on fallback"), ServiceUnavailable("503 on fallback")],
)
def test_fallback_stops_immediately_on_rate_limit_or_service_error(error):
    movie = _localized_movie()

    def handler(op, payload):
        if payload["video"]["title"] == "无间道":
            return _ok_result({"candidates": []})
        raise error

    worker = FakeWorker(handler)
    provider = _make_schema1_provider("example", worker_client=worker)

    with pytest.raises(type(error)):
        provider.list_subtitles(movie, {Language("zho")})
    # Primary + attempt 1 only; attempt 2 ("Mou gaan dou") is never sent.
    assert [call[1]["video"]["title"] for call in worker.calls] == [
        "无间道",
        "Infernal Affairs",
    ]


@pytest.mark.parametrize(
    "provider_name,raw_manifest",
    [
        ("autotranslate", {}),
        ("whisperai", {}),
        ("workflow_provider", {}),
        ("embeddedsubtitles", {}),
        ("bazarr_peer", {}),
        ("custom_gen", {"generated_subtitle": True}),
        ("custom_fallback", {"provider_tier": "fallback"}),
        ("custom_local", {"local_only": True}),
        ("custom_workflow", {"host_workflow": True}),
        ("custom_workflow_req", {"requires": ["host.workflow.v1"]}),
        ("custom_native_alt", {"native_alternative_titles": True}),
    ],
)
def test_no_fallback_for_skipped_and_native_providers(provider_name, raw_manifest):
    movie = _localized_movie()
    worker = FakeWorker(lambda op, payload: _ok_result({"candidates": []}))
    provider = _make_schema1_provider(
        provider_name, raw_manifest=raw_manifest, worker_client=worker
    )

    assert provider.list_subtitles(movie, {Language("zho")}) == []
    assert len(worker.calls) == 1


def test_no_fallback_when_no_distinct_alternative_titles():
    movie = Movie("/media/Infernal.Affairs.2002.mkv", "Infernal Affairs", year=2002)
    movie.alternative_titles = ["infernal affairs", "Infernal-Affairs!", "   "]
    worker = FakeWorker(lambda op, payload: _ok_result({"candidates": []}))
    provider = _make_schema1_provider("example", worker_client=worker)

    assert provider.list_subtitles(movie, {Language("zho")}) == []
    assert len(worker.calls) == 1


def test_fallback_capped_at_max_attempts_and_prioritizes_latin():
    movie = _localized_movie()
    movie.alternative_titles = [
        "無間道",
        "インファナル・アフェア",
        "Infernal Affairs",
        "Mou gaan dou",
        "Internal Affairs",
        "Another Title",
    ]
    worker = FakeWorker(lambda op, payload: _ok_result({"candidates": []}))
    provider = _make_schema1_provider("example", worker_client=worker)

    assert provider.list_subtitles(movie, {Language("zho")}) == []
    assert MAX_ALT_TITLE_FALLBACKS == 2
    # 1 primary + at most 2 fallback queries (the first two Latin titles).
    assert [call[1]["video"]["title"] for call in worker.calls] == [
        "无间道",
        "Infernal Affairs",
        "Mou gaan dou",
    ]


def test_sdk_schema2_provider_fallback_dedup_and_trait_skip(monkeypatch):
    movie = _localized_movie()
    seen_titles = []

    def fake_call_sdk(self, op, params, call=None):
        title = params["video"]["title"]
        seen_titles.append(title)
        if title == "无间道":
            return {"candidates": []}
        if title == "Infernal Affairs":
            return {
                "candidates": [
                    {
                        "id": "sdk-1",
                        "language": "zh",
                        "release_info": "Infernal.Affairs.2002.1080p.BluRay.x264-GRP",
                        "provider_payload": {"id": "sdk-1"},
                    },
                    {
                        "id": "sdk-1",
                        "language": "zh",
                        "release_info": "Infernal.Affairs.2002.1080p.BluRay.x264-GRP",
                        "provider_payload": {"id": "sdk-1"},
                    },
                    {
                        "id": "sdk-2",
                        "language": "zh",
                        "release_info": "Infernal.Affairs.2002.720p.BluRay.x264-GRP",
                        "provider_payload": {"id": "sdk-2"},
                    },
                ]
            }
        raise AssertionError(f"Unexpected title: {title}")

    monkeypatch.setattr(SdkHubProxyProvider, "_call_sdk", fake_call_sdk)

    provider = _make_schema2_provider("example_sdk")
    subtitles = provider.list_subtitles(movie, {Language("zho")})
    assert [sub.worker_id for sub in subtitles] == ["sdk-1", "sdk-2"]
    assert seen_titles == ["无间道", "Infernal Affairs"]
    assert subtitles[0].source_context is movie.source_context
    assert "title" in subtitles[0].get_matches(movie)

    # Provider declaring native_alternative_titles skips fallback cleanly.
    seen_titles.clear()
    native_provider = _make_schema2_provider(
        "native_sdk",
        raw_manifest={"permissions": ["network"], "native_alternative_titles": True},
    )
    assert native_provider.list_subtitles(movie, {Language("zho")}) == []
    assert seen_titles == ["无间道"]


def test_schema1_gated_fallback_releases_outcome_latch_before_retry():
    """Schema-1 gated fallback must release the worker outcome latch before retrying."""
    from provider_hub.worker import ProviderWorkerClient

    class GatedFakeWorker(ProviderWorkerClient):
        def __init__(self):
            # Initialize only the real gating primitives without spawning a subprocess.
            import threading

            self._lock = threading.Lock()
            self._outcome_latch = threading.Event()
            self._outcome_latch.set()
            self._latch_owner = threading.local()
            self._closed = False
            self.outcome_pending = False
            self.calls = []

        def request(self, op, payload=None, timeout=30.0, admit=None, **_kwargs):
            if admit is not None:
                self._acquire_gated(timeout, admit)
            try:
                self.calls.append((op, payload))
                title = payload["video"]["title"]
                if title == "无间道":
                    return _ok_result({"candidates": []})
                return _ok_result(
                    {
                        "candidates": [
                            _candidate(
                                "sub-gated",
                                release_info="Infernal.Affairs.2002.1080p.BluRay.x264-GRP",
                            )
                        ]
                    }
                )
            finally:
                if admit is not None:
                    self._lock.release()

    worker = GatedFakeWorker()
    admit_calls = []
    provider = _make_schema1_provider(
        "example_gated",
        worker_client=worker,
    )
    provider.admit = lambda: admit_calls.append(1) or True
    provider.timeout = 0.5
    movie = _localized_movie()
    subtitles = provider.list_subtitles(movie, {Language("zho")})

    assert [sub.worker_id for sub in subtitles] == ["sub-gated"]
    assert [call[1]["video"]["title"] for call in worker.calls] == [
        "无间道",
        "Infernal Affairs",
    ]
    assert len(admit_calls) == 2
    # Final outcome latch stays cleared until the pool records the call outcome.
    assert worker.outcome_pending is True
    assert not worker._outcome_latch.is_set()
    provider.outcome_recorded()
    assert worker.outcome_pending is False
    assert worker._outcome_latch.is_set()


def test_deduplicate_subtitles_preserves_distinct_language_variants():
    """Same subtitle ID with distinct languages, countries, forced or HI flags stay intact."""
    movie = _localized_movie()

    def handler(op, payload):
        return _ok_result(
            {
                "candidates": [
                    {
                        "id": "archive-1",
                        "language": {"alpha3": "zho", "country_alpha2": "CN"},
                        "release_info": "Infernal.Affairs.2002.CHS",
                        "provider_payload": {"id": "archive-1", "lang": "zh-CN"},
                    },
                    {
                        "id": "archive-1",
                        "language": {"alpha3": "zho", "country_alpha2": "TW"},
                        "release_info": "Infernal.Affairs.2002.CHT",
                        "provider_payload": {"id": "archive-1", "lang": "zh-TW"},
                    },
                    {
                        "id": "archive-1",
                        "language": {"alpha3": "eng", "forced": False, "hi": False},
                        "release_info": "Infernal.Affairs.2002.ENG",
                        "provider_payload": {"id": "archive-1", "lang": "en"},
                    },
                    {
                        "id": "archive-1",
                        "language": {"alpha3": "eng", "forced": True, "hi": False},
                        "release_info": "Infernal.Affairs.2002.ENG.Forced",
                        "provider_payload": {"id": "archive-1", "lang": "en-forced"},
                    },
                    {
                        "id": "archive-1",
                        "language": {"alpha3": "eng", "forced": False, "hi": True},
                        "release_info": "Infernal.Affairs.2002.ENG.HI",
                        "provider_payload": {"id": "archive-1", "lang": "en-hi"},
                    },
                    # Exact duplicate of zho-CN must still be collapsed.
                    {
                        "id": "archive-1",
                        "language": {"alpha3": "zho", "country_alpha2": "CN"},
                        "release_info": "Infernal.Affairs.2002.CHS.dup",
                        "provider_payload": {"id": "archive-1", "lang": "zh-CN"},
                    },
                ]
            }
        )

    worker = FakeWorker(handler)
    provider = _make_schema1_provider("zimuku_like", worker_client=worker)
    subtitles = provider.list_subtitles(
        movie,
        {
            Language("zho", "CN"),
            Language("zho", "TW"),
            Language("eng"),
            Language("eng", forced=True),
            Language("eng", hi=True),
        },
    )

    assert len(subtitles) == 5
    assert {sub.language for sub in subtitles} == {
        Language("zho", "CN"),
        Language("zho", "TW"),
        Language("eng"),
        Language("eng", forced=True),
        Language("eng", hi=True),
    }
