# coding=utf-8
"""Security hardening tests for indexed subtitles, Zip Slip, auth/API keys, filesystem URLs, and backups."""

import hashlib
import json
import logging
import os
import stat
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from dynaconf.validator import ValidationError
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import check_update, database as app_database
from app.database import (
    Base,
    TableArrInstances,
    TableEpisodes,
    TableMediaSourceLibraries,
    TableMediaSources,
    TableMovies,
    TableShows,
    TableSourceItems,
    TableSportsEvents,
    TableSportsLeagues,
    is_indexed_subtitle_path,
)
from utilities import backup, helper
from utilities.path_mappings import path_mappings
from utilities.security_guards import api_key_matches


SRT_CONTENT = "1\n00:00:01,000 --> 00:00:02,500\nHello world\n"


@pytest.fixture
def mem_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    monkeypatch.setattr(app_database, "database", session)
    yield session
    session.close()
    engine.dispose()


# ---------------------------------------------------------------------------
# Indexed subtitle path lookup across episodes, movies, sports, media_sources
# ---------------------------------------------------------------------------


def test_is_indexed_subtitle_path_supports_multi_instance_episodes_movies_sports_and_sources(
    mem_db, monkeypatch, tmp_path
):
    ep_dir = tmp_path / "sonarr2"
    mv_dir = tmp_path / "radarr2"
    sp_dir = tmp_path / "sportarr1"
    src_dir = tmp_path / "sources"
    for d in (ep_dir, mv_dir, sp_dir, src_dir):
        d.mkdir()

    ep_sub = ep_dir / "ep.en.srt"
    mv_sub = mv_dir / "movie.en.srt"
    sp_sub = sp_dir / "race.en.srt"
    src_sub = src_dir / "local.en.srt"
    unindexed_sub = ep_dir / "unindexed.en.srt"
    for f in (ep_sub, mv_sub, sp_sub, src_sub, unindexed_sub):
        f.write_text(SRT_CONTENT, encoding="utf-8")

    # Per-instance path mappings
    mem_db.add_all(
        [
            TableArrInstances(
                id=10,
                kind="sonarr",
                stable_key="sonarr-10",
                name="Sonarr 2",
                port=8989,
                enabled=1,
                path_mappings=json.dumps([["/remote-tv", str(ep_dir)]]),
            ),
            TableArrInstances(
                id=20,
                kind="radarr",
                stable_key="radarr-20",
                name="Radarr 2",
                port=7878,
                enabled=1,
                path_mappings=json.dumps([["/remote-movies", str(mv_dir)]]),
            ),
            TableArrInstances(
                id=30,
                kind="sportarr",
                stable_key="sportarr-30",
                name="Sportarr 1",
                port=8686,
                enabled=1,
                path_mappings=json.dumps([["/remote-sports", str(sp_dir)]]),
            ),
            TableArrInstances(
                id=31,
                kind="sportarr",
                stable_key="sportarr-31",
                name="Disabled Sportarr",
                port=8687,
                enabled=0,
                path_mappings=json.dumps([["/remote-disabled", str(sp_dir)]]),
            ),
        ]
    )
    mem_db.flush()

    show = TableShows(
        id=1,
        arr_instance_id=10,
        sonarrSeriesId=1,
        title="Show",
        path="/remote-tv",
    )
    mem_db.add(show)
    mem_db.flush()

    mem_db.add(
        TableEpisodes(
            id=1,
            arr_instance_id=10,
            series_id=1,
            sonarrSeriesId=1,
            sonarrEpisodeId=100,
            season=1,
            episode=1,
            title="Pilot",
            path="/remote-tv/ep.mkv",
            subtitles=repr([["en", "/remote-tv/ep.en.srt", 1]]),
        )
    )
    mem_db.add(
        TableMovies(
            id=1,
            arr_instance_id=20,
            radarrId=200,
            tmdbId="200",
            title="Movie",
            path="/remote-movies/movie.mkv",
            subtitles=repr([["en", "/remote-movies/movie.en.srt", 1]]),
        )
    )
    mem_db.add(
        TableSportsLeagues(
            id=1,
            arr_instance_id=30,
            sportarrLeagueId=1,
            title="League",
            path="/remote-sports",
        )
    )
    mem_db.add(
        TableSportsLeagues(
            id=2,
            arr_instance_id=31,
            sportarrLeagueId=2,
            title="Disabled League",
            path="/remote-disabled",
        )
    )
    mem_db.flush()
    mem_db.add(
        TableSportsEvents(
            id=1,
            arr_instance_id=30,
            league_id=1,
            sportarrEventId=300,
            file_id=1,
            title="Race",
            path="/remote-sports/race.mkv",
            subtitles=repr([["en", "/remote-sports/race.en.srt", 1]]),
        )
    )
    mem_db.add(
        TableSportsEvents(
            id=2,
            arr_instance_id=31,
            league_id=2,
            sportarrEventId=301,
            file_id=2,
            title="Disabled Race",
            path="/remote-disabled/disabled.mkv",
            subtitles=repr([["en", "/remote-disabled/disabled.en.srt", 1]]),
        )
    )
    mem_db.add(TableMediaSources(id=1, kind="folder", name="Local"))
    mem_db.flush()
    mem_db.add(
        TableMediaSourceLibraries(
            id=1,
            source_id=1,
            name="Movies",
            content_kind="movie",
            locator=str(src_dir),
        )
    )
    mem_db.flush()
    mem_db.add(
        TableSourceItems(
            id=1,
            source_id=1,
            library_id=1,
            kind="movie",
            path=str(src_dir / "local.mkv"),
            title="Local Film",
            sort_title="local film",
            identity_source="filename",
            identity_state="parsed",
            subtitles=repr([("en", str(src_sub))]),
        )
    )
    mem_db.commit()

    monkeypatch.setattr(path_mappings, "path_mapping_series", [])
    monkeypatch.setattr(path_mappings, "path_mapping_movies", [])

    assert is_indexed_subtitle_path(str(ep_sub), session=mem_db) is True
    assert is_indexed_subtitle_path(str(mv_sub), session=mem_db) is True
    assert is_indexed_subtitle_path(str(sp_sub), session=mem_db) is True
    assert is_indexed_subtitle_path(str(src_sub), session=mem_db) is True
    assert is_indexed_subtitle_path(str(unindexed_sub), session=mem_db) is False
    assert (
        is_indexed_subtitle_path(str(sp_dir / "disabled.en.srt"), session=mem_db)
        is False
    )
    # Path traversal and symlink escapes must be rejected
    assert (
        is_indexed_subtitle_path(
            str(ep_dir / ".." / "sonarr2" / "unindexed.en.srt"), session=mem_db
        )
        is False
    )
    escape_link = ep_dir / "escape.en.srt"
    escape_link.symlink_to(unindexed_sub)
    assert is_indexed_subtitle_path(str(escape_link), session=mem_db) is False


def test_is_indexed_subtitle_path_handles_escaped_unicode_filenames(
    mem_db, monkeypatch, tmp_path
):
    from app.database import _can_prefilter_basename, is_indexed_subtitle_path
    from utilities.path_mappings import path_mappings

    nbsp_sub = tmp_path / "Show\xa0Title.en.srt"
    zwsp_sub = tmp_path / "Show\u200bTitle.en.srt"
    nbsp_sub.write_text(SRT_CONTENT, encoding="utf-8")
    zwsp_sub.write_text(SRT_CONTENT, encoding="utf-8")

    assert _can_prefilter_basename(nbsp_sub.name) is False
    assert _can_prefilter_basename(zwsp_sub.name) is False
    assert _can_prefilter_basename("Plain.en.srt") is True

    mem_db.add(
        TableMovies(
            id=99,
            radarrId=99,
            tmdbId="99",
            path=str(tmp_path / "Show.mkv"),
            title="Unicode Test",
            subtitles=str([["en", str(nbsp_sub)], ["en", str(zwsp_sub)]]),
        )
    )
    mem_db.commit()

    monkeypatch.setattr(path_mappings, "path_mapping_series", [])
    monkeypatch.setattr(path_mappings, "path_mapping_movies", [])

    assert is_indexed_subtitle_path(str(nbsp_sub), session=mem_db) is True
    assert is_indexed_subtitle_path(str(zwsp_sub), session=mem_db) is True


def test_subtitles_contents_enforces_indexed_membership_and_rejects_txt(
    mem_db, monkeypatch, tmp_path
):
    from api.subtitles import subtitles_contents as contents_mod

    indexed_srt = tmp_path / "show.en.srt"
    unindexed_srt = tmp_path / "unindexed.srt"
    txt_file = tmp_path / "notes.txt"
    indexed_srt.write_text(SRT_CONTENT, encoding="utf-8")
    unindexed_srt.write_text(SRT_CONTENT, encoding="utf-8")
    txt_file.write_text(SRT_CONTENT, encoding="utf-8")

    show = TableShows(
        id=1, arr_instance_id=None, sonarrSeriesId=1, title="S", path="/tv"
    )
    mem_db.add(show)
    mem_db.flush()
    mem_db.add(
        TableEpisodes(
            id=1,
            arr_instance_id=None,
            series_id=1,
            sonarrSeriesId=1,
            sonarrEpisodeId=1,
            season=1,
            episode=1,
            title="Ep",
            path="/tv/show.mkv",
            subtitles=repr([["en", "/tv/show.en.srt", 1]]),
        )
    )
    mem_db.commit()

    monkeypatch.setattr(path_mappings, "path_mapping_series", [["/tv", str(tmp_path)]])
    monkeypatch.setattr(path_mappings, "path_mapping_movies", [])

    app = Flask(__name__)

    def call_contents(path_arg):
        with app.test_request_context(
            "/api/subtitles/contents", query_string={"subtitlePath": path_arg}
        ):
            return contents_mod.SubtitleNameContents.get.__wrapped__(
                contents_mod.SubtitleNameContents()
            )

    # Indexed SRT succeeds
    resp = call_contents(str(indexed_srt))
    assert isinstance(resp, dict)
    assert resp["data"][0]["content"] == "Hello world"

    # Unindexed SRT rejected with 404
    body, status = call_contents(str(unindexed_srt))
    assert status == 404
    assert "not indexed" in body.lower()

    # .txt rejected with 400
    _body, status = call_contents(str(txt_file))
    assert status == 400


def test_patch_subtitles_rejects_unknown_media_type_and_unindexed_paths_and_refs(
    mem_db, monkeypatch, tmp_path
):
    from api.subtitles import subtitles as endpoint

    video = tmp_path / "ep.mkv"
    indexed_sub = tmp_path / "ep.en.srt"
    indexed_ref = tmp_path / "ep.fr.srt"
    unindexed_sub = tmp_path / "rogue.en.srt"
    for f in (video, indexed_sub, indexed_ref, unindexed_sub):
        f.write_text(SRT_CONTENT, encoding="utf-8")

    show = TableShows(
        id=1, arr_instance_id=1, sonarrSeriesId=1, title="Show", path=str(tmp_path)
    )
    mem_db.add(show)
    mem_db.flush()
    mem_db.add(
        TableEpisodes(
            id=1,
            arr_instance_id=1,
            series_id=1,
            sonarrSeriesId=1,
            sonarrEpisodeId=55,
            season=1,
            episode=1,
            title="Ep",
            path=str(video),
            subtitles=repr([["en", str(indexed_sub), 1], ["fr", str(indexed_ref), 1]]),
        )
    )
    mem_db.commit()

    monkeypatch.setattr(endpoint, "database", mem_db)
    monkeypatch.setattr(
        endpoint.path_mappings, "path_replace_instance", lambda path, *a: path
    )
    monkeypatch.setattr(
        endpoint.path_mappings, "path_replace_reverse_instance", lambda path, *a: path
    )
    sync_calls = []
    monkeypatch.setattr(
        endpoint, "sync_subtitles", lambda **kwargs: sync_calls.append(kwargs) or 42
    )

    app = Flask(__name__)

    def call_patch(**params):
        with app.test_request_context(
            "/api/subtitles", method="PATCH", query_string=params
        ):
            return endpoint.Subtitles.patch.__wrapped__(endpoint.Subtitles())

    # Unknown media_type returns 400 instead of falling through to movie branch
    body, status = call_patch(
        action="sync",
        type="bogus",
        id=55,
        language="en",
        path=str(indexed_sub),
    )
    assert status == 400
    assert "Unknown media type" in body

    # Unindexed subtitles_path returns 404
    body, status = call_patch(
        action="sync",
        type="episode",
        id=55,
        arr_instance_id=1,
        language="en",
        path=str(unindexed_sub),
    )
    assert status == 404

    # Unindexed sync reference returns 404
    body, status = call_patch(
        action="sync",
        type="episode",
        id=55,
        arr_instance_id=1,
        language="en",
        path=str(indexed_sub),
        reference=str(unindexed_sub),
    )
    assert status == 404
    assert "Reference" in body

    # Valid sync references: a:0, s:1, video path, and another indexed subtitle
    for valid_ref in ("a:0", "s:1", str(video), str(indexed_ref)):
        resp, status = call_patch(
            action="sync",
            type="episode",
            id=55,
            arr_instance_id=1,
            language="en",
            path=str(indexed_sub),
            reference=valid_ref,
        )
        assert status == 202
        assert resp == {"job_id": 42}
    assert len(sync_calls) == 4


def test_patch_embedded_sync_validates_reference(mem_db, monkeypatch, tmp_path):
    from api.subtitles import subtitles as endpoint
    from subtitles.tools import embedded_extract

    video = tmp_path / "movie.mkv"
    video.write_bytes(b"")
    unindexed = tmp_path / "secret.srt"
    unindexed.write_text(SRT_CONTENT, encoding="utf-8")

    fake_track = SimpleNamespace(
        video_path=str(video),
        arr_instance_id=1,
        title="Movie",
        label="en",
    )
    monkeypatch.setattr(endpoint, "database", mem_db)
    monkeypatch.setattr(embedded_extract, "resolve_track", lambda *a, **k: fake_track)
    monkeypatch.setattr(embedded_extract, "taken_output", lambda *a, **k: None)
    monkeypatch.setattr(
        embedded_extract,
        "output_paths",
        lambda *a, **k: [str(tmp_path / "movie.en.srt")],
    )
    monkeypatch.setattr(
        embedded_extract, "run_tool_on_embedded_track", lambda *a, **k: 77
    )
    monkeypatch.setattr(endpoint, "alpha3_from_alpha2", lambda c: "eng")

    app = Flask(__name__)

    def call_embedded_sync(ref):
        with app.test_request_context(
            "/api/subtitles",
            method="PATCH",
            query_string={
                "action": "sync",
                "type": "movie",
                "id": 10,
                "language": "en",
                "path": "",
                "reference": ref,
            },
        ):
            return endpoint.Subtitles.patch.__wrapped__(endpoint.Subtitles())

    body, status = call_embedded_sync(str(unindexed))
    assert status == 404
    assert "Reference" in body

    body, status = call_embedded_sync("s:0")
    assert status == 202
    assert body["job_id"] == 77


# ---------------------------------------------------------------------------
# Zip Slip guard in apply_update()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_entry",
    [
        "release/../../evil.py",
        "release/../../../etc/cron.d/pwn",
        "release/..\\evil.py",
        "/etc/evil.py",
        "C:evil.py",
    ],
)
def test_check_release_archive_paths_rejects_zip_slip(tmp_path, bad_entry):
    bazarr_dir = tmp_path / "bazarr"
    bazarr_dir.mkdir()
    root = "release/" if bad_entry.startswith("release/") else ""
    with pytest.raises(ValueError, match="Unsafe path in release archive"):
        check_update.check_release_archive_paths([bad_entry], root, str(bazarr_dir))


def test_apply_update_rejects_zip_slip_before_deleting_build_dir(monkeypatch, tmp_path):
    install_dir = tmp_path / "install"
    build_dir = install_dir / "frontend" / "build"
    build_dir.mkdir(parents=True)
    marker = build_dir / "index.html"
    marker.write_text("existing-ui", encoding="utf-8")

    config_dir = tmp_path / "config"
    update_dir = config_dir / "update"
    update_dir.mkdir(parents=True)
    zip_path = update_dir / "bazarr.zip"
    with ZipFile(zip_path, "w") as zf:
        zf.writestr("bazarr/", "")
        zf.writestr("bazarr/bazarr/app.py", "ok")
        zf.writestr("bazarr/../../escaped.txt", "pwned")

    fake_module_file = install_dir / "bazarr" / "app" / "check_update.py"
    monkeypatch.setattr(check_update, "__file__", str(fake_module_file))
    monkeypatch.setattr(
        check_update, "args", SimpleNamespace(config_dir=str(config_dir))
    )

    check_update.apply_update()

    # Build directory must NOT have been deleted and escaped file must NOT exist
    assert marker.read_text(encoding="utf-8") == "existing-ui"
    assert not (tmp_path / "escaped.txt").exists()


# ---------------------------------------------------------------------------
# Basic Auth timing oracle, verified-credentials cache, IP logging, API key
# ---------------------------------------------------------------------------


def test_check_credentials_caches_pbkdf2_and_invalidates_on_password_change(
    monkeypatch,
):
    helper.clear_verified_credentials_cache()
    pw_hash_1 = helper.hash_password("secret-one")
    pw_hash_2 = helper.hash_password("secret-two")
    fake_settings = SimpleNamespace(
        auth=SimpleNamespace(username="admin", password=pw_hash_1),
        general=SimpleNamespace(flask_secret_key="test-flask-secret"),
    )
    monkeypatch.setattr(helper, "settings", fake_settings)

    app = Flask(__name__)
    pbkdf2_calls = []
    real_pbkdf2 = hashlib.pbkdf2_hmac

    def counting_pbkdf2(*args, **kwargs):
        pbkdf2_calls.append(1)
        return real_pbkdf2(*args, **kwargs)

    monkeypatch.setattr(helper.hashlib, "pbkdf2_hmac", counting_pbkdf2)

    with app.test_request_context("/", environ_base={"REMOTE_ADDR": "10.0.0.5"}):
        from flask import request

        assert helper.check_credentials("admin", "secret-one", request) is True
        first_count = len(pbkdf2_calls)
        assert first_count >= 1

        # Second call with same credentials hits cache without running PBKDF2 again
        assert helper.check_credentials("admin", "secret-one", request) is True
        assert len(pbkdf2_calls) == first_count

        # Password change invalidates cache: old password is rejected immediately
        fake_settings.auth.password = pw_hash_2
        assert helper.check_credentials("admin", "secret-one", request) is False
        assert len(pbkdf2_calls) > first_count


def test_check_credentials_runs_dummy_pbkdf2_on_wrong_username_and_legacy_hash(
    monkeypatch,
):
    helper.clear_verified_credentials_cache()
    legacy_md5 = hashlib.md5(b"hunter2").hexdigest()
    fake_settings = SimpleNamespace(
        auth=SimpleNamespace(username="admin", password=legacy_md5),
        general=SimpleNamespace(flask_secret_key="test-flask-secret"),
    )
    monkeypatch.setattr(helper, "settings", fake_settings)
    # Prime dummy hash before counting
    helper._get_dummy_password_hash()

    pbkdf2_calls = []
    real_pbkdf2 = hashlib.pbkdf2_hmac

    def counting_pbkdf2(*args, **kwargs):
        pbkdf2_calls.append(1)
        return real_pbkdf2(*args, **kwargs)

    monkeypatch.setattr(helper.hashlib, "pbkdf2_hmac", counting_pbkdf2)

    app = Flask(__name__)
    with app.test_request_context("/", environ_base={"REMOTE_ADDR": "10.0.0.9"}):
        from flask import request

        # Wrong username still performs dummy PBKDF2 work
        assert helper.check_credentials("nonexistent", "hunter2", request) is False
        assert len(pbkdf2_calls) == 1

        # Matching legacy MD5 also performs dummy PBKDF2 work
        assert helper.check_credentials("admin", "hunter2", request) is True
        assert len(pbkdf2_calls) == 2


def test_check_credentials_logs_remote_addr_ignoring_x_real_ip(monkeypatch, caplog):
    helper.clear_verified_credentials_cache()
    pw_hash = helper.hash_password("pw")
    monkeypatch.setattr(
        helper,
        "settings",
        SimpleNamespace(
            auth=SimpleNamespace(username="admin", password=pw_hash),
            general=SimpleNamespace(flask_secret_key="secret"),
        ),
    )

    app = Flask(__name__)
    with (
        caplog.at_level(logging.INFO),
        app.test_request_context(
            "/",
            environ_base={
                "REMOTE_ADDR": "192.0.2.44",
                "HTTP_X_REAL_IP": "198.51.100.99",
                "HTTP_X_FORWARDED_FOR": "203.0.113.77",
            },
        ),
    ):
        from flask import request

        assert helper.check_credentials("admin", "pw", request) is True

    assert "192.0.2.44" in caplog.text
    assert "198.51.100.99" not in caplog.text
    assert "203.0.113.77" not in caplog.text


def test_non_ascii_apikey_returns_false_and_401_instead_of_type_error(monkeypatch):
    from api import utils as api_utils

    assert api_key_matches("émoji🔑", "ascii-key") is False
    assert api_utils._safe_apikey_compare("émoji🔑", "ascii-key") is False

    monkeypatch.setattr(
        api_utils,
        "settings",
        SimpleNamespace(auth=SimpleNamespace(apikey="ascii-key")),
    )
    app = Flask(__name__)

    @app.route("/protected")
    @api_utils.authenticate
    def protected():
        return "ok"

    resp = app.test_client().get("/protected?apikey=émoji🔑")
    assert resp.status_code == 401


@pytest.mark.parametrize("auth_type", ["basic", "form"])
def test_validate_auth_rejects_empty_username_or_password(monkeypatch, auth_type):
    from app import config as config_mod

    monkeypatch.setattr(
        config_mod,
        "settings",
        SimpleNamespace(
            auth=SimpleNamespace(type=auth_type, username="", password="pbkdf2:abc:def")
        ),
    )
    with pytest.raises(ValidationError, match="username is required"):
        config_mod.validate_auth()

    monkeypatch.setattr(
        config_mod,
        "settings",
        SimpleNamespace(
            auth=SimpleNamespace(type=auth_type, username="admin", password="")
        ),
    )
    with pytest.raises(ValidationError, match="password is required"):
        config_mod.validate_auth()

    monkeypatch.setattr(
        config_mod,
        "settings",
        SimpleNamespace(
            auth=SimpleNamespace(
                type=auth_type, username="admin", password="pbkdf2:abc:def"
            )
        ),
    )
    config_mod.validate_auth()


def test_validate_auth_allows_disabled_auth_with_empty_credentials(monkeypatch):
    from app import config as config_mod

    monkeypatch.setattr(
        config_mod,
        "settings",
        SimpleNamespace(auth=SimpleNamespace(type=None, username="", password="")),
    )
    config_mod.validate_auth()


# ---------------------------------------------------------------------------
# Sonarr and Radarr filesystem URL query encoding
# ---------------------------------------------------------------------------


def test_sonarr_and_radarr_filesystem_urlencode_special_characters(monkeypatch):
    from radarr import filesystem as radarr_fs
    from sonarr import filesystem as sonarr_fs

    special_path = "/media/TV & Movies/100% #1 + Best?Show"
    captured = []

    class FakeClient:
        def get(self, url):
            captured.append(url)
            resp = Mock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"directories": []}
            return resp

    assert sonarr_fs.browse_sonarr_filesystem(
        special_path, arr_client=FakeClient()
    ) == {"directories": []}
    assert radarr_fs.browse_radarr_filesystem(
        special_path, arr_client=FakeClient()
    ) == {"directories": []}

    assert len(captured) == 2
    for url in captured:
        assert "/api/v3/filesystem?" in url
        assert "%26" in url  # &
        assert "%25" in url  # %
        assert "%23" in url  # #
        assert "%2B" in url  # +
        assert "%3F" in url  # ?
        assert "allowFoldersWithoutTrailingSlashes=true" in url
        assert "includeFiles=false" in url


# ---------------------------------------------------------------------------
# Backup permissions (0o600) and Dynaconf template rejection on restore
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode bits check")
def test_backup_archive_and_staging_files_use_0600_permissions(monkeypatch, tmp_path):
    config_dir = tmp_path / "config_root"
    (config_dir / "config").mkdir(parents=True)
    (config_dir / "db").mkdir(parents=True)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    (config_dir / "config" / "config.yaml").write_text(
        "general:\n  secrets_encryption_key: secret\n", encoding="utf-8"
    )
    db_path = config_dir / "db" / "bazarr.db"
    import sqlite3

    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE t (id INTEGER)")
        con.commit()

    monkeypatch.setenv("BAZARR_VERSION", "2.8.2")
    monkeypatch.setattr(backup, "args", SimpleNamespace(config_dir=str(config_dir)))
    monkeypatch.setattr(
        backup,
        "settings",
        SimpleNamespace(
            backup=SimpleNamespace(folder=str(backup_dir)),
            postgresql=SimpleNamespace(enabled=False),
        ),
    )
    monkeypatch.setattr(backup, "_postgres_enabled", lambda: False)
    monkeypatch.setattr(backup, "event_stream", lambda **k: None)
    monkeypatch.setattr(
        backup, "jobs_queue", SimpleNamespace(update_job_name=lambda **k: None)
    )
    monkeypatch.setattr(backup.datadir, "write_backup", lambda *a, **k: None)

    staging_modes = []
    real_copy = backup._copy_sqlite_database

    def observe_copy(src, dst):
        real_copy(src, dst)
        staging_modes.append(stat.S_IMODE(os.stat(dst).st_mode))

    monkeypatch.setattr(backup, "_copy_sqlite_database", observe_copy)

    assert backup._write_backup(job_id=99) is True
    assert staging_modes == [0o600]

    archives = list(backup_dir.glob("bazarr_backup_v*.zip"))
    assert len(archives) == 1
    assert stat.S_IMODE(os.stat(archives[0]).st_mode) == 0o600


@pytest.mark.parametrize(
    "template_yaml",
    [
        "general:\n  apikey: '@read_file /etc/passwd'\n",
        "general:\n  apikey: '@get general.flask_secret_key'\n",
        "general:\n  apikey: '@format {this.auth.apikey}'\n",
        "general:\n  apikey: '@jinja {{ 7 * 7 }}'\n",
        "nested:\n  items:\n    - 'safe'\n    - '@read_file /etc/shadow'\n",
    ],
)
def test_prepare_restore_rejects_dynaconf_template_values(
    monkeypatch, tmp_path, template_yaml
):
    config_dir = tmp_path / "config_root"
    config_dir.mkdir()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    archive_name = "bazarr_backup_v2.8.2_2026.12.15_12.00.00.zip"
    with ZipFile(backup_dir / archive_name, "w") as zf:
        zf.writestr("config.yaml", template_yaml)
        zf.writestr("bazarr.db", b"SQLite format 3\x00" + b"\x00" * 64)

    monkeypatch.setattr(backup, "args", SimpleNamespace(config_dir=str(config_dir)))
    monkeypatch.setattr(
        backup,
        "settings",
        SimpleNamespace(
            backup=SimpleNamespace(folder=str(backup_dir)),
            postgresql=SimpleNamespace(enabled=False),
        ),
    )
    monkeypatch.setattr(backup, "_postgres_enabled", lambda: False)

    assert backup.prepare_restore(archive_name) is False
    assert not (config_dir / "restore" / backup._BACKUP_STAGE).exists()


def test_prepare_restore_allows_literal_at_sign_passwords(monkeypatch, tmp_path):
    config_dir = tmp_path / "config_root"
    config_dir.mkdir()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    archive_name = "bazarr_backup_v2.8.2_2026.12.15_12.01.00.zip"
    with ZipFile(backup_dir / archive_name, "w") as zf:
        zf.writestr("config.yaml", "auth:\n  password: '@hunter2'\n")
        zf.writestr("bazarr.db", b"SQLite format 3\x00" + b"\x00" * 64)

    monkeypatch.setattr(backup, "args", SimpleNamespace(config_dir=str(config_dir)))
    monkeypatch.setattr(
        backup,
        "settings",
        SimpleNamespace(
            backup=SimpleNamespace(folder=str(backup_dir)),
            postgresql=SimpleNamespace(enabled=False),
        ),
    )
    monkeypatch.setattr(backup, "_postgres_enabled", lambda: False)

    assert backup.prepare_restore(archive_name) is True
    assert (config_dir / "restore" / backup._BACKUP_STAGE).is_dir()
