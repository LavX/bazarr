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
