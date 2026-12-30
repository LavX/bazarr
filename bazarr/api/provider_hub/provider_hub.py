# coding=utf-8
import os
import tempfile

from flask import request
from flask_restx import Namespace, Resource, reqparse

from api.password_confirm import require_password_confirmation
from api.utils import (
    UploadTooLarge,
    authenticate,
    copy_bounded_upload,
    upload_declared_too_large,
    upload_too_large_message,
)
from provider_hub import jobs as hub_jobs
from provider_hub import service
from provider_hub.kinds import SUBTITLE_PROVIDER, catalog_kind_of, kind_of
from provider_hub.service import CatalogSourceError, ProviderHubSettingsError
from provider_hub.state import CATALOG_SCOPE_PROVIDERS


api_ns_provider_hub = Namespace(
    "Provider Hub", description="Provider Hub catalog and installation lifecycle"
)


def _provider(provider_id, redact=True):
    """The installation, when it is a subtitle provider. These routes are the
    Subtitle Hub's; every other kind is addressed through the plugins routes."""
    installation = service.get_provider(provider_id, redact=False)
    if installation and kind_of(installation) == SUBTITLE_PROVIDER:
        return service.get_provider(provider_id, redact=redact)
    return None


@api_ns_provider_hub.route("provider-hub/catalog")
class ProviderHubCatalog(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    def get(self):
        catalog = service.list_catalog(auto_refresh=True, scope=CATALOG_SCOPE_PROVIDERS)
        catalog["entries"] = [
            entry
            for entry in catalog["entries"]
            if catalog_kind_of(entry) == SUBTITLE_PROVIDER
        ]
        return catalog


@api_ns_provider_hub.route("provider-hub/catalog/refresh")
class ProviderHubCatalogRefresh(Resource):
    @authenticate
    @api_ns_provider_hub.response(202, "Refresh queued as a job")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    def post(self):
        return {"job_id": hub_jobs.queue_catalog_refresh(force=True)}, 202


@api_ns_provider_hub.route("provider-hub/catalog/sources")
class ProviderHubCatalogSources(Resource):
    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(400, "Invalid catalog source")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    def post(self):
        payload = request.json or {}
        try:
            return service.add_catalog_source(
                name=payload.get("name"),
                url=payload.get("url"),
                scope=CATALOG_SCOPE_PROVIDERS,
            )
        except CatalogSourceError as error:
            return str(error), 400


@api_ns_provider_hub.route("provider-hub/catalog/sources/<path:name>")
class ProviderHubCatalogSource(Resource):
    @authenticate
    @api_ns_provider_hub.response(204, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(404, "Catalog source not found")
    def delete(self, name):
        if not service.remove_catalog_source(name):
            return "Catalog source not found", 404
        return "", 204

    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(400, "Invalid catalog source")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    @api_ns_provider_hub.response(404, "Catalog source not found")
    def patch(self, name):
        payload = request.json or {}
        kwargs = {}
        if "dev_ref" in payload:
            kwargs["dev_ref"] = payload["dev_ref"]
        try:
            source = service.update_catalog_source(name, **kwargs)
        except CatalogSourceError as error:
            return str(error), 400
        if source is None:
            return "Catalog source not found", 404
        # Auto-refresh so the UI reflects the new ref immediately.
        service.refresh_catalog()
        return service.get_catalog_source(name) or source


@api_ns_provider_hub.route("provider-hub/providers")
class ProviderHubProviders(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    def get(self):
        return {"data": service.list_providers()}


@api_ns_provider_hub.route("provider-hub/providers/<string:provider_id>")
class ProviderHubProvider(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(404, "Provider not found")
    def get(self, provider_id):
        provider = _provider(provider_id)
        if not provider:
            return "Provider not found", 404
        return provider

    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(404, "Provider not found")
    @api_ns_provider_hub.response(500, "The change could not be saved")
    def patch(self, provider_id):
        try:
            installation = service.get_provider(provider_id, redact=False)
            if installation is not None and kind_of(installation) != SUBTITLE_PROVIDER:
                return "Provider not found", 404
            payload = request.json or {}
            if not isinstance(payload, dict):
                return "a JSON object is required", 400
            if "enabled" in payload and not isinstance(payload["enabled"], bool):
                return "enabled must be true or false", 400
            provider = service.update_provider(
                provider_id,
                enabled=payload.get("enabled") if "enabled" in payload else None,
                config=payload.get("config") if "config" in payload else None,
            )
        except ValueError as error:
            return str(error), 400
        except ProviderHubSettingsError as error:
            return str(error), 500
        if not provider:
            return "Provider not found", 404
        return provider


@api_ns_provider_hub.route("provider-hub/providers/<string:provider_id>/test")
class ProviderHubProviderTest(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(404, "Provider not found")
    def post(self, provider_id):
        if not _provider(provider_id):
            return "Provider not found", 404
        result = service.test_provider_connection(provider_id)
        if not result:
            return "Provider not found", 404
        return result


@api_ns_provider_hub.route("provider-hub/installations")
class ProviderHubInstallations(Resource):
    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.response(202, "Install queued as a job")
    @api_ns_provider_hub.response(400, "No installable catalog entry")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    def post(self):
        # An install names a catalog entry by source, provider_id and version. A
        # raw manifest is taken only when it equals an entry the catalog holds.
        payload = request.json or {}
        if not isinstance(payload, dict):
            return "source, provider_id and version are required", 400
        try:
            entry = service.resolve_catalog_install(
                payload.get("source"),
                payload.get("provider_id"),
                payload.get("version"),
                manifest=payload.get("manifest"),
            )
        except service.ProviderHubInstallError as error:
            return str(error), 400
        try:
            # An answer that does not name a kind is read as a subtitle provider and still has its closure
            # checked, so a missing kind refuses what needs consent rather than letting it through.
            kind = entry.get("kind") or SUBTITLE_PROVIDER
            needs_consent = kind != SUBTITLE_PROVIDER or service.install_needs_consent(
                entry["source"],
                entry["provider_id"],
                entry["version"],
                entry_key=entry["entry_key"],
            )
        except service.ProviderHubInstallError as error:
            return str(error), 400
        if needs_consent:
            # The plugin routes can check consent for installs and replacements that need it.
            return (
                "The Subtitle Hub installs subtitle providers only when no consent is required",
                400,
            )
        # Validation, the bundle download and the smoke test run in the job,
        # which raises with the reason when any of them fails.
        return {
            "job_id": hub_jobs.queue_install(
                entry["source"],
                entry["provider_id"],
                entry["version"],
                entry["name"],
                entry_key=entry["entry_key"],
                catalog_registration=entry.get("catalog_registration"),
            )
        }, 202


def _package_too_large():
    return upload_too_large_message("Package", service.MAX_LOCAL_PACKAGE_SIZE), 413


@api_ns_provider_hub.route("provider-hub/installations/local")
class ProviderHubLocalInstallations(Resource):
    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.response(202, "Install queued as a job")
    @api_ns_provider_hub.response(400, "Invalid package")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    @api_ns_provider_hub.response(413, "Package is too large")
    def post(self):
        # Refuse an oversized package from the declared length, before the form
        # is parsed. The package then goes to a file for the job to install
        # from, never into memory or the job's arguments.
        if upload_declared_too_large(service.MAX_LOCAL_PACKAGE_SIZE):
            return _package_too_large()
        upload = request.files.get("file") or request.files.get("package")
        if upload is None:
            return "a .zip package file is required", 400
        uploads = service.local_package_uploads_dir()
        uploads.mkdir(parents=True, exist_ok=True)
        handle, package_path = tempfile.mkstemp(
            prefix="package-", suffix=".zip", dir=str(uploads)
        )
        try:
            with os.fdopen(handle, "wb") as spool:
                size = copy_bounded_upload(
                    upload, spool, service.MAX_LOCAL_PACKAGE_SIZE
                )
            if not size:
                service.discard_local_package(package_path)
                return "uploaded package is empty", 400
            job_id = hub_jobs.queue_install_local(package_path, upload.filename or None)
        except UploadTooLarge:
            service.discard_local_package(package_path)
            return _package_too_large()
        except BaseException:
            service.discard_local_package(package_path)
            raise
        return {"job_id": job_id}, 202


@api_ns_provider_hub.route("provider-hub/installations/<string:provider_id>")
class ProviderHubInstallation(Resource):
    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.response(202, "Uninstall queued as a job")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    @api_ns_provider_hub.response(404, "Provider not found")
    def delete(self, provider_id):
        provider = _provider(provider_id)
        if not provider:
            return "Provider not found", 404
        return {
            "job_id": hub_jobs.queue_uninstall(provider_id, provider.get("name"))
        }, 202


@api_ns_provider_hub.route("provider-hub/installations/<string:provider_id>/repair")
class ProviderHubInstallationRepair(Resource):
    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.response(202, "Repair queued as a job")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    @api_ns_provider_hub.response(404, "Provider not found")
    def post(self, provider_id):
        provider = _provider(provider_id)
        if not provider:
            return "Provider not found", 404
        return {"job_id": hub_jobs.queue_repair(provider_id, provider.get("name"))}, 202


@api_ns_provider_hub.route("provider-hub/updates/check")
class ProviderHubUpdatesCheck(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    def post(self):
        service.refresh_catalog()
        return service.check_updates(kind=SUBTITLE_PROVIDER)


@api_ns_provider_hub.route("provider-hub/updates/apply")
class ProviderHubUpdatesApply(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument("provider_id", type=str, required=True)

    @authenticate
    @require_password_confirmation
    @api_ns_provider_hub.doc(parser=post_request_parser)
    @api_ns_provider_hub.response(202, "Update queued as a job")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(403, "Password confirmation required")
    @api_ns_provider_hub.response(404, "Provider not found")
    def post(self):
        args = self.post_request_parser.parse_args()
        provider = _provider(args["provider_id"])
        if not provider:
            return "Provider not found", 404
        return {
            "job_id": hub_jobs.queue_update(args["provider_id"], provider.get("name"))
        }, 202


@api_ns_provider_hub.route("provider-hub/jobs")
class ProviderHubJobs(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    def get(self):
        return {"data": service.list_jobs()}


@api_ns_provider_hub.route("provider-hub/jobs/<string:job_id>")
class ProviderHubJob(Resource):
    @authenticate
    @api_ns_provider_hub.response(200, "Success")
    @api_ns_provider_hub.response(401, "Not Authenticated")
    @api_ns_provider_hub.response(404, "Job not found")
    def get(self, job_id):
        job = service.get_job(job_id)
        if not job:
            return "Job not found", 404
        return job
