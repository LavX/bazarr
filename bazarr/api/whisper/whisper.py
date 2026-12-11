# coding=utf-8
"""API routes for the WhisperAI Plugin Hub settings page."""

from flask import request
from flask_restx import Namespace, Resource

from api.utils import authenticate
from subtitles import whisper_runtime

api_ns_whisper = Namespace(
    "Whisper",
    description="WhisperAI plugin configuration, connection test, and model discovery",
)


@api_ns_whisper.route("/whisper/settings")
class WhisperSettings(Resource):
    @authenticate
    def get(self):
        return {"data": whisper_runtime.get_whisper_settings()}

    @authenticate
    def post(self):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"message": "Request body must be a JSON object."}, 400
        try:
            updated = whisper_runtime.save_whisper_settings(payload)
        except ValueError as exc:
            return {"message": str(exc)}, 400
        except whisper_runtime.WhisperRuntimeError as exc:
            return {
                "message": exc.message,
                "code": exc.code,
                "field_errors": exc.field_errors,
            }, exc.status_code
        return {"data": updated}


@api_ns_whisper.route("/whisper/test")
class WhisperTest(Resource):
    @authenticate
    def post(self):
        payload = request.get_json(silent=True)
        if payload is not None and not isinstance(payload, dict):
            return {"message": "Request body must be a JSON object."}, 400
        try:
            result = whisper_runtime.test_whisper_connection(payload or {})
        except ValueError as exc:
            return {"message": str(exc)}, 400
        except whisper_runtime.WhisperRuntimeError as exc:
            return {
                "message": exc.message,
                "code": exc.code,
                "field_errors": exc.field_errors,
            }, exc.status_code
        return {"data": result}


@api_ns_whisper.route("/whisper/models")
class WhisperModels(Resource):
    @authenticate
    def post(self):
        payload = request.get_json(silent=True)
        if payload is not None and not isinstance(payload, dict):
            return {"message": "Request body must be a JSON object."}, 400
        try:
            models = whisper_runtime.list_whisper_models(payload or {})
        except ValueError as exc:
            return {"message": str(exc)}, 400
        except whisper_runtime.WhisperRuntimeError as exc:
            return {
                "message": exc.message,
                "code": exc.code,
                "field_errors": exc.field_errors,
            }, exc.status_code
        return {"data": models}


@api_ns_whisper.route("/whisper/models/download")
class WhisperModelDownload(Resource):
    @authenticate
    def post(self):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"message": "Request body must be a JSON object."}, 400
        model = str(payload.get("model") or "").strip()
        if not model:
            return {"message": "model is required."}, 400
        try:
            result = whisper_runtime.download_whisper_model(model, payload)
        except ValueError as exc:
            return {"message": str(exc)}, 400
        except whisper_runtime.WhisperRuntimeError as exc:
            return {
                "message": exc.message,
                "code": exc.code,
                "field_errors": exc.field_errors,
            }, exc.status_code
        return {"data": result}


@api_ns_whisper.route("/whisper/models/delete")
class WhisperModelDelete(Resource):
    @authenticate
    def post(self):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"message": "Request body must be a JSON object."}, 400
        model = str(payload.get("model") or "").strip()
        if not model:
            return {"message": "model is required."}, 400
        try:
            result = whisper_runtime.delete_whisper_model(model, payload)
        except ValueError as exc:
            return {"message": str(exc)}, 400
        except whisper_runtime.WhisperRuntimeError as exc:
            return {
                "message": exc.message,
                "code": exc.code,
                "field_errors": exc.field_errors,
            }, exc.status_code
        return {"data": result}


@api_ns_whisper.route("/whisper/gpu/status")
class WhisperGpuStatus(Resource):
    @authenticate
    def get(self):
        service_id = request.args.get("service_id") or None
        return {"data": whisper_runtime.get_whisper_gpu_status(service_id)}


@api_ns_whisper.route("/whisper/gpu/prepare")
class WhisperGpuPrepare(Resource):
    @authenticate
    def post(self):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return {"message": "Request body must be a JSON object."}, 400
        service_id = str(payload.get("service_id") or "").strip() or None
        try:
            result = whisper_runtime.prepare_whisper_gpu_service(service_id)
        except ValueError as exc:
            return {"message": str(exc)}, 400
        except whisper_runtime.WhisperRuntimeError as exc:
            return {
                "message": exc.message,
                "code": exc.code,
                "field_errors": exc.field_errors,
            }, exc.status_code
        return {"data": result}
