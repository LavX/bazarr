from types import SimpleNamespace

from guessit import guessit
from media_sources.context import SourceItemContext
from subliminal import Movie
from subliminal_patch.score import compute_score
from subliminal_patch.subtitle import Subtitle, guess_matches
from subtitles import utils as subtitle_utils
from subzero.language import Language


def _dry_run_parse_video(monkeypatch):
    """Route the real ``parse_video`` through dry-run so tests do not need media files on disk."""
    real_parse_video = subtitle_utils.parse_video

    def parse_video(path, **kwargs):
        return real_parse_video(path, **{**kwargs, "dry_run": True})

    monkeypatch.setattr(subtitle_utils, "parse_video", parse_video)
    monkeypatch.setattr(subtitle_utils, "registered_refiners", {})
    monkeypatch.setattr(subtitle_utils.settings.general, "skip_hashing", True)


def test_get_video_episode_scene_name_overrides_original_series(monkeypatch):
    _dry_run_parse_video(monkeypatch)
    path = (
        "/tv/The Rainmaker (2025) {imdb-tt6151526}/Season 2/"
        "The Rainmaker (2025) - S02E01 - Dear Uncle Rudy [AMZN WEBDL-1080p][EAC3 5.1][h264].mkv"
    )
    scene_name = (
        "The.Rainmaker.S02E01.Dear.Uncle.Rudy.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB"
    )

    video = subtitle_utils.get_video(
        path, "The Rainmaker", scene_name, media_type="series"
    )

    assert video.year == 2025
    assert video.original_series is True
    assert video.release_group == "playWEB"

    release = (
        "The.Rainmaker.S02E01.Dear.Uncle.Rudy.1080p.AMZN.WEB-DL.DD.5.1.H.264-playWEB"
    )
    matches = guess_matches(video, guessit(release, {"type": "episode"}))
    assert "year" in matches
    subtitle = Subtitle(Language("eng"))
    score, _ = compute_score(matches, subtitle, video, hearing_impaired=False)
    assert score == 359


def test_get_source_video_episode_scene_name_overrides_original_series(monkeypatch):
    _dry_run_parse_video(monkeypatch)
    monkeypatch.setattr(
        subtitle_utils,
        "registered_refiners",
        {"anidb": lambda path, video: None, "anilist": lambda path, video: None},
    )
    monkeypatch.setattr("media_sources.refiner.local_stat", lambda path: None)
    path = (
        "/tv/The Rainmaker (2025)/Season 2/"
        "The Rainmaker (2025) - S02E01 - Dear Uncle Rudy [AMZN WEBDL-1080p][EAC3 5.1][h264].mkv"
    )
    scene_name = (
        "The.Rainmaker.S02E01.Dear.Uncle.Rudy.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB"
    )
    source = SourceItemContext(
        item_id=10,
        kind="episode",
        source_id=1,
        library_id=1,
        path=path,
        profile_id=1,
        title="Dear Uncle Rudy",
        year=2025,
        group_title="The Rainmaker",
        season=2,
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

    video = subtitle_utils.get_video(
        path, "The Rainmaker", scene_name, media_type="series", source=source
    )

    assert video.year == 2025
    assert video.original_series is True
    assert video.release_group == "playWEB"


def test_get_video_movie_keeps_original_series_from_path(monkeypatch):
    _dry_run_parse_video(monkeypatch)
    path = (
        "/movies/The Movie (2010) {imdb-tt1234567}/The.Movie.2010.1080p.BluRay-GRP.mkv"
    )

    video = subtitle_utils.get_video(
        path, "The Movie", "The.Movie.1080p.BluRay-GRP", media_type="movie"
    )

    assert not hasattr(video, "original_series")
    assert video.year == 2010


def test_sync_original_series_skips_movies_and_missing_inputs():
    movie = Movie("The.Movie.2010", "The Movie", year=2010)
    movie.original_series = False
    scene = SimpleNamespace(original_series=True)

    assert (
        subtitle_utils.sync_original_series_from_scenename(
            movie, scene, "movie"
        ).original_series
        is False
    )
    assert (
        subtitle_utils.sync_original_series_from_scenename(None, scene, "series")
        is None
    )

    episode = SimpleNamespace(original_series=False)
    subtitle_utils.sync_original_series_from_scenename(
        episode, SimpleNamespace(), "series"
    )
    assert episode.original_series is False

    subtitle_utils.sync_original_series_from_scenename(episode, scene, "series")
    assert episode.original_series is True
