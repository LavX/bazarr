from types import SimpleNamespace

from media_sources.context import SourceItemContext
from media_sources.refiner import refine_from_source
from subliminal import Episode
from subtitles.refiners import database as database_refiner


def _episode_row(**overrides):
    row = dict(
        seriesTitle="Yu-Gi-Oh!",
        season=1,
        episode=1,
        absoluteEpisode=None,
        episodeTitle="The Heart of the Cards",
        year="2000",
        tvdbId=None,
        alternativeTitles="[]",
        format=None,
        resolution=None,
        video_codec=None,
        audio_codec=None,
        imdbId=None,
        tmdbId=None,
        sonarrSeriesId=1,
        sonarrEpisodeId=2,
        arr_instance_id=None,
    )
    row.update(overrides)
    return SimpleNamespace(**row)


def test_database_refiner_allows_series_without_tvdb_id(monkeypatch):
    row = _episode_row(tvdbId=None)
    monkeypatch.setattr(
        database_refiner.database,
        "execute",
        lambda statement: SimpleNamespace(first=lambda: row),
    )
    monkeypatch.setattr(
        database_refiner.path_mappings, "path_replace_reverse", lambda path: path
    )
    video = Episode(
        "episode.mkv",
        series="Guessed series",
        season=1,
        episodes=[1],
        series_tvdb_id=123,
    )

    database_refiner.refine_from_db("episode.mkv", video)

    assert video.series == "Yu-Gi-Oh!"
    assert video.series_tvdb_id == 123


def test_database_refiner_allows_empty_tvdb_id(monkeypatch):
    row = _episode_row(tvdbId="")
    monkeypatch.setattr(
        database_refiner.database,
        "execute",
        lambda statement: SimpleNamespace(first=lambda: row),
    )
    monkeypatch.setattr(
        database_refiner.path_mappings, "path_replace_reverse", lambda path: path
    )
    video = Episode(
        "episode.mkv",
        series="Guessed series",
        season=1,
        episodes=[1],
        series_tvdb_id=456,
    )

    database_refiner.refine_from_db("episode.mkv", video)

    assert video.series_tvdb_id == 456


def test_database_refiner_sets_numeric_tvdb_id_when_present(monkeypatch):
    row = _episode_row(tvdbId="78901")
    monkeypatch.setattr(
        database_refiner.database,
        "execute",
        lambda statement: SimpleNamespace(first=lambda: row),
    )
    monkeypatch.setattr(
        database_refiner.path_mappings, "path_replace_reverse", lambda path: path
    )
    video = Episode(
        "episode.mkv",
        series="Guessed series",
        season=1,
        episodes=[1],
        series_tvdb_id=None,
    )

    database_refiner.refine_from_db("episode.mkv", video)

    assert video.series_tvdb_id == 78901


def test_standalone_source_refiner_allows_missing_series_tvdb_id(monkeypatch):
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    source = SourceItemContext(
        item_id=10,
        kind="episode",
        source_id=1,
        library_id=1,
        path="/media/episode.mkv",
        profile_id=1,
        title="The Heart of the Cards",
        year=2000,
        group_title="Yu-Gi-Oh!",
        season=1,
        episode=1,
        event_date=None,
        imdb_id=None,
        tmdb_id=None,
        tvdb_id=None,
        series_imdb_id=None,
        series_tvdb_id=None,
        publication_type="episode",
        identity_source="filename",
    )
    video = Episode(
        "/media/episode.mkv",
        series="Guessed series",
        season=1,
        episodes=[1],
        series_tvdb_id=321,
    )

    refine_from_source("/media/episode.mkv", video, source)

    assert video.series == "Yu-Gi-Oh!"
    assert video.series_tvdb_id == 321
