# coding=utf-8
"""Translation history of the v2 translation runtime.

Dark: while the ``translator.runtime_v2`` switch is off, or its tables are missing,
every route here answers 404 before it touches the database. The old
``/api/translator/*`` routes are not related to these and do not change.
"""

from flask import request
from flask_restx import Resource, Namespace, reqparse
from werkzeug.exceptions import NotFound

from app.database import database
from subtitles.tools.translate.runtime.history import HistoryStore
from subtitles.tools.translate.runtime.job_actions import (
    JobActionError,
    bulk_cancel_translation_jobs,
    bulk_retry_translation_jobs,
    cancel_translation_job,
    retry_or_handoff_job,
)

from ..utils import authenticate
from .guard import runtime_v2_only

api_ns_translation_history = Namespace(
    "Translation History", description="History of translation jobs"
)

MAX_PAGE = 200


@api_ns_translation_history.route("translation/history")
class TranslationHistory(Resource):
    get_request_parser = reqparse.RequestParser()
    get_request_parser.add_argument(
        "start", type=int, required=False, default=0, help="Paging start integer"
    )
    get_request_parser.add_argument(
        "length",
        type=int,
        required=False,
        default=50,
        help=f"Paging length integer, at most {MAX_PAGE}",
    )
    get_request_parser.add_argument(
        "status", type=str, required=False, help="Only jobs with this status"
    )
    get_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Only jobs of this Sonarr or Radarr instance",
    )

    @runtime_v2_only
    @authenticate
    @api_ns_translation_history.doc(parser=get_request_parser)
    @api_ns_translation_history.response(401, "Not Authenticated")
    @api_ns_translation_history.response(404, "Translation runtime is off")
    def get(self):
        """List translation jobs, newest first, each with the connections that contributed to it"""
        args = self.get_request_parser.parse_args()
        length = args.get("length")
        length = MAX_PAGE if length is None or length < 0 else min(length, MAX_PAGE)
        rows, total = HistoryStore(database).list_jobs(
            start=max(0, args.get("start") or 0),
            length=length,
            status=args.get("status") or None,
            arr_instance_id=args.get("arr_instance_id"),
        )
        return {"data": rows, "total": total}


@api_ns_translation_history.route("translation/history/<int:history_id>")
class TranslationHistoryItem(Resource):
    @runtime_v2_only
    @authenticate
    @api_ns_translation_history.response(401, "Not Authenticated")
    @api_ns_translation_history.response(
        404, "Not found, or the translation runtime is off"
    )
    def get(self, history_id):
        """Get one translation job with its per-connection rows"""
        row = HistoryStore(database).get(history_id)
        if row is None:
            raise NotFound()
        return row


@api_ns_translation_history.route("translation/jobs/<int:job_id>/retry")
class TranslationJobRetry(Resource):
    @runtime_v2_only
    @authenticate
    @api_ns_translation_history.response(200, "Handoff or reroute recorded")
    @api_ns_translation_history.response(202, "Retry queued")
    @api_ns_translation_history.response(401, "Not Authenticated")
    @api_ns_translation_history.response(
        404, "Not found, or the translation runtime is off"
    )
    @api_ns_translation_history.response(409, "Job action refused")
    def post(self, job_id):
        """Retry a job immediately or pass it to another back end while keeping checkpoints"""
        body = request.get_json(silent=True) or {}
        mode = body.get("mode") or "same"
        connection_id = body.get("connection_id")
        try:
            result = retry_or_handoff_job(
                job_id,
                mode=mode,
                connection_id=connection_id,
                session=database,
            )
        except JobActionError as error:
            return {"error": "job_action_refused", "message": str(error)}, error.status
        return result, 202 if result.get("action") == "queued" else 200


@api_ns_translation_history.route("translation/jobs/<int:job_id>/cancel")
class TranslationJobCancel(Resource):
    @runtime_v2_only
    @authenticate
    @api_ns_translation_history.response(200, "Cancelled")
    @api_ns_translation_history.response(401, "Not Authenticated")
    @api_ns_translation_history.response(
        404, "Not found, or the translation runtime is off"
    )
    @api_ns_translation_history.response(409, "Job action refused")
    def post(self, job_id):
        """Cancel a queued, waiting-to-retry, or running translation job"""
        try:
            result = cancel_translation_job(job_id, session=database)
        except JobActionError as error:
            return {"error": "job_action_refused", "message": str(error)}, error.status
        return result, 200


@api_ns_translation_history.route("translation/jobs/bulk/cancel")
class TranslationJobsBulkCancel(Resource):
    @runtime_v2_only
    @authenticate
    @api_ns_translation_history.response(200, "Waiting jobs cancelled")
    @api_ns_translation_history.response(400, "Invalid request")
    @api_ns_translation_history.response(401, "Not Authenticated")
    @api_ns_translation_history.response(404, "Translation runtime is off")
    def post(self):
        """Cancel queued and/or awaiting-retry translation jobs in bulk"""
        body = request.get_json(silent=True)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return {
                "error": "job_action_refused",
                "message": "Request body must be a JSON object.",
            }, 400
        try:
            result = bulk_cancel_translation_jobs(
                scope=body.get("scope") or "waiting",
                job_ids=body.get("job_ids"),
                session=database,
            )
        except JobActionError as error:
            return {"error": "job_action_refused", "message": str(error)}, error.status
        return result, 200


@api_ns_translation_history.route("translation/jobs/bulk/retry")
class TranslationJobsBulkRetry(Resource):
    @runtime_v2_only
    @authenticate
    @api_ns_translation_history.response(202, "Retries queued")
    @api_ns_translation_history.response(400, "Invalid request")
    @api_ns_translation_history.response(401, "Not Authenticated")
    @api_ns_translation_history.response(404, "Translation runtime is off")
    @api_ns_translation_history.response(409, "Job action refused")
    def post(self):
        """Retry awaiting-retry translation jobs in bulk while keeping checkpoints"""
        body = request.get_json(silent=True)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return {
                "error": "job_action_refused",
                "message": "Request body must be a JSON object.",
            }, 400
        kwargs = {
            "scope": body.get("scope") or "awaiting_retry",
            "job_ids": body.get("job_ids"),
            "mode": body.get("mode") or "same",
            "connection_id": body.get("connection_id"),
            "session": database,
        }
        if "limit" in body and body.get("limit") is not None:
            kwargs["limit"] = body["limit"]
        try:
            result = bulk_retry_translation_jobs(**kwargs)
        except JobActionError as error:
            return {"error": "job_action_refused", "message": str(error)}, error.status
        return result, 202
