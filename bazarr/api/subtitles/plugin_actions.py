# coding=utf-8
"""Universal subtitle and media plugin action API endpoints.

Exposes:
- ``GET /api/subtitles/plugin-actions``: aggregated ``subtitle_actions``,
  ``media_actions``, ``selectable_options``, and ``option_slots``.
- ``POST /api/subtitles/plugin-action``: queue any contributed plugin action on
  ``JobsQueue`` (returns 202 ``{job_id, session}``).
- ``POST /api/subtitles/plugin-action/preview``: run a ``supports_preview``
  post-processor action with ``dry_run=True`` on an in-memory buffer.
"""

from __future__ import annotations

import base64
from typing import Any, Mapping

from flask import request
from flask_restx import Namespace, Resource

from app.jobs_queue import jobs_queue
from provider_hub import contributions, host_ops, plugin_host
from provider_hub.runtime.errors import HostCallError
from provider_hub.traits import is_installation_active_and_enabled

from ..queued_job import queued_job_response
from ..utils import authenticate

api_ns_plugin_actions = Namespace(
    "Plugin Actions",
    description="Discovery, execution, and preview of plugin-contributed subtitle and media actions",
)


def _find_action(
    plugin_id: str,
    action_id: str | None,
    op: str | None,
    *,
    option_id: str | None = None,
) -> dict[str, Any] | None:
    contribs = contributions.get_plugin_contributions(plugin_id)
    lookup_id = action_id or option_id
    for bucket in ("subtitle_actions", "media_actions"):
        for item in contribs.get(bucket) or ():
            if lookup_id and item.get("id") == lookup_id:
                return item
            if not lookup_id and op and item.get("op") == op:
                return item
    if not action_id and option_id:
        for opts in (contribs.get("selectable_options") or {}).values():
            for item in opts or ():
                if item.get("id") == option_id:
                    return item
    return None


@api_ns_plugin_actions.route("subtitles/plugin-actions")
class PluginActionsList(Resource):
    @authenticate
    def get(self):
        all_c = contributions.all_contributions()
        subtitle_actions: list[dict[str, Any]] = []
        media_actions: list[dict[str, Any]] = []
        selectable_options: dict[str, list[dict[str, str]]] = {}
        for _pid, contribs in sorted(all_c.items()):
            subtitle_actions.extend(contribs.get("subtitle_actions") or ())
            media_actions.extend(contribs.get("media_actions") or ())
            for slot, opts in (contribs.get("selectable_options") or {}).items():
                selectable_options.setdefault(slot, []).extend(opts)
        return {
            "subtitle_actions": subtitle_actions,
            "media_actions": media_actions,
            "selectable_options": selectable_options,
            "option_slots": contributions.option_slot_metadata(),
        }, 200


@api_ns_plugin_actions.route("subtitles/plugin-action")
class PluginActionRun(Resource):
    @authenticate
    def post(self):
        data = request.get_json(silent=True)
        if not isinstance(data, Mapping):
            return {"error": "JSON object body is required."}, 400
        plugin_id = str(data.get("plugin_id") or "").strip()
        if not plugin_id:
            return {"error": "plugin_id is required."}, 400
        row = plugin_host.installation(plugin_id)
        if not is_installation_active_and_enabled(plugin_id, row):
            return {"error": f"Plugin '{plugin_id}' is not active."}, 404
        action_id = str(data.get("action_id") or "").strip() or None
        option_id = str(data.get("option_id") or "").strip() or None
        resolved_action_id = action_id or option_id
        action = _find_action(plugin_id, action_id, None, option_id=option_id)
        if action is None:
            return {"error": "Unknown plugin action."}, 404
        op = str((action or {}).get("op") or "run")
        if op not in ("process", "run"):
            return {"error": f"Unsupported action op '{op}'."}, 400

        media_type = (
            str(data.get("media_type") or data.get("type") or "").strip().lower()
        )
        target_id = data.get("id")
        arr_instance_id = data.get("arr_instance_id")
        target = data.get("target")
        if not isinstance(target, Mapping):
            target = {
                "media_type": media_type,
                "id": target_id,
                "arr_instance_id": arr_instance_id,
            }
        try:
            rt = host_ops.resolve_media_target(target)
        except HostCallError as exc:
            status = plugin_host.status_code_for_error(exc.code, default=400)
            return {"error": exc.message}, status

        canonical_target = {
            "media_type": rt.media_type,
            "id": rt.item_id,
            "arr_instance_id": rt.arr_instance_id,
        }
        raw_params = data.get("params")
        params: Mapping[str, Any] = (
            raw_params if isinstance(raw_params, Mapping) else {}
        )
        req_payload: dict[str, Any] = {
            "target": canonical_target,
            "action_id": resolved_action_id,
            "mode": "manual",
            "params": dict(params),
            "write": True,
        }
        if option_id is not None:
            req_payload["option_id"] = option_id
        if data.get("target_language"):
            req_payload["target_language"] = str(data["target_language"]).strip()
        if data.get("language"):
            req_payload["language"] = str(data["language"]).strip()
        if "hi" in data:
            req_payload["hi"] = bool(data["hi"])
        if "forced" in data:
            req_payload["forced"] = bool(data["forced"])
        if isinstance(data.get("subtitle_ref"), Mapping):
            req_payload["subtitle_ref"] = dict(data["subtitle_ref"])
        elif data.get("language"):
            req_payload["subtitle_ref"] = {
                "language": str(data["language"]).strip(),
                "hi": bool(data.get("hi", False)),
                "forced": bool(data.get("forced", False)),
            }
        if op == "process" and "subtitle_ref" not in req_payload:
            return {
                "error": "subtitle_ref or language is required for post-processor actions."
            }, 400

        label = str((action or {}).get("label") or resolved_action_id or plugin_id)
        jid = jobs_queue.feed_jobs_pending_queue(
            job_name=f"{label}: {rt.title}"[:160],
            module="provider_hub.host_ops",
            func="run_queued_plugin_job",
            kwargs={
                "plugin_id": plugin_id,
                "op": op,
                "request_payload": req_payload,
            },
            is_progress=True,
        )
        return queued_job_response(jid or None), 202


@api_ns_plugin_actions.route("subtitles/plugin-action/preview")
class PluginActionPreview(Resource):
    @authenticate
    def post(self):
        data = request.get_json(silent=True)
        if not isinstance(data, Mapping):
            return {"error": "JSON object body is required."}, 400
        plugin_id = str(data.get("plugin_id") or "").strip()
        if not plugin_id:
            return {"error": "plugin_id is required."}, 400
        row = plugin_host.installation(plugin_id)
        if not is_installation_active_and_enabled(plugin_id, row):
            return {"error": f"Plugin '{plugin_id}' is not active."}, 404
        action_id = str(data.get("action_id") or "").strip() or None
        action = _find_action(plugin_id, action_id, "process")
        if action is None or not action.get("supports_preview"):
            return {"error": "This plugin action does not support preview."}, 400
        content = data.get("content")
        content_b64 = data.get("content_b64")
        if not isinstance(content, str) and not isinstance(content_b64, str):
            return {"error": "content or content_b64 is required."}, 400
        try:
            if isinstance(content, str):
                raw_bytes = content.encode("utf-8")
            else:
                assert isinstance(content_b64, str)
                raw_bytes = base64.b64decode(content_b64, validate=True)
        except (ValueError, TypeError):
            return {"error": "content_b64 must be valid base64."}, 400
        if len(raw_bytes) > host_ops.MAX_SUBTITLE_BYTES:
            return {"error": "Subtitle content exceeds 16 MiB."}, 413
        fmt = str(data.get("format") or "srt").strip().lower()
        if fmt not in host_ops.ALLOWED_FORMATS:
            fmt = "srt"
        raw_params = data.get("params")
        params: Mapping[str, Any] = (
            raw_params if isinstance(raw_params, Mapping) else {}
        )
        raw_media = data.get("media")
        media: Mapping[str, Any] = raw_media if isinstance(raw_media, Mapping) else {}
        resolved_action_id = str(action.get("id") or action_id or "").strip() or None
        try:
            ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
            call_secrets = (
                plugin_host._secrets_for(ctx, cfg, secrets) if ctx is not None else None
            )
            request_body: dict[str, Any] = {
                "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                "format": fmt,
                "language": str(data.get("language") or "auto").strip(),
                "media": dict(media),
                "config": cfg,
                "params": dict(params),
                "dry_run": True,
            }
            if resolved_action_id is not None:
                request_body["action_id"] = resolved_action_id
            result = plugin_host.call_plugin(
                plugin_id,
                "process",
                {"request": request_body},
                secrets=call_secrets or None,
                timeout=300.0,
                heavy=True,
                network=False,
                allow_video_path_from_params=False,
                spillover_io=True,
            )
        except plugin_host.PluginHostError as exc:
            return {"error": exc.message}, exc.status_code
        return (result if isinstance(result, Mapping) else {"result": result}), 200
