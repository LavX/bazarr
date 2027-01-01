# coding=utf-8
"""REST API endpoints for the Raw Subtitle Manager (/subtitles)."""

from __future__ import annotations

from flask import g, request
from flask_restx import Namespace, Resource

from app.authz import is_allowed

from subtitles.inventory import (
    inventory_capabilities,
    query_subtitle_inventory,
    rebuild_subtitle_inventory,
    set_subtitle_trust,
)
from subtitles.inventory_bulk import (
    VALID_BULK_ACTIONS,
    run_inventory_bulk_job,
    run_inventory_scan_job,
    select_inventory_rows,
)
from subtitles.inventory_scan import MAX_AI_SAMPLE_BATCH

from ..queued_job import queued_job_response
from ..utils import authenticate

api_ns_subtitles_inventory = Namespace(
    "Subtitles Inventory",
    description="Unified subtitle inventory inspection, trust, MT scanning, and bulk actions",
)


@api_ns_subtitles_inventory.route("subtitles/inventory")
class SubtitlesInventory(Resource):
    @authenticate
    def get(self):
        """Return SQL-filtered, sorted, paginated live subtitles with facet counts and capabilities."""
        params = dict(request.args)
        return query_subtitle_inventory(params), 200


@api_ns_subtitles_inventory.route("subtitles/inventory/rebuild")
class SubtitlesInventoryRebuild(Resource):
    @authenticate
    def post(self):
        """Rebuild the normalized subtitle inventory projection from database tables (zero disk I/O)."""
        count = rebuild_subtitle_inventory()
        return {"rebuilt": count}, 200


@api_ns_subtitles_inventory.route("subtitles/inventory/bulk")
class SubtitlesInventoryBulk(Resource):
    @authenticate
    def post(self):
        """Queue a cancellable 4-domain bulk subtitle action job."""
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "").strip().lower()
        if action not in VALID_BULK_ACTIONS:
            return {
                "message": f"Invalid bulk action '{action}'. Must be one of: {', '.join(VALID_BULK_ACTIONS)}."
            }, 400

        ids = body.get("ids")
        filter_params = body.get("filter")
        if not ids and filter_params is None:
            return {"message": "Provide either 'ids' or 'filter'."}, 400

        also_block = bool(body.get("also_block_provider_mt", False))
        if also_block:
            principal = getattr(g, "principal", None)
            if principal is not None and not is_allowed(
                principal.permissions, {"admin"}
            ):
                return {
                    "message": "Admin permission is required to enable global MT blocking."
                }, 403
        note = body.get("note")
        job_id = run_inventory_bulk_job(
            action=action,
            ids=ids,
            filter_params=filter_params,
            also_block_provider_mt=also_block,
            note=note,
        )
        return queued_job_response(job_id or None), 202


@api_ns_subtitles_inventory.route("subtitles/inventory/scan")
class SubtitlesInventoryScan(Resource):
    @authenticate
    def post(self):
        """Queue a cancellable Tier 2 heuristic or Tier 3 AI sample MT scan job."""
        body = request.get_json(silent=True) or {}
        mode = str(body.get("mode") or "heuristic").strip().lower()
        if mode not in ("heuristic", "ai_sample"):
            return {
                "message": "Invalid scan mode. Must be 'heuristic' or 'ai_sample'."
            }, 400

        ids = body.get("ids")
        filter_params = body.get("filter")
        if mode == "ai_sample":
            rows = select_inventory_rows(ids=ids, filter_params=filter_params)
            if not rows:
                return {"message": "No subtitles selected for AI quality check."}, 400
            if len(rows) > MAX_AI_SAMPLE_BATCH:
                return {
                    "message": (
                        f"AI sample check is limited to {MAX_AI_SAMPLE_BATCH} subtitles per batch "
                        f"(selected {len(rows)})."
                    )
                }, 400
            if not inventory_capabilities().get("ai_check_available"):
                return {
                    "message": (
                        "AI sample quality check is not yet supported by the active "
                        "translator backend. Use heuristic scan instead."
                    )
                }, 409

        job_id = run_inventory_scan_job(
            mode=mode,
            ids=ids,
            filter_params=filter_params,
        )
        return queued_job_response(job_id or None), 202


@api_ns_subtitles_inventory.route("subtitles/inventory/trust")
class SubtitlesInventoryTrust(Resource):
    @authenticate
    def post(self):
        """Mark or unmark selected or filtered subtitles as trusted."""
        body = request.get_json(silent=True) or {}
        ids = body.get("ids")
        filter_params = body.get("filter")
        if not ids and filter_params is None:
            return {"message": "Provide either 'ids' or 'filter'."}, 400
        trusted = body.get("trusted", True)
        if not isinstance(trusted, bool):
            return {"message": "'trusted' must be a boolean."}, 400
        rows = select_inventory_rows(ids=ids, filter_params=filter_params)
        updated = set_subtitle_trust(rows, trusted=trusted, note=body.get("note"))
        if trusted:
            return {"trusted": updated}, 200
        return {"untrusted": updated}, 200

    @authenticate
    def delete(self):
        """Remove trust markers from selected or filtered subtitles."""
        body = request.get_json(silent=True) or {}
        ids = body.get("ids")
        filter_params = body.get("filter")
        if not ids and filter_params is None:
            return {"message": "Provide either 'ids' or 'filter'."}, 400
        rows = select_inventory_rows(ids=ids, filter_params=filter_params)
        updated = set_subtitle_trust(rows, trusted=False)
        return {"untrusted": updated}, 200
