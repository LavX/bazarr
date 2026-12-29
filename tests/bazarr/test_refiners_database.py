from types import SimpleNamespace

from media_sources.context import SourceItemContext
from media_sources.refiner import refine_from_source
from subliminal import Episode, Movie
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
    assert video.alternative_series == ["Guessed series"]


def _movie_source(**overrides):
    fields = dict(
        item_id=1,
        kind="movie",
        source_id=1,
        library_id=1,
        path="/movies/Infernal.Affairs.2002.1080p.mkv",
        profile_id=1,
        title="无间道",
        year=2002,
        group_title=None,
        season=None,
        episode=None,
        event_date=None,
        imdb_id="tt0338564",
        tmdb_id="10775",
        tvdb_id=None,
        series_imdb_id=None,
        series_tvdb_id=None,
        publication_type="movie",
        identity_source="media_server",
        parsed_title="Infernal Affairs",
    )
    fields.update(overrides)
    return SourceItemContext(**fields)


def _episode_source(**overrides):
    fields = dict(
        item_id=2,
        kind="episode",
        source_id=1,
        library_id=1,
        path="/tv/Breaking Bad/Season 1/Breaking.Bad.S01E01.1080p.mkv",
        profile_id=1,
        title="试播集",
        year=2008,
        group_title="绝命毒师",
        season=1,
        episode=1,
        event_date=None,
        imdb_id=None,
        tmdb_id=None,
        tvdb_id=None,
        series_imdb_id="tt0903747",
        series_tvdb_id=81189,
        series_tmdb_id="1396",
        publication_type="episode",
        identity_source="media_server",
        parsed_title="Breaking Bad",
        group_parsed_title="Breaking Bad",
    )
    fields.update(overrides)
    return SourceItemContext(**fields)


def test_source_refiner_movie_preserves_parsed_and_guessed_alternative_titles(
    monkeypatch,
):
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    original_alts = ["Wu Jian Dao", "  ", "无间道", "infernal affairs"]
    video = Movie(
        "/movies/Mou.Gaan.Dou.2002.1080p.mkv",
        title="Mou Gaan Dou",
        year=2002,
    )
    video.alternative_titles = original_alts
    source = _movie_source(parsed_title="Infernal Affairs")

    refine_from_source(source.path, video, source)

    assert video.title == "无间道"
    assert video.alternative_titles == [
        "Wu Jian Dao",
        "infernal affairs",
        "Mou Gaan Dou",
    ]
    # Never mutates the original list in place.
    assert video.alternative_titles is not original_alts
    assert original_alts == ["Wu Jian Dao", "  ", "无间道", "infernal affairs"]


def test_source_refiner_movie_deduplicates_primary_and_punctuation_variants(
    monkeypatch,
):
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    video = Movie(
        "/movies/Dune.Part.Two.2024.1080p.mkv",
        title="Dune Part Two",
        year=2024,
    )
    source = _movie_source(
        path="/movies/Dune.Part.Two.2024.1080p.mkv",
        title="Dune: Part Two",
        year=2024,
        parsed_title="  Dune   Part Two ",
    )

    refine_from_source(source.path, video, source)

    assert video.title == "Dune: Part Two"
    assert video.alternative_titles == []


def test_source_refiner_sports_event_does_not_leak_parsed_title_into_alternatives(
    monkeypatch,
):
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    video = Movie(
        "/sports/Formula.1.2024-05-26.Monaco.Grand.Prix.Race.1080p.mkv",
        title="Formula 1 Monaco Grand Prix Race",
        year=2024,
    )
    source = _movie_source(
        kind="sports_event",
        publication_type="sports",
        path="/sports/Formula.1.2024-05-26.Monaco.Grand.Prix.Race.1080p.mkv",
        title="Monaco Grand Prix Race",
        parsed_title="Monaco Grand Prix",
        imdb_id=None,
        tmdb_id=None,
    )

    refine_from_source(source.path, video, source)

    assert video.title == "Monaco Grand Prix Race"
    assert video.alternative_titles == []


def test_source_refiner_episode_preserves_group_and_item_parsed_series(monkeypatch):
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    original_alts = ["Existing Alias", "绝命毒师"]
    video = Episode(
        "/tv/Attack on Titan/Season 1/Attack.on.Titan.S01E01.1080p.mkv",
        series="Attack on Titan",
        season=1,
        episodes=[1],
    )
    video.alternative_series = original_alts
    source = _episode_source(
        group_title="绝命毒师",
        group_parsed_title="Shingeki no Kyojin",
        parsed_title="  attack on titan ",
    )

    refine_from_source(source.path, video, source)

    assert video.series == "绝命毒师"
    assert video.alternative_series == [
        "Existing Alias",
        "Shingeki no Kyojin",
        "attack on titan",
    ]
    assert video.alternative_series is not original_alts
    assert original_alts == ["Existing Alias", "绝命毒师"]


def test_source_refiner_episode_handles_missing_group_parsed_title_or_group_title(
    monkeypatch,
):
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    video = Episode(
        "/tv/Breaking Bad/Season 1/Breaking.Bad.S01E01.1080p.mkv",
        series="Breaking Bad",
        season=1,
        episodes=[1],
    )
    source = _episode_source(group_parsed_title=None, parsed_title="Breaking Bad")

    refine_from_source(source.path, video, source)

    assert video.series == "绝命毒师"
    assert video.alternative_series == ["Breaking Bad"]

    no_group_video = Episode(
        "/tv/Show/S01E01.mkv",
        series="Original Series",
        season=1,
        episodes=[1],
    )
    no_group_source = _episode_source(
        group_title=None,
        group_parsed_title="Alias Series",
        parsed_title="Original Series",
    )
    refine_from_source(no_group_source.path, no_group_video, no_group_source)
    assert no_group_video.series == "Original Series"
    assert no_group_video.alternative_series == ["Alias Series"]
