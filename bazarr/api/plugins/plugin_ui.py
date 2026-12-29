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
- ``GET /api/plugins/ui-slots``: list active, enabled plugins declaring
  ``ui.pages`` and ``ui.widgets``.
- ``POST /api/plugins/<plugin_id>/media-panel-action``: dispatch a scoped
  ``run_action`` call for an active plugin's declared ``ui.media_panel``.
- ``POST /api/plugins/<plugin_id>/panel-action``: dispatch a target-less
  ``run_action`` call for an active plugin's declared ``ui.pages`` or
  ``ui.widgets`` slot.
"""

from __future__ import annotations

import os
import re
import stat
from urllib.parse import quote
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from flask import Response, request
from flask_restx import Namespace, Resource

from api.utils import authenticate
from provider_hub import host_ops, plugin_host
from provider_hub.plugin_manifest import (
    MEDIA_PANEL_TYPES,
    PLUGIN_ID_RE,
    UI_ICON_ALLOWLIST,
    UI_MAX_PAGES,
    UI_MAX_WIDGETS,
    UI_RESERVED_SLOT_IDS,
    UI_SLOT_ID_RE,
    UI_SLOT_LABEL_MAX,
    UI_WIDGET_HEIGHT_DEFAULT,
    UI_WIDGET_HEIGHT_MAX,
    UI_WIDGET_HEIGHT_MIN,
    UI_WIDGET_SIZES,
)
from provider_hub.runtime.errors import HostCallError
from provider_hub.settings_schema import sdk_method_specs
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
_PANEL_ACTION_KEYS = frozenset({"panel_kind", "panel_id", "action", "params"})
_PANEL_ACTION_KINDS = frozenset({"page", "dashboard_widget"})
_NON_ACTION_KINDS = frozenset(
    {"service", "translator", "transcriber", "subtitle_provider"}
)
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


def _live_ui_manifest(
    plugin_id: str, row: Mapping[str, Any] | None
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """Return ``(manifest, ui)`` for an active, enabled plugin with a valid ID and ``ui`` object."""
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
    return manifest, ui


def _resolve_ui_entry_rel(raw_entry: Any, manifest: Mapping[str, Any]) -> str | None:
    """Validate and normalize a manifest-pinned ``ui/*.html`` entry relative to ``ui/``."""
    if (
        not isinstance(raw_entry, str)
        or not raw_entry.startswith("ui/")
        or "\\" in raw_entry
        or "\x00" in raw_entry
    ):
        return None
    rel_text = raw_entry[len("ui/") :]
    if not rel_text or any(part in ("", ".", "..") for part in rel_text.split("/")):
        return None
    rel = PurePosixPath(rel_text)
    if (
        rel.is_absolute()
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
    return rel_posix


def _media_panel_descriptor(
    plugin_id: str, row: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Return the descriptor for an active, enabled plugin's ``ui.media_panel``, or None."""
    live = _live_ui_manifest(plugin_id, row)
    if live is None or row is None:
        return None
    manifest, ui = live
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
    rel_posix = _resolve_ui_entry_rel(ui.get("entry"), manifest)
    if rel_posix is None:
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
        "url": _encode_plugin_ui_url(plugin_id, rel_posix),
        "media_types": media_types,
        "version": version,
    }


def _encode_plugin_ui_url(plugin_id: str, rel_posix: str) -> str:
    encoded_rel = "/".join(quote(seg, safe="") for seg in rel_posix.split("/"))
    return f"/api/plugins/{quote(plugin_id, safe='')}/ui/{encoded_rel}"


def _ui_slots_for_row(
    plugin_id: str, row: Mapping[str, Any] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(pages, widgets)`` descriptors for an active, enabled plugin."""
    live = _live_ui_manifest(plugin_id, row)
    if live is None or row is None:
        return [], []
    manifest, ui = live
    plugin_name = str(manifest.get("name") or plugin_id).strip()
    version = str(row.get("active_version") or manifest.get("version") or "")
    default_entry = ui.get("entry")
    pages: list[dict[str, Any]] = []
    raw_pages = ui.get("pages")
    if isinstance(raw_pages, list):
        seen_pages: set[str] = set()
        for item in raw_pages:
            if len(pages) >= UI_MAX_PAGES:
                break
            if not isinstance(item, Mapping):
                continue
            slot_id = item.get("id")
            if (
                not isinstance(slot_id, str)
                or not UI_SLOT_ID_RE.fullmatch(slot_id)
                or slot_id in UI_RESERVED_SLOT_IDS
                or slot_id in seen_pages
            ):
                continue
            raw_label = item.get("label")
            if not isinstance(raw_label, str) or not raw_label.strip():
                continue
            label = raw_label.strip()
            if len(label) > UI_SLOT_LABEL_MAX:
                continue
            raw_entry = (
                item.get("entry") if item.get("entry") is not None else default_entry
            )
            rel_posix = _resolve_ui_entry_rel(raw_entry, manifest)
            if rel_posix is None:
                continue
            raw_icon = item.get("icon")
            icon = (
                raw_icon
                if isinstance(raw_icon, str) and raw_icon in UI_ICON_ALLOWLIST
                else "puzzle"
            )
            seen_pages.add(slot_id)
            pages.append(
                {
                    "plugin_id": plugin_id,
                    "plugin_name": plugin_name,
                    "version": version,
                    "id": slot_id,
                    "label": label,
                    "icon": icon,
                    "full_bleed": item.get("full_bleed") is True,
                    "url": _encode_plugin_ui_url(plugin_id, rel_posix),
                }
            )
    widgets: list[dict[str, Any]] = []
    raw_widgets = ui.get("widgets")
    if isinstance(raw_widgets, list):
        seen_widgets: set[str] = set()
        for item in raw_widgets:
            if len(widgets) >= UI_MAX_WIDGETS:
                break
            if not isinstance(item, Mapping):
                continue
            slot_id = item.get("id")
            if (
                not isinstance(slot_id, str)
                or not UI_SLOT_ID_RE.fullmatch(slot_id)
                or slot_id in UI_RESERVED_SLOT_IDS
                or slot_id in seen_widgets
            ):
                continue
            raw_label = item.get("label")
            if not isinstance(raw_label, str) or not raw_label.strip():
                continue
            label = raw_label.strip()
            if len(label) > UI_SLOT_LABEL_MAX:
                continue
            raw_entry = (
                item.get("entry") if item.get("entry") is not None else default_entry
            )
            rel_posix = _resolve_ui_entry_rel(raw_entry, manifest)
            if rel_posix is None:
                continue
            raw_size = item.get("size")
            size = (
                raw_size
                if isinstance(raw_size, str) and raw_size in UI_WIDGET_SIZES
                else "half"
            )
            raw_height = item.get("height")
            if isinstance(raw_height, int) and not isinstance(raw_height, bool):
                height = max(
                    UI_WIDGET_HEIGHT_MIN, min(UI_WIDGET_HEIGHT_MAX, raw_height)
                )
            else:
                height = UI_WIDGET_HEIGHT_DEFAULT
            seen_widgets.add(slot_id)
            widgets.append(
                {
                    "plugin_id": plugin_id,
                    "plugin_name": plugin_name,
                    "version": version,
                    "id": slot_id,
                    "label": label,
                    "size": size,
                    "height": height,
                    "url": _encode_plugin_ui_url(plugin_id, rel_posix),
                }
            )
    return pages, widgets


def _parse_action_and_params(
    data: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any], tuple[dict[str, str], int] | None]:
    raw_action = data.get("action")
    if not isinstance(raw_action, str) or not _ACTION_ID_RE.fullmatch(raw_action):
        return (
            None,
            {},
            (
                {
                    "error": "action must be a valid action identifier.",
                    "code": "invalid_request",
                },
                400,
            ),
        )
    raw_params = data.get("params")
    if raw_params is None:
        return raw_action, {}, None
    if isinstance(raw_params, Mapping):
        return raw_action, dict(raw_params), None
    return (
        None,
        {},
        (
            {
                "error": "params must be an object.",
                "code": "invalid_request",
            },
            400,
        ),
    )


def _supports_run_action(row: Mapping[str, Any] | None) -> bool:
    if not isinstance(row, Mapping):
        return False
    manifest = row.get("manifest")
    kind_api = (
        str(manifest.get("kind_api") or "").strip()
        if isinstance(manifest, Mapping)
        else ""
    )
    if kind_api:
        specs = sdk_method_specs(kind_api)
        if specs:
            return "run_action" in specs
    kind = str(
        (manifest.get("kind") if isinstance(manifest, Mapping) else None)
        or row.get("kind")
        or ""
    ).strip()
    return kind not in _NON_ACTION_KINDS


def _invoke_panel_run_action(
    plugin_id: str,
    row: Mapping[str, Any] | None,
    action: str,
    params: dict[str, Any],
    *,
    target: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    if not _supports_run_action(row):
        return {
            "error": f"Plugin '{plugin_id}' does not support panel actions.",
            "code": "invalid_request",
        }, 400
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
        payload: dict[str, Any] = {
            "action": action,
            "params": params,
            "config": cfg,
        }
        if target is not None:
            payload["target"] = target
        result = plugin_host.call_plugin(
            plugin_id,
            "run_action",
            payload,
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


@api_ns_plugin_ui.route("plugins/ui-slots")
class PluginUiSlots(Resource):
    @authenticate
    @api_ns_plugin_ui.response(200, "Declared plugin pages and dashboard widgets")
    @api_ns_plugin_ui.response(401, "Not Authenticated")
    def get(self):
        installations = plugin_host.load_installations()
        pages: list[dict[str, Any]] = []
        widgets: list[dict[str, Any]] = []
        for plugin_id, row in installations.items():
            row_pages, row_widgets = _ui_slots_for_row(str(plugin_id), row)
            pages.extend(row_pages)
            widgets.extend(row_widgets)
        pages.sort(
            key=lambda item: (item["label"].lower(), item["plugin_id"], item["id"])
        )
        widgets.sort(
            key=lambda item: (item["label"].lower(), item["plugin_id"], item["id"])
        )
        return {"pages": pages, "widgets": widgets}, 200


@api_ns_plugin_ui.route("plugins/<string:plugin_id>/panel-action")
class PluginPanelAction(Resource):
    @authenticate
    @api_ns_plugin_ui.response(200, "Action succeeded")
    @api_ns_plugin_ui.response(400, "Invalid request")
    @api_ns_plugin_ui.response(401, "Not Authenticated")
    @api_ns_plugin_ui.response(404, "Plugin or UI slot not found")
    def post(self, plugin_id: str):
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return {"error": "Plugin not found.", "code": "not_found"}, 404
        data = request.get_json(silent=True)
        if not isinstance(data, Mapping):
            return {
                "error": "JSON object body is required.",
                "code": "invalid_request",
            }, 400
        unknown_keys = sorted(str(key) for key in data if key not in _PANEL_ACTION_KEYS)
        if unknown_keys:
            return {
                "error": f"Request contains unsupported fields: {', '.join(unknown_keys)}.",
                "code": "invalid_request",
            }, 400
        panel_kind = data.get("panel_kind")
        if not isinstance(panel_kind, str) or panel_kind not in _PANEL_ACTION_KINDS:
            allowed = ", ".join(sorted(_PANEL_ACTION_KINDS))
            return {
                "error": f"panel_kind must be one of: {allowed}.",
                "code": "invalid_request",
            }, 400
        panel_id = data.get("panel_id")
        if (
            not isinstance(panel_id, str)
            or not UI_SLOT_ID_RE.fullmatch(panel_id)
            or panel_id in UI_RESERVED_SLOT_IDS
        ):
            return {
                "error": "panel_id must be a valid slot identifier.",
                "code": "invalid_request",
            }, 400
        action, params, err = _parse_action_and_params(data)
        if err is not None or action is None:
            return err or (
                {"error": "Invalid action request.", "code": "invalid_request"},
                400,
            )
        row = plugin_host.installation(plugin_id)
        pages, widgets = _ui_slots_for_row(plugin_id, row)
        slots = pages if panel_kind == "page" else widgets
        if not any(slot["id"] == panel_id for slot in slots):
            return {
                "error": f"Plugin '{plugin_id}' has no active {panel_kind} slot '{panel_id}'.",
                "code": "not_found",
            }, 404
        return _invoke_panel_run_action(plugin_id, row, action, params)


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
        action, params, err = _parse_action_and_params(data)
        if err is not None or action is None:
            return err or (
                {"error": "Invalid action request.", "code": "invalid_request"},
                400,
            )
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
            if target_media_type in ("sports", "source")
            else _BASE_TARGET_KEYS
        )
        unknown_keys = sorted(str(key) for key in raw_target if key not in allowed_keys)
        if unknown_keys:
            return {
                "error": f"target contains unsupported fields: {', '.join(unknown_keys)}.",
                "code": "invalid_request",
            }, 400
        entity: str | None = "league" if target_media_type == "sports" else None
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
        elif target_media_type == "source" and raw_target.get("entity") is not None:
            raw_entity = raw_target.get("entity")
            if not isinstance(raw_entity, str) or raw_entity.strip().lower() != "group":
                return {
                    "error": "target.entity must be 'group'.",
                    "code": "invalid_request",
                }, 400
            entity = "group"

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
            elif target_media_type == "source" and entity == "group":
                rt = host_ops.resolve_source_group_target(clean_target)
            elif target_media_type == "sports_event":
                rt = host_ops.resolve_media_target(
                    {**clean_target, "media_type": "sports"}
                )
            else:
                rt = host_ops.resolve_media_target(clean_target)
        except HostCallError as exc:
            status = 404 if exc.code == "not_found" else 400
            return {"error": exc.message, "code": exc.code or "invalid"}, status

        canonical_target: dict[str, Any] = {
            "media_type": (
                "sports" if target_media_type == "sports_event" else rt.media_type
            ),
            "id": rt.item_id,
            "arr_instance_id": rt.arr_instance_id,
        }
        if target_media_type == "sports" and entity == "league":
            canonical_target["entity"] = "league"
        elif target_media_type == "source" and entity == "group":
            canonical_target["entity"] = "group"
        elif target_media_type == "sports_event":
            canonical_target["entity"] = "event"

        return _invoke_panel_run_action(
            plugin_id, row, action, params, target=canonical_target
        )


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
