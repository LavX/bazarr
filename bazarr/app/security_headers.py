# coding=utf-8

from urllib.parse import urlparse

from .config import base_url as default_base_url
from .config import settings as default_settings

_PERMISSIONS_POLICY = "camera=(), geolocation=(), microphone=()"
_REFERRER_POLICY = "strict-origin-when-cross-origin"
_COOP_VALUE = "same-origin-allow-popups"
_HSTS_VALUE = "max-age=300"

_SPA_CSP_DIRECTIVES = (
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' https://image.tmdb.org data: blob:",
    "font-src 'self' data:",
    "media-src 'self' blob:",
    "connect-src 'self' https://openrouter.ai",
    "worker-src 'self' blob:",
    "frame-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
)

_HOST_APPROVAL_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)

_SWAGGER_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

_CONNECTION_ALLOWLIST_REPORT_ONLY = '(response-origin "https://openrouter.ai" "https://image.tmdb.org"); redirects=allow'

_FETCH_METADATA_VARY = ("Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site")
_SAFE_FETCH_SITES = frozenset({"same-origin", "same-site", "none"})


def normalize_allowed_origins(raw) -> list[str]:
    """Parse an explicit CORS origin allowlist from config (string or list).

    Wildcards and non-HTTP(S) schemes are ignored so an operator opt-in cannot
    silently re-introduce Access-Control-Allow-Origin: *.
    """
    if not raw:
        return []
    if isinstance(raw, str):
        candidates = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    else:
        return []

    seen: set[str] = set()
    origins: list[str] = []
    for entry in candidates:
        if not isinstance(entry, str):
            continue
        cleaned = entry.strip().rstrip("/")
        if not cleaned or cleaned == "*":
            continue
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        if parsed.path or parsed.params or parsed.query or parsed.fragment:
            continue
        normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if normalized not in seen:
            seen.add(normalized)
            origins.append(normalized)
    return origins


def _has_csp_directive(csp: str, name: str) -> bool:
    target = name.lower()
    for part in csp.split(";"):
        stripped = part.strip()
        if stripped and stripped.lower().split(None, 1)[0] == target:
            return True
    return False


def _merge_csp_directives(existing: str | None, defaults: tuple[str, ...]) -> str:
    """Preserve route-specific directives while filling in missing baseline directives."""
    existing_parts = [
        part.strip() for part in (existing or "").split(";") if part.strip()
    ]
    present = {part.lower().split(None, 1)[0] for part in existing_parts}
    merged = list(defaults)
    merged_names = {part.lower().split(None, 1)[0] for part in merged}
    # Preserve any explicit directive already set by the route (for example,
    # require-trusted-types-for or a custom frame-src).
    final_parts: list[str] = []
    for part in defaults:
        name = part.lower().split(None, 1)[0]
        if name in present:
            for ext in existing_parts:
                if ext.lower().split(None, 1)[0] == name:
                    final_parts.append(ext)
                    break
        else:
            final_parts.append(part)
    for ext in existing_parts:
        name = ext.lower().split(None, 1)[0]
        if name not in merged_names:
            final_parts.append(ext)
    return "; ".join(final_parts)


def _merge_vary(existing: str | None, tokens: tuple[str, ...]) -> str:
    parts = [part.strip() for part in (existing or "").split(",") if part.strip()]
    present = {part.lower() for part in parts}
    for token in tokens:
        if token.lower() not in present:
            parts.append(token)
            present.add(token.lower())
    return ", ".join(parts)


def _is_swagger_path(path: str, base: str) -> bool:
    prefix = f"{base.rstrip('/')}/api"
    return (
        path == prefix or path == f"{prefix}/" or path.startswith(f"{prefix}/swaggerui")
    )


def _allows_self_framing(csp: str | None) -> bool:
    if not csp:
        return False
    for part in csp.split(";"):
        stripped = part.strip().lower()
        if stripped.startswith("frame-ancestors"):
            tokens = stripped.split()[1:]
            return "'self'" in tokens
    return False


def _is_cross_site_blocked(environ, allowed_origins: list[str]) -> bool:
    site = (environ.get("HTTP_SEC_FETCH_SITE") or "").strip().lower()
    if not site or site in _SAFE_FETCH_SITES:
        return False

    # Stateless API-key callers (automation, Distribution Hub clients) are
    # exempt from browser Fetch Metadata checks.
    if environ.get("HTTP_X_API_KEY") or environ.get("HTTP_API_KEY"):
        return False

    # Explicit CORS allowlist opt-in permits cross-site calls from listed origins.
    origin = (environ.get("HTTP_ORIGIN") or "").strip().rstrip("/").lower()
    if origin and origin in allowed_origins:
        return False

    method = (environ.get("REQUEST_METHOD") or "GET").upper()
    mode = (environ.get("HTTP_SEC_FETCH_MODE") or "").strip().lower()
    dest = (environ.get("HTTP_SEC_FETCH_DEST") or "").strip().lower()

    # Allow top-level safe navigations (links, bookmarks, OAuth redirects).
    if (
        method in ("GET", "HEAD")
        and mode == "navigate"
        and dest in ("document", "empty", "")
    ):
        return False

    return True


class SecurityHeadersMiddleware:
    """Apply baseline HTTP security/privacy headers and Fetch Metadata isolation.

    Runs at the WSGI layer inside ForwardedHeadersMiddleware so it covers
    Flask routes, HostAllowlistMiddleware 421 pages, and Socket.IO polling
    responses with the resolved request scheme.
    """

    def __init__(self, wsgi_app, config=default_settings, base_url_fn=None):
        self.wsgi_app = wsgi_app
        self.config = config
        self.base_url_fn = base_url_fn or (lambda: default_base_url)

    def _allowed_origins(self) -> list[str]:
        cors_cfg = getattr(self.config, "cors", None)
        if not cors_cfg or not bool(getattr(cors_cfg, "enabled", False)):
            return []
        return normalize_allowed_origins(getattr(cors_cfg, "allowed_origins", ""))

    def _hsts_enabled(self, environ) -> bool:
        auth_cfg = getattr(self.config, "auth", None)
        policy = getattr(auth_cfg, "cookie_secure", "auto") if auth_cfg else "auto"
        scheme = (environ.get("wsgi.url_scheme") or "http").lower()
        return policy == "always" and scheme == "https"

    def __call__(self, environ, start_response):
        allowed_origins = self._allowed_origins()
        path = environ.get("PATH_INFO", "") or ""
        base = self.base_url_fn() or ""

        if _is_cross_site_blocked(environ, allowed_origins):
            api_prefix = f"{base.rstrip('/')}/api/"
            is_api = path.startswith(api_prefix) or path == api_prefix.rstrip("/")
            if is_api:
                body = b'{"message": "Cross-site request blocked"}'
                content_type = "application/json"
            else:
                body = b"Forbidden"
                content_type = "text/plain; charset=utf-8"
            headers = [
                ("Content-Type", content_type),
                ("Content-Length", str(len(body))),
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", _REFERRER_POLICY),
                ("Vary", ", ".join(_FETCH_METADATA_VARY)),
            ]
            start_response("403 Forbidden", headers)
            return [body]

        hsts_active = self._hsts_enabled(environ)
        cors_active = bool(allowed_origins)

        def secured_start_response(status, headers, exc_info=None):
            header_list = list(headers)
            lower_map = {k.lower(): v for k, v in header_list}

            def set_if_missing(name: str, value: str):
                if name.lower() not in lower_map:
                    header_list.append((name, value))
                    lower_map[name.lower()] = value

            def replace_header(name: str, value: str):
                target = name.lower()
                header_list[:] = [(k, v) for k, v in header_list if k.lower() != target]
                header_list.append((name, value))
                lower_map[target] = value

            existing_csp = lower_map.get("content-security-policy")
            content_type = (lower_map.get("content-type") or "").lower()
            is_html = content_type.startswith("text/html")

            if is_html:
                if existing_csp and _has_csp_directive(existing_csp, "sandbox"):
                    # Keep sandboxed plugin UI iframe CSP intact.
                    pass
                elif status.startswith("421"):
                    replace_header("Content-Security-Policy", _HOST_APPROVAL_CSP)
                elif _is_swagger_path(path, base):
                    replace_header("Content-Security-Policy", _SWAGGER_CSP)
                else:
                    replace_header(
                        "Content-Security-Policy",
                        _merge_csp_directives(existing_csp, _SPA_CSP_DIRECTIVES),
                    )
                    set_if_missing(
                        "Connection-Allowlist-Report-Only",
                        _CONNECTION_ALLOWLIST_REPORT_ONLY,
                    )

            effective_csp = lower_map.get("content-security-policy")
            set_if_missing("X-Content-Type-Options", "nosniff")
            set_if_missing("Referrer-Policy", _REFERRER_POLICY)
            set_if_missing("Permissions-Policy", _PERMISSIONS_POLICY)
            if _allows_self_framing(effective_csp):
                set_if_missing("X-Frame-Options", "SAMEORIGIN")
            else:
                set_if_missing("X-Frame-Options", "DENY")
            set_if_missing("Cross-Origin-Opener-Policy", _COOP_VALUE)
            if not cors_active:
                set_if_missing("Cross-Origin-Resource-Policy", "same-origin")
            if hsts_active:
                set_if_missing("Strict-Transport-Security", _HSTS_VALUE)

            replace_header(
                "Vary",
                _merge_vary(lower_map.get("vary"), _FETCH_METADATA_VARY),
            )
            if exc_info is None:
                return start_response(status, header_list)
            return start_response(status, header_list, exc_info)

        return self.wsgi_app(environ, secured_start_response)
