# coding=utf-8

"""
Reverse proxy header handling with IP address and CIDR network trust rules.

Waitress is started with ``clear_untrusted_proxy_headers=False`` so every
``X-Forwarded-*`` header reaches the application unchanged.
:class:`ForwardedHeadersMiddleware` evaluates ``general.trusted_proxy`` on
every request (so changes apply live without a restart):

- When the setting is empty, no peer is trusted and every forwarded header is
  stripped.
- When the TCP peer matches a configured IP address, CIDR network, or ``*``,
  ``X-Forwarded-Proto`` sets ``wsgi.url_scheme``, ``X-Forwarded-Host`` sets
  ``HTTP_HOST`` (which ``HostAllowlistMiddleware`` checks alongside the raw
  ``Host`` header), and ``X-Forwarded-For`` resolves ``REMOTE_ADDR`` to the
  rightmost untrusted hop in the proxy chain.
- Any other peer has all forwarded headers stripped so untrusted clients can
  never spoof the request scheme, host, or rate-limit address.
"""

from collections.abc import Callable, Iterable
from typing import Any

from .host_policy import (
    is_trusted_proxy_address,
    parse_proxy_address,
    parse_trusted_proxies,
)

# Unused proxy headers are stripped from every request.
ALWAYS_STRIPPED_HEADERS = (
    "HTTP_X_FORWARDED_PORT",
    "HTTP_X_FORWARDED_BY",
    "HTTP_FORWARDED",
)
# Headers accepted only from peers matching general.trusted_proxy.
TRUSTED_ONLY_HEADERS = (
    "HTTP_X_FORWARDED_FOR",
    "HTTP_X_FORWARDED_HOST",
    "HTTP_X_FORWARDED_PROTO",
)
SCHEMES = ("http", "https")


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].strip()
    return text


def _apply_scheme(environ: dict[str, Any]) -> None:
    raw = environ.get("HTTP_X_FORWARDED_PROTO")
    if raw is None:
        return
    parts = [_strip_quotes(part).lower() for part in str(raw).split(",")]
    candidates = [part for part in parts if part]
    if not candidates:
        environ.pop("HTTP_X_FORWARDED_PROTO", None)
        return
    scheme = candidates[-1]
    if scheme not in SCHEMES:
        environ.pop("HTTP_X_FORWARDED_PROTO", None)
        return
    environ["wsgi.url_scheme"] = scheme
    environ["HTTP_X_FORWARDED_PROTO"] = scheme
    environ["SERVER_PORT"] = "443" if scheme == "https" else "80"


def _apply_host(environ: dict[str, Any]) -> None:
    raw = environ.get("HTTP_X_FORWARDED_HOST")
    if raw is None:
        return
    parts = [_strip_quotes(part) for part in str(raw).split(",")]
    candidates = [part for part in parts if part]
    if not candidates:
        environ.pop("HTTP_X_FORWARDED_HOST", None)
        return
    forwarded_host = candidates[-1]
    environ["HTTP_X_FORWARDED_HOST"] = forwarded_host
    environ["HTTP_HOST"] = forwarded_host
    if ":" in forwarded_host and not forwarded_host.endswith("]"):
        host, port = forwarded_host.rsplit(":", 1)
        environ["SERVER_NAME"] = host.strip()
        if port.strip():
            environ["SERVER_PORT"] = port.strip()
    else:
        environ["SERVER_NAME"] = forwarded_host


def _apply_client_addr(
    environ: dict[str, Any], peer_addr: Any, trust_any: bool, networks: list[Any]
) -> None:
    raw = environ.get("HTTP_X_FORWARDED_FOR")
    if not raw:
        return
    hops = [_strip_quotes(hop) for hop in str(raw).split(",")]
    hops = [hop for hop in hops if hop]
    if not hops:
        return
    # Walk right-to-left from the immediate peer so a spoofed left-side entry
    # from an untrusted client cannot forge REMOTE_ADDR or hide the real hop.
    resolved = peer_addr
    for hop in reversed(hops):
        address = parse_proxy_address(hop)
        if address is None:
            break
        resolved = address
        if not is_trusted_proxy_address(address, trust_any, networks):
            break
    if resolved is not None:
        client = str(resolved)
        environ["REMOTE_ADDR"] = client
        environ["REMOTE_HOST"] = client


def apply_forwarded_headers(
    environ: dict[str, Any], trusted_spec: str | Iterable[str] | None
) -> None:
    """Apply or strip forwarded headers in ``environ`` according to ``trusted_spec``.

    An empty ``trusted_spec`` trusts no peer and strips all forwarded headers.
    """
    trust_any, networks = parse_trusted_proxies(trusted_spec, default="")
    peer_addr = parse_proxy_address(environ.get("REMOTE_ADDR", ""))

    if not (trust_any or networks) or not is_trusted_proxy_address(
        peer_addr, trust_any, networks
    ):
        for header in ALWAYS_STRIPPED_HEADERS + TRUSTED_ONLY_HEADERS:
            environ.pop(header, None)
        return

    for header in ALWAYS_STRIPPED_HEADERS:
        environ.pop(header, None)

    _apply_scheme(environ)
    _apply_host(environ)
    _apply_client_addr(environ, peer_addr, trust_any, networks)


class ForwardedHeadersMiddleware:
    """WSGI middleware that applies trusted proxy rules live on every request."""

    def __init__(
        self,
        app: Callable[..., Iterable[bytes]],
        get_trusted_proxies: Callable[[], str | Iterable[str] | None],
    ) -> None:
        self.app = app
        self.get_trusted_proxies = get_trusted_proxies

    def __call__(
        self, environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        apply_forwarded_headers(environ, self.get_trusted_proxies())
        return self.app(environ, start_response)
