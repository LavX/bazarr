# coding=utf-8
"""Admin CRUD endpoints for roles and permission metadata."""

from __future__ import annotations

from functools import wraps
from typing import Any

from flask import after_this_request, request
from flask_restx import Namespace, Resource

from api.utils import authenticate
from app.auth import service
from app.authz import DESCRIPTIONS, PERMISSIONS, close_under_implication

api_ns_system_roles = Namespace(
    "System Roles", description="Manage Bazarr permission roles"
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


def _permission_catalogue() -> list[dict[str, Any]]:
    return [
        {
            "name": perm,
            "description": DESCRIPTIONS[perm],
            "implies": [
                implied
                for implied in PERMISSIONS
                if implied != perm and implied in close_under_implication((perm,))
            ],
        }
        for perm in PERMISSIONS
    ]


@api_ns_system_roles.route("system/roles")
class SystemRoles(Resource):
    @authenticate
    @_no_store
    def get(self):
        """List all roles alongside the fixed permission catalogue."""
        return {
            "data": service.list_roles(),
            "permissions": _permission_catalogue(),
        }, 200

    @authenticate
    @_no_store
    def post(self):
        """Create a custom role with implication-closed permissions."""
        payload = _read_payload()
        try:
            role = service.create_role(
                name=payload.get("name"),  # type: ignore[arg-type]
                permissions=payload.get("permissions"),  # type: ignore[arg-type]
                slug=payload.get("slug"),
            )
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": role}, 201


@api_ns_system_roles.route("system/roles/<int:role_id>")
class SystemRoleDetail(Resource):
    @authenticate
    @_no_store
    def get(self, role_id: int):
        """Return one role."""
        try:
            role = service.get_role(role_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": role}, 200

    @authenticate
    @_no_store
    def patch(self, role_id: int):
        """Update a custom role."""
        payload = _read_payload()
        try:
            role = service.update_role(
                role_id,
                name=payload["name"] if "name" in payload else None,
                permissions=payload["permissions"]
                if "permissions" in payload
                else None,
                slug=payload["slug"] if "slug" in payload else None,
            )
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"data": role}, 200

    @authenticate
    @_no_store
    def delete(self, role_id: int):
        """Delete a custom role when no users are assigned to it."""
        try:
            service.delete_role(role_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return "", 204
