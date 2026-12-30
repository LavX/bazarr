# coding=utf-8
"""Application-wide default-deny authorization request hook."""

from __future__ import annotations

import logging

from flask import g, jsonify, request

from app.auth.principal import Principal
from app.auth.session import (
    is_session_authenticated,
    session_auth_epoch,
    session_user_id,
)
from app.auth.store import (
    authenticate_password,
    bootstrap_principal,
    resolve_api_key,
    resolve_user_id,
    touch_last_used,
)
from app.authz import (
    AUTHENTICATED,
    PUBLIC,
    classify,
    is_allowed,
    missing_permission,
)
from app import config as app_config
from app.config import settings

logger = logging.getLogger(__name__)

# Endpoints outside the core user/role authorization table, named explicitly
# so the completeness test records every surface not governed here.
EXCLUDED_ENDPOINTS: frozenset[str] = frozenset({"front_refusal_notice"})
EXCLUDED_ENDPOINT_PREFIXES: tuple[str, ...] = ("compat.", "compat_stub.")

# Endpoints that accept browser session / Basic / implicit-admin auth in
# addition to X-API-KEY (all other /api/* and /test/* routes require an API key).
_BROWSER_AUTH_ENDPOINTS: frozenset[str] = frozenset(
    {
        "api.doc",
        "api.root",
        "api.specs",
        "api.System Session_system_session",
        "api.System Session_system_session_api_key",
        "api.System Session_system_session_api_key_rotate",
        "api.System Session_system_session_password",
        "ui.download_log",
        "ui.backup_download",
        "ui.movies_images",
        "ui.series_images",
    }
)

# Endpoints where an apikey in query string or form body is refused outright.
_HEADER_ONLY_ENDPOINTS: frozenset[str] = frozenset(
    {
        "ui.proxy",
        "ui.proxy_service",
        "api.Editor_editor_hls",
        "api.Editor_editor_info",
        "api.Editor_editor_peaks",
        "api.Editor_editor_stream_token",
        "api.Editor_editor_subtitles",
        "api.Editor_editor_sync",
    }
)


def is_excluded_endpoint(endpoint: str | None) -> bool:
    """True when ``endpoint`` is governed by its own auth surface rather than authz."""
    if not endpoint:
        return False
    if endpoint in EXCLUDED_ENDPOINTS:
        return True
    return any(endpoint.startswith(prefix) for prefix in EXCLUDED_ENDPOINT_PREFIXES)


def _unauthenticated_response(*, basic_challenge: bool = False):
    response = jsonify(
        {
            "message": "Authentication required",
            "reason": "unauthenticated",
            "permission": None,
        }
    )
    response.status_code = 401
    if basic_challenge:
        response.headers["WWW-Authenticate"] = 'Basic realm="Login Required"'
    path = request.path.rstrip("/")
    if path.endswith("/api/editor/stream-token"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Bazarr-Stream-Token-Route"] = "1"
    elif "/api/editor/hls/" in request.path:
        response.headers["Cache-Control"] = "no-store"
    return response


def _forbidden_response(permission: str | None, message: str | None = None):
    if message is None:
        message = (
            f"Missing required permission: {permission}"
            if permission
            else "Access denied"
        )
    response = jsonify(
        {
            "message": message,
            "reason": "forbidden",
            "permission": permission,
        }
    )
    response.status_code = 403
    return response


def _request_carries_url_apikey() -> bool:
    if "apikey" in request.args:
        return True
    if request.mimetype not in (
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    ):
        return False
    return "apikey" in request.form


def _resolve_api_key_principal(endpoint: str) -> Principal | None:
    if endpoint in _HEADER_ONLY_ENDPOINTS:
        if endpoint.startswith("api.Editor_") and _request_carries_url_apikey():
            return None
        header_key = request.headers.get("X-API-KEY")
        if header_key:
            return resolve_api_key(header_key)
        if endpoint == "api.Editor_editor_hls":
            return _resolve_editor_stream_token_principal()
        return None

    header_key = request.headers.get("X-API-KEY")
    principal = resolve_api_key(header_key) if header_key else None
    if principal is not None:
        return principal

    apikey_get = request.args.get("apikey")
    apikey_post = (
        request.form.get("apikey")
        if request.mimetype == "application/x-www-form-urlencoded"
        else None
    )
    principal = (resolve_api_key(apikey_get) if apikey_get else None) or (
        resolve_api_key(apikey_post) if apikey_post else None
    )
    if principal is not None and "/webhooks/" not in request.path:
        logging.warning(
            "API key passed via query string or an urlencoded form body is deprecated. "
            "Use the X-API-KEY header instead. "
            "Endpoint: %s %s",
            request.method,
            request.path,
        )
    return principal


def _resolve_editor_stream_token_principal() -> Principal | None:
    token = request.args.get("st")
    if not token:
        return None
    from api.editor import stream_token

    view_args = request.view_args or {}
    arr_instance_id = request.args.get("arr_instance_id")
    if arr_instance_id in (None, ""):
        parsed_arr_id = None
    else:
        try:
            parsed_arr_id = int(arr_instance_id)
        except (TypeError, ValueError):
            return None
    payload = stream_token.verify_stream_token_payload(
        token,
        view_args.get("media_type"),
        view_args.get("media_id"),
        parsed_arr_id,
        view_args.get("audio_track"),
    )
    if payload is None:
        return None

    if "u" in payload:
        try:
            uid = int(payload["u"])
            epoch = int(payload["ep"])
        except (KeyError, TypeError, ValueError):
            return None
        principal = resolve_user_id(uid, via="stream_token")
        if (
            principal is None
            or principal.auth_epoch != epoch
            or not is_allowed(principal.permissions, frozenset({"subtitles.write"}))
        ):
            return None
        g.editor_hls_stream_token = token
        return principal

    g.editor_hls_stream_token = token
    principal = bootstrap_principal(via="stream_token")
    if principal is not None:
        return principal
    # Minimal fallback when running without a seeded DB in isolated tests.
    return Principal(
        user_id=0,
        username="admin",
        role_slug="administrator",
        permissions=frozenset({"subtitles.write"}),
        auth_epoch=1,
        is_bootstrap=True,
        via="stream_token",
    )


def _resolve_browser_principal() -> Principal | None:
    auth_type = getattr(settings.auth, "type", None)
    if auth_type == "form":
        if not is_session_authenticated():
            return None
        uid = session_user_id()
        epoch = session_auth_epoch()
        if uid is not None:
            principal = resolve_user_id(uid, via="session")
            if principal is None or epoch is None or principal.auth_epoch != epoch:
                return None
            return principal
        return bootstrap_principal(via="session") or _fallback_admin("session")
    if auth_type == "basic":
        auth = request.authorization
        if not auth or auth.username is None or auth.password is None:
            return None
        principal, _upgraded = authenticate_password(
            auth.username, auth.password, use_basic_cache=True
        )
        if principal is not None:
            return principal
        if getattr(settings.auth, "username", "") or getattr(
            settings.auth, "password", ""
        ):
            from utilities.helper import check_credentials

            if check_credentials(
                auth.username, auth.password, request, log_success=False
            ):
                return bootstrap_principal(via="basic") or _fallback_admin("basic")
        return None
    # No login configured: browser UI routes act as the implicit bootstrap admin.
    return bootstrap_principal(via="implicit") or _fallback_admin("implicit")


def _fallback_admin(via: str) -> Principal:
    from app.authz import PERMISSIONS

    return Principal(
        user_id=0,
        username="admin",
        role_slug="administrator",
        permissions=frozenset(PERMISSIONS),
        auth_epoch=1,
        is_bootstrap=True,
        via=via,
    )


def enforce_request_authz():
    """Flask ``before_request`` hook enforcing the default-deny route table."""
    url_rule = request.url_rule
    if url_rule is None:
        # Unmatched path or 405; let Flask / ui.py error handlers respond.
        return None

    endpoint = request.endpoint or ""
    if is_excluded_endpoint(endpoint):
        return None

    # Automatic Flask OPTIONS response (CORS preflight / Allow discovery) runs
    # before any view handler and carries no credentials from browsers.
    if request.method == "OPTIONS":
        return None

    # Flask mounts blueprints using the boot-time app.config.base_url prefix and
    # keeps those URL rules fixed until restart. Stripping with the mounted
    # prefix ensures editing settings.general.base_url before restarting never
    # locks admins out of mounted routes.
    active_base = app_config.base_url if isinstance(app_config.base_url, str) else ""

    requirement = classify(
        request.method,
        endpoint,
        url_rule.rule,
        base_url=active_base,
    )

    if requirement is None:
        logger.error(
            "Unclassified route refused by default-deny authorization: %s %s (%s)",
            request.method,
            url_rule.rule,
            endpoint,
        )
        return _forbidden_response(None, "Route is not authorized")

    if requirement is PUBLIC:
        return None

    principal = getattr(g, "principal", None)
    if principal is None:
        principal = _resolve_api_key_principal(endpoint)
        if principal is not None and principal.user_id > 0:
            touch_last_used(principal.user_id)
    if (
        principal is None
        and endpoint in _BROWSER_AUTH_ENDPOINTS
        and not request.headers.get("X-API-KEY")
        and "apikey" not in request.args
    ):
        principal = _resolve_browser_principal()

    if principal is None:
        basic_challenge = (
            endpoint in _BROWSER_AUTH_ENDPOINTS
            and getattr(settings.auth, "type", None) == "basic"
        )
        return _unauthenticated_response(basic_challenge=basic_challenge)

    g.principal = principal

    if requirement is AUTHENTICATED:
        return None

    if not is_allowed(principal.permissions, requirement):
        missing = missing_permission(principal.permissions, requirement)
        return _forbidden_response(missing)

    return None
