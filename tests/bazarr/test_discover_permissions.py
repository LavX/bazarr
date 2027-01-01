# coding=utf-8
"""Permission isolation, user-bound handles, and fair cache tests for Discover."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.auth import store as auth_store
from app.database import TableRoles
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


def _role_id(slug: str) -> int:
    return int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == slug)
        ).scalar_one()
    )


def _setup_users(monkeypatch, tmp_path):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    _admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-discover-perms-0000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    client = app.test_client()

    s_resp = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={"username": "searcher1", "role_id": _role_id("searcher")},
    )
    assert s_resp.status_code == 201
    searcher_id = s_resp.get_json()["data"]["id"]
    searcher_key = s_resp.get_json()["api_key"]

    l_resp = client.post(
        "/api/system/users",
        headers={"X-API-KEY": admin_key},
        json={"username": "librarian1", "role_id": _role_id("librarian")},
    )
    assert l_resp.status_code == 201
    librarian_id = l_resp.get_json()["data"]["id"]
    librarian_key = l_resp.get_json()["api_key"]

    return (
        app,
        client,
        admin_key,
        (searcher_id, searcher_key),
        (librarian_id, librarian_key),
    )


def test_searcher_never_receives_local_matches_copies_or_library_endpoints(
    monkeypatch, tmp_path
):
    from discover import library, metadata

    _app, client, _admin_key, (_sid, searcher_key), (_lid, librarian_key) = (
        _setup_users(monkeypatch, tmp_path)
    )

    monkeypatch.setattr(
        metadata,
        "search_movies",
        lambda _q: {
            "data": {
                "status": "available",
                "configured": True,
                "source": "tmdb",
                "items": [
                    {
                        "id": 603,
                        "media_type": "movie",
                        "source": "tmdb",
                        "title": "The Matrix",
                        "year": 1999,
                    }
                ],
            }
        },
    )
    monkeypatch.setattr(
        metadata,
        "movie_details",
        lambda _mid: {
            "data": {
                "status": "available",
                "configured": True,
                "source": "tmdb",
                "item": {
                    "id": 603,
                    "media_type": "movie",
                    "source": "tmdb",
                    "title": "The Matrix",
                    "year": 1999,
                },
            }
        },
    )

    def _boom_combined(*_args, **_kwargs):
        raise AssertionError("combined_candidates must not be called for Searcher")

    monkeypatch.setattr(library, "combined_candidates", _boom_combined)
    monkeypatch.setattr(
        library,
        "attach_local_copies",
        lambda items: [
            {**item, "copies": [{"id": "radarr:1"}], "ownership": "radarr"}
            for item in items
        ],
    )

    # Searcher metadata search omits local items completely; literal "local" absent.
    search_resp = client.get(
        "/api/discover/metadata/search?type=movie&q=matrix&source=all&local_q=matrix",
        headers={"X-API-KEY": searcher_key},
    )
    assert search_resp.status_code == 200
    assert "local" not in search_resp.get_data(as_text=True).lower()

    # Searcher title details omits copies and ownership.
    details_resp = client.get(
        "/api/discover/metadata/movies/603?source=tmdb",
        headers={"X-API-KEY": searcher_key},
    )
    assert details_resp.status_code == 200
    item = details_resp.get_json()["data"]["item"]
    assert "copies" not in item
    assert "ownership" not in item

    # Librarian title details DOES receive copies.
    lib_details = client.get(
        "/api/discover/metadata/movies/603?source=tmdb",
        headers={"X-API-KEY": librarian_key},
    )
    assert lib_details.status_code == 200
    assert lib_details.get_json()["data"]["item"]["copies"] == [{"id": "radarr:1"}]

    # Searcher ?source=local returns 400.
    local_resp = client.get(
        "/api/discover/metadata/movies/1?source=local",
        headers={"X-API-KEY": searcher_key},
    )
    assert local_resp.status_code == 400

    # Searcher POST /api/discover/search with copy_id returns 400 (while a
    # Searcher can still search external TMDB/IMDb titles without copy_id).
    for payload in (
        {
            "media_type": "movie",
            "imdb_id": "tt0133093",
            "language": "en",
            "copy_id": "radarr:1",
        },
        {
            "media_type": "episode",
            "imdb_id": "tt0903747",
            "season": 1,
            "episode": 1,
            "language": "en",
            "copy_id": "sonarr:12",
        },
    ):
        resp = client.post(
            "/api/discover/search",
            headers={"X-API-KEY": searcher_key},
            json=payload,
        )
        assert resp.status_code == 400

    # Copies and summary return 403 naming library.read for a Searcher.
    copies_resp = client.get(
        "/api/discover/copies?media_type=movie&imdb_id=tt0133093",
        headers={"X-API-KEY": searcher_key},
    )
    assert copies_resp.status_code == 403
    assert copies_resp.get_json()["permission"] == "library.read"

    summary_resp = client.get(
        "/api/discover/summary", headers={"X-API-KEY": searcher_key}
    )
    assert summary_resp.status_code == 403
    assert summary_resp.get_json()["permission"] == "library.read"


def test_handles_are_bound_to_owner_and_revoked_on_key_rotation(monkeypatch, tmp_path):
    from discover import download as dl
    from discover.handles import mint_result, resolve_result

    (
        _app,
        client,
        admin_key,
        (searcher_id, searcher_key),
        (librarian_id, librarian_key),
    ) = _setup_users(monkeypatch, tmp_path)

    subtitle = SimpleNamespace(
        provider_name="opensubtitlescom",
        release_info="The.Matrix.1999",
        _reported_forced=False,
    )
    context = {
        "mode": "title",
        "media_type": "movie",
        "imdb_id": "tt0133093",
        "title": "The Matrix",
        "year": 1999,
        "language": "en",
    }
    handle, _exp = mint_result(subtitle, context, "search-1", 120, owner_id=searcher_id)

    # Unit check: handle resolves only for minting owner.
    assert resolve_result(handle, "search-1", owner_id=searcher_id) is not None
    assert resolve_result(handle, "search-1", owner_id=librarian_id) is None
    assert resolve_result(handle, "search-1", owner_id=None) is None

    monkeypatch.setattr(
        dl,
        "_provider_bytes",
        lambda _sub: b"1\n00:00:01,000 --> 00:00:02,000\nHello\n\n",
    )

    # User B (librarian) cannot preview user A's (searcher's) handle -> 410 expired.
    other_preview = client.get(
        f"/api/discover/preview?result_id={handle}&search_id=search-1",
        headers={"X-API-KEY": librarian_key},
    )
    assert other_preview.status_code == 410

    # User A (searcher) previews their own handle -> 200.
    own_preview = client.get(
        f"/api/discover/preview?result_id={handle}&search_id=search-1",
        headers={"X-API-KEY": searcher_key},
    )
    assert own_preview.status_code == 200

    # Rotating searcher's key bumps auth_epoch so an already-captured authority becomes invalid.
    with _app.test_request_context(
        f"/api/discover/preview?result_id={handle}&search_id=search-1",
        headers={"X-API-KEY": searcher_key},
    ):
        from api.discover.download import _authority
        from flask import g

        g.principal = auth_store.resolve_api_key(searcher_key)
        captured_authority = _authority()
        assert captured_authority.is_current() is True

    rotated = client.post(
        f"/api/system/users/{searcher_id}/api-key/rotate",
        headers={"X-API-KEY": admin_key},
    )
    assert rotated.status_code == 200
    assert captured_authority.is_current() is False


def test_fair_cache_preserves_other_scopes_and_enforces_per_user_inflight_cap(
    monkeypatch,
):
    from discover import download as dl
    from discover.handles import mint_result

    with dl._lock:
        dl._cache.clear()
        dl._inflight.clear()
        dl._abandoned.clear()
        dl._cache_bytes = 0

    # Two scopes with unexpired entries: pruning scope B preserves scope A.
    scope_a = b"scope-a"
    scope_b = b"scope-b"
    art_a = dl._Artifact(content=b"a" * 100, filename="a.srt")
    art_b = dl._Artifact(content=b"b" * 100, filename="b.srt")
    key_a = (scope_a, "r1", "s1", b"c1", "prov")
    key_b = (scope_b, "r2", "s2", b"c2", "prov")
    with dl._lock:
        dl._cache[key_a] = (time.monotonic() + 60, art_a)
        dl._cache[key_b] = (time.monotonic() + 60, art_b)
        dl._cache_bytes = 200
        dl._prune(scope_b)
        assert key_a in dl._cache
        assert key_b in dl._cache

        # Pushing scope A over its own byte budget evicts scope A's oldest, not scope B.
        monkeypatch.setattr(dl, "SCOPE_MAX_BYTES", 150)
        dl._make_room(100, ticket=False, scope=scope_a)
        assert key_a not in dl._cache
        assert key_b in dl._cache

    # Per-user inflight cap: user A with PER_USER_MAX_INFLIGHT fetches blocks A's next,
    # while user B still succeeds concurrently under FETCH_MAX_CONCURRENT.
    release_a = threading.Event()
    started_a = threading.Barrier(dl.PER_USER_MAX_INFLIGHT + 1)

    def _slow_or_fast(sub):
        if sub.release_info.startswith("slow-a"):
            started_a.wait(timeout=5)
            release_a.wait(timeout=5)
        return b"1\n00:00:01,000 --> 00:00:02,000\nLine\n\n"

    monkeypatch.setattr(dl, "_provider_bytes", _slow_or_fast)
    ctx = {
        "mode": "title",
        "media_type": "movie",
        "imdb_id": "tt0133093",
        "title": "The Matrix",
        "year": 1999,
        "language": "en",
    }
    auth_a = dl.ResultAuthority(scope_a, lambda: True, owner_id=10)
    auth_b = dl.ResultAuthority(scope_b, lambda: True, owner_id=20)

    handles_a = [
        mint_result(
            SimpleNamespace(
                provider_name="p", release_info=f"slow-a-{i}", _reported_forced=False
            ),
            ctx,
            f"sa-{i}",
            120,
            owner_id=10,
        )[0]
        for i in range(dl.PER_USER_MAX_INFLIGHT + 1)
    ]
    handle_b, _ = mint_result(
        SimpleNamespace(
            provider_name="p", release_info="fast-b", _reported_forced=False
        ),
        ctx,
        "sb-1",
        120,
        owner_id=20,
    )

    threads = [
        threading.Thread(
            target=dl.preview_result,
            args=(handles_a[i], f"sa-{i}"),
            kwargs={"authority": auth_a},
        )
        for i in range(dl.PER_USER_MAX_INFLIGHT)
    ]
    for t in threads:
        t.start()
    try:
        started_a.wait(timeout=5)
        with pytest.raises(TimeoutError, match="Subtitle retrieval busy"):
            dl.preview_result(
                handles_a[-1], f"sa-{dl.PER_USER_MAX_INFLIGHT}", authority=auth_a
            )
        # Meanwhile user B succeeds without waiting on user A.
        result_b = dl.preview_result(handle_b, "sb-1", authority=auth_b)
        assert result_b["total_cues"] == 1
    finally:
        release_a.set()
        for t in threads:
            t.join(timeout=5)
        with dl._lock:
            dl._cache.clear()
            dl._inflight.clear()
            dl._abandoned.clear()
            dl._cache_bytes = 0
