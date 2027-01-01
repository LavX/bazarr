# coding=utf-8
"""Admin CRUD and key rotation endpoints for users."""

from __future__ import annotations

from functools import wraps
from typing import Any

from flask import after_this_request, g, request
from flask_restx import Namespace, Resource

from api.password_confirm import (
    password_confirm_refusal,
    password_confirmation_live,
)
from api.utils import authenticate
from app.auth import service

api_ns_system_users = Namespace(
    "System Users", description="Manage Bazarr user accounts and API keys"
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


def _read_payload() -> dict[str, Any]:
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        return body
    return {key: request.form.get(key) for key in request.form.keys()}


def _error_response(exc: service.AuthServiceError):
    payload: dict[str, Any] = {"message": exc.message}
    if exc.code:
        payload["code"] = exc.code
    return payload, exc.status_code


def _parse_bool(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    raise service.ValidationServiceError(f"Invalid boolean value for '{field}'")


def _parse_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise service.ValidationServiceError(f"Invalid integer value for '{field}'")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise service.ValidationServiceError(
            f"Invalid integer value for '{field}'"
        ) from exc


@api_ns_system_users.route("system/users")
class SystemUsers(Resource):
    @authenticate
    @_no_store
    def get(self):
        """List all user accounts without exposing API keys or password hashes."""
        return {"data": service.list_users()}, 200

    @authenticate
    @_no_store
    def post(self):
        """Create a user account and return its API key once."""
        payload = _read_payload()
        try:
            username = payload.get("username")
            role_id = _parse_int(payload.get("role_id"), field="role_id")
            password = payload.get("password")
            enabled = (
                _parse_bool(payload["enabled"], field="enabled")
                if "enabled" in payload and payload["enabled"] is not None
                else True
            )
            user, api_key = service.create_user(
                username=username,  # type: ignore[arg-type]
                role_id=role_id,
                password=password,
                enabled=enabled,
            )
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": user, "api_key": api_key}, 201


@api_ns_system_users.route("system/users/<int:user_id>")
class SystemUserDetail(Resource):
    @authenticate
    @_no_store
    def get(self, user_id: int):
        """Return one user account."""
        try:
            user = service.get_user(user_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": user}, 200

    @authenticate
    @_no_store
    def patch(self, user_id: int):
        """Update a user's role, enabled state, or password."""
        payload = _read_payload()
        principal = getattr(g, "principal", None)
        caller_user_id = principal.user_id if principal is not None else None
        try:
            role_id = (
                _parse_int(payload["role_id"], field="role_id")
                if "role_id" in payload and payload["role_id"] is not None
                else None
            )
            enabled = (
                _parse_bool(payload["enabled"], field="enabled")
                if "enabled" in payload and payload["enabled"] is not None
                else None
            )
            password = payload["password"] if "password" in payload else None
            if password is not None and not password_confirmation_live():
                return password_confirm_refusal()
            user = service.update_user(
                user_id,
                role_id=role_id,
                enabled=enabled,
                password=password,
                caller_user_id=caller_user_id,
            )
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": user}, 200

    @authenticate
    @_no_store
    def delete(self, user_id: int):
        """Delete a user account."""
        principal = getattr(g, "principal", None)
        caller_user_id = principal.user_id if principal is not None else None
        try:
            service.delete_user(user_id, caller_user_id=caller_user_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return "", 204


@api_ns_system_users.route("system/users/<int:user_id>/api-key/rotate")
class SystemUserApiKeyRotate(Resource):
    @authenticate
    @_no_store
    def post(self, user_id: int):
        """Rotate a user's API key and return the new key once."""
        try:
            user, new_key = service.rotate_user_key(user_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": user, "api_key": new_key}, 200
