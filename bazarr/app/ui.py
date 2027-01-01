# coding=utf-8

import os
import ipaddress
import logging
import re
import socket
import time
import requests
import mimetypes

from pathlib import Path
from flask import (
    g,
    has_app_context,
    request,
    abort,
    render_template,
    Response,
    send_file,
    stream_with_context,
    Blueprint,
    jsonify,
    redirect,
    make_response,
    current_app,
)
from functools import wraps
from urllib.parse import unquote, urlparse

from constants import HEADERS
from literals import FILE_LOG
from sonarr.info import url_api_sonarr
from radarr.info import url_api_radarr
from utilities.helper import check_credentials
from utilities.central import get_log_file_path

from .auth import is_session_authenticated
from .config import (
    SettingsFollowupError,
    settings,
    base_url,
    get_ssl_verify,
    save_settings,
)
from .database import database, System, select
from .get_args import args
from .host_allowlist import check_active, host_page, verify_approval_code
from .host_policy import (
    APPROVAL_SEGMENT,
    effective_host,
    in_default_set,
    is_approvable_host,
    normalize_entries,
)
from .logger import CoverStreamAborted

_DEFAULT_CHECK_CREDENTIALS = check_credentials

frontend_build_path = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend", "build"
)

ui_bp = Blueprint(
    "ui",
    __name__,
    template_folder=frontend_build_path,
    static_folder=os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "frontend",
        "build",
        "assets",
    ),
    static_url_path="/assets",
)

if os.path.exists(
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "frontend",
        "build",
        "images",
    )
):
    static_directory = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "frontend",
        "build",
        "images",
    )
else:
    static_directory = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "frontend",
        "public",
        "images",
    )
static_bp = Blueprint(
    "images", __name__, static_folder=static_directory, static_url_path="/images"
)

ui_bp.register_blueprint(static_bp)


@ui_bp.after_request
def _cache_hashed_assets(response):
    """Emit long-lived immutable caching on Vite content-hashed /assets/* files."""
    if request.endpoint == "ui.static" and response.status_code in (200, 304):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("image/png", ".png")
mimetypes.add_type("image/x-icon", ".ico")
mimetypes.add_type("application/manifest+json", ".webmanifest")

pwa_assets = ["registerSW.js", "manifest.webmanifest", "sw.js"]


def check_login(actual_method):
    @wraps(actual_method)
    def wrapper(*args, **kwargs):
        if has_app_context() and getattr(g, "principal", None) is not None:
            return actual_method(*args, **kwargs)
        if settings.auth.type == "basic":
            auth = request.authorization
            principal = None
            if auth and auth.username is not None and auth.password is not None:
                from app.auth.store import authenticate_password

                principal, _ = authenticate_password(
                    auth.username, auth.password, use_basic_cache=True
                )
            legacy_config_active = bool(
                getattr(settings.auth, "username", "")
                or getattr(settings.auth, "password", "")
            ) or (check_credentials is not _DEFAULT_CHECK_CREDENTIALS)
            if principal is None and not (
                legacy_config_active
                and auth
                and check_credentials(
                    auth.username,
                    auth.password,
                    request,
                )
            ):
                return (
                    "Unauthorized",
                    401,
                    {"WWW-Authenticate": 'Basic realm="Login Required"'},
                )
            if principal is not None and has_app_context():
                g.principal = principal
        elif settings.auth.type == "form":
            if not is_session_authenticated():
                return abort(401)
        return actual_method(*args, **kwargs)

    return wrapper


def _require_proxy_api_key():
    """The /test connection proxies forward a server-side request to a
    user-supplied host (an SSRF surface). Require an admin principal resolved
    from the X-API-KEY header so they are never reachable unauthenticated or by
    a non-admin user, independent of settings.auth.type (which is None by
    default). The frontend already sends X-API-KEY on every request.

    Header only, unlike the deprecated query-string fallback the rest of the API
    still honours. On these routes `apikey` in the query string is the TARGET
    arr's key, which the endpoint forwards to the host it probes.
    """
    from app.auth.store import resolve_api_key, touch_last_used
    from app.authz import is_allowed

    header_key = request.headers.get("X-API-KEY")
    principal = resolve_api_key(header_key) if header_key else None
    if principal is None:
        abort(401)
    if not is_allowed(principal.permissions, {"admin"}):
        abort(403)
    g.principal = principal
    if principal.user_id > 0:
        touch_last_used(principal.user_id)


_API_METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "DELETE", "PATCH")


def _non_catch_all_methods(adapter, methods):
    matched = []
    for method in methods:
        try:
            rule, _ = adapter.match(method=method, return_rule=True)
        except Exception:
            continue
        if rule.endpoint not in ("ui.catch_all", "ui.api_root_not_found"):
            matched.append(method)
    return matched


def _api_method_not_allowed_response(allowed):
    response = jsonify({"message": "The method is not allowed for the requested URL."})
    response.status_code = 405
    response.allow.update(allowed)
    return response


@ui_bp.route("/api", methods=list(_API_METHODS))
def api_root_not_found():
    return jsonify({"message": "Not Found"}), 404


@ui_bp.app_errorhandler(405)
def handle_method_not_allowed(error):
    adapter = current_app.create_url_adapter(request)
    if adapter is not None and error.valid_methods:
        saw_api_catch_all = False
        for valid_method in error.valid_methods:
            try:
                rule, view_args = adapter.match(method=valid_method, return_rule=True)
            except Exception:
                continue
            if rule.endpoint != "ui.catch_all":
                if rule.endpoint.startswith("api.") and rule.endpoint not in (
                    "api.doc",
                    "api.root",
                ):
                    allowed = _non_catch_all_methods(adapter, _API_METHODS)
                    if allowed:
                        return _api_method_not_allowed_response(allowed)
                return error
            subpath = view_args.get("path", "")
            if subpath == "api" or subpath.startswith("api/"):
                saw_api_catch_all = True
        if saw_api_catch_all:
            allowed = _non_catch_all_methods(adapter, _API_METHODS)
            if allowed:
                return _api_method_not_allowed_response(allowed)
            response = jsonify({"message": "Not Found"})
            response.status_code = 404
            return response
    return error


@ui_bp.route("/", defaults={"path": ""})
@ui_bp.route("/<path:path>")
def catch_all(path):
    if path == "api" or path.startswith("api/"):
        adapter = current_app.create_url_adapter(request)
        if adapter is not None:
            allowed = _non_catch_all_methods(adapter, _API_METHODS)
            if allowed:
                return _api_method_not_allowed_response(allowed)
        response = jsonify({"message": "Not Found"})
        response.status_code = 404
        return response

    if path.startswith("login") and settings.auth.type not in ["basic", "form"]:
        # login page has been accessed when no authentication is enabled
        return redirect(base_url or "/", code=302)

    # PWA Assets are returned from frontend root folder.
    if path in pwa_assets or path.startswith("workbox-"):
        if os.path.isabs(path):
            return abort(403)
        build_root = os.path.realpath(frontend_build_path)
        fullpath = os.path.realpath(os.path.join(build_root, path))
        if not fullpath.startswith(build_root + os.sep) or not Path(
            fullpath
        ).is_relative_to(build_root):
            return abort(403)
        if not os.path.isfile(fullpath):
            return "", 404
        return send_file(fullpath)

    from api.system.session import build_session_payload
    from app.auth.enforce import _resolve_browser_principal
    from app.auth.store import get_decrypted_user_key

    principal = None
    if settings.auth.type == "basic":
        principal = _resolve_browser_principal()
        if principal is None:
            return make_response(
                "Unauthorized",
                401,
                {"WWW-Authenticate": 'Basic realm="Login Required"'},
            )
    elif settings.auth.type == "form":
        principal = _resolve_browser_principal()
    else:
        principal = _resolve_browser_principal()

    try:
        updated = database.scalar(select(System.updated))
    except Exception:
        updated = "0"

    try:
        configured = database.scalar(select(System.configured))
    except Exception:
        configured = "0"

    inject = dict()

    if not path.startswith("api/"):
        inject["baseUrl"] = base_url
        inject["canUpdate"] = not args.no_update
        inject["hasUpdate"] = updated != "0"
        inject["isConfigured"] = configured != "0"

        if principal is not None:
            user_key = get_decrypted_user_key(principal.user_id)
            if user_key:
                inject["apiKey"] = user_key
            elif principal.is_bootstrap and settings.auth.apikey:
                inject["apiKey"] = settings.auth.apikey
            inject["session"] = build_session_payload(principal)
        else:
            inject["session"] = {
                "authenticated": False,
                "authType": settings.auth.type,
            }

    template_url = base_url
    if not template_url.endswith("/"):
        template_url += "/"

    page = make_response(
        render_template("index.html", BAZARR_SERVER_INJECT=inject, baseUrl=template_url)
    )
    page.headers["Content-Security-Policy"] = _with_frame_src_self(
        page.headers.get("Content-Security-Policy")
    )
    if "apiKey" in inject:
        # The document carries the API key, so it is per signed-in browser and
        # must never be stored or replayed: a shared cache or the back button
        # would hand one visitor's key to the next, and a copy kept from before
        # a logout would still show it. The bundle files are separate routes and
        # keep their own caching.
        page.headers["Cache-Control"] = "no-store"
        page.vary.add("Cookie")
    return page


def _with_frame_src_self(csp: str | None) -> str:
    """Ensure a Content-Security-Policy header includes ``frame-src 'self'``."""
    if not csp or not csp.strip():
        return "frame-src 'self'"
    directives = [part.strip() for part in csp.split(";") if part.strip()]
    if any(
        directive.lower().split(None, 1)[0] == "frame-src" for directive in directives
    ):
        return "; ".join(directives)
    directives.append("frame-src 'self'")
    return "; ".join(directives)


@ui_bp.route("/" + FILE_LOG)
@check_login
def download_log():
    return send_file(get_log_file_path(), max_age=0, as_attachment=True)


@ui_bp.route("/" + APPROVAL_SEGMENT, methods=["POST"])
def approve_refused_host():
    """Allow a hostname through the request-host check with its console code.

    The endpoint is open to a refused hostname on purpose: the page that names
    the hostname is the only place that can submit it, and the one-time code
    is the credential. A wrong code counts against the same in-memory throttle
    login uses. The save goes through the settings path, so config.yaml and
    the live settings agree without a restart, and the same write is what the
    Docker supervisor re-reads. Only a hostname the allowlist can match may be
    added, and the endpoint answers 404 once a login mode is configured,
    because the check it serves is off then.
    """
    # Imported here: api.system.account reads app.config at import time, and
    # pulling it in at module scope would tie the ui blueprint to it.
    from api.system.account import _is_rate_limited, _record_failed_attempt

    if not check_active(settings):
        return abort(404)

    host = effective_host(request.form.get("host", ""))
    code = (request.form.get("code") or "").strip()
    address = request.remote_addr

    if _is_rate_limited(address):
        return host_page(
            host, message="Too many attempts. Try again in 5 minutes."
        ), 429

    if not is_approvable_host(host):
        _record_failed_attempt(address)
        return host_page(host, message="That hostname cannot be allowed."), 403

    if not code or not verify_approval_code(code):
        _record_failed_attempt(address)
        return host_page(
            host,
            message="Wrong or missing approval code. Use the most recent "
            "approval-code line printed to the console Bazarr+ runs "
            "in; it never appears in bazarr.log.",
        ), 403

    existing = normalize_entries(getattr(settings.general, "allowed_hosts", None))
    if host in existing or in_default_set(host):
        return redirect(base_url or "/", code=302)

    try:
        save_settings([("settings-general-allowed_hosts", existing + [host])])
    except SettingsFollowupError:
        # The configuration is on disk and the live settings hold it; only the
        # work after the save failed. The hostname is allowed, which is what
        # the operator asked for, so the page carries on and the log carries
        # the rest.
        logging.exception(
            "BAZARR allowed host %s through the request-host check, but applying the "
            "settings save failed",
            host,
        )
    except Exception:
        logging.exception(
            "BAZARR could not allow host %s through the request-host check", host
        )
        return host_page(
            host, message="The hostname could not be saved. Try again."
        ), 503

    logging.info(
        "BAZARR allowed host %s through the request-host check with the approval code.",
        host,
    )
    return redirect(base_url or "/", code=302)


def _instance_image_url(kind, url):
    """Build the (image_url, verify_ssl) for the cover proxy.

    With an ``arr_instance_id`` query arg (#156) the cover is fetched from that
    instance's Sonarr/Radarr (base url + decrypted key from its saved row);
    without it the scalar/default path is used, byte-identical to before.
    Returns (None, None) for an unknown/disabled instance.
    """
    from flask import request

    arr_instance_id = request.args.get("arr_instance_id", type=int)
    if arr_instance_id is None:
        if kind == "sonarr":
            base = settings.sonarr.base_url
            return (
                f"{url_api_sonarr()}{url.lstrip(base)}?apikey={settings.sonarr.apikey}",
                get_ssl_verify("sonarr"),
            )
        base = settings.radarr.base_url
        return (
            f"{url_api_radarr()}{url.lstrip(base)}?apikey={settings.radarr.apikey}",
            get_ssl_verify("radarr"),
        )

    from arr_instances.resolution import client_for_instance
    from app.database import database as _db

    client = client_for_instance(_db, arr_instance_id)
    if client is None or client.kind != kind:
        return None, None
    # Strip the instance's own base_url prefix from the stored path so it is not
    # duplicated; then fetch from the instance's /api/v3 cover endpoint.
    inst_base = (getattr(client, "_base_url_raw", "") or "").strip("/")
    path = (
        url[len(inst_base) :].lstrip("/")
        if inst_base and url.startswith(inst_base)
        else url
    )
    return (
        f"{client.base_url()}/api/v3/{path}?apikey={client.api_key}",
        client.verify_ssl,
    )


# How long a browser may reuse a library cover without asking again. Cover art
# changes when someone replaces it in Sonarr/Radarr, which is rare, and a day-old
# poster costs nothing; re-fetching every cover on every page view costs a round
# trip through Bazarr to the arr instance for each one.
#
# A day and no more. Radarr paths carry a ``lastWrite`` query, so replaced movie
# art arrives under a new URL and is picked up at once, but the Sonarr parser
# strips the query from its image URLs, so a replaced series poster has no new
# address to arrive under and only this window ends it. A
# ``stale-while-revalidate`` leg on top would have stretched that to eight days.
COVER_MAX_AGE = 86400
COVER_CACHE_CONTROL = f"private, max-age={COVER_MAX_AGE}"
# Relayed in both directions so the once-a-day revalidation can be answered with
# an empty 304 instead of the image again.
COVER_VALIDATORS = ("ETag", "Last-Modified")


def _proxy_cover(kind, url, rewrite=None):
    """Stream one library cover from its owning arr instance, cached.

    The reader's own validators are carried upstream and the upstream answer is
    carried back, so an unchanged cover is answered with a 304 and no body. An
    upstream failure stays a 404 here rather than being dressed up as a 200
    whose body is the arr instance's error page.
    """
    url = url.strip("/")
    url_image, verify = _instance_image_url(kind, url)
    if url_image is None:
        return "", 404
    if rewrite:
        url_image = url_image.replace(*rewrite)
    headers = dict(HEADERS)
    for header in ("If-None-Match", "If-Modified-Since"):
        value = request.headers.get(header)
        if value:
            headers[header] = value
    try:
        req = requests.get(
            url_image, stream=True, timeout=15, verify=verify, headers=headers
        )
    except Exception:
        return "", 404

    passthrough = {
        name: req.headers[name] for name in COVER_VALIDATORS if name in req.headers
    }
    if req.status_code == 304:
        req.close()
        return Response(
            status=304, headers={"Cache-Control": COVER_CACHE_CONTROL, **passthrough}
        )
    if req.status_code != 200:
        req.close()
        return "", 404
    headers = {"Cache-Control": COVER_CACHE_CONTROL, **passthrough}
    # The length the arr declared, when the bytes relayed are the bytes it
    # counted: requests decodes a compressed body, and a chunked one ends where
    # its chunks do, whatever length came with it. Without it, a reverse proxy
    # that talks HTTP/1.0 to Bazarr, as nginx does by default, reads a dropped
    # connection as the end of a whole image.
    length = req.headers.get("Content-Length", "")
    if (
        req.headers.get("Content-Encoding", "identity").strip().lower() == "identity"
        and "Transfer-Encoding" not in req.headers
        and length.isascii()
        and length.isdigit()
    ):
        headers["Content-Length"] = length
    response = Response(
        stream_with_context(_relay_cover(req)),
        content_type=req.headers.get("content-type", "application/octet-stream"),
        headers=headers,
    )
    # A HEAD answer has no body, so _relay_cover never starts and its finally
    # never runs. Closing on the response covers that path as well.
    response.call_on_close(req.close)
    return response


def _relay_cover(req):
    """The cover's bytes as the arr sends them, aborting if it stops partway.

    Ending the body quietly would complete the response, and the browser would
    keep a truncated poster for as long as COVER_CACHE_CONTROL allows. Raising
    makes waitress drop the connection before the response is complete, and the
    logger knows not to print a traceback for CoverStreamAborted outside debug.
    A client can tell that drop from a finished image when the arr sent a length,
    which _proxy_cover relays, or over HTTP/1.1 without one, where the last chunk
    never comes. Over HTTP/1.0 with no length, the end of the connection is the
    only end there is. Sonarr and Radarr send a length with their covers.
    """
    try:
        yield from req.iter_content(2048)
    except requests.exceptions.RequestException as error:
        logging.debug(
            "BAZARR cover transfer from the arr instance broke off: %s", error
        )
        raise CoverStreamAborted(str(error)) from None
    finally:
        req.close()


@ui_bp.route("/images/series/<path:url>", methods=["GET"])
@check_login
def series_images(url):
    # Sonarr stores the 250px poster; the UI wants the 500px one.
    return _proxy_cover("sonarr", url, rewrite=("poster-250", "poster-500"))


@ui_bp.route("/images/movies/<path:url>", methods=["GET"])
@check_login
def movies_images(url):
    return _proxy_cover("radarr", url)


# --- Cinematic login backdrops (pre-auth) --------------------------------
#
# The login page renders before authentication, so it can't use the auth-gated
# /images/... library proxy. Like Overseerr/Jellyseerr, we show TMDB trending
# backdrops instead: public catalog art, never the user's own library, so there
# is no private data on the pre-auth surface and no per-item proxying. The TMDB
# key stays server-side; the browser only ever receives public image.tmdb.org
# URLs, which it loads directly.

# The built-in key and its resolution rule live in app.tmdb, shared with
# Discover, so the two surfaces that call TMDB can never drift apart. With no key
# at all the endpoint returns an empty list and the login screen falls back to
# its gradient.
_TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/original"
_TMDB_TRENDING_URL = "https://api.themoviedb.org/3/trending/all/week"
# How many backdrops the login screen rotates through, and how long the TMDB
# response is cached so repeated pre-auth hits don't hammer the API.
_BACKDROP_SAMPLE_CAP = 12
_BACKDROP_CACHE_TTL = 6 * 3600
_backdrop_cache = {"at": 0.0, "urls": []}


def _tmdb_api_key():
    """Resolve the TMDB key: env override first, then the built-in default."""
    from app.tmdb import builtin_api_key

    return builtin_api_key()


def _fetch_tmdb_backdrops():
    """Trending backdrop image URLs from TMDB.

    Returns an empty list on any failure (no key, network error, unexpected
    payload) so the caller degrades cleanly to the gradient fallback.
    """
    key = _tmdb_api_key()
    if not key:
        return []
    try:
        resp = requests.get(
            _TMDB_TRENDING_URL, params={"api_key": key}, timeout=10, headers=HEADERS
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
    except Exception:
        return []
    urls = [
        f"{_TMDB_IMAGE_BASE}{r['backdrop_path']}"
        for r in results
        if isinstance(r, dict) and r.get("backdrop_path")
    ]
    return urls[:_BACKDROP_SAMPLE_CAP]


@ui_bp.route("/system/backdrops", methods=["GET"])
def login_backdrops():
    """Trending TMDB backdrop URLs for the cinematic login screen.

    Unauthenticated by design, but safe: the response is public TMDB catalog art
    (image.tmdb.org URLs), never the user's library, and the TMDB key stays
    server-side. Cached for several hours so repeated login-page hits don't call
    the TMDB API each time. Empty list (no key / failure) lets the frontend fall
    back to a plain gradient.
    """
    now = time.monotonic()
    cached = _backdrop_cache["urls"]
    if not cached or now - _backdrop_cache["at"] > _BACKDROP_CACHE_TTL:
        fresh = _fetch_tmdb_backdrops()
        if fresh:
            _backdrop_cache["urls"] = fresh
            _backdrop_cache["at"] = now
            cached = fresh
    return {"backdrops": cached}


@ui_bp.route("/system/backup/download/<path:filename>", methods=["GET"])
@check_login
def backup_download(filename):
    backup_folder = os.path.realpath(settings.backup.folder)
    fullpath = os.path.realpath(os.path.join(backup_folder, filename))
    # Only allow regular files directly inside the backup folder; realpath
    # resolves symlinks and `..`, and is_relative_to rejects sibling prefixes.
    if (
        not fullpath.startswith(backup_folder + os.sep)
        or not Path(fullpath).is_relative_to(backup_folder)
        or os.path.dirname(fullpath) != backup_folder
        or not os.path.isfile(fullpath)
    ):
        return "", 404
    return send_file(fullpath, max_age=0, as_attachment=True)


def swaggerui_static_dir():
    """Where flask_restx keeps the swagger UI assets.

    Resolved from the installed package: the old vendored ``libs/flask_restx``
    tree is gone since the library unvendoring, and pointing there made every
    asset request 500 so the API documentation page rendered blank.
    """
    import flask_restx

    return os.path.realpath(
        os.path.join(os.path.dirname(flask_restx.__file__), "static")
    )


@ui_bp.route("/api/swaggerui/static/<path:filename>", methods=["GET"])
def swaggerui_static(filename):
    basepath = swaggerui_static_dir()
    fullpath = os.path.realpath(os.path.join(basepath, filename))
    if (
        not fullpath.startswith(basepath + os.sep)
        or not Path(fullpath).is_relative_to(basepath)
        or not os.path.isfile(fullpath)
    ):
        return "", 404
    return send_file(fullpath)


# Why a connection test refused its target. A refusal reports one of these and
# never the exception's own text: a resolver error or a malformed port quotes
# back what the caller typed.
_BLOCKED_REASONS = {
    "protocol": "unsupported protocol",
    "host": "missing host",
    "query": "query strings and fragments are not allowed in url",
    "relative": "relative path segments are not allowed in url",
    "invalid_url": "invalid port or URL",
    "no_addresses": "DNS resolution returned no results",
    "loopback": "All resolved addresses are link-local or loopback",
    "no_usable_address": "No usable address resolved (multicast and unspecified are not valid TCP targets)",
}


class _BlockedTarget(ValueError):
    """A connection-test target a validator refused, named by its reason code."""

    def __init__(self, code):
        super().__init__(_BLOCKED_REASONS[code])
        self.code = code


def _blocked(error):
    """The reply for a refused target, its reason chosen by exception type."""
    if isinstance(error, _BlockedTarget):
        reason = _BLOCKED_REASONS[error.code]
    elif isinstance(error, socket.gaierror):
        reason = "hostname could not be resolved"
    else:
        reason = "invalid port or URL"
    return dict(status=False, error=f"Request blocked: {reason}", code=0)


def _probe_failure(error):
    """What a probe that raised reports, chosen by exception type. The exception
    text names the probed URL, and on the legacy route that URL carries the
    target's API key in its query string, so only the log keeps the detail and
    the file formatter strips the key there."""
    logging.debug("BAZARR connection test probe failed", exc_info=error)
    if isinstance(error, requests.exceptions.SSLError):
        return "Cannot connect: TLS handshake failed"
    if isinstance(error, requests.Timeout):
        return "Cannot connect: timed out"
    if isinstance(error, requests.ConnectionError):
        return "Cannot connect: connection refused or host unreachable"
    return "Cannot connect: request failed"


def _parse_target(url_str):
    """Parse a target URL and its port. The parser's own errors (a malformed
    port, a broken IPv6 literal) quote back what the caller typed, so they are
    refused with a fixed reason like every other invalid target."""
    try:
        parsed = urlparse(url_str)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise _BlockedTarget("invalid_url")
    return parsed, port


def _resolve_and_validate(url_str):
    """Resolve DNS once and validate resolved IPs. Pick a safe address to pin to.
    Returns (resolved_ip, hostname, parsed) or raises ValueError."""
    parsed, port = _parse_target(url_str)
    hostname = parsed.hostname
    if not hostname:
        raise _BlockedTarget("host")
    addrs = socket.getaddrinfo(hostname, port)
    if not addrs:
        raise _BlockedTarget("no_addresses")
    # Find a safe (non-link-local, non-loopback) address to pin to.
    # Dual-stack hosts may resolve to both private LAN and link-local IPv6.
    safe_ip = None
    for _, _, _, _, sockaddr in addrs:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_link_local and not ip.is_loopback:
            if safe_ip is None:
                safe_ip = sockaddr[0]
    if safe_ip is None:
        raise _BlockedTarget("loopback")
    return safe_ip, hostname, parsed


def _resolve_and_validate_constrained(url_str):
    """Relaxed twin of _resolve_and_validate for the connection-test path.

    The request path is fixed by the caller, not typed: the Sonarr, Radarr and
    Whisper tests hard-code a status path, so an authenticated UI session can
    only probe whether such a service is listening at the user's typed
    host:port. The FlareSolverr address test is the one caller that also GETs
    the service root as typed, and POSTs a read-only command to /v1. That stays
    bounded: the session needs authentication, no response body is echoed, and
    only a regex-bounded version string and fixed sentences come back. The
    bounded surface justifies allowing loopback, link-local, and private
    targets that the strict guard rejects.

    Loopback supports bare-metal installs where Bazarr+ and Sonarr both
    bind to localhost. IPv6 link-local (fe80::/10) is the default for
    every IPv6 NIC on a single-host install. IPv4 link-local
    (169.254.0.0/16) is the DHCP fallback. None of these are valid
    rejection targets once the path is locked.

    The IP-class guard is reduced to a sanity filter: only multicast
    and unspecified addresses are rejected because those cannot host a
    TCP service. Everything else passes.

    Returns (resolved_ips, hostname, parsed) where `resolved_ips` is a
    de-duplicated list of every safe address from the DNS query in the
    order returned by getaddrinfo. The list lets the caller fall back
    to the next address when a connection is refused, which matters on
    dual-stack hosts where a hostname resolves to both IPv6 and IPv4 but
    only one of the two has the service actually listening (the typical
    'localhost -> ::1 first, but only 127.0.0.1 binds' case).

    Raises ValueError if no usable address was returned.
    """
    parsed, port = _parse_target(url_str)
    hostname = parsed.hostname
    if not hostname:
        raise _BlockedTarget("host")
    addrs = socket.getaddrinfo(hostname, port)
    if not addrs:
        raise _BlockedTarget("no_addresses")
    seen = set()
    resolved_ips = []
    for _, _, _, _, sockaddr in addrs:
        ip_str = sockaddr[0]
        if ip_str in seen:
            continue
        seen.add(ip_str)
        ip = ipaddress.ip_address(ip_str)
        if ip.is_multicast or ip.is_unspecified:
            continue
        resolved_ips.append(ip_str)
    if not resolved_ips:
        raise _BlockedTarget("no_usable_address")
    return resolved_ips, hostname, parsed


# Each entry pins:
#   paths: tuple of upstream status endpoints to probe in order. First 200
#          wins. Sonarr/Radarr accept a v1 legacy + v3 path; Whisper-ASR
#          exposes a single /status endpoint.
#   apikey_required: True for Sonarr/Radarr (X-Api-Key required upstream);
#                    False for Whisper which has no API-key concept.
#   has_verify_ssl_setting: True only if `settings.<service>.verify_ssl`
#                           exists. get_ssl_verify is consulted in that
#                           case; otherwise we default verify=True so
#                           public Whisper instances over HTTPS still
#                           validate certificates.
_TEST_SERVICES = {
    "sonarr": {
        "paths": ("/api/system/status", "/api/v3/system/status"),
        "apikey_required": True,
        "has_verify_ssl_setting": True,
    },
    "radarr": {
        "paths": ("/api/system/status", "/api/v3/system/status"),
        "apikey_required": True,
        "has_verify_ssl_setting": True,
    },
    "whisperai": {
        "paths": ("/status",),
        "apikey_required": False,
        "has_verify_ssl_setting": False,
    },
}


def _validate_test_base_url(base):
    """Reject obviously hostile or nonsensical inputs. Allow reverse-proxy
    base paths like /sonarr but refuse anything that smuggles a different
    request via .., query string, or fragment.
    """
    parsed, _ = _parse_target(base)
    if parsed.scheme not in ("http", "https"):
        raise _BlockedTarget("protocol")
    if not parsed.hostname:
        raise _BlockedTarget("host")
    if parsed.query or parsed.fragment:
        raise _BlockedTarget("query")
    if ".." in (parsed.path or ""):
        raise _BlockedTarget("relative")
    return parsed


def _format_host_header(hostname, original_port, scheme):
    """Build an RFC 7230 §5.4-compliant Host header value.

    IPv6 literals MUST be bracketed in the Host header (`[::1]:8989`,
    not `::1:8989`) because the colon is otherwise ambiguous with the
    port separator. urlparse(...).hostname strips brackets, so we have
    to put them back when emitting the header.

    Port is included only when non-default for the scheme, matching the
    convention urllib3 follows when it generates Host headers itself.
    """
    is_ipv6 = ":" in hostname
    host = f"[{hostname}]" if is_ipv6 else hostname
    default_port = 443 if scheme == "https" else 80
    if original_port and original_port != default_port:
        return f"{host}:{original_port}"
    return host


def _build_request_url(base_parsed, status_path, resolved_ip, hostname, pin):
    """Construct the (request_url, request_headers) pair for one probe.

    When `pin=True`, the URL is rewritten to use `resolved_ip` in the
    netloc and a `Host:` header is set so DNS rebinding between resolve
    and connect cannot redirect the request. This mode is correct for
    HTTP and for HTTPS with TLS verification disabled.

    When `pin=False`, the original hostname is preserved so urllib3 can
    set SNI to the hostname and validate the TLS certificate against
    it. This mode is correct for HTTPS with verify_ssl enabled. Pinning
    in that case would replace the hostname with an IP literal in the
    URL, urllib3 would set SNI to the IP, the server's cert (issued for
    e.g. sonarr.example.com) would not match the IP, and TLS hostname
    validation would fail every legitimate test.
    """
    base_path = (base_parsed.path or "").rstrip("/")
    test_path = base_path + status_path
    test_url = base_parsed._replace(path=test_path).geturl()
    headers = dict(HEADERS)
    if not pin:
        return test_url, headers
    parsed = urlparse(test_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    pinned_netloc = (
        f"[{resolved_ip}]:{port}" if ":" in resolved_ip else f"{resolved_ip}:{port}"
    )
    pinned_url = parsed._replace(netloc=pinned_netloc).geturl()
    headers["Host"] = _format_host_header(hostname, parsed.port, parsed.scheme)
    return pinned_url, headers


# Both connection-test routes exist to read one version string out of a
# Sonarr/Radarr style handshake, and the far end is a host the caller typed, so
# everything it sends back is caller influenced. Bound what may be echoed to the
# shape a version string can have instead of passing the response through.
_VERSION_MAX_LENGTH = 64
_VERSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


def _handshake_version(payload):
    """Return the version from a status handshake, or None when it is not one.

    None means the far end answered 200 with something that is not a version
    string: wrong service, a captive portal, an HTML error page that happens to
    parse, or a field long enough to be a payload rather than a version.
    """
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    if not isinstance(version, str):
        return None
    version = version.strip()
    if not version or len(version) > _VERSION_MAX_LENGTH:
        return None
    if not _VERSION_PATTERN.fullmatch(version):
        return None
    return version


@ui_bp.route("/test/<service>", methods=["GET"])
@check_login
def proxy_service(service):
    """Constrained connection tester for Sonarr/Radarr.

    Frontend supplies only base URL and apikey via query params; backend
    appends the known /api/[v3/]system/status path itself, so the surface
    available to an authenticated UI session is bounded to a status probe
    against the user-typed host:port. Loopback and link-local are allowed
    targets here (bare-metal installs, single-NIC IPv6 hosts) because the
    locked path makes the bounded surface safe.

    See LavX/bazarr#92 for the original report and rationale.
    """
    _require_proxy_api_key()
    if service not in _TEST_SERVICES:
        return dict(status=False, error="unsupported service", code=0)
    config = _TEST_SERVICES[service]
    base = (request.args.get("url") or "").strip()
    apikey = (request.args.get("apikey") or "").strip()
    if not base:
        return dict(status=False, error="missing url", code=0)
    if config["apikey_required"] and not apikey:
        return dict(status=False, error="missing apikey", code=0)

    try:
        base_parsed = _validate_test_base_url(base)
    except ValueError as e:
        return _blocked(e)

    try:
        resolved_ips, hostname, _ = _resolve_and_validate_constrained(
            base_parsed.geturl()
        )
    except (ValueError, socket.gaierror) as e:
        return _blocked(e)

    verify = get_ssl_verify(service) if config["has_verify_ssl_setting"] else True
    # Pin to a resolved IP only when TLS hostname validation is NOT
    # going to do the work for us. For HTTPS + verify=True, the cert's
    # SAN/CN check provides equivalent DNS-rebinding mitigation: an
    # attacker who poisons DNS still cannot mint a valid cert for the
    # hostname. Pinning in that case would replace the hostname with
    # the IP literal in the URL, SNI would be set to the IP, and a
    # legitimate cert installation would fail TLS validation.
    pin_to_ip = not (base_parsed.scheme == "https" and verify is True)
    # When pinning is off, dual-stack fallback is unnecessary: urllib3
    # already iterates DNS-resolved addresses internally during the
    # actual GET. Iterate only the first usable IP slot in that case;
    # `_build_request_url(pin=False)` ignores it.
    candidate_ips = resolved_ips if pin_to_ip else resolved_ips[:1]

    last_response_code = 0
    last_error = None
    last_connection_error = None
    reachable_ip = None
    # Outer loop: each safe IP returned by DNS, in original order. Inner
    # loop: each status path. Fall through to the next IP on
    # ConnectionError so dual-stack hosts where one address family is
    # not actually listening (e.g. localhost -> ::1 first but only
    # 127.0.0.1 binds) still produce a successful test.
    for resolved_ip in candidate_ips:
        if reachable_ip and reachable_ip != resolved_ip:
            # Already proven a different IP is reachable; do not
            # cross-probe additional addresses.
            break
        for status_path in config["paths"]:
            request_url, request_headers = _build_request_url(
                base_parsed, status_path, resolved_ip, hostname, pin_to_ip
            )
            if apikey:
                request_headers["X-Api-Key"] = apikey
            try:
                result = requests.get(
                    request_url,
                    allow_redirects=False,
                    verify=verify,
                    timeout=5,
                    headers=request_headers,
                )
            except requests.ConnectionError as e:
                last_connection_error = _probe_failure(e)
                # Cannot reach this IP; try the next one. Skip the
                # remaining status paths for this IP.
                break
            except Exception as e:
                return dict(status=False, error=_probe_failure(e))
            reachable_ip = resolved_ip
            last_response_code = result.status_code
            if result.status_code == 200:
                try:
                    version = _handshake_version(result.json())
                except Exception:
                    version = None
                if version is None:
                    # Reached something that answers 200 but is not the
                    # handshake. Keep the existing behaviour of recording it and
                    # trying the remaining candidates rather than settling here.
                    last_error = "Error Occurred. Check your settings."
                    continue
                return jsonify(status=True, version=version, code=result.status_code)
            elif result.status_code == 401:
                return dict(
                    status=False,
                    error="Access Denied. Check API key.",
                    code=result.status_code,
                )
            elif result.status_code == 404:
                last_error = "Cannot get version. Maybe unsupported legacy API call?"
                continue
            elif 300 <= result.status_code <= 399:
                return dict(
                    status=False, error="Wrong URL Base.", code=result.status_code
                )
            else:
                # result.raise_for_status() raises on 4xx/5xx
                # rather than returning a value, so wrapping it in dict()
                # made the route propagate an HTTPError to Flask and
                # surface as 500 to the frontend. Return a structured
                # error string instead so the UI can show the upstream
                # status code on transient failures.
                return dict(
                    status=False,
                    error=f"Upstream returned status {result.status_code}",
                    code=result.status_code,
                )
    if reachable_ip is None and last_connection_error is not None:
        return dict(status=False, error=last_connection_error, code=0)
    return dict(
        status=False,
        error=last_error or "Cannot reach Sonarr/Radarr at the configured URL.",
        code=last_response_code,
    )


@ui_bp.route("/test/<protocol>/<path:url>", methods=["GET"])
@check_login
def proxy(protocol, url):
    _require_proxy_api_key()
    scheme = protocol.lower()
    if scheme not in ["http", "https"]:
        return dict(status=False, error="Unsupported protocol", code=0)
    url = f"{scheme}://{unquote(url)}"
    try:
        resolved_ip, hostname, parsed = _resolve_and_validate(url)
    except (ValueError, socket.gaierror) as e:
        return _blocked(e)
    verify = True
    pin_to_ip = not (parsed.scheme == "https" and verify is True)
    pinned_headers = dict(HEADERS)
    if pin_to_ip:
        # Pin request to resolved IP to prevent DNS rebinding
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        resolved_ip_str = str(resolved_ip)
        pinned_netloc = (
            f"[{resolved_ip_str}]:{port}"
            if ":" in resolved_ip_str
            else f"{resolved_ip_str}:{port}"
        )
        request_url = parsed._replace(netloc=pinned_netloc).geturl()
        pinned_headers["Host"] = _format_host_header(
            hostname, parsed.port, parsed.scheme
        )
    else:
        request_url = parsed.geturl()
    params = request.args
    try:
        result = requests.get(
            request_url,
            params,
            allow_redirects=False,
            verify=verify,
            timeout=5,
            headers=pinned_headers,
        )
    except Exception as e:
        return dict(status=False, error=_probe_failure(e))
    else:
        if result.status_code == 200:
            try:
                version = _handshake_version(result.json())
            except Exception:
                version = None
            if version is None:
                return dict(
                    status=False,
                    error="Error Occurred. Check your settings.",
                    code=result.status_code,
                )
            # jsonify rather than a bare dict: the body is JSON, and saying so
            # at the return site keeps the content type out of the reader's
            # assumptions, Flask's and a static analyser's alike.
            return jsonify(status=True, version=version, code=result.status_code)
        elif result.status_code == 401:
            return dict(
                status=False,
                error="Access Denied. Check API key.",
                code=result.status_code,
            )
        elif result.status_code == 404:
            return dict(
                status=False,
                error="Cannot get version. Maybe unsupported legacy API call?",
                code=result.status_code,
            )
        elif 300 <= result.status_code <= 399:
            return dict(status=False, error="Wrong URL Base.", code=result.status_code)
        else:
            return dict(
                status=False,
                error=f"Upstream returned status {result.status_code}",
                code=result.status_code,
            )
