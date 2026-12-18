# coding=utf-8
"""Generic host endpoint for serving sandboxed plugin-bundled static UI assets.

Exposes:
- ``GET /api/plugins/<plugin_id>/ui/<asset_path>``: serve read-only manifest-pinned
  static assets strictly inside the active plugin bundle's ``ui/`` directory with
  lockdown CSP and nosniff headers.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from flask import Response
from flask_restx import Namespace, Resource

from provider_hub import plugin_host
from provider_hub.plugin_manifest import PLUGIN_ID_RE
from provider_hub.state import provider_hub_dir
from provider_hub.venv import validated_bundle_path

api_ns_plugin_ui = Namespace(
    "Plugin UI",
    description="Generic sandboxed static UI assets for installed plugins",
)

_ALLOWED_UI_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}
_MAX_UI_ASSET_BYTES = 2 * 1024 * 1024  # 2 MiB
_UI_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'none'"
)


def _safe_ui_asset(plugin_id: str, asset_path: str) -> tuple[bytes, str] | None:
    """Resolve and read one manifest-pinned static file strictly inside ``<bundle>/ui/``."""
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        return None
    if not isinstance(asset_path, str) or not asset_path or "\x00" in asset_path:
        return None
    if asset_path.startswith("/") or "\\" in asset_path:
        return None

    rel = PurePosixPath(asset_path)
    if any(part in ("", ".", "..") for part in rel.parts):
        return None
    mime = _ALLOWED_UI_MIME.get(rel.suffix.lower())
    if mime is None:
        return None

    row = plugin_host.installation(plugin_id)
    if row is None or not plugin_host.is_live(row):
        return None
    manifest = row.get("manifest")
    if not isinstance(manifest, Mapping) or not isinstance(manifest.get("ui"), Mapping):
        return None
    manifest_files = manifest.get("files")
    declared_key = f"ui/{rel.as_posix()}"
    if not isinstance(manifest_files, Mapping) or declared_key not in manifest_files:
        return None

    active_path = row.get("active_path")
    if not isinstance(active_path, str) or not active_path:
        return None
    bundle = validated_bundle_path(provider_hub_dir(), active_path)
    if bundle is None or bundle.is_symlink():
        return None

    ui_root = bundle / "ui"
    try:
        root_st = os.lstat(ui_root)
    except OSError:
        return None
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return None

    cursor = ui_root
    for part in rel.parts:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        real_root = Path(os.path.realpath(ui_root))
        real_target = Path(os.path.realpath(cursor))
        if not real_target.is_relative_to(real_root):
            return None
        fd = os.open(real_target, flags)
    except OSError:
        return None

    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode) or st_fd.st_size > _MAX_UI_ASSET_BYTES:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(_MAX_UI_ASSET_BYTES + 1)
        if len(data) > _MAX_UI_ASSET_BYTES:
            return None
        return data, mime
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


@api_ns_plugin_ui.route("plugins/<string:plugin_id>/ui/<path:asset_path>")
class PluginUiAsset(Resource):
    @api_ns_plugin_ui.response(200, "Static plugin UI asset")
    @api_ns_plugin_ui.response(404, "Not Found")
    def get(self, plugin_id: str, asset_path: str):
        asset = _safe_ui_asset(plugin_id, asset_path)
        if asset is None:
            return {"error": "UI asset not found"}, 404
        data, mime = asset
        resp = Response(data, status=200, content_type=mime)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = _UI_CSP
        return resp
