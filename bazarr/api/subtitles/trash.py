# coding=utf-8
"""REST endpoints for Subtitle Trash listing, restore, delete, and purge."""

from __future__ import annotations

from flask import request
from flask_restx import Namespace, Resource

from subtitles.tools.trash import (
    SubtitleTrashError,
    delete_trashed_subtitle,
    list_trashed_subtitles,
    purge_trashed_subtitles,
    restore_trashed_subtitle,
)

from ..utils import authenticate

api_ns_subtitle_trash = Namespace(
    "Subtitle Trash",
    description="List, restore, delete, and purge archived subtitle sidecars in Trash",
)


@api_ns_subtitle_trash.route("subtitles/trash")
class SubtitleTrashCollection(Resource):
    @authenticate
    @api_ns_subtitle_trash.response(200, "Success")
    @api_ns_subtitle_trash.response(401, "Not Authenticated")
    def get(self):
        """List active subtitle sidecars in Trash"""
        try:
            start = int(request.args.get("start", 0) or 0)
            length = int(request.args.get("length", 50) or 50)
        except (TypeError, ValueError):
            return {
                "error": "invalid_pagination",
                "message": "start and length must be integers.",
            }, 400
        return (
            list_trashed_subtitles(
                start=start,
                length=length,
                media_type=request.args.get("media_type"),
                action_type=request.args.get("action_type"),
                search=request.args.get("search"),
            ),
            200,
        )


@api_ns_subtitle_trash.route("subtitles/trash/<int:trash_id>/restore")
class SubtitleTrashRestore(Resource):
    @authenticate
    @api_ns_subtitle_trash.response(200, "Subtitle restored")
    @api_ns_subtitle_trash.response(400, "Invalid request")
    @api_ns_subtitle_trash.response(401, "Not Authenticated")
    @api_ns_subtitle_trash.response(403, "Path outside authorized library")
    @api_ns_subtitle_trash.response(404, "Trash entry not found")
    @api_ns_subtitle_trash.response(409, "Restore conflict")
    def post(self, trash_id: int):
        """Restore a trashed subtitle sidecar back to its authorized original path"""
        body = request.get_json(silent=True)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return {
                "error": "invalid_body",
                "message": "Request body must be a JSON object.",
            }, 400
        overwrite = bool(body.get("overwrite", False))
        try:
            result = restore_trashed_subtitle(trash_id, overwrite=overwrite)
        except SubtitleTrashError as exc:
            return {"error": exc.code, "message": str(exc)}, exc.status
        return result, 200


@api_ns_subtitle_trash.route("subtitles/trash/<int:trash_id>")
class SubtitleTrashItem(Resource):
    @authenticate
    @api_ns_subtitle_trash.response(200, "Trash entry deleted")
    @api_ns_subtitle_trash.response(401, "Not Authenticated")
    @api_ns_subtitle_trash.response(404, "Trash entry not found")
    def delete(self, trash_id: int):
        """Permanently delete a single Trash entry"""
        try:
            result = delete_trashed_subtitle(trash_id)
        except SubtitleTrashError as exc:
            return {"error": exc.code, "message": str(exc)}, exc.status
        return result, 200


@api_ns_subtitle_trash.route("subtitles/trash/purge")
class SubtitleTrashPurge(Resource):
    @authenticate
    @api_ns_subtitle_trash.response(200, "Trash purged")
    @api_ns_subtitle_trash.response(400, "Invalid mode")
    @api_ns_subtitle_trash.response(401, "Not Authenticated")
    def post(self):
        """Purge expired items or empty all active Subtitle Trash"""
        body = request.get_json(silent=True)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return {
                "error": "invalid_body",
                "message": "Request body must be a JSON object.",
            }, 400
        mode = body.get("mode") or "expired"
        try:
            result = purge_trashed_subtitles(mode=mode)
        except SubtitleTrashError as exc:
            return {"error": exc.code, "message": str(exc)}, exc.status
        return result, 200
