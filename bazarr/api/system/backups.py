# coding=utf-8

from typing import Any

from flask import request
from flask_restx import Resource, Namespace, reqparse, fields, marshal
from werkzeug.datastructures import FileStorage

from app.app import MAX_REQUEST_BODY_SIZE
from utilities.backup import (
    BACKUP_UPLOAD_MAX_BYTES,
    BackupUploadError,
    get_backup_files,
    prepare_restore,
    delete_backup_file,
    backup_to_zip,
    save_uploaded_backup,
    schedule_restore_restart,
)

from ..password_confirm import require_password_confirmation
from ..utils import UPLOAD_FORM_ALLOWANCE, authenticate, upload_declared_too_large

api_ns_system_backups = Namespace(
    "System Backups", description="List, create, restore or delete backups"
)


@api_ns_system_backups.route("system/backups")
class SystemBackups(Resource):
    get_response_model = api_ns_system_backups.model(
        "SystemBackupsGetResponse",
        {
            "date": fields.String(),
            "filename": fields.String(),
            "size": fields.String(),
            "type": fields.String(),
        },
    )

    @authenticate
    @api_ns_system_backups.doc(parser=None)
    @api_ns_system_backups.response(204, "Success")
    @api_ns_system_backups.response(401, "Not Authenticated")
    def get(self):
        """List backup files"""
        backups = get_backup_files(fullpath=False)
        return marshal(backups, self.get_response_model, envelope="data")

    @authenticate
    @api_ns_system_backups.doc(parser=None)
    @api_ns_system_backups.response(204, "Success")
    @api_ns_system_backups.response(401, "Not Authenticated")
    @api_ns_system_backups.response(500, "Error while starting backup. Check logs.")
    def post(self):
        """Create a new backup"""
        if not backup_to_zip():
            return "Unable to start the backup. Check logs.", 500
        return "", 204

    patch_request_parser = reqparse.RequestParser()
    patch_request_parser.add_argument(
        "filename", type=str, required=True, help="Backups to restore filename"
    )

    patch_response_model = api_ns_system_backups.model(
        "SystemBackupsPatchResponse",
        {
            "restart": fields.Boolean(),
            "message": fields.String(),
        },
    )

    @authenticate
    @require_password_confirmation
    @api_ns_system_backups.doc(parser=patch_request_parser)
    @api_ns_system_backups.response(
        200, "Restore staged; restart follows", patch_response_model
    )
    @api_ns_system_backups.response(400, "Filename not provided")
    @api_ns_system_backups.response(401, "Not Authenticated")
    @api_ns_system_backups.response(403, "Password confirmation required")
    @api_ns_system_backups.response(500, "Error while restoring backup. Check logs.")
    def patch(self):
        """Restore a backup file"""
        args = self.patch_request_parser.parse_args()
        filename = args.get("filename")
        if filename:
            restored = prepare_restore(filename)
            if restored:
                schedule_restore_restart()
                return {
                    "restart": True,
                    "message": "Restore staged; Bazarr will restart to apply it",
                }, 200
            else:
                return "Error while restoring backup. Check logs.", 500
        else:
            return "Filename not provided", 400

    delete_request_parser = reqparse.RequestParser()
    delete_request_parser.add_argument(
        "filename", type=str, required=True, help="Backups to delete filename"
    )

    @authenticate
    @api_ns_system_backups.doc(parser=delete_request_parser)
    @api_ns_system_backups.response(204, "Success")
    @api_ns_system_backups.response(400, "Filename not provided")
    @api_ns_system_backups.response(401, "Not Authenticated")
    def delete(self):
        """Delete a backup file"""
        args = self.delete_request_parser.parse_args()
        filename = args.get("filename")
        if filename:
            deleted = delete_backup_file(filename)
            if deleted:
                return "", 204
        return "Filename not provided", 400


@api_ns_system_backups.route("system/backups/upload")
class SystemBackupsUpload(Resource):
    upload_request_parser = reqparse.RequestParser()
    upload_request_parser.add_argument(
        "file",
        type=FileStorage,
        location="files",
        required=True,
        help="Backup archive to upload",
    )

    def dispatch_request(self, *args: object, **kwargs: object) -> Any:
        """Apply the upload size ceiling before Werkzeug parses the multipart body."""
        request.max_content_length = min(
            BACKUP_UPLOAD_MAX_BYTES + UPLOAD_FORM_ALLOWANCE,
            MAX_REQUEST_BODY_SIZE,
        )
        return super().dispatch_request(*args, **kwargs)

    @authenticate
    @require_password_confirmation
    @api_ns_system_backups.expect(upload_request_parser)
    @api_ns_system_backups.response(204, "Success")
    @api_ns_system_backups.response(
        400, "Invalid filename or not a valid backup archive"
    )
    @api_ns_system_backups.response(401, "Not Authenticated")
    @api_ns_system_backups.response(403, "Password confirmation required")
    @api_ns_system_backups.response(409, "A backup with this name already exists")
    @api_ns_system_backups.response(413, "Backup archive is too large")
    def post(self) -> tuple[str, int]:
        """Upload a backup archive into the backup directory"""
        effective_limit = min(
            BACKUP_UPLOAD_MAX_BYTES,
            max(0, MAX_REQUEST_BODY_SIZE - UPLOAD_FORM_ALLOWANCE),
        )
        if upload_declared_too_large(effective_limit):
            return "The uploaded backup archive is too large.", 413
        uploaded_file = request.files.get("file")
        if uploaded_file is None:
            return "Backup archive file is required.", 400
        try:
            save_uploaded_backup(
                uploaded_file.stream,
                uploaded_file.filename,
                max_bytes=effective_limit,
            )
        except BackupUploadError as error:
            return str(error), error.status_code
        return "", 204
