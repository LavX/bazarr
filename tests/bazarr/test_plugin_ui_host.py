# coding=utf-8
"""Tests for the generic sandboxed plugin-bundled UI host and manifest validation."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_restx import Api

from api.plugins.plugin_ui import api_ns_plugin_ui, _safe_ui_asset
from provider_hub.plugin_host import _ui_settings_panel
from provider_hub.plugin_manifest import ManifestValidationError, parse_plugin_manifest


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _base_manifest(ui: dict, extra_files: dict[str, str] | None = None) -> dict:
    files = {
        "entry.py": _sha("class Demo: pass\n"),
        "ui/index.html": _sha("<!doctype html><html></html>"),
        "ui/app.js": _sha("console.log('ok');"),
    }
    if extra_files:
        files.update(extra_files)
    return {
        "schema_version": 2,
        "id": "demo_ui_plugin",
        "name": "Demo UI",
        "version": "0.1.0",
        "kind": "post_processor",
        "kind_api": "bazarr.post_processor.v1",
        "platforms": ["any"],
        "python_tags": ["py3"],
        "runtime": {"artifact": "python", "process": "worker"},
        "entry_module": "entry",
        "entry_class": "Demo",
        "files": files,
        "ui": ui,
    }


def test_parse_manifest_accepts_valid_settings_panel():
    parsed = parse_plugin_manifest(
        _base_manifest(
            {
                "entry": "ui/index.html",
                "settings_panel": {"label": "Demo Builder", "full_bleed": True},
            }
        )
    )
    assert parsed.ui == {
        "entry": "ui/index.html",
        "settings_panel": {
            "entry": "ui/index.html",
            "label": "Demo Builder",
            "full_bleed": True,
        },
    }


@pytest.mark.parametrize(
    "bad_ui",
    [
        {"entry": "../escape.html"},
        {"entry": "entry.py"},
        {"entry": "ui/app.js"},
        {"entry": "ui/missing.html"},
        {"entry": "ui/index.html", "unknown": True},
        {"entry": "ui/index.html", "settings_panel": {"full_bleed": "yes"}},
        {"entry": "ui/index.html", "settings_panel": {"entry": "ui/missing.html"}},
        {"entry": "ui/index.html", "settings_panel": {"extra": 1}},
    ],
)
def test_parse_manifest_rejects_invalid_ui(bad_ui):
    with pytest.raises(ManifestValidationError):
        parse_plugin_manifest(_base_manifest(bad_ui))


def test_safe_ui_asset_serves_pinned_and_blocks_escapes(tmp_path: Path, monkeypatch):
    hub_dir = tmp_path / "provider_hub"
    bundle = hub_dir / "bundles" / "demo_ui_plugin" / "0.1.0"
    ui_dir = bundle / "ui"
    ui_dir.mkdir(parents=True)
    html = "<!doctype html><html><body>ok</body></html>"
    (ui_dir / "index.html").write_text(html, encoding="utf-8")
    (ui_dir / "undeclared.js").write_text("alert(1)", encoding="utf-8")
    (bundle / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.html"
    outside.write_text("nope", encoding="utf-8")
    os.symlink(outside, ui_dir / "link.html")
    fifo_path = ui_dir / "pipe.json"
    os.mkfifo(fifo_path)

    manifest = _base_manifest(
        {"entry": "ui/index.html", "settings_panel": {"full_bleed": True}},
        extra_files={
            "ui/index.html": _sha(html),
            "ui/link.html": _sha("nope"),
            "ui/pipe.json": _sha(""),
        },
    )
    row = {
        "provider_id": "demo_ui_plugin",
        "state": "active",
        "active_version": "0.1.0",
        "active_path": str(bundle),
        "manifest": manifest,
    }
    monkeypatch.setattr("api.plugins.plugin_ui.provider_hub_dir", lambda: hub_dir)
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.installation",
        lambda pid: row if pid == "demo_ui_plugin" else None,
    )
    monkeypatch.setattr("api.plugins.plugin_ui.plugin_host.is_live", lambda r: r is row)
    monkeypatch.setattr(
        "api.plugins.plugin_ui.validated_bundle_path",
        lambda root, p: Path(p) if Path(p) == bundle else None,
    )

    served = _safe_ui_asset("demo_ui_plugin", "index.html")
    assert served == (html.encode("utf-8"), "text/html; charset=utf-8")
    assert _safe_ui_asset("demo_ui_plugin", "undeclared.js") is None
    assert _safe_ui_asset("demo_ui_plugin", "../secret.py") is None
    assert _safe_ui_asset("demo_ui_plugin", "link.html") is None
    assert _safe_ui_asset("demo_ui_plugin", "pipe.json") is None
    assert _safe_ui_asset("other", "index.html") is None

    app = Flask(__name__)
    api = Api(app, prefix="/api")
    api.add_namespace(api_ns_plugin_ui, path="/")
    client = app.test_client()
    resp = client.get("/api/plugins/demo_ui_plugin/ui/index.html")
    assert resp.status_code == 200
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["Cache-Control"] == "no-store"
    assert "script-src 'self'" in resp.headers["Content-Security-Policy"]
    assert "connect-src 'none'" in resp.headers["Content-Security-Policy"]
    assert client.get("/api/plugins/demo_ui_plugin/ui/undeclared.js").status_code == 404


def test_ui_settings_panel_descriptor(monkeypatch):
    manifest = _base_manifest(
        {
            "entry": "ui/index.html",
            "settings_panel": {"label": "Canvas", "full_bleed": True},
        }
    )
    row = {
        "state": "active",
        "active_version": "0.1.0",
        "active_path": "/x",
        "manifest": manifest,
    }
    monkeypatch.setattr("provider_hub.plugin_host.is_live", lambda r: r is row)
    ctx = SimpleNamespace(plugin_id="demo_ui_plugin", name="Demo UI", row=row)
    assert _ui_settings_panel(ctx) == {
        "url": "/api/plugins/demo_ui_plugin/ui/index.html",
        "label": "Canvas",
        "full_bleed": True,
    }
    inactive_ctx = SimpleNamespace(plugin_id="demo_ui_plugin", name="Demo UI", row=None)
    assert _ui_settings_panel(inactive_ctx) is None


_TEST_API_KEY = "plugin-ui-host-test-key"  # pragma: allowlist secret


def _make_ui_client(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings.auth, "apikey", _TEST_API_KEY)
    app = Flask(__name__)
    api = Api(app, prefix="/api")
    api.add_namespace(api_ns_plugin_ui, path="/")
    return app.test_client()


def _media_panel_row(
    plugin_id: str = "demo_panel",
    *,
    label: str = "Demo Panel",
    icon: str = "sparkles",
    media_types: list[str] | None = None,
    entry: str = "ui/index.html",
    panel_entry: str | None = None,
    include_file: bool = True,
    enabled: bool = True,
    state: str = "active",
    version: str = "0.2.0",
) -> dict:
    files = {"entry.py": _sha("class Demo: pass\n")}
    target_entry = panel_entry or entry
    if include_file:
        files[target_entry] = _sha("<!doctype html><html></html>")
        files["ui/index.html"] = _sha("<!doctype html><html></html>")
    panel: dict = {
        "label": label,
        "icon": icon,
        "media_types": ["movie", "series"] if media_types is None else media_types,
    }
    if panel_entry is not None:
        panel["entry"] = panel_entry
    return {
        "provider_id": plugin_id,
        "kind": "extension",
        "state": state,
        "enabled": enabled,
        "active_version": version,
        "active_path": f"/hub/bundles/{plugin_id}/{version}",
        "manifest": {
            "schema_version": 2,
            "id": plugin_id,
            "name": "Demo Name",
            "version": version,
            "kind": "extension",
            "kind_api": "bazarr.extension.v1",
            "files": files,
            "ui": {"entry": entry, "media_panel": panel},
        },
    }


def test_ui_bridge_sdk_route(tmp_path: Path, monkeypatch):
    client = _make_ui_client(monkeypatch)
    missing = tmp_path / "bazarr-ui-bridge.v1.js"
    monkeypatch.setattr("api.plugins.plugin_ui._ui_bridge_path", lambda: missing)
    assert client.get("/api/plugins/_sdk/ui-bridge.v1.js").status_code == 404

    target = tmp_path / "real-bridge.js"
    target.write_text("window.BazarrPluginUI = {};\n", encoding="utf-8")
    os.symlink(target, missing)
    assert client.get("/api/plugins/_sdk/ui-bridge.v1.js").status_code == 404

    missing.unlink()
    missing.write_text("window.BazarrPluginUI = {v: 1};\n", encoding="utf-8")
    resp = client.get("/api/plugins/_sdk/ui-bridge.v1.js")
    assert resp.status_code == 200
    assert resp.content_type == "text/javascript; charset=utf-8"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.get_data(as_text=True) == "window.BazarrPluginUI = {v: 1};\n"


def test_media_panels_list_auth_validation_and_filtering(monkeypatch):
    client = _make_ui_client(monkeypatch)
    headers = {"X-API-KEY": _TEST_API_KEY}

    assert client.get("/api/plugins/media-panels?media_type=movie").status_code == 401
    assert client.get("/api/plugins/media-panels", headers=headers).status_code == 400
    assert (
        client.get(
            "/api/plugins/media-panels?media_type=invalid", headers=headers
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/api/plugins/media-panels?media_type=source_group", headers=headers
        ).status_code
        == 400
    )

    installations = {
        "zeta_ext": _media_panel_row("zeta_ext", label="Zeta", media_types=["movie"]),
        "alpha_ext": _media_panel_row(
            "alpha_ext",
            label="Alpha",
            icon="wand",
            media_types=["movie", "episode"],
            entry="ui/panel/view.html",
            version="1.2.3",
        ),
        "disabled_ext": _media_panel_row(
            "disabled_ext", label="Disabled", enabled=False
        ),
        "staged_ext": _media_panel_row("staged_ext", label="Staged", state="staged"),
        "missing_file_ext": _media_panel_row(
            "missing_file_ext",
            label="Missing",
            panel_entry="ui/missing.html",
            include_file=False,
        ),
        "escape_ext": _media_panel_row(
            "escape_ext", label="Escape", entry="ui/../secret.html"
        ),
        "sports_only": _media_panel_row(
            "sports_only", label="Sports", media_types=["sports"]
        ),
    }
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.load_installations", lambda: installations
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.is_installation_active_and_enabled",
        lambda pid, row: bool(
            row and row.get("state") == "active" and row.get("enabled", True)
        ),
    )

    resp = client.get("/api/plugins/media-panels?media_type=movie", headers=headers)
    assert resp.status_code == 200
    assert resp.get_json() == {
        "panels": [
            {
                "plugin_id": "alpha_ext",
                "label": "Alpha",
                "icon": "wand",
                "url": "/api/plugins/alpha_ext/ui/panel/view.html",
                "media_types": ["movie", "episode"],
                "version": "1.2.3",
            },
            {
                "plugin_id": "zeta_ext",
                "label": "Zeta",
                "icon": "sparkles",
                "url": "/api/plugins/zeta_ext/ui/index.html",
                "media_types": ["movie"],
                "version": "0.2.0",
            },
        ]
    }
    for valid_type in ("episode", "movie", "series", "sports", "source"):
        check = client.get(
            f"/api/plugins/media-panels?media_type={valid_type}", headers=headers
        )
        assert check.status_code == 200


def test_media_panel_action_dispatch_and_validation(monkeypatch):
    from provider_hub.host_ops import ResolvedTarget
    from provider_hub.plugin_host import PluginHostError
    from provider_hub.runtime.errors import HostCallError

    client = _make_ui_client(monkeypatch)
    headers = {"X-API-KEY": _TEST_API_KEY}
    row = _media_panel_row(
        "demo_panel", media_types=["movie", "series", "sports", "source"]
    )
    inactive = _media_panel_row("off_panel", enabled=False)
    movie_only = _media_panel_row("movie_only", media_types=["movie"])
    rows = {
        "demo_panel": row,
        "off_panel": inactive,
        "movie_only": movie_only,
    }
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.installation", lambda pid: rows.get(pid)
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.is_installation_active_and_enabled",
        lambda pid, r: bool(
            r and r.get("state") == "active" and r.get("enabled", True)
        ),
    )

    assert (
        client.post("/api/plugins/demo_panel/media-panel-action", json={}).status_code
        == 401
    )
    assert (
        client.post(
            "/api/plugins/BAD-ID/media-panel-action", json={}, headers=headers
        ).status_code
        == 404
    )
    for bad_body in (
        "not-json",
        {"action": "", "target": {"media_type": "movie", "id": 1}},
        {"action": "run\n", "target": {"media_type": "movie", "id": 1}},
        {"action": "run", "target": "movie:1"},
        {"action": "run", "target": {"media_type": "bogus", "id": 1}},
        {
            "action": "run",
            "target": {"media_type": "movie", "id": 1, "video_path": "/etc/passwd"},
        },
        {
            "action": "run",
            "target": {"media_type": "movie", "id": 1, "entity": "league"},
        },
        {
            "action": "run",
            "target": {"media_type": "sports", "id": 1, "entity": "team"},
        },
        {"action": "run", "target": {"media_type": "movie", "id": 1}, "params": []},
    ):
        if isinstance(bad_body, str):
            resp = client.post(
                "/api/plugins/demo_panel/media-panel-action",
                data=bad_body,
                content_type="text/plain",
                headers=headers,
            )
        else:
            resp = client.post(
                "/api/plugins/demo_panel/media-panel-action",
                json=bad_body,
                headers=headers,
            )
        assert resp.status_code == 400, bad_body

    assert (
        client.post(
            "/api/plugins/off_panel/media-panel-action",
            json={"action": "run", "target": {"media_type": "movie", "id": 1}},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/plugins/movie_only/media-panel-action",
            json={"action": "run", "target": {"media_type": "series", "id": 1}},
            headers=headers,
        ).status_code
        == 403
    )

    def _rt(media_type: str, item_id: int, arr_id: int | None = None):
        return ResolvedTarget(
            media_type=media_type,
            item_id=item_id,
            arr_instance_id=arr_id,
            video_path="/secret/host/path.mkv",
            db_path="/secret/db/path.mkv",
            title="Item",
            year=2025,
            profile_id=1,
            series_id=item_id if media_type == "series" else None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )

    resolved_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "api.plugins.plugin_ui.host_ops.resolve_media_target",
        lambda t: (
            resolved_calls.append(("media", dict(t)))
            or _rt(t["media_type"], t["id"], t.get("arr_instance_id"))
        ),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.host_ops.resolve_series_target",
        lambda t: (
            resolved_calls.append(("series", dict(t)))
            or _rt("series", t["id"], t.get("arr_instance_id"))
        ),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.host_ops.resolve_sports_league_target",
        lambda t: (
            resolved_calls.append(("league", dict(t)))
            or _rt("sports", t["id"], t.get("arr_instance_id"))
        ),
    )

    fake_ctx = SimpleNamespace(plugin_id="demo_panel")
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.optional_context_config",
        lambda pid: (
            fake_ctx,
            {"mode": "fast"},
            {"api_key": "s3cr3t"},
        ),  # pragma: allowlist secret
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host._secrets_for",
        lambda ctx, cfg, sec: {"api_key": sec["api_key"]},
    )

    calls: list[dict] = []

    def fake_call_plugin(plugin_id, op, params, **kwargs):
        calls.append(
            {"plugin_id": plugin_id, "op": op, "params": params, "kwargs": kwargs}
        )
        return {"ok": True, "echo": params["action"]}

    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.call_plugin", fake_call_plugin
    )

    ok_movie = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={
            "action": "inspect",
            "target": {"media_type": "movie", "id": 12, "arr_instance_id": 2},
            "params": {"limit": 5},
        },
        headers=headers,
    )
    assert ok_movie.status_code == 200
    assert ok_movie.get_json() == {"data": {"ok": True, "echo": "inspect"}}
    assert resolved_calls[-1] == (
        "media",
        {"media_type": "movie", "id": 12, "arr_instance_id": 2},
    )
    assert calls[-1] == {
        "plugin_id": "demo_panel",
        "op": "run_action",
        "params": {
            "action": "inspect",
            "target": {"media_type": "movie", "id": 12, "arr_instance_id": 2},
            "params": {"limit": 5},
            "config": {"mode": "fast"},
        },
        "kwargs": {
            "secrets": {"api_key": "s3cr3t"},  # pragma: allowlist secret
            "heavy": False,
            "network": False,
            "allow_video_path_from_params": False,
            "spillover_io": True,
        },
    }

    ok_series = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={"action": "sync", "target": {"media_type": "series", "id": 77}},
        headers=headers,
    )
    assert ok_series.status_code == 200
    assert resolved_calls[-1][0] == "series"
    assert calls[-1]["params"]["target"] == {
        "media_type": "series",
        "id": 77,
        "arr_instance_id": None,
    }

    ok_league = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={
            "action": "standings",
            "target": {
                "media_type": "sports",
                "id": 9,
                "arr_instance_id": 3,
                "entity": "league",
            },
        },
        headers=headers,
    )
    assert ok_league.status_code == 200
    assert resolved_calls[-1][0] == "league"
    assert calls[-1]["params"]["target"] == {
        "media_type": "sports",
        "id": 9,
        "arr_instance_id": 3,
        "entity": "league",
    }

    ok_event = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={"action": "event_info", "target": {"media_type": "sports", "id": 9}},
        headers=headers,
    )
    assert ok_event.status_code == 200
    assert resolved_calls[-1][0] == "media"
    assert "entity" not in calls[-1]["params"]["target"]

    monkeypatch.setattr(
        "api.plugins.plugin_ui.host_ops.resolve_media_target",
        lambda _t: (_ for _ in ()).throw(
            HostCallError("not_found", "Movie 99 not found.")
        ),
    )
    missing_resp = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={"action": "inspect", "target": {"media_type": "movie", "id": 99}},
        headers=headers,
    )
    assert missing_resp.status_code == 404
    assert missing_resp.get_json() == {"error": "Movie 99 not found."}

    monkeypatch.setattr(
        "api.plugins.plugin_ui.host_ops.resolve_media_target",
        lambda t: _rt("movie", t["id"]),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.call_plugin",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            PluginHostError("Backend unavailable", code="unavailable", status_code=503)
        ),
    )
    err_resp = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={"action": "inspect", "target": {"media_type": "movie", "id": 12}},
        headers=headers,
    )
    assert err_resp.status_code == 503
    assert err_resp.get_json() == {"error": "Backend unavailable"}


def test_resolve_series_and_sports_league_targets(monkeypatch):
    from provider_hub import host_ops
    from provider_hub.runtime.errors import HostCallError

    fake_show = SimpleNamespace(
        sonarrSeriesId=42,
        arr_instance_id=2,
        path="/tv/Example",
        title="Example Show",
        year="2024",
        profileId=3,
    )
    fake_league = SimpleNamespace(
        id=7,
        arr_instance_id=5,
        path="/sports/League",
        title="Premier League",
        profileId=4,
    )

    class _FakeResult:
        def __init__(self, row):
            self._row = row

        def scalar_one_or_none(self):
            return self._row

    current_row = {"value": fake_show}
    monkeypatch.setattr(
        "app.database.database.execute", lambda _stmt: _FakeResult(current_row["value"])
    )
    monkeypatch.setattr(host_ops, "resolve_instance_id", lambda kind, iid, key: iid)

    rt_show = host_ops.resolve_series_target(
        {"media_type": "series", "id": 42, "arr_instance_id": 2}
    )
    assert (rt_show.media_type, rt_show.item_id, rt_show.arr_instance_id) == (
        "series",
        42,
        2,
    )
    assert rt_show.title == "Example Show"

    current_row["value"] = None
    with pytest.raises(HostCallError) as exc_info:
        host_ops.resolve_series_target({"media_type": "series", "id": 42})
    assert exc_info.value.code == "not_found"

    current_row["value"] = fake_league
    rt_league = host_ops.resolve_sports_league_target(
        {"media_type": "sports", "id": 7, "arr_instance_id": 5}
    )
    assert (rt_league.media_type, rt_league.item_id, rt_league.arr_instance_id) == (
        "sports",
        7,
        5,
    )
    assert rt_league.title == "Premier League"

    with pytest.raises(HostCallError) as bad_exc:
        host_ops.resolve_sports_league_target({"media_type": "movie", "id": 7})
    assert bad_exc.value.code == "invalid"
