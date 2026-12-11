# coding=utf-8

import logging

from flask import request
from flask_restx import Namespace, Resource, fields

from app.database import database
from media_servers import service
from media_servers.dispatcher import _ERROR_CODES, _refusal_code, get_refresh_status
from media_servers.http import MediaServerError
from media_servers.retry_job import queue_retry_pending
from ..queued_job import queued_job_model, queued_job_response
from ..utils import authenticate

api_ns_system_media_server_instances = Namespace(
    "media_server_instances", description="Native media server destinations"
)
_ROOT = "system/media-server-instances"


def _body(*, optional=False):
    if optional and not request.data and not request.form:
        return {}
    return request.get_json(silent=True)


@api_ns_system_media_server_instances.route(_ROOT)
class MediaServerInstances(Resource):
    @authenticate
    def get(self):
        return service.list_instances(database, request.args.get("kind"))

    @authenticate
    def post(self):
        return service.create_instance(database, _body())


@api_ns_system_media_server_instances.route(_ROOT + "/probe")
class MediaServerProbe(Resource):
    @authenticate
    def post(self):
        """Test unsaved connection settings for any destination kind."""
        return service.probe_connection(_body())


@api_ns_system_media_server_instances.route(_ROOT + "/probe-libraries")
class MediaServerProbeLibraries(Resource):
    @authenticate
    def post(self):
        """List libraries for unsaved connection settings of any kind."""
        return service.probe_connection(_body(), libraries=True)


@api_ns_system_media_server_instances.route(_ROOT + "/<string:instance_id>")
class MediaServerInstance(Resource):
    @authenticate
    def get(self, instance_id):
        return service.get_instance(database, instance_id)

    @authenticate
    def patch(self, instance_id):
        return service.update_instance(database, instance_id, _body())

    @authenticate
    def delete(self, instance_id):
        return service.delete_instance(database, instance_id)


@api_ns_system_media_server_instances.route(
    _ROOT + "/<string:instance_id>/test-connection"
)
class MediaServerInstanceTest(Resource):
    @authenticate
    def post(self, instance_id):
        return service.probe_instance(database, instance_id, _body(optional=True))


@api_ns_system_media_server_instances.route(_ROOT + "/<string:instance_id>/libraries")
class MediaServerInstanceLibraries(Resource):
    @authenticate
    def post(self, instance_id):
        return service.probe_instance(
            database, instance_id, _body(optional=True), libraries=True
        )


@api_ns_system_media_server_instances.route(_ROOT + "/<string:instance_id>/status")
class MediaServerInstanceStatus(Resource):
    @authenticate
    def get(self, instance_id):
        _body, status = service.get_instance(database, instance_id)
        if status != 200:
            return _body, status
        try:
            return get_refresh_status(instance_id), 200
        except MediaServerError:
            return {
                "pending": 0,
                "state": "unconfirmed",
                "error_code": "migration_failed",
            }, 200


@api_ns_system_media_server_instances.route(
    _ROOT + "/<string:instance_id>/refresh-libraries"
)
class MediaServerInstanceLibraryRefresh(Resource):
    @authenticate
    def post(self, instance_id):
        """Rescan every library this destination is scoped to, now."""
        from media_servers.libraries import refresh_libraries

        body, status = service.get_instance(database, instance_id)
        if status != 200:
            return body, status
        try:
            return refresh_libraries(instance_id), 200
        except MediaServerError as error:
            return {"requested": 0, "error_code": error.code}, 400
        except Exception as error:
            # Read as the refresh worker reads it: a known code is a refusal,
            # whatever module generation raised it (see _refusal_code).
            code = _refusal_code(error)
            if code in _ERROR_CODES:
                return {"requested": 0, "error_code": code}, 400
            # The clients turn every transport failure into a MediaServerError,
            # so this is a fault in Bazarr, not the connection.
            logging.exception(
                "BAZARR could not refresh the libraries of media server destination %s",
                instance_id,
            )
            return {"requested": 0, "error_code": "internal_error"}, 400


@api_ns_system_media_server_instances.route(
    _ROOT + "/<string:instance_id>/retry-pending"
)
class MediaServerInstanceRetry(Resource):
    post_job_model = api_ns_system_media_server_instances.model(
        "MediaServerRetryQueued",
        {
            "queued": fields.Integer(
                description="How many refreshes were waiting when the retry was queued."
            ),
            **queued_job_model,
        },
    )

    @authenticate
    @api_ns_system_media_server_instances.response(
        200, "Nothing was waiting, so nothing was queued"
    )
    @api_ns_system_media_server_instances.response(
        202, "Retry queued as a job", post_job_model
    )
    def post(self, instance_id):
        """Retry the refreshes waiting for a destination, as a job.

        Answers at once. What is waiting is retried by a job that reports how
        many it has drained and fails with the destination's reason, so the
        press shows in the Jobs list instead of only on the status card. Nothing
        waiting queues nothing."""
        instance, status = service.get_instance(database, instance_id)
        if status != 200:
            return instance, status
        body = request.get_json(silent=True) if request.data else {}
        if not isinstance(body, dict) or body:
            return {"error_code": "invalid_settings"}, 400
        try:
            pending = get_refresh_status(instance_id)["pending"]
        except MediaServerError:
            return {"queued": 0}, 200
        if not pending:
            return {"queued": 0}, 200
        job_id = queue_retry_pending(instance_id, instance.get("name"))
        return {"queued": pending, **queued_job_response(job_id)}, 202
