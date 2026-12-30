"""Legacy user exclusions through the search pool and the Excluded/History APIs."""

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_restx import Api
from plugin_platform_helpers import provider_manifest_v1
from signed_feed_helpers import HEAD, FeedResponse, SignedWorld
from subliminal.video import Episode, Movie
from subzero.language import Language


PROVIDER = "subsource"
STAMP = datetime(2026, 1, 2, 12)
RELEASE = "a" * 64


@pytest.fixture(autouse=True)
def local_hub_state(monkeypatch, tmp_path):
    from provider_hub import catalog_feed, state, state_store

    monkeypatch.delenv("BAZARR_PROVIDER_HUB_STATE", raising=False)
    snapshot = tmp_path / "provider_hub" / "state.json"
    monkeypatch.setattr(state, "state_file", lambda: snapshot)
    monkeypatch.setattr(state_store, "legacy_state_path", lambda: snapshot)
    monkeypatch.setattr(
        catalog_feed, "counter_file", lambda: tmp_path / "feed-counter.json"
    )
    engine = sa.create_engine(
        f"sqlite:///{tmp_path / 'hub.db'}", isolation_level="AUTOCOMMIT"
    )
    state_store.use_engine(engine)
    try:
        yield state
    finally:
        state_store.reset()
        engine.dispose()


def _candidate(provider, worker_id, **fields):
    return {
        "provider": provider,
        "id": worker_id,
        "language": {"alpha3": "eng"},
        "provider_payload": {},
        "display": {"_official_catalog_ids_allowed": True},
        **fields,
    }


def _worker_proxy(
    monkeypatch,
    provider=PROVIDER,
    worker_ids=("501", "502"),
    *,
    origin="catalog",
    source="official",
    trusted=True,
    candidates=None,
    languages=("eng",),
):
    from provider_hub import registry, state

    raw = {
        "bundle_sha256": RELEASE,
        "source": {"repo": state.OFFICIAL_CATALOG_REPO, "commit": HEAD},
    }
    manifest = SimpleNamespace(
        provider_id=provider,
        languages=languages,
        raw=raw,
        supported_media=("movie", "episode"),
        bundle_sha256=RELEASE,
        version="1",
        source_commit=HEAD,
    )
    installation = SimpleNamespace(
        trusted=trusted,
        source_id=source,
        origin=origin,
        active_path=None,
        python_path=None,
    )
    document = state.load_state()
    document["catalog_sources"]["official"].update(
        dev_ref=HEAD, resolved_commit=HEAD, catalog_channel=None
    )
    document["trust_cache"] = {
        "heads": {"main": HEAD},
        "answers": {HEAD: {"main": True}},
    }
    document["installations"][provider] = {
        **vars(installation),
        "manifest": raw,
        "state": "active",
        "active_version": "1",
        "source_bound": True,
        "enabled": True,
    }
    state.save_state(document)
    proxy = registry._make_provider_class(manifest, installation=installation)
    if candidates is None:
        candidates = [_candidate(provider, worker_id) for worker_id in worker_ids]
    monkeypatch.setattr(
        proxy,
        "_operation",
        lambda self: nullcontext(SimpleNamespace(config=lambda cfg: cfg)),
    )
    monkeypatch.setattr(
        proxy,
        "_gated_request",
        lambda *args, **kwargs: SimpleNamespace(
            payload={"candidates": candidates}, events=[]
        ),
    )
    return proxy


@pytest.fixture
def register_proxy():
    from subliminal_patch.extensions import provider_registry

    registered = []

    def register(proxy):
        provider = proxy.provider_name
        registered.append((provider, provider_registry[provider], proxy))
        provider_registry.register(provider, proxy)

    yield register
    for provider, previous, proxy in reversed(registered):
        if previous is None:
            provider_registry.unregister(provider, expected=proxy)
        else:
            provider_registry.register(provider, previous)


@pytest.fixture
def search_pool(monkeypatch):
    from subtitles import pool
    from subliminal_patch.core import SZProviderPool

    monkeypatch.setattr(pool, "_pools", {})
    monkeypatch.setattr(pool, "provider_pool", lambda: SZProviderPool)
    monkeypatch.setattr(pool, "provider_is_usable", lambda *args, **kwargs: True)
    monkeypatch.setattr(pool, "get_providers_sorted", lambda: [PROVIDER])
    monkeypatch.setattr(pool, "get_providers_auth", dict)
    monkeypatch.setattr(pool, "get_provider_language_hook", lambda: None)
    monkeypatch.setattr(pool, "get_language_equals", list)
    return pool


@pytest.fixture
def movie_episode_api(source_db, search_pool, languages_loaded, monkeypatch):
    from api.episodes import blacklist as episodes_api, history as episodes_history
    from api.movies import blacklist as movies_api, history as movies_history
    from radarr import blacklist as movies
    from sonarr import blacklist as episodes

    for module in (
        movies_api,
        episodes_api,
        movies_history,
        episodes_history,
        movies,
        episodes,
    ):
        monkeypatch.setattr(module, "database", source_db)
    for module in (movies, episodes):
        monkeypatch.setattr(module, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(
        movies_history, "get_upgradable_movies_subtitles", lambda **kwargs: {}
    )
    monkeypatch.setattr(
        episodes_history, "get_upgradable_episode_subtitles", lambda **kwargs: {}
    )
    for module in (movies_history, episodes_history):
        monkeypatch.setattr(module, "_language_still_desired", lambda *args: True)
    from auth_test_helpers import seed_bootstrap_admin

    _, api_key = seed_bootstrap_admin(source_db, monkeypatch)

    app = Flask(__name__)
    app.config["TESTING"] = True
    api = Api(app, prefix="/api")
    for namespace in (
        movies_api.api_ns_movies_blacklist,
        episodes_api.api_ns_episodes_blacklist,
        movies_history.api_ns_movies_history,
        episodes_history.api_ns_episodes_history,
    ):
        api.add_namespace(namespace, path="/")
    client = app.test_client()
    client.environ_base["HTTP_X_API_KEY"] = api_key
    return client


def test_upgrade_uses_existing_rows_after_restart_and_removal(
    source_db, search_pool, movie_episode_api, monkeypatch
):
    from app.database import (
        TableBlacklist,
        TableBlacklistMovie,
        TableEpisodes,
        TableHistory,
        TableHistoryMovie,
        TableMovies,
        TableShows,
    )
    from subliminal_patch.extensions import provider_registry

    src = source_db
    src.execute(
        sa.insert(TableMovies).values(
            id=10,
            radarrId=100,
            arr_instance_id=3,
            title="Movie",
            path="/media/movie.mkv",
            subtitles="[]",
            tmdbId="100",
        )
    )
    src.execute(
        sa.insert(TableShows).values(
            id=20,
            sonarrSeriesId=200,
            arr_instance_id=4,
            title="Series",
            path="/media/series",
        )
    )
    src.execute(
        sa.insert(TableEpisodes).values(
            id=30,
            series_id=20,
            sonarrEpisodeId=300,
            sonarrSeriesId=200,
            arr_instance_id=4,
            title="Episode",
            path="/media/series/episode.mkv",
            season=1,
            episode=1,
            subtitles="[]",
        )
    )
    exclusion = dict(provider=PROVIDER, language="en", timestamp=STAMP)
    movie_exclusion = dict(**exclusion, movie_id=10, radarr_id=100, arr_instance_id=3)
    episode_exclusion = dict(
        **exclusion,
        series_id=20,
        episode_id=30,
        sonarr_series_id=200,
        sonarr_episode_id=300,
        arr_instance_id=4,
    )
    exact_id = f"{PROVIDER}:503"
    src.execute(
        sa.insert(TableBlacklistMovie),
        [
            dict(**movie_exclusion, id=11, subs_id="501"),
            dict(**movie_exclusion, id=13, subs_id=exact_id),
        ],
    )
    src.execute(
        sa.insert(TableBlacklist),
        [
            dict(**episode_exclusion, id=21, subs_id="502"),
            dict(**episode_exclusion, id=23, subs_id=exact_id),
        ],
    )
    history_fields = dict(
        provider=PROVIDER,
        language="en",
        action=1,
        description="Downloaded",
        timestamp=STAMP,
    )
    src.execute(
        sa.insert(TableHistoryMovie).values(
            **history_fields,
            id=12,
            movie_id=10,
            radarrId=100,
            arr_instance_id=3,
            subs_id="501",
        )
    )
    src.execute(
        sa.insert(TableHistory).values(
            **history_fields,
            id=22,
            series_id=20,
            episode_id=30,
            sonarrSeriesId=200,
            sonarrEpisodeId=300,
            arr_instance_id=4,
            subs_id="502",
        )
    )
    src.commit()

    tables = (TableBlacklistMovie, TableBlacklist, TableHistoryMovie, TableHistory)

    def snapshot():
        return [src.execute(sa.select(table.__table__)).all() for table in tables]

    before = snapshot()
    proxy = _worker_proxy(monkeypatch, worker_ids=("501", "502", "503"))
    previous = provider_registry[PROVIDER]
    provider_registry.register(PROVIDER, proxy)
    try:
        targets = (
            (
                "movie",
                "/api/movies",
                Movie("/media/movie.mkv", "Movie", year=2026),
                "501",
                "502",
                3,
            ),
            (
                "series",
                "/api/episodes",
                Episode("/media/episode.mkv", "Series", 1, 1),
                "502",
                "501",
                4,
            ),
        )
        pools = {}
        for _ in range(2):
            # Reopening the session and rebuilding the pools reruns the upgrade lookup.
            src.remove()
            for media, _, video, _, allowed, _ in targets:
                pool = search_pool._init_pool(media)
                pools[media] = pool
                assert [
                    item.id
                    for item in pool.list_subtitles_provider(
                        PROVIDER, video, {Language("eng")}
                    )
                ] == [
                    f"{PROVIDER}:{allowed}",
                ]
            assert snapshot() == before

        for media, path, video, blocked, allowed, owner in targets:
            response = movie_episode_api.get(f"{path}/blacklist")
            assert response.status_code == 200
            entries = {row["subs_id"]: row for row in response.get_json()["data"]}
            assert set(entries) == {blocked, exact_id}
            row = entries[blocked]
            assert (row["provider"], row["subs_id"], row["arr_instance_id"]) == (
                PROVIDER,
                blocked,
                owner,
            )
            (history_row,) = movie_episode_api.get(f"{path}/history").get_json()["data"]
            assert (history_row["subs_id"], history_row["blacklisted"]) == (
                blocked,
                True,
            )

            # Same identifier and instance submitted by the Excluded page.
            form = {key: row[key] for key in ("provider", "subs_id", "arr_instance_id")}
            expected_status = 200 if media == "movie" else 204
            assert (
                movie_episode_api.delete(
                    f"{path}/blacklist?all=false",
                    data={**form, "arr_instance_id": 99},
                ).status_code
                == expected_status
            )
            assert {
                item["subs_id"]
                for item in movie_episode_api.get(f"{path}/blacklist").get_json()[
                    "data"
                ]
            } == {
                blocked,
                exact_id,
            }
            assert (
                movie_episode_api.delete(
                    f"{path}/blacklist?all=false", data=form
                ).status_code
                == expected_status
            )
            (remaining,) = movie_episode_api.get(f"{path}/blacklist").get_json()["data"]
            assert remaining["subs_id"] == exact_id
            (history_row,) = movie_episode_api.get(f"{path}/history").get_json()["data"]
            assert (history_row["subs_id"], history_row["blacklisted"]) == (
                blocked,
                False,
            )

            pool = pools[media]
            search_pool._pools[search_pool._pool_key(media, None, None)] = pool
            search_pool._update_pool(media)
            assert {
                item.id
                for item in pool.list_subtitles_provider(
                    PROVIDER, video, {Language("eng")}
                )
            } == {
                f"{PROVIDER}:{blocked}",
                f"{PROVIDER}:{allowed}",
            }
            assert (
                movie_episode_api.delete(
                    f"{path}/blacklist?all=false",
                    data={**form, "subs_id": exact_id},
                ).status_code
                == expected_status
            )
        assert snapshot() == [[], [], *before[2:]]
    finally:
        if previous is None:
            provider_registry.unregister(PROVIDER, expected=proxy)
        else:
            provider_registry.register(PROVIDER, previous)


@pytest.mark.parametrize(
    ("provider", "old", "language", "raw", "blocked"),
    [
        ("betaseries", "12345", "en", "betaseries-12345-eng", True),
        ("bsplayer", "1056176", "en", "bsplayer-1056176", True),
        ("greeksubs", "tok3n", "el", "greeksubs-tok3n", True),
        ("hdbits", "hdbits_5519", "en", "hdbits-5519", True),
        ("opensubtitlescom", "3344", "de", "opensubtitlescom-3344-deu", True),
        ("opensubtitlescom", "3345", "de:hi", "opensubtitlescom-3345-deu", True),
        ("subsource", "501", "en", "501", True),
        ("subsro", "6001", "ro", "subsro-6001-ron", True),
        ("supersubtitles", "77", "hu", "supersubtitles-77-hun", True),
        ("supersubtitles", "77", "hu:forced", "supersubtitles-77-hun-forced", True),
        ("titlovi", "445", "sr-Cyrl", "titlovi-445-srp", True),
        ("titulky", "98001", "cs", "titulky-98001-ces", True),
        ("tvsubtitles", "7788", "fr", "tvsubtitles-7788-fra", True),
        ("wizdom", "321", "he", "wizdom-321", True),
        ("subdl", "sd1234567", "en", "782", False),
        ("subdl", "782", "en", "782", False),
        ("subsource", "subsource:501", "en", "subsource:501", False),
        ("subsro", "https://example.invalid/sub/6001", "ro", "subsro-6001-ron", False),
        ("supersubtitles", "77", "hu", "supersubtitles-77-hun-forced", False),
        ("supersubtitles", "77", "hu:unknown", "supersubtitles-77-hun", False),
        ("opensubtitles", "4312", "en", "opensubtitles-native-4312", False),
        ("ktuvit", "91827", "he", "91827", False),
    ],
)
def test_only_confirmed_catalog_ids_match(
    monkeypatch, register_proxy, provider, old, language, raw, blocked
):
    from provider_hub.legacy_subs_id import blacklist_from_rows
    from provider_hub.protocol import language_to_payload
    from subliminal_patch.core import SZProviderPool

    tag, _, variant = language.partition(":")
    requested = Language.fromietf(tag)
    reported = Language.rebuild(
        requested, hi=variant == "hi", forced=raw.endswith("-forced")
    )
    payload = language_to_payload(reported)
    rows = blacklist_from_rows([(provider, old, language)])
    register_proxy(
        _worker_proxy(
            monkeypatch,
            provider,
            languages=(tag,),
            candidates=[
                _candidate(provider, raw, language=payload),
                _candidate(provider, "unrelated", language=payload),
                _candidate("different-provider", raw, language=payload),
            ],
        )
    )
    pool = SZProviderPool(providers=[provider], blacklist=rows)
    video = Movie("/movie.mkv", "Movie", year=2026)
    assert [
        item.id for item in pool.list_subtitles_provider(provider, video, {requested})
    ] == [
        *([] if blocked else [f"{provider}:{raw}"]),
        f"{provider}:unrelated",
        f"different-provider:{raw}",
    ]
    assert not rows.is_valid(provider, SimpleNamespace(id=old))
    assert list(rows) == [(provider, old)]


@pytest.mark.parametrize(
    ("worker_id", "payload", "flags"),
    [
        pytest.param("sd1234567", {"is_pack": False}, {}, id="individual-or-unmarked"),
        pytest.param("sd1234567", {}, {}, id="unknown"),
        pytest.param("sd1234567", {"is_pack": True}, {}, id="pack-without-members"),
        pytest.param(
            "sd1234567",
            {"is_pack": True, "archive_download_url": "fixture.zip"},
            {},
            id="member-collision",
        ),
        pytest.param(
            "782",
            {"is_pack": True, "archive_download_url": "fixture.zip"},
            {},
            id="member",
        ),
        pytest.param(
            "sd1234567", {"is_pack": False}, {"ai_translated": True}, id="published-ai"
        ),
        pytest.param(
            "ai:782:EN:plain",
            {"kind": "ai_translation"},
            {"ai_translated": True},
            id="generated-ai",
        ),
    ],
)
def test_subdl_legacy_individual_id_never_aliases(
    monkeypatch, register_proxy, worker_id, payload, flags
):
    from provider_hub.legacy_subs_id import blacklist_from_rows
    from subliminal_patch.core import SZProviderPool

    provider = "subdl"
    video = Movie("/movie.mkv", "Movie")
    languages = {Language("eng")}
    register_proxy(
        _worker_proxy(
            monkeypatch,
            provider,
            candidates=[
                _candidate(provider, worker_id, provider_payload=payload, **flags),
                _candidate(provider, "unrelated"),
            ],
        )
    )
    old_id = "sd1234567"
    pool = SZProviderPool(
        providers=[provider], blacklist=blacklist_from_rows([(provider, old_id, "en")])
    )
    assert [
        item.id for item in pool.list_subtitles_provider(provider, video, languages)
    ] == [
        f"{provider}:{worker_id}",
        f"{provider}:unrelated",
    ]
    pool.blacklist = blacklist_from_rows([(provider, f"{provider}:{worker_id}", "en")])
    assert [
        item.id for item in pool.list_subtitles_provider(provider, video, languages)
    ] == [f"{provider}:unrelated"]


@pytest.mark.parametrize(
    ("section", "changes"),
    [
        ("installation", {"trusted": False, "source_id": None}),
        ("installation", {"source_id": "community"}),
        ("installation", {"enabled": False}),
        ("installation", {"state": "staged", "pending_restart": True}),
        (
            "installation",
            {
                "manifest": {
                    "bundle_sha256": "b" * 64,
                    "source": {"repo": "LavX/bazarr-provider-catalog"},
                }
            },
        ),
        ("source", {"trusted": False}),
        ("source", {"enabled": False}),
        ("trust_cache", {"answers": {}}),
    ],
)
def test_running_worker_rechecks_official_trust_at_match(
    monkeypatch,
    register_proxy,
    local_hub_state,
    section,
    changes,
):
    from provider_hub.legacy_subs_id import blacklist_from_rows
    from subliminal_patch.core import SZProviderPool

    register_proxy(_worker_proxy(monkeypatch, worker_ids=("501", "502", "503")))
    rows = blacklist_from_rows(
        [(PROVIDER, "501", "en"), (PROVIDER, f"{PROVIDER}:503", "en")]
    )
    pool = SZProviderPool(providers=[PROVIDER], blacklist=rows)
    video = Movie("/movie.mkv", "Movie")
    languages = {Language("eng")}
    worker = pool[PROVIDER]
    candidate = worker.list_subtitles(video, languages)[0]
    assert not rows.is_valid(PROVIDER, candidate)
    assert [
        item.id for item in pool.list_subtitles_provider(PROVIDER, video, languages)
    ] == [f"{PROVIDER}:502"]

    document = local_hub_state.load_state()
    target = {
        "installation": document["installations"][PROVIDER],
        "source": document["catalog_sources"]["official"],
        "trust_cache": document["trust_cache"],
    }[section]
    target.update(changes)
    local_hub_state.save_state(document)
    assert pool[PROVIDER] is worker
    assert rows.is_valid(PROVIDER, candidate)
    assert [
        item.id for item in pool.list_subtitles_provider(PROVIDER, video, languages)
    ] == [
        f"{PROVIDER}:501",
        f"{PROVIDER}:502",
    ]


@pytest.mark.parametrize("active_loses_trust", [True, False])
def test_dropped_signed_update_keeps_the_running_releases_own_alias_trust(
    monkeypatch,
    register_proxy,
    active_loses_trust,
):
    from provider_hub import kinds, registry, sandbox, service, state, state_store
    from provider_hub.legacy_subs_id import blacklist_from_rows
    from subliminal_patch.core import SZProviderPool

    monkeypatch.setattr(
        kinds.get_kind("subtitle_provider"), "attach_policy", kinds.ATTACH_ON_RESTART
    )

    # This synthetic worker uses no network and needs no platform sandbox probe.
    monkeypatch.setattr(sandbox, "provider_profile_enabled", lambda: False)
    world = SignedWorld(monkeypatch)
    compare_available = True

    def get(url, **kwargs):
        if not compare_available and "/compare/" in url:
            return FeedResponse(status_code=503)
        return world._get(url, **kwargs)

    monkeypatch.setattr(service.requests, "get", get)
    worker_code = b"""class ExampleProvider:
    def search(self, video, languages, config):
        return [{"id": item, "language": languages[0], "provider_payload": {}} for item in ("501", "502", "503")]
"""
    next_head, final_head = "e" * 40, "f" * 40
    for commit, version, code in (
        (HEAD, "1.0.0", worker_code),
        (next_head, "2.0.0", worker_code + b"\n"),
    ):
        manifest = provider_manifest_v1(
            PROVIDER,
            version,
            file_payloads={"provider.py": code},
            source={"repo": state.OFFICIAL_CATALOG_REPO, "ref": "main"},
        )
        world.files[commit, "provider.py"] = code
        world.publish(
            commit=commit,
            providers=[manifest],
            source_commit=commit,
            version=100 if commit == HEAD else 101,
        )

    def refresh():
        service.refresh_catalog(source_ids={"official"})
        assert state.load_state()["catalog_sources"]["official"]["last_error"] is None

    refresh()
    service.install_catalog_entry("official", PROVIDER, "1.0.0")
    assert service.activate_staged_installations() == [PROVIDER]
    refresh()
    (installation,) = state.active_installations()
    proxy = registry._make_provider_class(
        registry.validate_manifest(installation.manifest), installation=installation
    )
    register_proxy(proxy)
    rows = blacklist_from_rows(
        [(PROVIDER, "501", "en"), (PROVIDER, f"{PROVIDER}:503", "en")]
    )
    pool = SZProviderPool(providers=[PROVIDER], blacklist=rows)
    video = Movie("/movie.mkv", "Movie")
    languages = {Language("eng")}
    worker = pool[PROVIDER]

    def found():
        return [
            item.id for item in pool.list_subtitles_provider(PROVIDER, video, languages)
        ]

    try:
        assert found() == [f"{PROVIDER}:502"]
        process = worker.worker_client.process
        world.heads.update(main=next_head, beta=next_head)
        if not active_loses_trust:
            world.ancestors.add(HEAD)
        refresh()
        active = state.load_state()["installations"][PROVIDER]
        assert active["trusted"] is not active_loses_trust
        assert bool(active.get("demoted_commit")) is active_loses_trust
        expected = (
            [f"{PROVIDER}:501", f"{PROVIDER}:502"]
            if active_loses_trust
            else [f"{PROVIDER}:502"]
        )
        assert found() == expected

        service.install_catalog_entry("official", PROVIDER, "2.0.0")
        staged = state.load_state()["installations"][PROVIDER]
        assert staged["trusted"] and staged["staged_version"] == "2.0.0"
        assert found() == [f"{PROVIDER}:501", f"{PROVIDER}:502"]

        world.heads.update(main=final_head, beta=final_head)
        world.ancestors.add(next_head)
        compare_available = not active_loses_trust
        world.publish(
            commit=final_head,
            source_commit=HEAD,
            version=102,
            revocations=[{"id": PROVIDER, "version": "2.0.0"}],
        )
        refresh()

        document = state.load_state()
        source = document["catalog_sources"]["official"]
        assert source["catalog_signed_version"] == 102
        assert source["catalog_signed_commit"] == HEAD
        assert [
            (release.version, release.state)
            for release in state_store.list_releases(PROVIDER)
        ] == [
            ("1.0.0", "active"),
            ("2.0.0", "failed"),
        ]
        assert pool[PROVIDER] is worker
        assert found() == expected
        assert worker.worker_client.process is process
        assert list(rows) == [(PROVIDER, "501"), (PROVIDER, f"{PROVIDER}:503")]

        if active_loses_trust:
            compare_available = True
            world.ancestors.add(HEAD)
            refresh()
            assert found() == [f"{PROVIDER}:502"]

        if not active_loses_trust:
            # A cache restored behind the signed counter cannot supply alias provenance.
            document = state.load_state()
            document["catalog_sources"]["official"]["catalog_signed_version"] = 101
            state.save_state(document)
            assert found() == [f"{PROVIDER}:501", f"{PROVIDER}:502"]
    finally:
        worker.terminate()


@pytest.mark.parametrize(
    "provenance",
    [
        {"origin": "local"},
        {"source": "another-catalog"},
        {"source": None},
        {"trusted": False},
    ],
)
def test_an_unrelated_installation_keeps_exact_id_matching(monkeypatch, provenance):
    from provider_hub.legacy_subs_id import blacklist_from_rows

    worker = _worker_proxy(monkeypatch, worker_ids=("501",), **provenance)()
    (candidate,) = worker.list_subtitles(
        Movie("/movie.mkv", "Movie", year=2026), {Language("eng")}
    )
    assert blacklist_from_rows([(PROVIDER, "501", "en")]).is_valid(PROVIDER, candidate)
    assert not blacklist_from_rows([(PROVIDER, candidate.id, "en")]).is_valid(
        PROVIDER, candidate
    )


def test_source_rows_keep_their_kind_and_match_confirmed_legacy_ids(
    source_db, search_pool, monkeypatch
):
    from app.database import TableSourceBlacklist

    source_db.execute(
        sa.insert(TableSourceBlacklist).values(
            item_kind="movie",
            provider=PROVIDER,
            subs_id="501",
            language="en",
            timestamp=STAMP,
        )
    )
    source_db.execute(
        sa.insert(TableSourceBlacklist).values(
            item_kind="movie",
            provider=PROVIDER,
            subs_id=f"{PROVIDER}:502",
            language="en",
            timestamp=STAMP,
        )
    )
    source_db.execute(
        sa.insert(TableSourceBlacklist).values(
            item_kind="episode",
            provider=PROVIDER,
            subs_id=f"{PROVIDER}:503",
            language="en",
            timestamp=STAMP,
        )
    )
    worker = _worker_proxy(monkeypatch, worker_ids=("501", "502", "503"))()
    movie, exact_movie, exact_episode = worker.list_subtitles(
        Movie("/movie.mkv", "Movie", year=2026), {Language("eng")}
    )
    movies = search_pool._init_pool(
        "movie", source=SimpleNamespace(kind="movie")
    ).blacklist
    episodes = search_pool._init_pool(
        "series", source=SimpleNamespace(kind="episode")
    ).blacklist
    # The legacy movie row matches its confirmed catalog ID, as arr and Sportarr rows do.
    assert not movies.is_valid(PROVIDER, movie)
    assert not movies.is_valid(PROVIDER, exact_movie)
    assert movies.is_valid(PROVIDER, exact_episode)
    assert episodes.is_valid(PROVIDER, movie)
    assert episodes.is_valid(PROVIDER, exact_movie)
    assert not episodes.is_valid(PROVIDER, exact_episode)


def test_source_manual_download_refuses_a_confirmed_legacy_exclusion(
    source_db, tmp_path, monkeypatch
):
    from app.database import TableSourceBlacklist
    from app.jobs_queue import JobFailed
    from media_source_helpers import add_item, add_source, video
    from media_sources.analysis import local_content_stamp
    from media_sources.context import resolve_item
    from media_sources.manual import SourceCandidate, validate_source_candidate

    source_id, library_id, root = add_source(source_db, tmp_path)
    path = video(root / "Movie.2026.mkv")
    source = resolve_item(
        add_item(source_db, source_id, library_id, path, title="Movie", year="2026")
    )
    worker = _worker_proxy(monkeypatch, worker_ids=("501", "502"))()
    legacy, other = worker.list_subtitles(
        Movie(str(path), "Movie", year=2026), {Language("eng")}
    )

    def validate(subtitle):
        validate_source_candidate(
            SourceCandidate(source, subtitle, local_content_stamp(source.path)),
            source,
            PROVIDER,
        )

    validate(legacy)
    source_db.execute(
        sa.insert(TableSourceBlacklist).values(
            item_kind="movie",
            provider=PROVIDER,
            subs_id="501",
            language="en",
            timestamp=STAMP,
        )
    )
    with pytest.raises(JobFailed, match="excluded"):
        validate(legacy)
    validate(other)


def test_sportarr_legacy_exclusions_stay_with_the_owner(
    source_db, search_pool, monkeypatch, tmp_path, register_proxy
):
    from app.database import (
        TableArrInstances,
        TableBlacklistSports,
        TableSportsEvents,
        TableSportsLeagues,
    )
    from sportarr import history, subtitles
    from sportarr.identity import resolve_event_in_session

    monkeypatch.setattr(subtitles, "database", source_db)
    monkeypatch.setattr(history, "notify", lambda *_: None)
    event_path = tmp_path / "event.mkv"
    event_path.touch()
    for owner in (1, 2):
        source_db.execute(
            sa.insert(TableArrInstances).values(
                id=owner,
                kind="sportarr",
                stable_key=f"owner-{owner}",
                name=f"Owner {owner}",
                port=9000 + owner,
            )
        )
        source_db.execute(
            sa.insert(TableSportsLeagues).values(
                id=owner,
                arr_instance_id=owner,
                sportarrLeagueId=50,
                title="League",
            )
        )
        source_db.execute(
            sa.insert(TableSportsEvents).values(
                id=owner,
                league_id=owner,
                arr_instance_id=owner,
                sportarrEventId=90,
                file_id=91,
                title="Event",
                path=str(event_path),
            )
        )
    source_db.execute(
        sa.insert(TableBlacklistSports).values(
            id=1,
            event_id=1,
            league_id=1,
            arr_instance_id=1,
            provider=PROVIDER,
            subs_id="501",
            language="en",
            timestamp=STAMP,
        )
    )
    source_db.commit()

    register_proxy(_worker_proxy(monkeypatch))
    video = Movie(str(event_path), "Event")
    languages = {Language("eng")}
    assert not history.remove_blacklist(source_db, 1, 2)
    # Check the other owner while the original exclusion is still present.
    for owner in (2, 1):
        context = resolve_event_in_session(source_db, owner, owner)
        pool = search_pool._get_pool("sports", context=context)
        expected = (
            ["subsource:502"] if owner == 1 else ["subsource:501", "subsource:502"]
        )
        assert [
            item.id for item in pool.list_subtitles_provider(PROVIDER, video, languages)
        ] == expected
        subtitle = pool[PROVIDER].list_subtitles(video, languages)[0]
        candidate = subtitles.bind_candidate(context, subtitle)
        if owner == 1:
            with pytest.raises(ValueError, match="blacklisted"):
                subtitles.validate_candidate(candidate, context, source_db)
            assert history.remove_blacklist(source_db, 1, 1)
            search_pool._update_pool("sports", context=context)
            assert [
                item.id
                for item in pool.list_subtitles_provider(PROVIDER, video, languages)
            ] == [
                "subsource:501",
                "subsource:502",
            ]
            subtitles.validate_candidate(candidate, context, source_db)
        else:
            subtitles.validate_candidate(candidate, context, source_db)
