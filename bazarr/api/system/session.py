# coding=utf-8
"""Session bootstrap and self-service account endpoints."""

from __future__ import annotations

import os
from functools import wraps
from typing import Any

from flask import after_this_request, g, request, session as flask_session
from flask_restx import Namespace, Resource
from sqlalchemy import select

from api.utils import authenticate
from app.auth import (
    establish_session,
    is_session_authenticated,
    service,
    store as auth_store,
)
from app.auth.generation import current_generation
from app.auth.principal import Principal
from app.auth.projection import project_ui_settings
from app.authz import PERMISSIONS
from app.config import get_settings, settings
from app.database import TableRoles, TableSettingsLanguages, database

api_ns_system_session = Namespace(
    "System Session",
    description="Session bootstrap, UI settings projection, and self-service account actions",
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


def _enabled_language_codes() -> list[str]:
    try:
        rows = (
            database.execute(
                select(TableSettingsLanguages.code2).where(
                    TableSettingsLanguages.enabled == 1
                )
            )
            .scalars()
            .all()
        )
        return [str(code) for code in rows if code]
    except Exception:
        return []


def _role_metadata(principal: Principal) -> dict[str, Any]:
    role_id = 0
    role_name = principal.role_slug.replace("_", " ").replace("-", " ").title()
    builtin = principal.role_slug == "administrator"
    try:
        row = auth_store.database.execute(
            select(TableRoles.id, TableRoles.name, TableRoles.builtin).where(
                TableRoles.slug == principal.role_slug
            )
        ).one_or_none()
        if row is not None:
            role_id = int(row[0])
            role_name = str(row[1])
            builtin = bool(row[2])
    except Exception:
        pass
    return {
        "id": role_id,
        "slug": str(principal.role_slug),
        "name": role_name,
        "builtin": builtin,
    }


def build_session_payload(principal: Principal) -> dict[str, Any]:
    """Build the non-secret session bootstrap payload for ``principal``."""
    settings_dict = get_settings()
    enabled_languages = _enabled_language_codes()
    ui_settings = project_ui_settings(
        settings_dict,
        principal,
        enabled_languages=enabled_languages,
    )
    auth_type = getattr(getattr(settings, "auth", None), "type", None)
    password_min_length = int(
        getattr(getattr(settings, "auth", None), "password_min_length", 8) or 8
    )
    is_implicit_admin = auth_type is None and (
        principal.user_id == 0 or principal.is_bootstrap
    )
    username = None if is_implicit_admin else (principal.username or None)
    permissions = [perm for perm in PERMISSIONS if perm in principal.permissions]
    return {
        "authenticated": True,
        "user": {
            "id": int(principal.user_id),
            "username": username,
            "is_bootstrap": bool(principal.is_bootstrap),
        },
        "role": _role_metadata(principal),
        "permissions": permissions,
        "auth": {
            "type": auth_type,
            "password_min_length": password_min_length,
        },
        "ui": ui_settings,
        "version": os.environ.get("BAZARR_VERSION", ""),
        "instance_name": str(
            getattr(getattr(settings, "general", None), "instance_name", "Bazarr")
            or "Bazarr"
        ),
    }


@api_ns_system_session.route("system/session")
class SystemSession(Resource):
    @authenticate
    @_no_store
    def get(self):
        """Return the current principal's identity, permissions, and UI settings projection."""
        principal: Principal = g.principal
        return build_session_payload(principal), 200


@api_ns_system_session.route("system/session/password")
class SystemSessionPassword(Resource):
    @authenticate
    @_no_store
    def post(self):
        """Change the current user's password and re-issue their active browser session."""
        principal: Principal = g.principal
        payload = _read_payload()
        was_signed_in = is_session_authenticated()
        try:
            new_epoch = service.change_own_password(
                principal.user_id,
                current_password=str(payload.get("current_password") or ""),
                new_password=str(payload.get("new_password") or ""),
            )
        except service.AuthServiceError as exc:
            return _error_response(exc)

        if was_signed_in:
            generation = current_generation()
            if generation is not None:
                establish_session(
                    generation,
                    user_id=principal.user_id if principal.user_id > 0 else None,
                    auth_epoch=new_epoch,
                )
            else:
                flask_session["auth_epoch"] = new_epoch
                if principal.user_id > 0:
                    flask_session["uid"] = principal.user_id
        return "", 204


@api_ns_system_session.route("system/session/api-key")
class SystemSessionApiKey(Resource):
    @authenticate
    @_no_store
    def get(self):
        """Return the current user's own API key."""
        principal: Principal = g.principal
        try:
            api_key, prefix = service.get_own_api_key(principal.user_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {"api_key": api_key, "api_key_prefix": prefix}, 200


@api_ns_system_session.route("system/session/api-key/rotate")
class SystemSessionApiKeyRotate(Resource):
    @authenticate
    @_no_store
    def post(self):
        """Rotate the current user's own API key and return the new key once."""
        principal: Principal = g.principal
        try:
            user, new_key = service.rotate_own_key(principal.user_id)
        except service.AuthServiceError as exc:
            return _error_response(exc)
        return {
            "api_key": new_key,
            "api_key_prefix": user["api_key_prefix"],
        }, 200
