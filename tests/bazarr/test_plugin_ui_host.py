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

from api.plugins.plugin_ui import _safe_ui_asset, api_ns_plugin_ui
from provider_hub.plugin_host import _ui_settings_panel
from provider_hub.plugin_manifest import (
    MEDIA_PANEL_TYPES,
    ManifestValidationError,
    UI_MEDIA_TYPES,
    parse_plugin_manifest,
)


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
    svg = '<svg xmlns="http://www.w3.org/2000/svg"></svg>'
    css = "body { color: #111; }"
    js = "console.log('ok');"
    data_json = '{"ok": true}'
    (ui_dir / "index.html").write_text(html, encoding="utf-8")
    (ui_dir / "icon.svg").write_text(svg, encoding="utf-8")
    (ui_dir / "style.css").write_text(css, encoding="utf-8")
    (ui_dir / "app.js").write_text(js, encoding="utf-8")
    (ui_dir / "data.json").write_text(data_json, encoding="utf-8")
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
            "ui/icon.svg": _sha(svg),
            "ui/style.css": _sha(css),
            "ui/app.js": _sha(js),
            "ui/data.json": _sha(data_json),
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
    html_csp = resp.headers["Content-Security-Policy"]
    assert "sandbox allow-scripts;" in html_csp
    assert "allow-same-origin" not in html_csp
    assert "object-src 'none'" in html_csp
    assert "frame-src 'none'" in html_csp
    assert "script-src 'self'" in html_csp
    assert "connect-src 'none'" in html_csp
    assert "frame-ancestors 'self'" in html_csp
    assert "base-uri 'none'" in html_csp
    assert "form-action 'none'" in html_csp

    svg_resp = client.get("/api/plugins/demo_ui_plugin/ui/icon.svg")
    assert svg_resp.status_code == 200
    svg_csp = svg_resp.headers["Content-Security-Policy"]
    assert "sandbox;" in svg_csp
    assert "allow-scripts" not in svg_csp
    assert "allow-same-origin" not in svg_csp
    assert "script-src 'none'" in svg_csp
    assert svg_resp.headers["X-Content-Type-Options"] == "nosniff"

    for sub_asset in ("app.js", "style.css", "data.json"):
        sub_resp = client.get(f"/api/plugins/demo_ui_plugin/ui/{sub_asset}")
        assert sub_resp.status_code == 200
        assert sub_resp.headers["X-Content-Type-Options"] == "nosniff"
        assert "sandbox" not in sub_resp.headers.get("Content-Security-Policy", "")

    missing_asset = client.get("/api/plugins/demo_ui_plugin/ui/undeclared.js")
    assert missing_asset.status_code == 404
    assert missing_asset.get_json()["code"] == "not_found"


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
    permissions: list[str] | None = None,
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
            "permissions": list(permissions or ()),
            "files": files,
            "ui": {"entry": entry, "media_panel": panel},
        },
    }


def test_ui_bridge_sdk_route(tmp_path: Path, monkeypatch):
    client = _make_ui_client(monkeypatch)
    missing = tmp_path / "bazarr-ui-bridge.v1.js"
    monkeypatch.setattr("api.plugins.plugin_ui._ui_bridge_path", lambda: missing)
    missing_bridge = client.get("/api/plugins/_sdk/ui-bridge.v1.js")
    assert missing_bridge.status_code == 404
    assert missing_bridge.get_json()["code"] == "not_found"

    target = tmp_path / "real-bridge.js"
    target.write_text("window.BazarrPluginUI = {};\n", encoding="utf-8")
    os.symlink(target, missing)
    missing_bridge = client.get("/api/plugins/_sdk/ui-bridge.v1.js")
    assert missing_bridge.status_code == 404
    assert missing_bridge.get_json()["code"] == "not_found"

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

    assert MEDIA_PANEL_TYPES == frozenset(
        {"movie", "series", "episode", "source", "sports", "sports_event"}
    )
    assert UI_MEDIA_TYPES == MEDIA_PANEL_TYPES
    assert client.get("/api/plugins/media-panels?media_type=movie").status_code == 401
    for bad_query in (
        "/api/plugins/media-panels",
        "/api/plugins/media-panels?media_type=invalid",
        "/api/plugins/media-panels?media_type=source_group",
    ):
        bad_resp = client.get(bad_query, headers=headers)
        assert bad_resp.status_code == 400
        assert bad_resp.get_json()["code"] == "invalid_request"

    installations = {
        "zeta_ext": _media_panel_row("zeta_ext", label="Zeta", media_types=["movie"]),
        "alpha_ext": _media_panel_row(
            "alpha_ext",
            label="Alpha",
            icon="wand",
            media_types=["movie", "episode", "series"],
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
                "media_types": ["movie", "episode", "series"],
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
    for valid_type in (
        "movie",
        "series",
        "episode",
        "sports",
        "sports_event",
        "source",
    ):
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
        "demo_panel",
        media_types=["movie", "series", "episode", "sports", "sports_event", "source"],
    )
    net_panel = _media_panel_row(
        "net_panel", media_types=["movie"], permissions=["network"]
    )
    inactive = _media_panel_row("off_panel", enabled=False)
    movie_only = _media_panel_row("movie_only", media_types=["movie"])
    rows = {
        "demo_panel": row,
        "net_panel": net_panel,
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
    bad_id_resp = client.post(
        "/api/plugins/BAD-ID/media-panel-action", json={}, headers=headers
    )
    assert bad_id_resp.status_code == 404
    assert bad_id_resp.get_json()["code"] == "not_found"
    for bad_body in (
        "not-json",
        {"action": "", "target": {"media_type": "movie", "id": 1}},
        {"action": "run\n", "target": {"media_type": "movie", "id": 1}},
        {"action": "run", "target": "movie:1"},
        {"action": "run", "target": {"media_type": "bogus", "id": 1}},
        {"action": "run", "target": {"media_type": "source_group", "id": 1}},
        {
            "action": "run",
            "target": {"media_type": "sports_event", "id": 1, "entity": "event"},
        },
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
        {
            "action": "run",
            "target": {"media_type": "sports", "id": 1, "entity": "event"},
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
        assert resp.get_json()["code"] == "invalid_request", bad_body

    off_resp = client.post(
        "/api/plugins/off_panel/media-panel-action",
        json={"action": "run", "target": {"media_type": "movie", "id": 1}},
        headers=headers,
    )
    assert off_resp.status_code == 404
    assert off_resp.get_json()["code"] == "not_found"
    wrong_type_resp = client.post(
        "/api/plugins/movie_only/media-panel-action",
        json={"action": "run", "target": {"media_type": "series", "id": 1}},
        headers=headers,
    )
    assert wrong_type_resp.status_code == 403
    assert wrong_type_resp.get_json()["code"] == "denied"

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

    ok_default_sports = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={"action": "league_default", "target": {"media_type": "sports", "id": 9}},
        headers=headers,
    )
    assert ok_default_sports.status_code == 200
    assert resolved_calls[-1][0] == "league"
    assert calls[-1]["params"]["target"]["entity"] == "league"

    ok_episode = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={
            "action": "ep_inspect",
            "target": {"media_type": "episode", "id": 44, "arr_instance_id": 1},
        },
        headers=headers,
    )
    assert ok_episode.status_code == 200
    assert resolved_calls[-1] == (
        "media",
        {"media_type": "episode", "id": 44, "arr_instance_id": 1},
    )
    assert calls[-1]["params"]["target"] == {
        "media_type": "episode",
        "id": 44,
        "arr_instance_id": 1,
    }

    ok_sports_event = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={
            "action": "match_info",
            "target": {"media_type": "sports_event", "id": 55, "arr_instance_id": 3},
        },
        headers=headers,
    )
    assert ok_sports_event.status_code == 200
    assert resolved_calls[-1] == (
        "media",
        {"media_type": "sports", "id": 55, "arr_instance_id": 3},
    )
    assert calls[-1]["params"]["target"] == {
        "media_type": "sports",
        "entity": "event",
        "id": 55,
        "arr_instance_id": 3,
    }

    ok_net = client.post(
        "/api/plugins/net_panel/media-panel-action",
        json={"action": "fetch", "target": {"media_type": "movie", "id": 12}},
        headers=headers,
    )
    assert ok_net.status_code == 200
    assert calls[-1]["kwargs"]["network"] is True

    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.optional_context_config",
        lambda pid: (SimpleNamespace(plugin_id=pid, page=None), {}, {}),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host._secrets_for",
        lambda *_a: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    ok_panel_only = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={"action": "ping", "target": {"media_type": "movie", "id": 12}},
        headers=headers,
    )
    assert ok_panel_only.status_code == 200
    assert calls[-1]["kwargs"]["secrets"] is None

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
    assert missing_resp.get_json() == {
        "error": "Movie 99 not found.",
        "code": "not_found",
    }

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
    assert err_resp.get_json() == {
        "error": "Backend unavailable",
        "code": "unavailable",
    }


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


def test_spa_shell_sets_frame_src_self_csp(monkeypatch):
    from app.config import settings
    from app.ui import _with_frame_src_self, catch_all

    assert _with_frame_src_self(None) == "frame-src 'self'"
    assert _with_frame_src_self("") == "frame-src 'self'"
    assert (
        _with_frame_src_self("default-src 'self'; object-src 'none';")
        == "default-src 'self'; object-src 'none'; frame-src 'self'"
    )
    assert (
        _with_frame_src_self("default-src 'self'; frame-src 'none'")
        == "default-src 'self'; frame-src 'none'"
    )

    monkeypatch.setattr(settings.auth, "type", "None")
    monkeypatch.setattr(settings.auth, "apikey", _TEST_API_KEY)
    monkeypatch.setattr("app.ui.render_template", lambda *_a, **_kw: "<html></html>")
    monkeypatch.setattr("app.ui.database.scalar", lambda *_a, **_kw: "1")
    app = Flask(__name__)
    with app.test_request_context("/"):
        resp = catch_all("")
    assert resp.headers["Content-Security-Policy"] == "frame-src 'self'"


def test_ui_slots_and_panel_action_endpoints(monkeypatch):
    client = _make_ui_client(monkeypatch)
    headers = {"X-API-KEY": _TEST_API_KEY}

    def _slot_row(
        plugin_id: str,
        *,
        name: str = "Slot Plugin",
        kind: str = "extension",
        kind_api: str = "bazarr.extension.v1",
        ui: dict,
        files: dict | None = None,
        enabled: bool = True,
        state: str = "active",
        version: str = "1.0.0",
        permissions: list[str] | None = None,
    ) -> dict:
        default_files = {
            "entry.py": _sha("pass"),
            "ui/index.html": _sha("<html></html>"),
            "ui/page.html": _sha("<html></html>"),
            "ui/widget.html": _sha("<html></html>"),
        }
        return {
            "provider_id": plugin_id,
            "kind": kind,
            "state": state,
            "enabled": enabled,
            "active_version": version,
            "manifest": {
                "schema_version": 2,
                "id": plugin_id,
                "name": name,
                "version": version,
                "kind": kind,
                "kind_api": kind_api,
                "permissions": list(permissions or ()),
                "files": default_files if files is None else files,
                "ui": ui,
            },
        }

    rows = {
        "zeta_ext": _slot_row(
            "zeta_ext",
            name="Zeta",
            ui={
                "entry": "ui/index.html",
                "pages": [{"id": "z_page", "label": "Zeta", "icon": "globe"}],
                "widgets": [
                    {"id": "z_w", "label": "Zeta Widget", "size": "full", "height": 320}
                ],
            },
            permissions=["network"],
        ),
        "alpha_ext": _slot_row(
            "alpha_ext",
            name="Alpha",
            ui={
                "pages": [
                    {
                        "id": "a_page",
                        "label": "alpha",
                        "entry": "ui/page.html",
                        "full_bleed": True,
                    },
                    {"id": "missing", "label": "Missing", "entry": "ui/missing.html"},
                ],
                "widgets": [
                    {"id": "a_w", "label": "Alpha Widget", "entry": "ui/widget.html"}
                ],
            },
            version="2.0.0",
        ),
        "off_ext": _slot_row(
            "off_ext",
            enabled=False,
            ui={
                "pages": [{"id": "off", "label": "Off", "entry": "ui/page.html"}],
                "widgets": [{"id": "off", "label": "Off", "entry": "ui/widget.html"}],
            },
        ),
        "escape_ext": _slot_row(
            "escape_ext",
            ui={"pages": [{"id": "bad", "label": "Bad", "entry": "ui/../secret.html"}]},
        ),
        "tr_ext": _slot_row(
            "tr_ext",
            kind="translator",
            kind_api="bazarr.translator.v1",
            ui={"pages": [{"id": "dash", "label": "Dash", "entry": "ui/page.html"}]},
        ),
    }
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.load_installations", lambda: rows
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.installation", lambda pid: rows.get(pid)
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.is_installation_active_and_enabled",
        lambda pid, r: bool(
            r and r.get("state") == "active" and r.get("enabled", True)
        ),
    )

    assert client.get("/api/plugins/ui-slots").status_code == 401
    slots_resp = client.get("/api/plugins/ui-slots", headers=headers)
    assert slots_resp.status_code == 200
    assert slots_resp.get_json() == {
        "pages": [
            {
                "plugin_id": "alpha_ext",
                "plugin_name": "Alpha",
                "version": "2.0.0",
                "id": "a_page",
                "label": "alpha",
                "icon": "puzzle",
                "full_bleed": True,
                "url": "/api/plugins/alpha_ext/ui/page.html",
            },
            {
                "plugin_id": "tr_ext",
                "plugin_name": "Slot Plugin",
                "version": "1.0.0",
                "id": "dash",
                "label": "Dash",
                "icon": "puzzle",
                "full_bleed": False,
                "url": "/api/plugins/tr_ext/ui/page.html",
            },
            {
                "plugin_id": "zeta_ext",
                "plugin_name": "Zeta",
                "version": "1.0.0",
                "id": "z_page",
                "label": "Zeta",
                "icon": "globe",
                "full_bleed": False,
                "url": "/api/plugins/zeta_ext/ui/index.html",
            },
        ],
        "widgets": [
            {
                "plugin_id": "alpha_ext",
                "plugin_name": "Alpha",
                "version": "2.0.0",
                "id": "a_w",
                "label": "Alpha Widget",
                "size": "half",
                "height": 240,
                "url": "/api/plugins/alpha_ext/ui/widget.html",
            },
            {
                "plugin_id": "zeta_ext",
                "plugin_name": "Zeta",
                "version": "1.0.0",
                "id": "z_w",
                "label": "Zeta Widget",
                "size": "full",
                "height": 320,
                "url": "/api/plugins/zeta_ext/ui/index.html",
            },
        ],
    }

    assert (
        client.post("/api/plugins/alpha_ext/panel-action", json={}).status_code == 401
    )
    assert (
        client.post(
            "/api/plugins/BAD-ID/panel-action", json={}, headers=headers
        ).status_code
        == 404
    )
    for bad_body in (
        {
            "panel_kind": "page",
            "panel_id": "a_page",
            "action": "run",
            "target": {"media_type": "movie", "id": 1},
        },
        {"panel_kind": "page", "panel_id": "a_page", "action": "run", "extra": True},
        {"panel_kind": "media", "panel_id": "a_page", "action": "run"},
        {"panel_kind": "page", "panel_id": "constructor", "action": "run"},
        {"panel_kind": "page", "panel_id": "Bad", "action": "run"},
        {"panel_kind": "page", "panel_id": "a_page", "action": ""},
        {"panel_kind": "page", "panel_id": "a_page", "action": "run", "params": []},
    ):
        resp = client.post(
            "/api/plugins/alpha_ext/panel-action", json=bad_body, headers=headers
        )
        assert resp.status_code == 400, bad_body
        assert resp.get_json()["code"] == "invalid_request"

    for pid, body in (
        ("alpha_ext", {"panel_kind": "page", "panel_id": "unknown", "action": "run"}),
        (
            "alpha_ext",
            {"panel_kind": "dashboard_widget", "panel_id": "a_page", "action": "run"},
        ),
        ("off_ext", {"panel_kind": "page", "panel_id": "off", "action": "run"}),
    ):
        resp = client.post(
            f"/api/plugins/{pid}/panel-action", json=body, headers=headers
        )
        assert resp.status_code == 404, (pid, body)

    calls: list[dict] = []
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.optional_context_config",
        lambda pid: (
            SimpleNamespace(plugin_id=pid),
            {"k": "v"},
            {"tok": "secret-val"},  # pragma: allowlist secret
        ),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host._secrets_for",
        lambda _ctx, _cfg, sec: dict(sec),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.call_plugin",
        lambda pid, op, params, **kw: (
            calls.append({"plugin_id": pid, "op": op, "params": params, "kwargs": kw})
            or {"ok": True}
        ),
    )

    unsupported = client.post(
        "/api/plugins/tr_ext/panel-action",
        json={"panel_kind": "page", "panel_id": "dash", "action": "refresh"},
        headers=headers,
    )
    assert unsupported.status_code == 400
    assert unsupported.get_json()["code"] == "invalid_request"
    assert calls == []

    ok_page = client.post(
        "/api/plugins/alpha_ext/panel-action",
        json={
            "panel_kind": "page",
            "panel_id": "a_page",
            "action": "refresh",
            "params": {"page": 2},
        },
        headers=headers,
    )
    assert ok_page.status_code == 200
    assert ok_page.get_json() == {"data": {"ok": True}}
    assert "target" not in calls[-1]["params"]
    assert calls[-1]["params"] == {
        "action": "refresh",
        "params": {"page": 2},
        "config": {"k": "v"},
    }
    assert calls[-1]["kwargs"]["network"] is False
    assert calls[-1]["kwargs"]["allow_video_path_from_params"] is False
    assert calls[-1]["kwargs"]["secrets"] == {
        "tok": "secret-val"
    }  # pragma: allowlist secret

    ok_widget = client.post(
        "/api/plugins/zeta_ext/panel-action",
        json={"panel_kind": "dashboard_widget", "panel_id": "z_w", "action": "stats"},
        headers=headers,
    )
    assert ok_widget.status_code == 200
    assert "target" not in calls[-1]["params"]
    assert calls[-1]["kwargs"]["network"] is True


def test_resolve_source_group_target_and_media_panel_action(monkeypatch):
    from provider_hub import host_ops
    from provider_hub.runtime.errors import HostCallError

    fake_show_group = SimpleNamespace(
        id=11,
        kind="show",
        group_key="/tv/Fullmetal Alchemist",
        title="Fullmetal Alchemist",
        year="2009",
        profile_id=2,
        tmdb_id="31911",
        tvdb_id=85249,
        imdb_id="tt1355642",
    )
    fake_league_group = SimpleNamespace(
        id=12,
        kind="league",
        group_key="/sports/Formula 1",
        title="Formula 1",
        year=None,
        profile_id=3,
        tmdb_id=None,
        tvdb_id=None,
        imdb_id=None,
    )
    groups = {11: fake_show_group, 12: fake_league_group}
    monkeypatch.setattr(
        "media_sources.repository.get_group", lambda gid: groups.get(gid)
    )

    rt_show = host_ops.resolve_source_group_target(
        {"media_type": "source", "id": 11, "entity": "group"}
    )
    assert rt_show.media_type == "source"
    assert rt_show.item_id == 11
    assert rt_show.entity == "group"
    assert rt_show.source_group_id == 11
    assert rt_show.source_kind == "show"
    assert rt_show.tmdb_id == "31911"
    assert rt_show.tvdb_id == 85249
    assert rt_show.imdb_id == "tt1355642"
    assert rt_show.year == 2009

    rt_league = host_ops.resolve_source_group_target(
        {"media_type": "source", "id": 12, "entity": "group"}
    )
    assert rt_league.source_kind == "league"
    assert rt_league.source_group_id == 12
    assert rt_league.entity == "group"

    with pytest.raises(HostCallError) as missing_exc:
        host_ops.resolve_source_group_target({"media_type": "source", "id": 999})
    assert missing_exc.value.code == "not_found"

    with pytest.raises(HostCallError) as bad_type_exc:
        host_ops.resolve_source_group_target({"media_type": "movie", "id": 11})
    assert bad_type_exc.value.code == "invalid"

    # Verify /api/plugins/<id>/media-panel-action accepts media_type="source", entity="group".
    client = _make_ui_client(monkeypatch)
    headers = {"X-API-KEY": _TEST_API_KEY}
    demo_row = {
        "provider_id": "demo_panel",
        "kind": "extension",
        "state": "active",
        "enabled": True,
        "active_version": "1.0.0",
        "manifest": {
            "schema_version": 2,
            "id": "demo_panel",
            "name": "Demo Panel",
            "version": "1.0.0",
            "kind": "extension",
            "kind_api": "bazarr.extension.v1",
            "permissions": [],
            "files": {"entry.py": _sha("pass"), "ui/panel.html": _sha("<html></html>")},
            "ui": {
                "entry": "ui/panel.html",
                "media_panel": {
                    "label": "Demo Panel",
                    "icon": "puzzle",
                    "media_types": ["source"],
                },
            },
        },
    }
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.installation",
        lambda pid: demo_row if pid == "demo_panel" else None,
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.is_installation_active_and_enabled",
        lambda _pid, r: bool(r and r.get("state") == "active" and r.get("enabled")),
    )
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.optional_context_config",
        lambda pid: (SimpleNamespace(plugin_id=pid, page=None), {}, {}),
    )
    calls: list[dict] = []
    monkeypatch.setattr(
        "api.plugins.plugin_ui.plugin_host.call_plugin",
        lambda pid, op, params, **kwargs: (
            calls.append({"pid": pid, "op": op, "params": params, "kwargs": kwargs})
            or {"ok": True}
        ),
    )

    bad_entity = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={
            "action": "inspect",
            "target": {"media_type": "source", "id": 11, "entity": "bogus"},
        },
        headers=headers,
    )
    assert bad_entity.status_code == 400

    ok_group = client.post(
        "/api/plugins/demo_panel/media-panel-action",
        json={
            "action": "inspect",
            "target": {"media_type": "source", "id": 11, "entity": "group"},
        },
        headers=headers,
    )
    assert ok_group.status_code == 200
    assert calls[-1]["params"]["target"] == {
        "media_type": "source",
        "id": 11,
        "arr_instance_id": None,
        "entity": "group",
    }


def test_host_media_get_item_container_and_metadata_fields(monkeypatch):
    from provider_hub import host_ops

    monkeypatch.setattr(host_ops, "_subtitle_entries", lambda _rt: [])

    monkeypatch.setattr(
        host_ops,
        "resolve_series_target",
        lambda _t: host_ops.ResolvedTarget(
            media_type="series",
            item_id=10,
            arr_instance_id=1,
            video_path="",
            db_path="/tv/FMA",
            title="Fullmetal Alchemist",
            year=2009,
            profile_id=1,
            series_id=10,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
            tmdb_id="31911",
            tvdb_id=85249,
            imdb_id="tt1355642",
        ),
    )
    series_item = host_ops.host_media_call(
        {"op": "get_item", "target": {"media_type": "series", "id": 10}}, 5.0
    )["item"]
    assert series_item["target"] == {
        "media_type": "series",
        "id": 10,
        "arr_instance_id": 1,
    }
    assert series_item["tmdb_id"] == "31911"
    assert series_item["tvdb_id"] == 85249
    assert series_item["imdb_id"] == "tt1355642"
    assert series_item["series_id"] == 10
    assert series_item["entity"] is None

    monkeypatch.setattr(
        host_ops,
        "resolve_sports_league_target",
        lambda _t: host_ops.ResolvedTarget(
            media_type="sports",
            item_id=5,
            arr_instance_id=2,
            video_path="",
            db_path="/sports/F1",
            title="Formula 1",
            year=None,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
            entity="league",
            league_id=5,
            sport="Motorsport",
        ),
    )
    league_item = host_ops.host_media_call(
        {
            "op": "get_item",
            "target": {"media_type": "sports", "id": 5, "entity": "league"},
        },
        5.0,
    )["item"]
    assert league_item["target"] == {
        "media_type": "sports",
        "id": 5,
        "arr_instance_id": 2,
        "entity": "league",
    }
    assert league_item["entity"] == "league"
    assert league_item["league_id"] == 5
    assert league_item["sport"] == "Motorsport"

    monkeypatch.setattr(
        host_ops,
        "resolve_source_group_target",
        lambda _t: host_ops.ResolvedTarget(
            media_type="source",
            item_id=11,
            arr_instance_id=None,
            video_path="",
            db_path="/tv/FMA",
            title="Fullmetal Alchemist",
            year=2009,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
            entity="group",
            tmdb_id="31911",
            tvdb_id=85249,
            imdb_id="tt1355642",
            source_group_id=11,
            source_kind="show",
        ),
    )
    group_item = host_ops.host_media_call(
        {
            "op": "get_item",
            "target": {"media_type": "source", "id": 11, "entity": "group"},
        },
        5.0,
    )["item"]
    assert group_item["target"] == {
        "media_type": "source",
        "id": 11,
        "arr_instance_id": None,
        "entity": "group",
    }
    assert group_item["source_group_id"] == 11
    assert group_item["source_kind"] == "show"
    assert group_item["tvdb_id"] == 85249

    monkeypatch.setattr(
        host_ops,
        "resolve_media_target",
        lambda _t: host_ops.ResolvedTarget(
            media_type="episode",
            item_id=101,
            arr_instance_id=1,
            video_path="",
            db_path="/tv/FMA/S01E01.mkv",
            title="Fullmetal Alchemist - Ep 1",
            year=2009,
            profile_id=1,
            series_id=10,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
            tmdb_id="31911",
            tvdb_id=85249,
            imdb_id="tt1355642",
            season_number=1,
            episode_number=1,
            season=1,
        ),
    )
    ep_item = host_ops.host_media_call(
        {"op": "get_item", "target": {"media_type": "episode", "id": 101}}, 5.0
    )["item"]
    assert ep_item["series_id"] == 10
    assert ep_item["season_number"] == 1
    assert ep_item["episode_number"] == 1
    assert ep_item["season"] == 1
    assert ep_item["tvdb_id"] == 85249


def test_host_media_serialize_seasons_titles_and_profile_languages(monkeypatch):
    from provider_hub import host_ops

    monkeypatch.setattr(host_ops, "_subtitle_entries", lambda _rt: [])
    monkeypatch.setattr(
        host_ops,
        "_profile_languages",
        lambda pid: ["hu", "en"] if pid == 7 else [],
    )

    rt_series = host_ops.ResolvedTarget(
        media_type="series",
        item_id=10,
        arr_instance_id=1,
        video_path="",
        db_path="/tv/FMA",
        title="Fullmetal Alchemist",
        year=2009,
        profile_id=7,
        series_id=10,
        scene_name=None,
        raw_subtitles=[],
        missing_subtitles=[],
        audio_language=[],
        series_title="Fullmetal Alchemist",
        seasons=[1, 2],
    )
    ser = host_ops._serialize_target(rt_series)
    assert ser["series_title"] == "Fullmetal Alchemist"
    assert ser["league_title"] is None
    assert ser["seasons"] == [1, 2]
    assert ser["profile_languages"] == ["hu", "en"]

    rt_league = host_ops.ResolvedTarget(
        media_type="sports",
        item_id=5,
        arr_instance_id=2,
        video_path="",
        db_path="/sports/F1",
        title="Formula 1",
        year=None,
        profile_id=None,
        series_id=None,
        scene_name=None,
        raw_subtitles=[],
        missing_subtitles=[],
        audio_language=[],
        entity="league",
        league_id=5,
        league_title="Formula 1",
        sport="Motorsport",
        seasons=[2024, 2025],
    )
    leg = host_ops._serialize_target(rt_league)
    assert leg["league_title"] == "Formula 1"
    assert leg["seasons"] == [2024, 2025]
    assert leg["profile_languages"] == []


def test_host_media_list_items_filters_by_source_group_and_season(monkeypatch):
    from provider_hub import host_ops

    fake_items = [
        SimpleNamespace(
            id=1,
            group_id=11,
            kind="episode",
            season=1,
            year=2009,
            missing_subtitles="[]",
        ),
        SimpleNamespace(
            id=2,
            group_id=11,
            kind="episode",
            season=2,
            year=2010,
            missing_subtitles="[]",
        ),
        SimpleNamespace(
            id=3,
            group_id=99,
            kind="episode",
            season=1,
            year=2020,
            missing_subtitles="[]",
        ),
    ]
    monkeypatch.setattr(
        "media_sources.repository.list_items",
        lambda limit=50, offset=0: fake_items if offset == 0 else [],
    )
    monkeypatch.setattr(
        host_ops,
        "resolve_media_target",
        lambda tgt: host_ops.ResolvedTarget(
            media_type="source",
            item_id=tgt["id"],
            arr_instance_id=None,
            video_path="",
            db_path=f"/tv/ep{tgt['id']}.mkv",
            title=f"Ep {tgt['id']}",
            year=2009,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
            source_group_id=11 if tgt["id"] in (1, 2) else 99,
            source_kind="episode",
            season_number=1 if tgt["id"] in (1, 3) else 2,
            season=1 if tgt["id"] in (1, 3) else 2,
        ),
    )
    monkeypatch.setattr(host_ops, "_subtitle_entries", lambda _rt: [])
    monkeypatch.setattr(host_ops, "_profile_languages", lambda _pid: ["hu"])

    res = host_ops.host_media_call(
        {
            "op": "list_items",
            "media_types": ["source"],
            "source_group_id": 11,
            "season_number": 1,
        },
        5.0,
    )
    assert [it["target"]["id"] for it in res["items"]] == [1]
    assert res["items"][0]["profile_languages"] == ["hu"]


def test_host_media_list_items_scopes_episodes_by_arr_instance_id(monkeypatch):
    from provider_hub import host_ops

    captured_stmts = []
    episode_rows = [
        SimpleNamespace(
            sonarrEpisodeId=101,
            arr_instance_id=1,
            profileId=1,
            missing_subtitles="[]",
        ),
        SimpleNamespace(
            sonarrEpisodeId=202,
            arr_instance_id=2,
            profileId=1,
            missing_subtitles="[]",
        ),
    ]

    class _FakeExecResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    def _fake_execute(stmt):
        captured_stmts.append(stmt)
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        if "table_episodes.arr_instance_id = 2" in compiled:
            return _FakeExecResult([r for r in episode_rows if r.arr_instance_id == 2])
        return _FakeExecResult(episode_rows)

    monkeypatch.setattr("app.database.database.execute", _fake_execute)
    monkeypatch.setattr(host_ops, "resolve_instance_id", lambda kind, iid, key: iid)
    monkeypatch.setattr(
        host_ops,
        "resolve_media_target",
        lambda tgt, allow_legacy_unscoped=False: host_ops.ResolvedTarget(
            media_type="episode",
            item_id=tgt["id"],
            arr_instance_id=tgt.get("arr_instance_id"),
            video_path="",
            db_path=f"/tv/ep{tgt['id']}.mkv",
            title=f"Ep {tgt['id']}",
            year=2024,
            profile_id=1,
            series_id=1,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
            season_number=1,
            episode_number=1,
        ),
    )
    monkeypatch.setattr(host_ops, "_subtitle_entries", lambda _rt: [])
    monkeypatch.setattr(host_ops, "_profile_languages", lambda _pid: ["en"])

    res = host_ops.host_media_call(
        {
            "op": "list_items",
            "media_types": ["episode"],
            "series_id": 1,
            "arr_instance_id": 2,
        },
        5.0,
    )
    assert len(captured_stmts) == 1
    compiled_sql = str(
        captured_stmts[0].compile(compile_kwargs={"literal_binds": True})
    )
    assert "table_episodes.arr_instance_id = 2" in compiled_sql
    assert 'table_episodes."sonarrSeriesId" = 1' in compiled_sql
    assert [
        (it["target"]["id"], it["target"]["arr_instance_id"]) for it in res["items"]
    ] == [(202, 2)]
