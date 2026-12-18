# coding=utf-8
"""Generic host endpoint for serving sandboxed plugin-bundled static UI assets.

Exposes:
- ``GET /api/plugins/<plugin_id>/ui/<asset_path>``: serve read-only manifest-pinned
  static assets strictly inside the active plugin bundle's ``ui/`` directory with
  lockdown CSP and nosniff headers.
- ``GET /api/plugins/_sdk/ui-bridge.v1.js``: serve the vendored UI bridge helper JS
  for sandboxed plugin iframes.
- ``GET /api/plugins/media-panels``: list active, enabled plugins declaring
  ``ui.media_panel`` for a requested ``media_type``.
- ``POST /api/plugins/<plugin_id>/media-panel-action``: dispatch a scoped
  ``run_action`` call for an active plugin's declared ``ui.media_panel``.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from flask import Response, request
from flask_restx import Namespace, Resource

from api.utils import authenticate
from provider_hub import host_ops, plugin_host
from provider_hub.plugin_manifest import MEDIA_PANEL_TYPES, PLUGIN_ID_RE
from provider_hub.runtime.errors import HostCallError
from provider_hub.state import provider_hub_dir
from provider_hub.traits import is_installation_active_and_enabled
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
_UI_HTML_CSP = (
    "sandbox allow-scripts; "
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'none'; "
    "object-src 'none'; "
    "frame-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'none'"
)
_UI_SVG_CSP = (
    "sandbox; "
    "default-src 'none'; "
    "script-src 'none'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'none'; "
    "object-src 'none'; "
    "frame-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'none'"
)
_UI_SUBRESOURCE_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'none'"
)
_UI_BRIDGE_FILENAME = "bazarr-ui-bridge.v1.js"
_ACTION_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_BASE_TARGET_KEYS = frozenset(
    {"media_type", "id", "arr_instance_id", "arr_instance_key"}
)
_SPORTS_ENTITIES = frozenset({"league"})
_UNSET = object()


def _ui_bridge_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "provider_hub"
        / "sdk_dist"
        / "bazarr_plugin_sdk"
        / "ui"
        / _UI_BRIDGE_FILENAME
    )


def _read_regular_file(
    path: Path, max_bytes: int = _MAX_UI_ASSET_BYTES
) -> bytes | None:
    """Read one regular, non-symlink file capped at ``max_bytes``, or return None."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode) or st_fd.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _media_panel_descriptor(
    plugin_id: str, row: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Return the descriptor for an active, enabled plugin's ``ui.media_panel``, or None."""
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        return None
    if not is_installation_active_and_enabled(plugin_id, row) or row is None:
        return None
    manifest = row.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    ui = manifest.get("ui")
    if not isinstance(ui, Mapping):
        return None
    panel = ui.get("media_panel")
    if not isinstance(panel, Mapping):
        return None
    raw_types = panel.get("media_types")
    if not isinstance(raw_types, list):
        return None
    media_types: list[str] = []
    for item in raw_types:
        if (
            isinstance(item, str)
            and item in MEDIA_PANEL_TYPES
            and item not in media_types
        ):
            media_types.append(item)
    if not media_types:
        return None
    raw_entry = panel.get("entry") or ui.get("entry")
    if (
        not isinstance(raw_entry, str)
        or not raw_entry.startswith("ui/")
        or "\\" in raw_entry
        or "\x00" in raw_entry
    ):
        return None
    rel_text = raw_entry[len("ui/") :]
    rel = PurePosixPath(rel_text)
    if (
        not rel_text
        or rel.is_absolute()
        or any(part in ("", ".", "..") for part in rel.parts)
        or rel.suffix.lower() != ".html"
    ):
        return None
    rel_posix = rel.as_posix()
    manifest_files = manifest.get("files")
    if (
        not isinstance(manifest_files, Mapping)
        or f"ui/{rel_posix}" not in manifest_files
    ):
        return None
    raw_label = panel.get("label")
    label = (
        raw_label.strip()
        if isinstance(raw_label, str) and raw_label.strip()
        else str(manifest.get("name") or plugin_id).strip()
    )
    raw_icon = panel.get("icon")
    icon = (
        raw_icon.strip() if isinstance(raw_icon, str) and raw_icon.strip() else "puzzle"
    )
    version = str(row.get("active_version") or manifest.get("version") or "")
    return {
        "plugin_id": plugin_id,
        "label": label,
        "icon": icon,
        "url": f"/api/plugins/{plugin_id}/ui/{rel_posix}",
        "media_types": media_types,
        "version": version,
    }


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

    try:
        real_root = Path(os.path.realpath(ui_root))
        real_target = Path(os.path.realpath(cursor))
        if not real_target.is_relative_to(real_root):
            return None
    except OSError:
        return None
    data = _read_regular_file(real_target, _MAX_UI_ASSET_BYTES)
    if data is None:
        return None
    return data, mime


@api_ns_plugin_ui.route("plugins/_sdk/ui-bridge.v1.js")
class PluginUiBridgeSdk(Resource):
    # Static SDK script loaded by sandbox="allow-scripts" plugin iframes, which
    # have an opaque origin and cannot send X-API-KEY (matches PluginUiAsset).
    @api_ns_plugin_ui.response(200, "Vendored plugin UI bridge script")
    @api_ns_plugin_ui.response(404, "Not Found")
    def get(self):
        data = _read_regular_file(_ui_bridge_path(), _MAX_UI_ASSET_BYTES)
        if data is None:
            return {"error": "UI bridge SDK not found", "code": "not_found"}, 404
        resp = Response(data, status=200, content_type="text/javascript; charset=utf-8")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp


@api_ns_plugin_ui.route("plugins/media-panels")
class PluginMediaPanels(Resource):
    @authenticate
    @api_ns_plugin_ui.response(200, "Matching plugin media panels")
    @api_ns_plugin_ui.response(400, "Invalid media_type")
    @api_ns_plugin_ui.response(401, "Not Authenticated")
    def get(self):
        media_type = str(request.args.get("media_type") or "").strip().lower()
        if media_type not in MEDIA_PANEL_TYPES:
            allowed = ", ".join(sorted(MEDIA_PANEL_TYPES))
            return {
                "error": f"media_type must be one of: {allowed}.",
                "code": "invalid_request",
            }, 400
        installations = plugin_host.load_installations()
        panels: list[dict[str, Any]] = []
        for plugin_id, row in installations.items():
            descriptor = _media_panel_descriptor(str(plugin_id), row)
            if descriptor is not None and media_type in descriptor["media_types"]:
                panels.append(descriptor)
        panels.sort(key=lambda item: (item["label"].lower(), item["plugin_id"]))
        return {"panels": panels}, 200


@api_ns_plugin_ui.route("plugins/<string:plugin_id>/media-panel-action")
class PluginMediaPanelAction(Resource):
    @authenticate
    @api_ns_plugin_ui.response(200, "Action succeeded")
    @api_ns_plugin_ui.response(400, "Invalid request")
    @api_ns_plugin_ui.response(401, "Not Authenticated")
    @api_ns_plugin_ui.response(403, "Unsupported media type for plugin panel")
    @api_ns_plugin_ui.response(404, "Plugin, media panel, or target not found")
    def post(self, plugin_id: str):
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return {"error": "Plugin not found.", "code": "not_found"}, 404
        data = request.get_json(silent=True)
        if not isinstance(data, Mapping):
            return {
                "error": "JSON object body is required.",
                "code": "invalid_request",
            }, 400
        raw_action = data.get("action")
        if not isinstance(raw_action, str) or not _ACTION_ID_RE.fullmatch(raw_action):
            return {
                "error": "action must be a valid action identifier.",
                "code": "invalid_request",
            }, 400
        action = raw_action
        raw_target = data.get("target")
        if not isinstance(raw_target, Mapping):
            return {
                "error": "target must be an object.",
                "code": "invalid_request",
            }, 400
        target_media_type = str(raw_target.get("media_type") or "").strip().lower()
        if target_media_type not in MEDIA_PANEL_TYPES:
            allowed = ", ".join(sorted(MEDIA_PANEL_TYPES))
            return {
                "error": f"target.media_type must be one of: {allowed}.",
                "code": "invalid_request",
            }, 400
        allowed_keys = (
            _BASE_TARGET_KEYS | {"entity"}
            if target_media_type == "sports"
            else _BASE_TARGET_KEYS
        )
        unknown_keys = sorted(str(key) for key in raw_target if key not in allowed_keys)
        if unknown_keys:
            return {
                "error": f"target contains unsupported fields: {', '.join(unknown_keys)}.",
                "code": "invalid_request",
            }, 400
        entity = "league"
        if target_media_type == "sports" and raw_target.get("entity") is not None:
            raw_entity = raw_target.get("entity")
            if (
                not isinstance(raw_entity, str)
                or raw_entity.strip().lower() not in _SPORTS_ENTITIES
            ):
                return {
                    "error": "target.entity must be 'league'.",
                    "code": "invalid_request",
                }, 400
            entity = raw_entity.strip().lower()
        raw_params = data.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            params = dict(raw_params)
        else:
            return {
                "error": "params must be an object.",
                "code": "invalid_request",
            }, 400

        row = plugin_host.installation(plugin_id)
        panel = _media_panel_descriptor(plugin_id, row)
        if panel is None:
            return {
                "error": f"Plugin '{plugin_id}' has no active media panel.",
                "code": "not_found",
            }, 404
        if target_media_type not in panel["media_types"]:
            return {
                "error": f"Plugin '{plugin_id}' does not declare a media panel for '{target_media_type}'.",
                "code": "denied",
            }, 403

        clean_target: dict[str, Any] = {
            "media_type": target_media_type,
            "id": raw_target.get("id"),
        }
        if "arr_instance_id" in raw_target:
            clean_target["arr_instance_id"] = raw_target["arr_instance_id"]
        if "arr_instance_key" in raw_target:
            clean_target["arr_instance_key"] = raw_target["arr_instance_key"]
        try:
            if target_media_type == "series":
                rt = host_ops.resolve_series_target(clean_target)
            elif target_media_type == "sports" and entity == "league":
                rt = host_ops.resolve_sports_league_target(clean_target)
            else:
                rt = host_ops.resolve_media_target(clean_target)
        except HostCallError as exc:
            status = 404 if exc.code == "not_found" else 400
            return {"error": exc.message, "code": exc.code or "invalid"}, status

        canonical_target: dict[str, Any] = {
            "media_type": rt.media_type,
            "id": rt.item_id,
            "arr_instance_id": rt.arr_instance_id,
        }
        if target_media_type == "sports" and entity == "league":
            canonical_target["entity"] = "league"

        manifest = row.get("manifest") if isinstance(row, Mapping) else {}
        perms = manifest.get("permissions") if isinstance(manifest, Mapping) else ()
        allow_network = isinstance(perms, list) and "network" in perms

        try:
            ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
            call_secrets = (
                plugin_host._secrets_for(ctx, cfg, secrets)
                if ctx is not None and getattr(ctx, "page", _UNSET) is not None
                else None
            )
            result = plugin_host.call_plugin(
                plugin_id,
                "run_action",
                {
                    "action": action,
                    "target": canonical_target,
                    "params": params,
                    "config": cfg,
                },
                secrets=call_secrets or None,
                heavy=False,
                network=allow_network,
                allow_video_path_from_params=False,
                spillover_io=True,
            )
        except plugin_host.PluginHostError as exc:
            return {
                "error": exc.message,
                "code": exc.code or "internal",
            }, exc.status_code
        return {"data": result}, 200


@api_ns_plugin_ui.route("plugins/<string:plugin_id>/ui/<path:asset_path>")
class PluginUiAsset(Resource):
    @api_ns_plugin_ui.response(200, "Static plugin UI asset")
    @api_ns_plugin_ui.response(404, "Not Found")
    def get(self, plugin_id: str, asset_path: str):
        asset = _safe_ui_asset(plugin_id, asset_path)
        if asset is None:
            return {"error": "UI asset not found", "code": "not_found"}, 404
        data, mime = asset
        resp = Response(data, status=200, content_type=mime)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        ext = PurePosixPath(asset_path).suffix.lower()
        if ext == ".html":
            resp.headers["Content-Security-Policy"] = _UI_HTML_CSP
        elif ext == ".svg":
            resp.headers["Content-Security-Policy"] = _UI_SVG_CSP
        else:
            resp.headers["Content-Security-Policy"] = _UI_SUBRESOURCE_CSP
        return resp
