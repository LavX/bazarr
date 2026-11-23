"""Legacy user exclusions through the search pool and the Excluded/History APIs."""
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from flask import Flask
from flask_restx import Api
from subliminal.video import Episode, Movie
from subzero.language import Language


PROVIDER = "subsource"
STAMP = datetime(2026, 1, 2, 12)


def _worker_proxy(monkeypatch, provider=PROVIDER, worker_ids=("501", "502"), *,
                  origin="catalog", source="official", trusted=True):
    from provider_hub import registry

    manifest = SimpleNamespace(provider_id=provider, languages=("eng",), raw={}, supported_media=("movie", "episode"))
    installation = SimpleNamespace(
        trusted=trusted, source_id=source, origin=origin, active_path=None, python_path=None,
    )
    proxy = registry._make_provider_class(manifest, installation=installation)
    candidates = [
        {"provider": provider, "id": worker_id, "language": {"alpha3": "eng"},
         "provider_payload": {}, "display": {"_official_catalog_ids": True}}
        for worker_id in worker_ids
    ]
    monkeypatch.setattr(proxy, "_operation", lambda self: nullcontext(SimpleNamespace(config=lambda cfg: cfg)))
    monkeypatch.setattr(proxy, "_gated_request", lambda *args, **kwargs:
                        SimpleNamespace(payload={"candidates": candidates}, events=[]))
    return proxy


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
    from api import utils
    from api.episodes import blacklist as episodes_api, history as episodes_history
    from api.movies import blacklist as movies_api, history as movies_history
    from radarr import blacklist as movies
    from sonarr import blacklist as episodes

    for module in (movies_api, episodes_api, movies_history, episodes_history, movies, episodes):
        monkeypatch.setattr(module, "database", source_db)
    for module in (movies, episodes):
        monkeypatch.setattr(module, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(movies_history, "get_upgradable_movies_subtitles", lambda **kwargs: {})
    monkeypatch.setattr(episodes_history, "get_upgradable_episode_subtitles", lambda **kwargs: {})
    for module in (movies_history, episodes_history):
        monkeypatch.setattr(module, "_language_still_desired", lambda *args: True)
    monkeypatch.setattr(utils, "_safe_apikey_compare", lambda *args: True)

    app = Flask(__name__)
    app.config["TESTING"] = True
    api = Api(app, prefix="/api")
    for namespace in (movies_api.api_ns_movies_blacklist, episodes_api.api_ns_episodes_blacklist,
                      movies_history.api_ns_movies_history, episodes_history.api_ns_episodes_history):
        api.add_namespace(namespace, path="/")
    return app.test_client()


def test_upgrade_uses_existing_rows_after_restart_and_removal(source_db, search_pool, movie_episode_api, monkeypatch):
    from app.database import TableBlacklist, TableBlacklistMovie, TableEpisodes, TableHistory, TableHistoryMovie, \
        TableMovies, TableShows
    from subliminal_patch.extensions import provider_registry

    src = source_db
    src.execute(sa.insert(TableMovies).values(
        id=10, radarrId=100, arr_instance_id=3, title="Movie", path="/media/movie.mkv", subtitles="[]", tmdbId="100",
    ))
    src.execute(sa.insert(TableShows).values(
        id=20, sonarrSeriesId=200, arr_instance_id=4, title="Series", path="/media/series",
    ))
    src.execute(sa.insert(TableEpisodes).values(
        id=30, series_id=20, sonarrEpisodeId=300, sonarrSeriesId=200, arr_instance_id=4,
        title="Episode", path="/media/series/episode.mkv", season=1, episode=1, subtitles="[]",
    ))
    src.execute(sa.insert(TableBlacklistMovie).values(
        id=11, movie_id=10, radarr_id=100, arr_instance_id=3, provider=PROVIDER, subs_id="501",
        language="en", timestamp=STAMP,
    ))
    src.execute(sa.insert(TableBlacklist).values(
        id=21, series_id=20, episode_id=30, sonarr_series_id=200, sonarr_episode_id=300, arr_instance_id=4,
        provider=PROVIDER, subs_id="502", language="en", timestamp=STAMP,
    ))
    history_fields = dict(provider=PROVIDER, language="en", action=1, description="Downloaded", timestamp=STAMP)
    src.execute(sa.insert(TableHistoryMovie).values(
        **history_fields, id=12, movie_id=10, radarrId=100, arr_instance_id=3, subs_id="501",
    ))
    src.execute(sa.insert(TableHistory).values(
        **history_fields, id=22, series_id=20, episode_id=30, sonarrSeriesId=200, sonarrEpisodeId=300,
        arr_instance_id=4, subs_id="502",
    ))
    src.commit()

    tables = (TableBlacklistMovie, TableBlacklist, TableHistoryMovie, TableHistory)

    def snapshot():
        return [src.execute(sa.select(table.__table__)).all() for table in tables]

    before = snapshot()
    proxy = _worker_proxy(monkeypatch)
    previous = provider_registry[PROVIDER]
    provider_registry.register(PROVIDER, proxy)
    try:
        targets = (
            ("movie", "/api/movies", Movie("/media/movie.mkv", "Movie", year=2026), "501", "502", 3),
            ("series", "/api/episodes", Episode("/media/episode.mkv", "Series", 1, 1), "502", "501", 4),
        )
        pools = {}
        for _ in range(2):
            # Reopening the session and rebuilding the pools reruns the upgrade lookup.
            src.remove()
            for media, _, video, _, allowed, _ in targets:
                pool = search_pool._init_pool(media)
                pools[media] = pool
                assert [item.id for item in pool.list_subtitles_provider(PROVIDER, video, {Language("eng")})] == [
                    f"{PROVIDER}:{allowed}",
                ]
            assert snapshot() == before

        for media, path, video, blocked, allowed, owner in targets:
            response = movie_episode_api.get(f"{path}/blacklist")
            assert response.status_code == 200
            row, = response.get_json()["data"]
            assert (row["provider"], row["subs_id"], row["arr_instance_id"]) == (PROVIDER, blocked, owner)
            history_row, = movie_episode_api.get(f"{path}/history").get_json()["data"]
            assert (history_row["subs_id"], history_row["blacklisted"]) == (blocked, True)

            # Same identifier and instance submitted by the Excluded page.
            form = {key: row[key] for key in ("provider", "subs_id", "arr_instance_id")}
            expected_status = 200 if media == "movie" else 204
            assert movie_episode_api.delete(f"{path}/blacklist?all=false", data=form).status_code == expected_status
            assert movie_episode_api.get(f"{path}/blacklist").get_json()["data"] == []
            history_row, = movie_episode_api.get(f"{path}/history").get_json()["data"]
            assert (history_row["subs_id"], history_row["blacklisted"]) == (blocked, False)

            pool = pools[media]
            search_pool._pools[search_pool._pool_key(media, None, None)] = pool
            search_pool._update_pool(media)
            assert {item.id for item in pool.list_subtitles_provider(PROVIDER, video, {Language("eng")})} == {
                f"{PROVIDER}:{blocked}", f"{PROVIDER}:{allowed}",
            }
        assert snapshot() == [[], [], *before[2:]]
    finally:
        if previous is None:
            provider_registry.unregister(PROVIDER, expected=proxy)
        else:
            provider_registry.register(PROVIDER, previous)


@pytest.mark.parametrize(("provider", "old", "language", "raw", "blocked"), [
    ("betaseries", "12345", "en", "betaseries-12345-eng", True),
    ("bsplayer", "1056176", "en", "bsplayer-1056176", True),
    ("greeksubs", "tok3n", "el", "greeksubs-tok3n", True),
    ("hdbits", "hdbits_5519", "en", "hdbits-5519", True),
    ("opensubtitlescom", "3345", "de:hi", "opensubtitlescom-3345-deu", True),
    ("subdl", "sd1234567", "en", "sd1234567", True),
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
])
def test_only_confirmed_catalog_ids_match(monkeypatch, provider, old, language, raw, blocked):
    from provider_hub.legacy_subs_id import blacklist_from_rows

    rows = blacklist_from_rows([(provider, old, language)])
    worker = _worker_proxy(monkeypatch, provider, (raw,))()
    candidate, = worker.list_subtitles(Movie("/movie.mkv", "Movie", year=2026), {Language("eng")})
    assert rows.is_valid(provider, candidate) is not blocked
    assert not rows.is_valid(provider, SimpleNamespace(id=old))
    assert list(rows) == [(provider, old)]


@pytest.mark.parametrize("provenance", [
    {"origin": "local"}, {"source": "another-catalog"}, {"source": None}, {"trusted": False},
])
def test_an_unrelated_installation_keeps_exact_id_matching(monkeypatch, provenance):
    from provider_hub.legacy_subs_id import blacklist_from_rows

    worker = _worker_proxy(monkeypatch, worker_ids=("501",), **provenance)()
    candidate, = worker.list_subtitles(Movie("/movie.mkv", "Movie", year=2026), {Language("eng")})
    assert blacklist_from_rows([(PROVIDER, "501", "en")]).is_valid(PROVIDER, candidate)
    assert not blacklist_from_rows([(PROVIDER, candidate.id, "en")]).is_valid(PROVIDER, candidate)


def test_source_rows_keep_their_kind_and_exact_ids(source_db, search_pool, monkeypatch):
    from app.database import TableSourceBlacklist

    source_db.execute(sa.insert(TableSourceBlacklist).values(
        item_kind="movie", provider=PROVIDER, subs_id="501", language="en", timestamp=STAMP,
    ))
    source_db.execute(sa.insert(TableSourceBlacklist).values(
        item_kind="movie", provider=PROVIDER, subs_id=f"{PROVIDER}:502", language="en", timestamp=STAMP,
    ))
    source_db.execute(sa.insert(TableSourceBlacklist).values(
        item_kind="episode", provider=PROVIDER, subs_id=f"{PROVIDER}:503", language="en", timestamp=STAMP,
    ))
    worker = _worker_proxy(monkeypatch, worker_ids=("501", "502", "503"))()
    movie, exact_movie, exact_episode = worker.list_subtitles(Movie("/movie.mkv", "Movie", year=2026), {Language("eng")})
    movies = search_pool._init_pool("movie", source=SimpleNamespace(kind="movie")).blacklist
    episodes = search_pool._init_pool("series", source=SimpleNamespace(kind="episode")).blacklist
    assert movies.is_valid(PROVIDER, movie)
    assert not movies.is_valid(PROVIDER, exact_movie)
    assert movies.is_valid(PROVIDER, exact_episode)
    assert episodes.is_valid(PROVIDER, exact_movie)
    assert not episodes.is_valid(PROVIDER, exact_episode)


def test_sportarr_legacy_exclusions_stay_with_the_owner(source_db, search_pool, monkeypatch, tmp_path):
    from app.database import TableArrInstances, TableBlacklistSports, TableSportsEvents, TableSportsLeagues
    from sportarr import subtitles
    from sportarr.identity import resolve_event_in_session

    monkeypatch.setattr(subtitles, "database", source_db)
    event_path = tmp_path / "event.mkv"
    event_path.touch()
    for owner in (1, 2):
        source_db.execute(sa.insert(TableArrInstances).values(
            id=owner, kind="sportarr", stable_key=f"owner-{owner}", name=f"Owner {owner}", port=9000 + owner,
        ))
        source_db.execute(sa.insert(TableSportsLeagues).values(
            id=owner, arr_instance_id=owner, sportarrLeagueId=50, title="League",
        ))
        source_db.execute(sa.insert(TableSportsEvents).values(
            id=owner, league_id=owner, arr_instance_id=owner, sportarrEventId=90,
            file_id=91, title="Event", path=str(event_path),
        ))
    source_db.execute(sa.insert(TableBlacklistSports).values(
        id=1, event_id=1, league_id=1, arr_instance_id=1, provider=PROVIDER,
        subs_id="501", language="en", timestamp=STAMP,
    ))
    source_db.commit()

    worker = _worker_proxy(monkeypatch, worker_ids=("501",))()
    subtitle, = worker.list_subtitles(Movie(str(event_path), "Event"), {Language("eng")})
    for owner in (1, 2):
        context = resolve_event_in_session(source_db, owner, owner)
        blacklist = search_pool._init_pool("sports", context=context).blacklist
        assert blacklist.is_valid(PROVIDER, subtitle) == (owner == 2)
        candidate = subtitles.bind_candidate(context, subtitle)
        if owner == 1:
            with pytest.raises(ValueError, match="blacklisted"):
                subtitles.validate_candidate(candidate, context, source_db)
        else:
            subtitles.validate_candidate(candidate, context, source_db)
