# coding=utf-8

import logging
import os
import select

from datetime import timedelta

from flask import Flask, jsonify, redirect, request, Request
from flask.sessions import SecureCookieSessionInterface
from itsdangerous import BadData

from flask_compress import Compress
from flask_cors import CORS
from flask_socketio import SocketIO

from utilities.security_guards import api_key_matches

from .auth import is_session_authenticated
from .auth.generation import (
    LEGACY_UPGRADE_KEYS,
    before_save_cleanup,
    open_session_cleanup,
    session_cookie_must_expire,
)
from .database import database
from .get_args import args
from .config import settings, base_url
from .host_allowlist import (
    HostAllowlistMiddleware,
    RAW_HOST_ENVIRON,
    front_refusal_notice,
)
from .host_policy import APPROVAL_SEGMENT, normalize_trusted_proxy
from .process_session import PROCESS_SESSION
from .proxy_headers import ForwardedHeadersMiddleware
from .proxy_monitor import ProxySchemeMonitorMiddleware
from .security_headers import SecurityHeadersMiddleware, normalize_allowed_origins

socketio = SocketIO()

# docker/supervisor.py starts the backend with a per-boot token in this
# variable and polls /api/system/status until an answer carries the token back
# in SUPERVISOR_TOKEN_HEADER. On a network namespace shared by two instances
# that is how a supervisor tells its own backend from a neighbour's.
SUPERVISOR_TOKEN_ENV = "BAZARR_SUPERVISOR_TOKEN"
SUPERVISOR_TOKEN_HEADER = "X-Bazarr-Supervisor-Token"
# The supervisor also sets the address the backend binds, which is loopback.
BACKEND_HOST_ENV = "BAZARR_BACKEND_HOST"


def supervisor_token():
    """The token of the supervisor that started this process, or None."""
    return os.environ.get(SUPERVISOR_TOKEN_ENV, "").strip() or None


class SupervisorTokenMiddleware:
    """Name this backend to its supervisor on every response.

    The supervisor's proxy refuses any answer without the token, so this sits
    in front of the whole WSGI stack: Flask-SocketIO answers the event stream
    from its own middleware, where Flask's response hooks never run. The proxy
    strips the header again, and without a supervisor there is nothing to add.
    """

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        token = supervisor_token()
        if not token:
            return self.wsgi_app(environ, start_response)

        def stamped_start_response(status, headers, exc_info=None):
            headers = [
                (name, value)
                for name, value in headers
                if name.lower() != SUPERVISOR_TOKEN_HEADER.lower()
            ]
            headers.append((SUPERVISOR_TOKEN_HEADER, token))
            return start_response(status, headers, exc_info)

        return self.wsgi_app(environ, stamped_start_response)


class CustomRequest(Request):
    def __init__(self, *args, **kwargs):
        super(CustomRequest, self).__init__(*args, **kwargs)
        # required to increase form-data size before returning a 413
        self.max_form_parts = 10000


class SchemeAwareSessionInterface(SecureCookieSessionInterface):
    """Decide the session cookie's Secure flag per request.

    Flask reads SESSION_COOKIE_SECURE once, from config, which forces a single
    answer for an application that is reached both ways: marking the cookie
    Secure breaks a plain-http LAN install, and leaving it unmarked sends the
    cookie in the clear for everyone behind HTTPS. Under the 'auto' policy the
    flag follows the scheme of the request the cookie is being set on, so both
    work. 'always' and 'never' are the explicit overrides, and 'always' is what
    an HTTPS proxy this instance cannot detect needs.

    The scheme seen here is the one the forwarded-header middleware in
    create_app derived from X-Forwarded-Proto, which it passes on only for
    peers matching general.trusted_proxy.
    """

    def get_cookie_secure(self, app):
        policy = app.config.get("SESSION_COOKIE_SECURE_POLICY", "auto")
        if policy == "always":
            return True
        if policy == "never":
            return False
        return bool(request and request.is_secure)

    def get_cookie_name(self, app):
        base_name = super().get_cookie_name(app)
        if app.config.get("SESSION_COOKIE_SECURE_POLICY") == "always":
            cookie_path = self.get_cookie_path(app)
            cookie_domain = self.get_cookie_domain(app)
            if cookie_path == "/" and not cookie_domain:
                return f"__Host-{base_name}"
            return f"__Secure-{base_name}"
        return base_name

    def open_session(self, app, request):
        """Refuse a cookie from a revoked generation instead of carrying it on.

        Without this a stale cookie is still re-signed on every request that
        carries it, which is how a read already in flight at logout handed the
        browser a fresh copy of the session it had just deleted. The gate
        refuses such a cookie anyway; this also keeps its contents away from
        every handler and stops it being renewed. It is not deleted either,
        except a cookie carrying a legacy upgrade key: see open_session_cleanup.

        Flask refuses a cookie older than the session lifetime without reading
        it, so a legacy key in such a cookie would never reach that cleanup. A
        legacy-key cookie signed with the current secret is therefore expired
        whatever its age. A cookie signed with another secret cannot be
        verified and is left alone.
        """
        session = open_session_cleanup(super().open_session(app, request))
        if not session and self._aged_legacy_cookie(app, request):
            fresh = self.session_class()
            fresh.expire_cookie_on_save = True
            # save_session deletes only an empty session that is marked modified.
            fresh.modified = True
            return fresh
        return session

    def _aged_legacy_cookie(self, app, request):
        """True when the request's cookie decodes, with its signature checked, to a legacy key.

        The age is not checked here: the payload is read only to detect the
        legacy keys, and is never restored into the session. Any failure to
        decode keeps the cookie as it was.
        """
        value = request.cookies.get(self.get_cookie_name(app))
        serializer = self.get_signing_serializer(app)
        if not value or serializer is None:
            return False
        try:
            data = serializer.loads(value)
        except BadData:
            return False
        return isinstance(data, dict) and any(
            key in data for key in LEGACY_UPGRADE_KEYS
        )

    def save_session(self, app, session, response):
        if not session and session_cookie_must_expire(session):
            # Flask deletes an empty session that is marked modified, with the
            # same name, path and attributes as the session cookie. A fresh
            # session from open_session needs the mark too.
            session.modified = True
            return super().save_session(app, session, response)
        if not before_save_cleanup(session):
            # A stale session sends no cookie header, neither a renewal nor a
            # deletion (see before_save_cleanup). The Vary header that a
            # session read earns is still owed.
            if session.accessed:
                response.vary.add("Cookie")
            return None
        return super().save_session(app, session, response)


def configure_session_cookie(app, config=settings):
    """Apply the session cookie policy to an app.

    SameSite=Lax is set explicitly rather than left to the browser default:
    the value decides whether the cookie survives a top-level redirect back
    into Bazarr, which is what an external identity provider returning to a
    callback looks like, while still not riding along on a cross-site POST.
    """
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE_POLICY"] = config.auth.cookie_secure
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
        days=config.auth.session_lifetime_days
    )
    app.session_interface = SchemeAwareSessionInterface()
    return app


def trusted_proxy_value(config=settings):
    """Render general.trusted_proxy for the forwarded-header middleware.

    Supports a comma-separated list of IP addresses and CIDR networks, ``*`` to
    trust any peer, or an empty string / ``None`` to trust nothing.
    """
    raw = config.general.trusted_proxy
    if raw is None:
        return None
    value = normalize_trusted_proxy(raw)
    return value or None


def current_trusted_proxies(config=settings) -> str:
    """Return the live trusted proxy specification from settings."""
    return trusted_proxy_value(config) or ""


# Waitress spools a request body to disk before any route sees it, and its own
# default ceiling is 1 GiB. The largest upload a route accepts is a 150 MiB
# subtitle file, and each upload route refuses its own excess, so this is the
# backstop for every other path, including a request that never authenticates.
# In the image, docker/supervisor.py refuses a body at this ceiling in front of
# it, because waitress's own refusal would not reach the page.
MAX_REQUEST_BODY_SIZE = 256 * 1024 * 1024  # 256 MiB


def waitress_server_options():
    """The waitress options beyond host and port, in one place.

    ``trusted_proxy`` is deliberately absent: the forwarded headers are
    parsed inside create_app, against the trust rule of the application
    itself. ``clear_untrusted_proxy_headers`` is off for the same reason:
    with no proxy options, that flag is on by default and makes waitress
    wrap the app in its own proxy middleware with no trusted proxy, which
    strips every forwarded header before the app's own parsing runs; a
    request the operator's proxy forwarded in good faith would then be
    judged by its proxied hostname alone, and the forwarded scheme, address
    and host would never arrive. The app clears the headers of peers it
    does not trust itself, so nothing is left unfiltered.
    """
    options = {
        "max_request_body_size": MAX_REQUEST_BODY_SIZE,
        "clear_untrusted_proxy_headers": False,
    }
    if hasattr(select, "poll"):
        options["asyncore_use_poll"] = True
    return options


def cors_is_enabled(config=settings):
    """Read the cors.enabled flag.

    This used to be `settings.get('cors', 'enabled')`, which reads like "the
    enabled key of the cors section" but is dynaconf's get(key, default): it
    returned the whole `cors` section and fell back to the string 'enabled'.
    Either way the result was a non-empty truthy object, so CORS was on for
    everyone and the setting did nothing.
    """
    return bool(config.cors.enabled)


def cors_allowed_origins(config=settings) -> list[str]:
    """Return the validated explicit CORS allowlist when CORS is enabled."""
    if not cors_is_enabled(config):
        return []
    return normalize_allowed_origins(getattr(config.cors, "allowed_origins", ""))


def socket_allowed_origins(config=settings):
    """Which origins may open the event socket.

    None is engineio's same-origin mode: it builds the allowed origin from the
    request's own scheme and host, honouring X-Forwarded-Proto and
    X-Forwarded-Host, so a reverse-proxied install keeps working. Cross-origin
    access requires both cors.enabled and explicit origins in
    cors.allowed_origins (never a wildcard that reflects arbitrary origins).
    """
    origins = cors_allowed_origins(config)
    return origins if origins else None


@socketio.on("connect")
def _authorize_socket_connection(auth=None):
    """Refuse a socket connection that cannot prove who it is.

    There was no connect handler at all, so the gate that protects the rest of
    the application did not exist here: anyone who could reach the port could
    subscribe and watch every library and task event, with no cookie and no API
    key. Returning False rejects the connection.

    Two credentials are accepted, because no single one covers every
    configuration. The session cookie rides along on the handshake under form
    login. The API key, which the client sends in the connect payload, is what
    the rest of the API always requires and is the only thing available with
    basic auth (where nothing guarantees the browser attaches the header to a
    background XHR) or with no login mode configured. Requiring one of the two
    in every mode also closes the case where auth.type is None and the event
    stream, which carries media names, was readable by anything that could
    reach the port while /api was not.

    Everything is wrapped, because python-socketio joins the client to the
    namespace before calling this handler and only catches
    ConnectionRefusedError around it. Any other exception escaping would leave
    the client in the room receiving events, so an error here has to mean
    "refuse", not "carry on".
    """
    try:
        if settings.auth.type == "form" and is_session_authenticated():
            return True

        if settings.auth.type == "basic":
            # Imported here: utilities.helper reads app.config at import time,
            # and pulling it in at module scope makes this module part of that
            # cycle.
            from utilities.helper import check_credentials

            credentials = request.authorization
            if credentials and check_credentials(
                credentials.username, credentials.password, request, log_success=False
            ):
                return True

        supplied = (auth or {}).get("apiKey") if isinstance(auth, dict) else None
        return api_key_matches(supplied, settings.auth.apikey)
    except Exception:
        logging.exception("Socket authorization failed, refusing the connection")
        return False


@socketio.on("session")
def _report_process_session():
    """Answer which backend run this socket is connected to.

    Job ids restart with every backend start, so a client that reconnects needs
    to know whether it is talking to the run it left or to a new one before it
    decides what to keep. The answer rides back as the acknowledgement of the
    client's own request, so it cannot arrive before the connect gate has let
    the client in or be mistaken for a data event. The reply is the whole
    protocol: the client compares it with the stamp it already holds.
    """
    return {"session": PROCESS_SESSION}


def create_app():
    # Flask Setup
    # API routes authenticate via the X-API-KEY header and session cookies use
    # SameSite=Lax with HostAllowlistMiddleware; Flask-WTF CSRF is not used so
    # stateless API-key clients and webhooks continue to work.
    app = Flask(__name__)  # NOSONAR
    app.request_class = CustomRequest
    app.config["COMPRESS_ALGORITHM"] = "gzip"
    Compress(app)

    app.config["SECRET_KEY"] = settings.general.flask_secret_key
    configure_session_cookie(app)
    app.config["JSONIFY_PRETTYPRINT_REGULAR"] = True
    app.config["JSON_AS_ASCII"] = False

    app.config["RESTX_MASK_SWAGGER"] = False

    # Disabled by default (cors.enabled=False); explicit origin allowlist without credentials.
    allowed_cors_origins = cors_allowed_origins()
    if allowed_cors_origins:
        CORS(app, origins=allowed_cors_origins, supports_credentials=False)
    elif cors_is_enabled():
        logging.warning(
            "BAZARR cors.enabled is true without cors.allowed_origins; wildcard CORS is disabled"
        )

    # Gated behind the explicit --dev CLI flag (default False).
    app.config["DEBUG"] = bool(args.dev)  # NOSONAR

    from engineio.async_drivers import threading  # noqa: F401

    socketio.init_app(
        app,
        path=f"{base_url.rstrip('/')}/api/socket.io",
        cors_allowed_origins=socket_allowed_origins(),
        async_mode="threading",
        allow_upgrades=False,
        transports="polling",
        engineio_logger=False,
    )
    # The scheme monitor sits right outside Socket.IO so it sees the resolved
    # scheme and host after trusted proxy headers are applied (or stripped) and
    # after the host allowlist passes the request. ForwardedHeadersMiddleware
    # reads general.trusted_proxy on every request, so updates apply live
    # without a restart. The shim outside it records the raw Host header so
    # HostAllowlistMiddleware judges both the arrived Host and a trusted
    # X-Forwarded-Host.
    app.wsgi_app = ProxySchemeMonitorMiddleware(app.wsgi_app)
    app.wsgi_app = HostAllowlistMiddleware(app.wsgi_app)
    app.wsgi_app = SecurityHeadersMiddleware(app.wsgi_app)
    app.wsgi_app = ForwardedHeadersMiddleware(app.wsgi_app, current_trusted_proxies)
    app.wsgi_app = _raw_host_shim(app.wsgi_app)
    # Outermost, so it also covers what Flask-SocketIO's middleware answers.
    app.wsgi_app = SupervisorTokenMiddleware(app.wsgi_app)

    # The front listener in front of this backend reports the hostnames its
    # own request-host check refused here, authenticated with the token it
    # started this process with.
    app.add_url_rule(
        f"{base_url}/_supervisor/host_refusal",
        "front_refusal_notice",
        front_refusal_notice,
        methods=["POST"],
    )
    if base_url.rstrip("/"):
        # A proxy that strips the install's base_url prefix leaves the
        # approval form at the root, so the same submission is served there
        # too; the blueprint below registers the prefixed path.
        from .ui import approve_refused_host

        app.add_url_rule(
            f"/{APPROVAL_SEGMENT}",
            "approve_refused_host_at_root",
            approve_refused_host,
            methods=["POST"],
        )

    @app.errorhandler(404)
    def page_not_found(_):
        api_prefix = f"{base_url.rstrip('/')}/api/"
        if request.path == api_prefix.rstrip("/") or request.path.startswith(
            api_prefix
        ):
            return jsonify({"message": "Not Found"}), 404
        return redirect(base_url, code=302)

    # This hook ensures that a connection is opened to handle any queries
    # generated by the request.
    @app.before_request
    def _db_connect():
        database.begin()

    from .auth.enforce import enforce_request_authz

    app.before_request(enforce_request_authz)

    @app.after_request
    def _apply_trusted_types_csp(response):
        return apply_trusted_types_csp(response, request.path)

    # This hook ensures that the thread-local scoped session is removed when
    # we've finished processing the request.
    @app.teardown_request
    def _db_close(exc):
        try:
            database.remove()
        except Exception:
            logging.exception(
                "BAZARR failed to remove database session at request teardown"
            )

    return app


def apply_trusted_types_csp(response, path: str):
    """Enforce Trusted Types on SPA HTML responses without clobbering Swagger UI or sandboxed plugin frames."""
    if response.mimetype != "text/html":
        return response
    if _is_swagger_doc_path(path):
        return response
    existing = response.headers.get("Content-Security-Policy")
    if existing and _has_csp_directive(existing, "sandbox"):
        return response
    response.headers["Content-Security-Policy"] = _with_trusted_types_csp(existing)
    return response


def _has_csp_directive(csp: str, name: str) -> bool:
    target = name.lower()
    for part in csp.split(";"):
        stripped = part.strip()
        if not stripped:
            continue
        if stripped.lower().split(None, 1)[0] == target:
            return True
    return False


def _is_swagger_doc_path(path: str) -> bool:
    prefix = f"{base_url.rstrip('/')}/api"
    return (
        path == prefix or path == f"{prefix}/" or path.startswith(f"{prefix}/swaggerui")
    )


def _with_trusted_types_csp(csp: str | None) -> str:
    """Append Trusted Types enforcement directives to an HTML CSP header."""
    directives = [part.strip() for part in (csp or "").split(";") if part.strip()]
    existing_names = {d.lower().split(None, 1)[0] for d in directives}
    if "require-trusted-types-for" not in existing_names:
        directives.append("require-trusted-types-for 'script'")
    if "trusted-types" not in existing_names:
        directives.append("trusted-types default bazarr-sami-parser")
    return "; ".join(directives)


def _raw_host_shim(wsgi_app):
    """Keep the Host header a request arrived with, before it is replaced.

    ForwardedHeadersMiddleware overwrites environ['HTTP_HOST'] with the
    forwarded host of a trusted proxy, and the request-host gate wants both
    values, so this runs first and stores the original.
    """

    def shim(environ, start_response):
        environ[RAW_HOST_ENVIRON] = environ.get("HTTP_HOST", "")
        return wsgi_app(environ, start_response)

    return shim
