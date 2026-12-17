# coding=utf-8

"""
Detection of Socket.IO handshakes refused because the reverse proxy scheme was
not applied.

Behind a TLS-terminating reverse proxy, the browser sends ``Origin: https://host``
while Bazarr receives plain ``http`` unless ``X-Forwarded-Proto`` arrives from a
trusted proxy. Engine.IO then refuses the handshake with 400. This middleware
counts those mismatched requests so ``GET /api/system/health`` can report the
misconfiguration clearly.
"""

import threading
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

_lock = threading.Lock()
_scheme_mismatches = 0


def is_scheme_mismatch(environ: dict[str, Any]) -> bool:
    """Return True for a Socket.IO request whose Origin host matches Host with a different scheme."""
    if "/socket.io" not in environ.get("PATH_INFO", ""):
        return False
    origin = environ.get("HTTP_ORIGIN")
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.netloc.lower() != environ.get("HTTP_HOST", "").lower():
        return False
    return parsed.scheme != environ.get("wsgi.url_scheme")


def scheme_mismatch_count() -> int:
    """Return how many Socket.IO requests had a scheme mismatch since startup or reset."""
    with _lock:
        return _scheme_mismatches


def reset_scheme_mismatch_count() -> None:
    """Clear the recorded scheme mismatch count."""
    global _scheme_mismatches
    with _lock:
        _scheme_mismatches = 0


class ProxySchemeMonitorMiddleware:
    """WSGI middleware that counts Socket.IO requests with an Origin/scheme mismatch."""

    def __init__(self, app: Callable[..., Iterable[bytes]]) -> None:
        self.app = app

    def __call__(
        self, environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        global _scheme_mismatches
        if is_scheme_mismatch(environ):
            with _lock:
                _scheme_mismatches += 1
        return self.app(environ, start_response)
