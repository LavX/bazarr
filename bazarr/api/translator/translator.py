# coding=utf-8

from flask import request as flask_request
from flask_restx import Resource, Namespace

from subtitles.tools.translate.availability import translation_available
from subtitles.tools.translate.pick import pin_value
from subtitles.tools.translate.editor import (
    cancel_editor_translation,
    editor_translation_state,
    release_editor_translation,
    enqueue_editor_translation,
)
from ..utils import authenticate

api_ns_translator = Namespace(
    "Translator", description="Subtitle editor translation jobs"
)


@api_ns_translator.route("translator/editor")
class TranslatorEditorJobs(Resource):
    @authenticate
    @api_ns_translator.doc(
        responses={202: "Queued", 400: "Bad Request", 409: "Translation unavailable"}
    )
    def post(self):
        """Queue a translation of subtitle editor lines as a Bazarr job.

        Answers 202 with the job id. Progress arrives on the jobs socket like any
        other job, and GET returns the translated lines once the job has finished.
        """
        data = flask_request.get_json(silent=True) or {}
        picks = {}
        for name, key in (("connection_id", "connectionId"), ("engine_id", "engineId")):
            value = data.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int)
            ):
                return {"error": f"{key} must be a whole number"}, 400
            picks[name] = value
        try:
            pin = pin_value(**picks)
        except ValueError as exc:
            return {"error": str(exc)}, 400
        # A manual pick is answered for that one back end or engine, whatever engine is selected.
        availability = translation_available(pin=pin)
        if not availability.available:
            return {"error": availability.reason}, 409

        lines = data.get("lines")
        if not lines or not data.get("targetLanguage"):
            return {"error": "Missing required fields: lines, targetLanguage"}, 400
        try:
            lines = [
                {"position": int(item["position"]), "line": str(item["line"])}
                for item in lines
            ]
        except (KeyError, TypeError, ValueError):
            return {"error": "Each line needs a position and a line"}, 400

        job_id = enqueue_editor_translation(
            lines,
            data.get("sourceLanguage", ""),
            data["targetLanguage"],
            title=data.get("title", ""),
            media_type=data.get("mediaType", ""),
            **({"pinned_connection_id": pin} if pin is not None else {}),
        )
        if not job_id:
            return {"error": "The translation could not be queued, try again"}, 409
        return {"jobId": job_id}, 202

    @authenticate
    @api_ns_translator.doc(
        responses={200: "Success", 400: "Bad Request", 404: "Not Found"}
    )
    def get(self):
        """The state of an editor translation job, with its lines once it has completed."""
        try:
            job_id = int(flask_request.args.get("jobId", ""))
        except (TypeError, ValueError):
            return {"error": "jobId must be an integer"}, 400
        state = editor_translation_state(job_id)
        if state is None:
            return {"status": "not_found"}, 404
        return state, 200

    @authenticate
    @api_ns_translator.doc(
        responses={204: "Stopped", 400: "Bad Request", 404: "Not Found"}
    )
    def delete(self):
        """Stop an editor translation job, queued or running.

        With ``release=true`` the caller only stops following it, as an editor does when it is closed: the job
        goes on, and the count of editors waiting on it stays honest for the Stop of one that is still there.
        """
        try:
            job_id = int(flask_request.args.get("jobId", ""))
        except (TypeError, ValueError):
            return {"error": "jobId must be an integer"}, 400
        if flask_request.args.get("release", "").lower() == "true":
            if not release_editor_translation(job_id):
                return {"status": "not_found"}, 404
            return "", 204
        if not cancel_editor_translation(job_id):
            return {"status": "not_found"}, 404
        return "", 204
