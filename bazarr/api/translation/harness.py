# coding=utf-8
"""REST endpoints for configuring and authenticating CLI AI harnesses (`claude`, `codex`, `opencode`)."""

from __future__ import annotations

from flask import request
from flask_restx import Namespace, Resource

from subtitles.tools.translate.runtime import ai_harness
from subtitles.tools.translate.runtime.settings_service import ServiceError

from ..utils import authenticate
from .guard import runtime_v2_only
from .translation import refusal

api_ns_translation_harness = Namespace(
    "TranslationHarness",
    description="Configuration and guided sign-in for CLI AI harnesses",
)


class _HarnessUnavailableError(ServiceError):
    status = 503
    code = "harness_unavailable"


def _json_body() -> dict:
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ServiceError("The request body must be a JSON object.")
    return payload


@api_ns_translation_harness.route("translation/harness/status")
class HarnessStatus(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def get(self):
        return ai_harness.get_harness_status()


@api_ns_translation_harness.route("translation/harness/config")
class HarnessConfig(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def put(self):
        body = _json_body()
        try:
            return ai_harness.save_external_config(
                body.get("external_url", ""),
                body.get("external_token"),
                clear_token=bool(body.get("clear_token")),
            )
        except (ValueError, RuntimeError) as error:
            raise ServiceError(str(error)) from None


@api_ns_translation_harness.route("translation/harness/<string:harness>/auth/token")
class HarnessTokenAuth(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def post(self, harness: str):
        try:
            return ai_harness.save_harness_token(harness, _json_body())
        except ValueError as error:
            raise ServiceError(str(error)) from None


@api_ns_translation_harness.route("translation/harness/<string:harness>/auth/start")
class HarnessDeviceAuthStart(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def post(self, harness: str):
        try:
            return ai_harness.start_device_auth(harness)
        except ValueError as error:
            raise ServiceError(str(error)) from None
        except ai_harness.HarnessNotReadyError as error:
            raise _HarnessUnavailableError(str(error)) from None


@api_ns_translation_harness.route(
    "translation/harness/<string:harness>/auth/poll/<string:session_id>"
)
class HarnessDeviceAuthPoll(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def get(self, harness: str, session_id: str):
        try:
            return ai_harness.poll_device_auth(harness, session_id)
        except ValueError as error:
            raise ServiceError(str(error)) from None
        except ai_harness.HarnessNotReadyError as error:
            raise _HarnessUnavailableError(str(error)) from None


@api_ns_translation_harness.route(
    "translation/harness/<string:harness>/auth/code/<string:session_id>"
)
class HarnessAuthCodeSubmit(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def post(self, harness: str, session_id: str):
        body = _json_body()
        try:
            return ai_harness.submit_auth_code(harness, session_id, body.get("code"))
        except ValueError as error:
            raise ServiceError(str(error)) from None
        except ai_harness.HarnessNotReadyError as error:
            raise _HarnessUnavailableError(str(error)) from None


@api_ns_translation_harness.route("translation/harness/<string:harness>/auth")
class HarnessAuthClear(Resource):
    @runtime_v2_only
    @authenticate
    @refusal
    def delete(self, harness: str):
        try:
            return ai_harness.clear_harness_auth(harness)
        except ValueError as error:
            raise ServiceError(str(error)) from None
