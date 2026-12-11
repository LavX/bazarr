# coding=utf-8

import os
import shutil
import pytest
from unittest.mock import patch
from types import SimpleNamespace

from subtitles.tools.combine.main import (
    CombineResult,
    _post_write,
    _profile_for,
    try_combine_for_video,
)
from subtitles.tools.combine.rules import SourcePaths


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "combine")


@pytest.fixture
def tmp_video(tmp_path):
    video = tmp_path / "Movie.mkv"
    video.write_text("")
    return str(video)


def make_sources(tmp_path, primary_src, secondary_src):
    p = tmp_path / "primary.srt"
    s = tmp_path / "secondary.srt"
    shutil.copy(os.path.join(FIXTURES, primary_src), p)
    shutil.copy(os.path.join(FIXTURES, secondary_src), s)
    return SourcePaths(primary=str(p), secondaries=[str(s)])


class TestTryCombine:
    @patch("subtitles.tools.combine.main.get_combine_rule")
    @patch("subtitles.tools.combine.main.resolve_source_paths")
    @patch("subtitles.tools.combine.main.compose_combined_filename")
    @patch("subtitles.tools.combine.main._post_write")
    def test_builds_when_sources_present(
        self,
        mock_post_write,
        mock_filename,
        mock_resolve,
        mock_rule,
        tmp_video,
        tmp_path,
    ):
        mock_rule.return_value = {"languages": ["en", "hu"], "format": "srt"}
        mock_resolve.return_value = make_sources(
            tmp_path, "en_hu_sibling_en.srt", "en_hu_sibling_hu.srt"
        )
        out_path = str(tmp_path / "Movie.en.combined-hu.srt")
        mock_filename.return_value = out_path

        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
            languages=["en", "hu"],
            format="srt",
        )
        assert isinstance(result, CombineResult)
        assert result.status == "built"
        assert result.path == out_path
        assert os.path.exists(out_path)
        mock_post_write.assert_called_once()

    @patch("subtitles.tools.combine.main.get_combine_rule")
    @patch("subtitles.tools.combine.main.resolve_source_paths")
    @patch("subtitles.tools.combine.main.compose_combined_filename")
    @patch("subtitles.tools.combine.main._post_write")
    def test_removes_stale_other_format_sibling(
        self,
        mock_post_write,
        mock_filename,
        mock_resolve,
        mock_rule,
        tmp_video,
        tmp_path,
    ):
        # A combined output is one logical subtitle. Building the .srt must drop
        # a leftover .ass for the same combined language so it is not indexed
        # twice and the editor never loads the positioned ASS as overlaps.
        mock_rule.return_value = {"languages": ["en", "hu"], "format": "srt"}
        mock_resolve.return_value = make_sources(
            tmp_path, "en_hu_sibling_en.srt", "en_hu_sibling_hu.srt"
        )
        out_path = str(tmp_path / "Movie.en.combined-hu.srt")
        stale_ass = tmp_path / "Movie.en.combined-hu.ass"
        stale_ass.write_text("stale positioned ass")
        mock_filename.return_value = out_path

        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
            languages=["en", "hu"],
            format="srt",
        )
        assert result.status == "built"
        assert os.path.exists(out_path)
        assert not stale_ass.exists()

    @patch("subtitles.tools.combine.main.get_combine_rule")
    @patch("subtitles.tools.combine.main._profile_for")
    def test_skips_when_no_rule(self, mock_profile, mock_rule, tmp_video):
        mock_profile.return_value = {"items": []}
        mock_rule.return_value = None
        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
        )
        assert result.status == "skipped"
        assert result.reason == "no rule"

    def test_rejects_duplicate_adhoc_languages(self, tmp_video):
        # Ad-hoc override with a duplicate language must be rejected before
        # resolving sources or writing Movie.en.combined-en.srt.
        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
            languages=["en", "en"],
            format="srt",
        )
        assert result.status == "failed"
        assert "distinct" in result.error

    def test_rejects_too_many_adhoc_languages(self, tmp_video):
        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
            languages=["en", "hu", "de", "es"],
            format="srt",
        )
        assert result.status == "failed"

    def test_rejects_non_two_letter_adhoc_languages(self, tmp_video):
        # Defends compose_combined_filename against a crafted code reaching the
        # on-disk filename.
        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
            languages=["en", "../../etc/passwd"],
            format="srt",
        )
        assert result.status == "failed"
        assert "2-letter" in result.error

    @patch("subtitles.tools.combine.main.get_combine_rule")
    @patch("subtitles.tools.combine.main._profile_for")
    @patch("subtitles.tools.combine.main.resolve_source_paths")
    def test_skips_when_source_missing(
        self,
        mock_resolve,
        mock_profile,
        mock_rule,
        tmp_video,
    ):
        mock_profile.return_value = {"items": []}
        mock_rule.return_value = {"languages": ["en", "hu"], "format": "srt"}
        mock_resolve.return_value = None
        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
        )
        assert result.status == "skipped"
        assert "missing" in result.reason

    @patch("subtitles.tools.combine.main.get_combine_rule")
    @patch("subtitles.tools.combine.main._profile_for")
    @patch("subtitles.tools.combine.main.resolve_source_paths")
    @patch("subtitles.tools.combine.main.compose_combined_filename")
    @patch("subtitles.tools.combine.main.compose")
    def test_failed_compose_returns_failed(
        self,
        mock_compose,
        mock_filename,
        mock_resolve,
        mock_profile,
        mock_rule,
        tmp_video,
        tmp_path,
    ):
        mock_profile.return_value = {"items": []}
        mock_rule.return_value = {"languages": ["en", "hu"], "format": "srt"}
        mock_resolve.return_value = make_sources(
            tmp_path, "en_hu_sibling_en.srt", "en_hu_sibling_hu.srt"
        )
        mock_filename.return_value = str(tmp_path / "Movie.en.combined-hu.srt")
        mock_compose.side_effect = ValueError("bad SRT")

        result = try_combine_for_video(
            video_path=tmp_video,
            media_type="movies",
            radarr_id=42,
        )
        assert result.status == "failed"
        assert "bad SRT" in result.error


class TestPostWrite:
    @patch("subtitles.tools.combine.main._metadata_for")
    @patch("api.subtitles.subtitles.postprocess_subtitles")
    def test_maps_series_to_episode(self, mock_pp, mock_db):
        meta = SimpleNamespace(arr_instance_id=7)
        mock_db.return_value = meta
        _post_write(
            "/out.srt", "/video.mkv", "series", sonarr_episode_id=99, radarr_id=None
        )
        mock_pp.assert_called_once_with(
            "/out.srt", "/video.mkv", "episode", meta, 99, arr_instance_id=7
        )

    @patch("subtitles.tools.combine.main._metadata_for")
    @patch("api.subtitles.subtitles.postprocess_subtitles")
    def test_maps_movies_to_movie(self, mock_pp, mock_db):
        meta = SimpleNamespace(arr_instance_id=7)
        mock_db.return_value = meta
        _post_write(
            "/out.srt", "/video.mkv", "movies", sonarr_episode_id=None, radarr_id=42
        )
        mock_pp.assert_called_once_with(
            "/out.srt", "/video.mkv", "movie", meta, 42, arr_instance_id=7
        )

    @patch("subtitles.tools.combine.main._metadata_for")
    @patch("api.subtitles.subtitles.postprocess_subtitles")
    def test_maps_singular_movie_to_movie(self, mock_pp, mock_db):
        # The auto-combine path forwards process_subtitle's singular 'movie'.
        meta = SimpleNamespace(arr_instance_id=7)
        mock_db.return_value = meta
        _post_write(
            "/out.srt", "/video.mkv", "movie", sonarr_episode_id=None, radarr_id=42
        )
        mock_pp.assert_called_once_with(
            "/out.srt", "/video.mkv", "movie", meta, 42, arr_instance_id=7
        )


class TestProfileFor:
    @patch("app.database.get_profiles_list")
    @patch("subtitles.tools.combine.main._metadata_for")
    def test_singular_movie_resolves_via_radarr_id(self, mock_pid, mock_list):
        # Regression: the auto-combine path passes 'movie' (singular); it must
        # resolve the movie profile by radarr id, not fall through to the
        # episode/series branch (which has no ids and returns no rule).
        mock_pid.return_value = SimpleNamespace(profileId=7)
        mock_list.return_value = {"profileId": 7}
        result = _profile_for(
            "movie", sonarr_series_id=None, sonarr_episode_id=None, radarr_id=42
        )
        mock_pid.assert_called_once_with(None, "movie", None, 42, None)
        assert result == {"profileId": 7}

    @patch("app.database.get_profiles_list")
    @patch("subtitles.tools.combine.main._metadata_for")
    def test_plural_movies_resolves_via_radarr_id(self, mock_pid, mock_list):
        mock_pid.return_value = SimpleNamespace(profileId=7)
        mock_list.return_value = {"profileId": 7}
        _profile_for(
            "movies", sonarr_series_id=None, sonarr_episode_id=None, radarr_id=42
        )
        mock_pid.assert_called_once_with(None, "movies", None, 42, None)


class TestCustomLanguageRoundTrip:
    """A combined artifact built for a custom language must be rebuildable.

    The indexer stores such an artifact's language through CustomLanguage, so
    the DB row reads "zh-TW:combined-en" and the API hands the UI code2
    "zh-TW". Rebuild posts that value straight back, so the entry point has to
    accept it or every custom-language combined file is a dead end.
    """

    @patch("subtitles.tools.combine.main._post_write")
    def test_rebuild_accepts_the_code_the_api_hands_back(
        self,
        mock_post_write,
        tmp_path,
    ):
        video = tmp_path / "Movie.mkv"
        video.write_text("")
        shutil.copy(
            os.path.join(FIXTURES, "en_hu_sibling_en.srt"), tmp_path / "Movie.en.srt"
        )
        shutil.copy(
            os.path.join(FIXTURES, "en_hu_sibling_hu.srt"), tmp_path / "Movie.zh-TW.srt"
        )

        built = try_combine_for_video(
            video_path=str(video),
            media_type="movies",
            radarr_id=42,
            languages=["zt", "en"],
            format="srt",
        )
        assert built.status == "built", built.error
        assert os.path.basename(built.path) == "Movie.zt.combined-en.srt"

        from subtitles.indexer.utils import _get_lang_from_str
        from subtitles.tools.combine.naming import parse_combined_filename

        info = parse_combined_filename(built.path)
        indexed_code2 = str(_get_lang_from_str(info.primary))
        assert indexed_code2 == "zh-TW"

        rebuilt = try_combine_for_video(
            video_path=str(video),
            media_type="movies",
            radarr_id=42,
            languages=[indexed_code2] + info.secondaries,
            format="srt",
        )
        assert rebuilt.status == "built", rebuilt.error
        assert rebuilt.path == built.path

    @patch("subtitles.tools.combine.main._post_write")
    def test_normalized_codes_still_reject_duplicates(
        self,
        mock_post_write,
        tmp_path,
    ):
        # "zh-TW" and "zt" are the same language; asking for both must fail the
        # distinctness check rather than produce Movie.zt.combined-zt.srt.
        video = tmp_path / "Movie.mkv"
        video.write_text("")
        result = try_combine_for_video(
            video_path=str(video),
            media_type="movies",
            radarr_id=42,
            languages=["zh-TW", "zt"],
            format="srt",
        )
        assert result.status == "failed"
        assert "distinct" in result.error
