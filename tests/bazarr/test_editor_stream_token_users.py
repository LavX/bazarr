# coding=utf-8
"""Per-user binding on editor stream tokens and arr-instance labels endpoint."""

from __future__ import annotations

import os
from urllib.parse import quote

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import store as auth_store
from app.database import TableArrInstances, TableRoles, TableUsers
from auth_test_helpers import seed_bootstrap_admin


def _build_app(monkeypatch, tmp_path):
    from api import api_bp
    from app import app as app_module
    from app import config as config_module
    from app import host_allowlist, ui as ui_module
    from app.database import database as shared_database
    from compat import register as register_compat

    build_dir = tmp_path / "frontend_build"
    build_dir.mkdir(exist_ok=True)
    (build_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(ui_module, "frontend_build_path", str(build_dir))
    monkeypatch.setattr(ui_module.ui_bp, "template_folder", str(build_dir))

    socketio = app_module.socketio
    for name in ("server", "sockio_mw", "async_mode"):
        monkeypatch.setattr(
            socketio, name, getattr(socketio, name, None), raising=False
        )
    monkeypatch.setattr(socketio, "server_options", dict(socketio.server_options))
    monkeypatch.setattr(
        host_allowlist, "_refusals", host_allowlist.BoundedRefusalRecorder()
    )
    monkeypatch.setattr(
        host_allowlist, "_approval_code", host_allowlist._ApprovalCode()
    )
    monkeypatch.setattr(config_module, "write_config", lambda *a, **k: True)

    flask_app = app_module.create_app()
    flask_app.template_folder = str(build_dir)
    register_compat(flask_app, base_url="")
    flask_app.register_blueprint(
        api_bp, url_prefix=config_module.base_url.rstrip("/") + "/api"
    )
    flask_app.register_blueprint(
        ui_module.ui_bp, url_prefix=config_module.base_url.rstrip("/")
    )
    shared_database.close()
    return flask_app


def _make_session_with_arr_instances():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        isolation_level="AUTOCOMMIT",
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    TableRoles.__table__.create(engine, checkfirst=True)
    TableUsers.__table__.create(engine, checkfirst=True)
    TableArrInstances.__table__.create(engine, checkfirst=True)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    return session, engine


def _role_id(slug: str) -> int:
    return int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == slug)
        ).scalar_one()
    )


def _setup_hls_fixture(monkeypatch, tmp_path):
    from api.editor import editor as editor_mod
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")

    admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-stream-token-00000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    client = app.test_client()

    # Fake video files on disk for media 50 and media 51.
    video_50 = tmp_path / "movie50.mkv"
    video_51 = tmp_path / "movie51.mkv"
    video_50.write_bytes(b"fake-video-50")
    video_51.write_bytes(b"fake-video-51")

    hls_root = tmp_path / "hls_cache"
    hls_root.mkdir()
    monkeypatch.setattr(editor_mod, "HLS_CACHE_DIR", str(hls_root))
    monkeypatch.setattr(
        editor_mod,
        "_resolve_video_path",
        lambda media_type, media_id, arr_instance_id=None: (
            str(video_50)
            if (media_type, media_id) == ("movie", 50)
            else str(video_51)
            if (media_type, media_id) == ("movie", 51)
            else ("Movie not found", 404)
        ),
    )
    monkeypatch.setattr(
        editor_mod,
        "_probe_video",
        lambda _path: {"format": {"duration": "7200"}},
    )

    def _fake_spawn(
        video_path,
        audio_track,
        start_time_sec,
        cache_dir,
        player=None,
        native_hls=False,
    ):
        os.makedirs(cache_dir, exist_ok=True)
        playlist = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:7\n"
            '#EXT-X-MAP:URI="init.mp4"\n'
            "#EXTINF:4.0,\n"
            "segment_00000.m4s\n"
        )
        with open(os.path.join(cache_dir, "playlist.m3u8"), "w", encoding="utf-8") as f:
            f.write(playlist)
        with open(os.path.join(cache_dir, "init.mp4"), "wb") as f:
            f.write(b"init-bytes")
        with open(os.path.join(cache_dir, "segment_00000.m4s"), "wb") as f:
            f.write(b"seg-bytes")
        return True

    monkeypatch.setattr(editor_mod, "_spawn_hls_encoder", _fake_spawn)
    monkeypatch.setattr(editor_mod, "_wait_for_first_segment", lambda *a, **k: True)
    monkeypatch.setattr(editor_mod, "_touch_hls_session", lambda *a, **k: None)

    return app, client, admin_id, admin_key


def _create_user(client, admin_key, username, role_slug, password=None):
    payload = {"username": username, "role_id": _role_id(role_slug)}
    if password is not None:
        payload["password"] = password
    resp = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json=payload,
    )
    assert resp.status_code == 201, resp.get_json()
    body = resp.get_json()
    return body["data"]["id"], body["api_key"]


def test_stream_token_binds_user_epoch_permission_and_admin_hmac_rotation(
    monkeypatch, tmp_path
):
    from api.editor import stream_token

    _app, client, admin_id, admin_key = _setup_hls_fixture(monkeypatch, tmp_path)

    # Users 1 and 2 are both Librarians; neither is bootstrap admin.
    u1_id, u1_key = _create_user(
        client, admin_key, "librarian1", "librarian", password="librarian1-password"
    )
    u2_id, u2_key = _create_user(
        client, admin_key, "librarian2", "librarian", password="librarian2-password"
    )
    _v_id, viewer_key = _create_user(client, admin_key, "viewer1", "viewer")

    # Viewer cannot mint a stream token (403 naming subtitles.write).
    viewer_mint = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50",
        headers={"X-API-KEY": viewer_key},
    )
    assert viewer_mint.status_code == 403
    assert viewer_mint.get_json()["permission"] == "subtitles.write"

    # Both Librarians mint valid tokens with PRD 0058 lifetime (7200 + 1800 = 9000).
    mint1 = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50&audioTrack=0",
        headers={"X-API-KEY": u1_key},
    )
    assert mint1.status_code == 200
    assert mint1.headers.get("Cache-Control") == "no-store"
    assert mint1.get_json()["lifetime"] == 9000
    t1 = mint1.get_json()["token"]

    mint2 = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50&audioTrack=0",
        headers={"X-API-KEY": u2_key},
    )
    assert mint2.status_code == 200
    t2 = mint2.get_json()["token"]

    # Playlist fetched with valid st carries that same st on map & segment URIs, no apikey.
    playlist = client.get(
        f"/api/editor/hls/movie/50/0/0/playlist.m3u8?st={quote(t1, safe='')}"
    )
    assert playlist.status_code == 200
    assert playlist.headers.get("Cache-Control") == "no-store"
    body = playlist.get_data(as_text=True)
    assert f"st={quote(t1, safe='')}" in body
    assert 'URI="init.mp4?' in body
    assert "segment_00000.m4s?" in body
    assert "apikey" not in body.lower()

    # Segment with valid st and no header is 200.
    seg = client.get(
        f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t1, safe='')}"
    )
    assert seg.status_code == 200
    assert seg.data == b"seg-bytes"

    # Wrong media (media B = 51) is 401.
    wrong_media = client.get(
        f"/api/editor/hls/movie/51/0/0/playlist.m3u8?st={quote(t1, safe='')}"
    )
    assert wrong_media.status_code == 401
    assert wrong_media.headers.get("Cache-Control") == "no-store"

    # Expired token is 401.
    expired_t1 = stream_token.mint_stream_token(
        "movie", 50, None, 0, -10, user_id=u1_id, auth_epoch=1
    )
    expired_resp = client.get(
        f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(expired_t1, safe='')}"
    )
    assert expired_resp.status_code == 401

    # editor/peaks and editor/sync stay header-only: st without X-API-KEY is 401.
    peaks_resp = client.get(
        f"/api/editor/peaks?mediaType=movie&mediaId=50&st={quote(t1, safe='')}"
    )
    assert peaks_resp.status_code == 401
    sync_resp = client.get(
        f"/api/editor/sync?mediaType=movie&mediaId=50&st={quote(t1, safe='')}"
    )
    assert sync_resp.status_code == 401

    # Rotate user 1's key -> t1 is 401, while user 2's t2 still plays.
    rot1 = client.post(
        f"/api/system/users/{u1_id}/api-key/rotate",
        headers={"X-API-KEY": admin_key},
    )
    assert rot1.status_code == 200
    u1_key = rot1.get_json()["api_key"]
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t1, safe='')}"
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t2, safe='')}"
        ).status_code
        == 200
    )

    # User 1 mints a fresh token, then password change invalidates it while u2 still plays.
    t1_b = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50&audioTrack=0",
        headers={"X-API-KEY": u1_key},
    ).get_json()["token"]
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t1_b, safe='')}"
        ).status_code
        == 200
    )
    admin_browser = _app.test_client()
    assert (
        admin_browser.post(
            "/api/system/account",
            data={
                "action": "login",
                "username": "admin",
                "password": "admin-secret-pw",
            },
        ).status_code
        == 204
    )
    assert (
        admin_browser.post(
            "/api/system/account/confirm",
            headers={"X-API-KEY": admin_key},
            data={"password": "admin-secret-pw"},
        ).status_code
        == 204
    )
    pw_resp = admin_browser.patch(
        f"/api/system/users/{u1_id}",
        headers={"X-API-KEY": admin_key},
        json={"password": "librarian1-new-password"},
    )
    assert pw_resp.status_code == 200
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t1_b, safe='')}"
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t2, safe='')}"
        ).status_code
        == 200
    )

    # User 1 mints a fresh token, then losing subtitles.write invalidates it while u2 still plays.
    t1_c = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50&audioTrack=0",
        headers={"X-API-KEY": u1_key},
    ).get_json()["token"]
    demote = client.patch(
        f"/api/system/users/{u1_id}",
        headers={"X-API-KEY": admin_key},
        json={"role_id": _role_id("viewer")},
    )
    assert demote.status_code == 200
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t1_c, safe='')}"
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t2, safe='')}"
        ).status_code
        == 200
    )

    # Restore user 1 to librarian, mint, then disable user 1 -> 401 while u2 still plays.
    assert (
        client.patch(
            f"/api/system/users/{u1_id}",
            headers={"X-API-KEY": admin_key},
            json={"role_id": _role_id("librarian")},
        ).status_code
        == 200
    )
    t1_d = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50&audioTrack=0",
        headers={"X-API-KEY": u1_key},
    ).get_json()["token"]
    assert (
        client.patch(
            f"/api/system/users/{u1_id}",
            headers={"X-API-KEY": admin_key},
            json={"enabled": False},
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t1_d, safe='')}"
        ).status_code
        == 401
    )
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t2, safe='')}"
        ).status_code
        == 200
    )

    # Contrasting case: rotating the bootstrap admin's key rotates the mirrored
    # installation key that the HMAC is keyed on, invalidating user 2's token too.
    rot_admin = client.post(
        f"/api/system/users/{admin_id}/api-key/rotate",
        headers={"X-API-KEY": admin_key},
    )
    assert rot_admin.status_code == 200
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t2, safe='')}"
        ).status_code
        == 401
    )

    # Minting a new token with user 2's unchanged key plays again.
    t2_re = client.get(
        "/api/editor/stream-token?mediaType=movie&mediaId=50&audioTrack=0",
        headers={"X-API-KEY": u2_key},
    )
    assert t2_re.status_code == 200
    assert (
        client.get(
            f"/api/editor/hls/movie/50/0/0/segment_00000.m4s?st={quote(t2_re.get_json()['token'], safe='')}"
        ).status_code
        == 200
    )


def test_arr_instance_labels_returns_minimal_fields_for_viewer(monkeypatch, tmp_path):
    from api.system import arr_instances as arr_api
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")

    session, engine = _make_session_with_arr_instances()
    try:
        monkeypatch.setattr(arr_api, "database", session)
        _admin_id, admin_key = seed_bootstrap_admin(
            session,
            monkeypatch,
            api_key="admin-key-arr-labels-0000000001",
            username="admin",
            password_hash=helper.hash_password("admin-secret-pw"),
        )
        session.add(
            TableArrInstances(
                kind="sonarr",
                stable_key="sonarr-4k",
                name="Sonarr 4K",
                ip="10.0.0.5",
                port=8989,
                base_url="/sonarr",
                api_key="enc:secret",
                enabled=1,
                is_default=1,
            )
        )
        session.add(
            TableArrInstances(
                kind="radarr",
                stable_key="radarr-main",
                name="Radarr Main",
                ip="10.0.0.6",
                port=7878,
                base_url="/radarr",
                api_key="enc:secret2",
                enabled=1,
                is_default=1,
            )
        )
        session.flush()

        app = _build_app(monkeypatch, tmp_path)
        client = app.test_client()
        _v_id, viewer_key = _create_user(client, admin_key, "viewer_labels", "viewer")

        # Full arr-instances list stays 403 for Viewer.
        full_resp = client.get(
            "/api/system/arr-instances", headers={"X-API-KEY": viewer_key}
        )
        assert full_resp.status_code == 403

        # Labels endpoint returns [{id, kind, name}] only.
        labels_resp = client.get(
            "/api/system/arr-instances/labels", headers={"X-API-KEY": viewer_key}
        )
        assert labels_resp.status_code == 200
        items = labels_resp.get_json()
        assert len(items) == 2
        for item in items:
            assert set(item.keys()) == {"id", "kind", "name"}
        assert {item["name"] for item in items} == {"Sonarr 4K", "Radarr Main"}

        # Optional kind filter works.
        sonarr_only = client.get(
            "/api/system/arr-instances/labels?kind=sonarr",
            headers={"X-API-KEY": viewer_key},
        )
        assert sonarr_only.status_code == 200
        assert len(sonarr_only.get_json()) == 1
        assert sonarr_only.get_json()[0]["kind"] == "sonarr"
    finally:
        session.remove()
        engine.dispose()
