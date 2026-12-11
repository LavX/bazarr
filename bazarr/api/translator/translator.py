# coding=utf-8

import logging
import urllib.parse
import requests
from flask import request as flask_request
from flask_restx import Resource, Namespace

from app.config import settings
from app.jobs_queue import jobs_queue
from secret_store.scrub import scrub_text
from subtitles.tools.translate.availability import translation_available
from subtitles.tools.translate.pick import pin_value
from subtitles.tools.translate.editor import (
    cancel_editor_translation,
    editor_translation_state,
    release_editor_translation,
    enqueue_editor_translation,
)
from subtitles.tools.translate.services.auth import get_translator_auth_headers
from subtitles.tools.translate.services.sidecar_errors import describe_sidecar_refusal
from ..utils import authenticate

api_ns_translator = Namespace(
    "Translator", description="AI Subtitle Translator service operations"
)

logger = logging.getLogger(__name__)

KEY_HELD_MESSAGE = (
    "No OpenRouter key is saved in Bazarr. If the translator service holds its own key, "
    "Bazarr cannot test it from here; a translation will show whether the service can use it."
)


def _validate_service_url(raw_url):
    """Validate an admin-configured translator sidecar URL.

    ``TranslatorTest.post`` is ``@authenticate``-protected for administrators
    testing a self-hosted translator sidecar, so local, loopback, and LAN/container
    hostnames (for example ``http://ai-subtitle-translator:8765``) are
    intentionally permitted. Non-HTTP(S) schemes (``file://``, ``ftp://``, etc.),
    missing hostnames, and embedded credentials are rejected.
    """
    if not isinstance(raw_url, str):
        return None, "serviceUrl must be a string"
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return None, None
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None, "Translator service URL must be a valid HTTP or HTTPS URL"
    if parsed.scheme.lower() not in {"http", "https"}:
        return None, "Translator service URL must use http:// or https://"
    if not parsed.hostname:
        return None, "Translator service URL must include a valid hostname"
    if parsed.username or parsed.password:
        return None, "Translator service URL must not embed credentials"
    return cleaned, None


def get_service_url():
    """Get the AI Subtitle Translator service URL from settings."""
    url = settings.translator.openrouter_url
    if url:
        return url.rstrip("/")
    return None


@api_ns_translator.route("translator/status")
class TranslatorStatus(Resource):
    @authenticate
    @api_ns_translator.doc(responses={200: "Success", 503: "Service Unavailable"})
    def get(self):
        """Get AI Subtitle Translator service status"""
        service_url = get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        try:
            response = requests.get(
                f"{service_url}/api/v1/status",
                headers=get_translator_auth_headers(),
                timeout=10,
            )
            if response.status_code == 200:
                data = response.json()
                # Bazarr-side translation jobs, the same ones the translation lane counts
                data["bazarr_queue"] = jobs_queue.translation_lane_counts()
                return data, 200
            else:
                return {"error": f"Service returned {response.status_code}"}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except requests.exceptions.Timeout:
            return {"error": "Service timeout"}, 503
        except Exception as e:
            logger.error(f"Error getting translator status: {e}")  # noqa: G004
            return {"error": str(e)}, 500


@api_ns_translator.route("translator/jobs")
class TranslatorJobs(Resource):
    @authenticate
    @api_ns_translator.doc(responses={200: "Success", 503: "Service Unavailable"})
    def get(self):
        """Get all translation jobs"""
        service_url = get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        try:
            response = requests.get(
                f"{service_url}/api/v1/jobs",
                headers=get_translator_auth_headers(),
                timeout=10,
            )
            if response.status_code == 200:
                return response.json(), 200
            else:
                return {"error": f"Service returned {response.status_code}"}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except requests.exceptions.Timeout:
            return {"error": "Service timeout"}, 503
        except Exception as e:
            logger.error(f"Error getting jobs: {e}")  # noqa: G004
            return {"error": str(e)}, 500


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
        # The editor translates through the AI Subtitle Translator service
        # whatever the settings page selected, so it asks the gate about that
        # engine. The gate's reason replaces the URL-only refusal, which said
        # nothing about an encryption key the client cannot even use.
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
        availability = (
            translation_available("openrouter", pin=pin)
            if pin is not None
            else translation_available("openrouter")
        )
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


@api_ns_translator.route("translator/jobs/<job_id>")
class TranslatorJob(Resource):
    @authenticate
    @api_ns_translator.doc(
        responses={200: "Success", 404: "Not Found", 503: "Service Unavailable"}
    )
    def get(self, job_id):
        """Get specific job status"""
        service_url = get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        try:
            response = requests.get(
                f"{service_url}/api/v1/jobs/{job_id}",
                headers=get_translator_auth_headers(),
                timeout=10,
            )
            if response.status_code == 200:
                return response.json(), 200
            elif response.status_code == 404:
                return {"error": "Job not found"}, 404
            else:
                return {"error": f"Service returned {response.status_code}"}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except Exception as e:
            logger.error(f"Error getting job {job_id}: {e}")  # noqa: G004
            return {"error": str(e)}, 500

    @authenticate
    @api_ns_translator.doc(
        responses={200: "Success", 404: "Not Found", 503: "Service Unavailable"}
    )
    def delete(self, job_id):
        """Cancel/delete a job"""
        service_url = get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        try:
            response = requests.delete(
                f"{service_url}/api/v1/jobs/{job_id}",
                headers=get_translator_auth_headers(),
                timeout=10,
            )
            if response.status_code == 200:
                return response.json(), 200
            elif response.status_code == 404:
                return {"error": "Job not found"}, 404
            else:
                return {"error": f"Service returned {response.status_code}"}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except Exception as e:
            logger.error(f"Error deleting job {job_id}: {e}")  # noqa: G004
            return {"error": str(e)}, 500


@api_ns_translator.route("translator/models")
class TranslatorModels(Resource):
    @authenticate
    @api_ns_translator.doc(responses={200: "Success", 503: "Service Unavailable"})
    def get(self):
        """Get available AI translation models from the service"""
        service_url = get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        try:
            response = requests.get(
                f"{service_url}/api/v1/models",
                headers=get_translator_auth_headers(),
                timeout=10,
            )
            if response.status_code == 200:
                return response.json(), 200
            else:
                return {"error": f"Service returned {response.status_code}"}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except requests.exceptions.Timeout:
            return {"error": "Service timeout"}, 503
        except Exception as e:
            logger.error(f"Error getting models: {e}")  # noqa: G004
            return {"error": str(e)}, 500


@api_ns_translator.route("translator/config")
class TranslatorConfig(Resource):
    @authenticate
    @api_ns_translator.doc(responses={200: "Success", 503: "Service Unavailable"})
    def get(self):
        """Get service configuration"""
        service_url = get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        try:
            response = requests.get(
                f"{service_url}/api/v1/config",
                headers=get_translator_auth_headers(),
                timeout=10,
            )
            if response.status_code == 200:
                return response.json(), 200
            else:
                return {"error": f"Service returned {response.status_code}"}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except Exception as e:
            logger.error(f"Error getting config: {e}")  # noqa: G004
            return {"error": str(e)}, 500


@api_ns_translator.route("translator/test")
class TranslatorTest(Resource):
    @authenticate
    @api_ns_translator.doc(
        responses={200: "Success", 400: "Bad Request", 503: "Service Unavailable"}
    )
    def post(self):
        """Test connection, encryption, and API key with the translator service.

        Accepts optional JSON body with current (unsaved) form values:
        - serviceUrl: override saved service URL
        - apiKey: override saved OpenRouter API key
        - encryptionKey: override saved encryption key
        """
        data = flask_request.get_json(silent=True) or {}

        raw_override = data.get("serviceUrl")
        if raw_override is not None:
            if not isinstance(raw_override, str):
                return {"error": "serviceUrl must be a string"}, 400
            raw_override = raw_override.strip()
        service_url = raw_override or get_service_url()
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503
        service_url, url_error = _validate_service_url(service_url)
        if url_error:
            return {"error": url_error}, 400
        if not service_url:
            return {"error": "AI Subtitle Translator service URL not configured"}, 503

        api_key = (
            data.get("apiKey")
            if "apiKey" in data
            else settings.translator.openrouter_api_key
        )
        if api_key is not None and not isinstance(api_key, str):
            return {"error": "apiKey must be a string"}, 400
        if not api_key or not api_key.strip():
            return {"keyHeldByService": True, "message": KEY_HELD_MESSAGE}, 200

        encryption_key = (
            data.get("encryptionKey")
            if "encryptionKey" in data
            else settings.translator.openrouter_encryption_key
        )
        if encryption_key:
            try:
                from subtitles.tools.translate.services.encryption import (
                    encrypt_api_key,
                )

                api_key = encrypt_api_key(api_key, encryption_key)
            except ValueError as e:
                return {"error": f"Invalid encryption key: {e}"}, 400

        try:
            response = requests.post(
                f"{service_url}/api/v1/test",
                json={"apiKey": api_key},
                headers={
                    "Content-Type": "application/json",
                    **get_translator_auth_headers(encryption_key),
                },
                timeout=10,
            )
            if response.status_code == 200:
                return response.json(), 200
            # The service's own body names which setting is wrong; the client
            # turns its detail envelope into the sentence the toast shows.
            return {"error": scrub_text(describe_sidecar_refusal(response))}, 502
        except requests.exceptions.ConnectionError:
            return {"error": "Cannot connect to AI Subtitle Translator service"}, 503
        except requests.exceptions.Timeout:
            return {"error": "Service timeout"}, 503
        except Exception as e:
            logger.error(f"Error testing translator: {e}")  # noqa: G004
            return {"error": scrub_text(str(e))}, 500
