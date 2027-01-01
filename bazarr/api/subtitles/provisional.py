# coding=utf-8

from flask import request
from flask_restx import Namespace, Resource

from app.event_handler import event_stream
from subtitles.provisional import (
    VALID_PROVISIONAL_MEDIA_TYPES,
    pin_provisional_subtitle,
)

from ..utils import authenticate

api_ns_subtitle_provisional = Namespace(
    "SubtitleProvisional",
    description="Manage provisional AI subtitle status",
)


@api_ns_subtitle_provisional.route("subtitles/provisional/pin")
class SubtitleProvisionalPin(Resource):
    @authenticate
    @api_ns_subtitle_provisional.response(200, "Success")
    @api_ns_subtitle_provisional.response(400, "Invalid request")
    @api_ns_subtitle_provisional.response(401, "Not Authenticated")
    @api_ns_subtitle_provisional.response(404, "Provisional subtitle not found")
    def post(self):
        """Pin (approve) a provisional AI subtitle so auto-upgrade leaves it alone."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form.to_dict() if request.form else {}

        media_type = str(payload.get("media_type") or "").strip().lower()
        if media_type == "series":
            media_type = "episode"
        if media_type not in VALID_PROVISIONAL_MEDIA_TYPES:
            return {"error": "Invalid media_type"}, 400

        raw_media_id = payload.get("media_id")
        try:
            if isinstance(raw_media_id, bool) or raw_media_id is None:
                raise ValueError("missing media_id")
            media_id = int(raw_media_id)
            if media_id <= 0:
                raise ValueError("non-positive media_id")
        except (TypeError, ValueError):
            return {"error": "Invalid media_id"}, 400

        raw_instance = payload.get("arr_instance_id")
        arr_instance_id = None
        if raw_instance not in (None, "", "null"):
            try:
                if isinstance(raw_instance, bool):
                    raise ValueError("bool arr_instance_id")
                arr_instance_id = int(raw_instance)
            except (TypeError, ValueError):
                return {"error": "Invalid arr_instance_id"}, 400

        language = payload.get("language")
        language = str(language).strip() if isinstance(language, str) else None
        path = payload.get("path")
        path = str(path).strip() if isinstance(path, str) else None
        if not language and not path:
            return {"error": "Either language or path is required"}, 400

        pinned = pin_provisional_subtitle(
            media_type=media_type,
            media_id=media_id,
            arr_instance_id=arr_instance_id,
            language=language or None,
            subtitle_path=path or None,
        )
        if not pinned:
            return {"error": "Provisional subtitle not found"}, 404

        if media_type == "episode":
            event_stream(type="episode", payload=media_id)
        elif media_type == "movie":
            event_stream(type="movie", payload=media_id)
        elif media_type == "sports":
            event_stream(type="sports", payload=media_id)
        elif media_type == "source":
            event_stream(type="source-item", payload=media_id)

        return {"pinned": True}, 200
