# coding=utf-8
"""Passkeys (WebAuthn) HTTP endpoints for registration, sign-in, step-up reauth, and management."""

from __future__ import annotations

from functools import wraps

from flask import after_this_request, g, request, session
from flask_restx import Namespace, Resource

from api.password_confirm import require_password_confirmation
from api.utils import authenticate
from app.auth import (
    establish_session,
    is_session_authenticated,
    mark_password_confirmed,
    passkeys as passkey_service,
)
from app.auth.generation import between_saves, stamp_session
from app.auth.service import AuthServiceError
from app.auth.session import session_user_id
from app.auth.store import record_last_login
from app.config import settings

api_ns_system_passkeys = Namespace(
    "System Passkeys",
    description="WebAuthn passkey registration, sign-in, management, and step-up confirmation",
)


def _no_store(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        @after_this_request
        def _set_header(response):
            response.headers["Cache-Control"] = "no-store"
            return response

        return func(*args, **kwargs)

    return wrapper


def _handle_error(exc: AuthServiceError):
    payload: dict[str, object] = {"message": exc.message}
    if exc.code:
        payload["code"] = exc.code
    if isinstance(exc, passkey_service.UnknownPasskeyError):
        payload["credential_id"] = exc.credential_id
        payload["rp_id"] = exc.rp_id
    return payload, exc.status_code


@api_ns_system_passkeys.route("system/passkeys")
class SystemPasskeysList(Resource):
    @_no_store
    @authenticate
    def get(self):
        """List passkeys registered to the signed-in user."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        try:
            return passkey_service.list_credentials(uid, req=request), 200
        except AuthServiceError as exc:
            return _handle_error(exc)


@api_ns_system_passkeys.route("system/passkeys/register/options")
class SystemPasskeysRegisterOptions(Resource):
    @_no_store
    @authenticate
    @require_password_confirmation
    def post(self):
        """Generate WebAuthn registration options for the signed-in user."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        try:
            options = passkey_service.begin_registration(
                uid, req=request, flask_session=session
            )
            return options, 200
        except AuthServiceError as exc:
            return _handle_error(exc)


@api_ns_system_passkeys.route("system/passkeys/register/verify")
class SystemPasskeysRegisterVerify(Resource):
    @_no_store
    @authenticate
    @require_password_confirmation
    def post(self):
        """Verify and store a newly registered passkey for the signed-in user."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        body = request.get_json(silent=True) or {}
        credential = body.get("credential", body)
        nickname = str(body.get("nickname") or "") if isinstance(body, dict) else ""
        try:
            created = passkey_service.finish_registration(
                uid,
                credential,
                nickname=nickname,
                flask_session=session,
            )
            return {"data": created}, 201
        except AuthServiceError as exc:
            return _handle_error(exc)


@api_ns_system_passkeys.route("system/passkeys/<string:credential_id>")
class SystemPasskeyItem(Resource):
    @_no_store
    @authenticate
    def patch(self, credential_id: str):
        """Rename a passkey belonging to the signed-in user."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        body = request.get_json(silent=True) or {}
        nickname = str(body.get("nickname") or "") if isinstance(body, dict) else ""
        try:
            updated = passkey_service.rename_credential(uid, credential_id, nickname)
            return {"data": updated}, 200
        except AuthServiceError as exc:
            return _handle_error(exc)

    @_no_store
    @authenticate
    def delete(self, credential_id: str):
        """Delete a passkey belonging to the signed-in user."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        try:
            passkey_service.delete_credential(uid, credential_id)
            return "", 204
        except AuthServiceError as exc:
            return _handle_error(exc)


@api_ns_system_passkeys.route("system/passkeys/authenticate/options")
class SystemPasskeysAuthOptions(Resource):
    @_no_store
    def post(self):
        """Generate discoverable passkey authentication options (public sign-in)."""
        try:
            options = passkey_service.begin_authentication(
                req=request, flask_session=session
            )
            return options, 200
        except AuthServiceError as exc:
            return _handle_error(exc)


@api_ns_system_passkeys.route("system/passkeys/authenticate/verify")
class SystemPasskeysAuthVerify(Resource):
    @_no_store
    def post(self):
        """Verify a passkey assertion and establish a signed-in form session."""
        body = request.get_json(silent=True) or {}
        credential = body.get("credential", body) if isinstance(body, dict) else body
        with between_saves() as generation:
            try:
                principal = passkey_service.finish_authentication(
                    credential, flask_session=session
                )
            except AuthServiceError as exc:
                return _handle_error(exc)

        if generation is None or not establish_session(
            generation,
            user_id=principal.user_id,
            auth_epoch=principal.auth_epoch,
        ):
            return {"message": "Authentication settings changed; try again"}, 403

        record_last_login(principal.user_id)
        return {
            "authenticated": True,
            "user": {"id": principal.user_id, "username": principal.username},
        }, 200


@api_ns_system_passkeys.route("system/passkeys/reauth/options")
class SystemPasskeysReauthOptions(Resource):
    @_no_store
    @authenticate
    def post(self):
        """Generate user-scoped passkey options for step-up reauthentication."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        try:
            options = passkey_service.begin_reauth(
                uid, req=request, flask_session=session
            )
            return options, 200
        except AuthServiceError as exc:
            return _handle_error(exc)


@api_ns_system_passkeys.route("system/passkeys/reauth/verify")
class SystemPasskeysReauthVerify(Resource):
    @_no_store
    @authenticate
    def post(self):
        """Verify a user-scoped passkey assertion and open the step-up window."""
        principal = getattr(g, "principal", None)
        uid = int(principal.user_id) if principal is not None else 0
        body = request.get_json(silent=True) or {}
        credential = body.get("credential", body) if isinstance(body, dict) else body
        with between_saves() as generation:
            if settings.auth.type == "form":
                if not is_session_authenticated():
                    return {"message": "Sign in first"}, 401
                sess_uid = session_user_id()
                if sess_uid is not None and uid > 0 and sess_uid != uid:
                    return {
                        "message": "Passkey confirmation belongs to a different user"
                    }, 403
            try:
                verified_principal = passkey_service.finish_reauth(
                    uid, credential, flask_session=session
                )
            except AuthServiceError as exc:
                return _handle_error(exc)
            if generation is None or not stamp_session(generation):
                return {"message": "Authentication changed. Confirm again."}, 403
            if verified_principal.user_id > 0:
                session["uid"] = verified_principal.user_id
                session["auth_epoch"] = verified_principal.auth_epoch
            mark_password_confirmed()
        return "", 204
