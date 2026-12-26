# coding=utf-8

"""Unit tests for the episode combine REST endpoint.

Pattern matches test_editor_api.py: patch sys.modules before import, then call
resource methods directly on instantiated objects. No Flask test client needed.
"""

import sys
from unittest.mock import MagicMock, patch

from flask_restx.reqparse import Argument

# Snapshot sys.modules so we can fully restore it after importing the module
# under test, preventing mock/transitive-import leakage into later test files.
from tests.bazarr import _module_isolation

_SYS_BEFORE = dict(sys.modules)


# ---------------------------------------------------------------------------
# Patch heavy dependencies before importing the module under test.
# Same approach as test_editor_api.py.
# ---------------------------------------------------------------------------


def _passthrough_decorator(*args, **kwargs):
    def wrap(target):
        return target

    return wrap


class _FakeNamespace:
    def __init__(self, *args, **kwargs):
        pass

    def route(self, *args, **kwargs):
        return _passthrough_decorator()

    def doc(self, *args, **kwargs):
        return _passthrough_decorator()

    def response(self, *args, **kwargs):
        return _passthrough_decorator()

    def __getattr__(self, name):
        return MagicMock()


class _FakeResource:
    pass


class _FakeField:
    """Stands in for the field classes the API modules subclass.

    A class statement on a MagicMock base makes a mock that answers one call
    and then raises StopIteration, so the jobs model's second NullableRaw() broke
    the import.
    """

    def __init__(self, *args, **kwargs):
        pass


_fake_flask_restx = MagicMock()
_fake_flask_restx.Namespace = _FakeNamespace
_fake_flask_restx.Resource = _FakeResource
_fake_flask_restx.fields = MagicMock(
    Raw=_FakeField, Integer=_FakeField, String=_FakeField
)
_fake_flask_restx.reqparse = MagicMock(Argument=Argument)

_api_utils_mock = MagicMock()
_api_utils_mock.authenticate = lambda fn: fn

_patches = {
    "flask_restx": _fake_flask_restx,
    "app.get_args": MagicMock(args=MagicMock(config_dir="/tmp/bazarr_test")),
    "app.config": MagicMock(),
    "app.database": MagicMock(),
    "app.event_handler": MagicMock(),
    "app.get_providers": MagicMock(),
    # A real class: the translator service error subclasses JobFailed at import.
    "app.jobs_queue": MagicMock(JobFailed=type("JobFailed", (Exception,), {})),
    "app.scheduler": MagicMock(),
    "app.signalr_client": MagicMock(),
    "utilities.path_mappings": MagicMock(),
    "utilities.binaries": MagicMock(),
    "api.utils": _api_utils_mock,
    "subliminal_patch": MagicMock(),
    "subliminal_patch.core": MagicMock(SUBTITLE_EXTENSIONS=[".srt", ".ass"]),
    "subliminal_patch.core_persistent": MagicMock(),
    "subliminal_patch.exceptions": MagicMock(),
    "subliminal_patch.extensions": MagicMock(),
    "subliminal_patch.score": MagicMock(MAX_SCORES={"movie": 100, "episode": 100}),
    "subliminal_patch.subtitle": MagicMock(),
    "subtitles.indexer.movies": MagicMock(),
    "subtitles.indexer.series": MagicMock(),
    "subtitles.manual": MagicMock(),
    "subtitles.upload": MagicMock(),
    "subtitles.mass_download.series": MagicMock(),
    "subtitles.upgrade": MagicMock(),
    "subtitles.download": MagicMock(),
    "subtitles.tools.delete": MagicMock(),
    "subtitles.tools.combine.main": MagicMock(),
    "init": MagicMock(startTime=0),
    "flask": MagicMock(),
    "werkzeug.datastructures": MagicMock(),
}

_preexisting = {k: sys.modules.get(k) for k in _patches}
for _mod, _obj in _patches.items():
    # Force-install (not setdefault) so that even when an earlier test loaded
    # the real api.utils etc., the mock replaces them at the critical moment
    # the module under test imports its decorators.
    sys.modules[_mod] = _obj

_module_isolation.ensure_package_stub("api", "bazarr", "api")
_module_isolation.ensure_package_stub("api.episodes", "bazarr", "api", "episodes")

# Drop any cached api.episodes.episodes_subtitles so the re-import below
# resolves `authenticate` against the mocked api.utils, not the real one
# loaded eagerly via api/__init__.py during an earlier test.
sys.modules.pop("api.episodes.episodes_subtitles", None)

import api.episodes.episodes_subtitles as episodes_subtitles_module  # noqa: E402

# Fully restore sys.modules to its pre-import state: drop everything this module
# added (mocks + transitive imports) and put back any originals we replaced.
_module_isolation.restore(_SYS_BEFORE)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_result(status, path="", alignment="", reason="", error=""):
    return type(
        "CombineResult",
        (),
        {
            "status": status,
            "path": path,
            "alignment": alignment,
            "reason": reason,
            "error": error,
        },
    )()


def _make_db_row(path="/series/Show/S01E01.mkv", sonarr_series_id=7):
    return type(
        "Row",
        (),
        {"path": path, "sonarrSeriesId": sonarr_series_id, "arr_instance_id": 7},
    )()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestEpisodesSubtitlesCombinePost:
    def _make_request(self, payload):
        mock_request = MagicMock()
        mock_request.get_json.return_value = payload
        mock_request.args.get.return_value = None
        return mock_request

    def test_post_combine_uses_profile_rule(self):
        """Empty payload: languages and format should both be None (profile-driven)."""
        resource = episodes_subtitles_module.EpisodesSubtitlesCombine()

        mock_db_result = MagicMock()
        mock_db_result.first.return_value = _make_db_row()

        with (
            patch.object(episodes_subtitles_module, "database") as mock_db,
            patch.object(episodes_subtitles_module, "path_mappings") as mock_pm,
            patch.object(
                episodes_subtitles_module, "try_combine_for_video"
            ) as mock_combine,
            patch.object(episodes_subtitles_module, "request", self._make_request({})),
        ):
            mock_db.execute.return_value = mock_db_result
            mock_pm.path_replace_instance.return_value = (
                "/mapped/series/Show/S01E01.mkv"
            )
            mock_combine.return_value = _make_result(
                status="built",
                path="/series/Show/S01E01.en.combined-hu.srt",
                alignment="ok",
            )

            body, status_code = resource.post(episode_id=99)

        assert status_code == 200
        assert body["status"] == "built"
        assert body["path"].endswith("combined-hu.srt")
        mock_combine.assert_called_once()
        kwargs = mock_combine.call_args.kwargs
        assert kwargs["languages"] is None
        assert kwargs["format"] is None
        assert kwargs["media_type"] == "series"
        assert kwargs["sonarr_series_id"] == 7
        assert kwargs["sonarr_episode_id"] == 99
        assert kwargs["radarr_id"] is None

    def test_post_combine_with_explicit_languages(self):
        """Explicit languages and format are forwarded to try_combine_for_video."""
        resource = episodes_subtitles_module.EpisodesSubtitlesCombine()

        mock_db_result = MagicMock()
        mock_db_result.first.return_value = _make_db_row()

        payload = {"languages": ["de", "es", "zh"], "format": "ass"}

        with (
            patch.object(episodes_subtitles_module, "database") as mock_db,
            patch.object(episodes_subtitles_module, "path_mappings") as mock_pm,
            patch.object(
                episodes_subtitles_module, "try_combine_for_video"
            ) as mock_combine,
            patch.object(
                episodes_subtitles_module, "request", self._make_request(payload)
            ),
        ):
            mock_db.execute.return_value = mock_db_result
            mock_pm.path_replace_instance.return_value = (
                "/mapped/series/Show/S01E01.mkv"
            )
            mock_combine.return_value = _make_result(
                status="built",
                path="/x.srt",
                alignment="ok",
            )

            body, status_code = resource.post(episode_id=99)

        assert status_code == 200
        kwargs = mock_combine.call_args.kwargs
        assert kwargs["languages"] == ["de", "es", "zh"]
        assert kwargs["format"] == "ass"
        assert kwargs["media_type"] == "series"
        assert kwargs["sonarr_series_id"] == 7
        assert kwargs["sonarr_episode_id"] == 99
        assert kwargs["radarr_id"] is None

    def test_post_combine_skipped(self):
        """A skipped result (no rule matching) returns HTTP 200 with status=skipped."""
        resource = episodes_subtitles_module.EpisodesSubtitlesCombine()

        mock_db_result = MagicMock()
        mock_db_result.first.return_value = _make_db_row()

        with (
            patch.object(episodes_subtitles_module, "database") as mock_db,
            patch.object(episodes_subtitles_module, "path_mappings") as mock_pm,
            patch.object(
                episodes_subtitles_module, "try_combine_for_video"
            ) as mock_combine,
            patch.object(episodes_subtitles_module, "request", self._make_request({})),
        ):
            mock_db.execute.return_value = mock_db_result
            mock_pm.path_replace_instance.return_value = (
                "/mapped/series/Show/S01E01.mkv"
            )
            mock_combine.return_value = _make_result(
                status="skipped",
                reason="no rule",
            )

            body, status_code = resource.post(episode_id=99)

        assert status_code == 200
        assert body["status"] == "skipped"
        assert "no rule" in body["reason"]

    def test_post_combine_failed(self):
        """A failed result returns HTTP 500."""
        resource = episodes_subtitles_module.EpisodesSubtitlesCombine()

        mock_db_result = MagicMock()
        mock_db_result.first.return_value = _make_db_row()

        with (
            patch.object(episodes_subtitles_module, "database") as mock_db,
            patch.object(episodes_subtitles_module, "path_mappings") as mock_pm,
            patch.object(
                episodes_subtitles_module, "try_combine_for_video"
            ) as mock_combine,
            patch.object(episodes_subtitles_module, "request", self._make_request({})),
        ):
            mock_db.execute.return_value = mock_db_result
            mock_pm.path_replace_instance.return_value = (
                "/mapped/series/Show/S01E01.mkv"
            )
            mock_combine.return_value = _make_result(
                status="failed",
                error="malformed SRT",
            )

            body, status_code = resource.post(episode_id=99)

        assert status_code == 500
        assert "malformed SRT" in body["error"]

    def test_post_combine_episode_not_found(self):
        """Missing episode in DB returns HTTP 404."""
        resource = episodes_subtitles_module.EpisodesSubtitlesCombine()

        mock_db_result = MagicMock()
        mock_db_result.first.return_value = None

        with (
            patch.object(episodes_subtitles_module, "database") as mock_db,
            patch.object(episodes_subtitles_module, "request", self._make_request({})),
        ):
            mock_db.execute.return_value = mock_db_result

            body, status_code = resource.post(episode_id=999)

        assert status_code == 404
