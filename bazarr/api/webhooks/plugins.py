# coding=utf-8
"""Universal authenticated inbound webhook endpoint for plugins.

Exposes ``POST /api/webhooks/plugins/<plugin_id>`` and
``POST /api/webhooks/plugins/<plugin_id>/<hook_id>``. Core enforces only the
transport and security envelope (JSON content-type, 64 KiB body cap before auth
and during authenticated bounded reads, ``Cache-Control: no-store``,
``X-API-KEY`` header-only authentication, per-hook rate limiting, and optional
HMAC-SHA256 verification over ``host_only`` secrets). Payload routing,
idempotency keys, and async queueing via ``host.jobs.v1`` live in the plugin.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import threading
import time
from functools import wraps
from typing import Any, Mapping

from flask import after_this_request, make_response, request
from flask_restx import Namespace, Resource

from provider_hub import contributions, plugin_host
from provider_hub.traits import is_installation_active_and_enabled

from ..utils import _never_cacheable, authenticate_header_only

api_ns_webhooks_plugins = Namespace(
    "Plugin Webhooks",
    description="Authenticated inbound webhooks routed to installed plugins",
)

MAX_BODY_BYTES = 65536
_BUCKET_LOCK = threading.Lock()
_BUCKETS: dict[tuple[str, str], tuple[float, float]] = {}


def _check_rate_limit(plugin_id: str, hook_id: str, per_minute: int) -> int | None:
    """In-memory token bucket. Returns retry-after seconds when limited, else None."""
    now = time.monotonic()
    key = (plugin_id, hook_id)
    capacity = float(max(1, per_minute))
    refill_per_sec = capacity / 60.0
    with _BUCKET_LOCK:
        tokens, last = _BUCKETS.get(key, (capacity, now))
        tokens = min(capacity, tokens + max(0.0, now - last) * refill_per_sec)
        if tokens < 1.0:
            _BUCKETS[key] = (tokens, now)
            return max(1, int(math.ceil((1.0 - tokens) / refill_per_sec)))
        _BUCKETS[key] = (tokens - 1.0, now)
    return None


def _no_store_response(
    body: Any, status: int, headers: Mapping[str, str] | None = None
):
    resp = make_response(json.dumps(body), status)
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Cache-Control"] = "no-store"
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _header_envelope_before_auth(fn):
    """Reject non-JSON and oversized declared bodies before auth without draining the stream."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        after_this_request(_never_cacheable)
        if request.mimetype != "application/json":
            return _no_store_response(
                {"error": "Content-Type must be application/json."}, 415
            )
        if (
            request.content_length is not None
            and request.content_length > MAX_BODY_BYTES
        ):
            return _no_store_response(
                {"error": f"Request body exceeds {MAX_BODY_BYTES} bytes."}, 413
            )
        return fn(*args, **kwargs)

    return wrapper


def _verify_signature(
    ctx: Any, secret_field: str, raw_body: bytes, secrets: Mapping[str, Any]
) -> bool:
    spec = ctx.page.fields.get(secret_field)
    if spec is None or not spec.secret or not spec.host_only:
        return False
    secret = secrets.get(secret_field)
    if not isinstance(secret, str) or not secret:
        return False
    header = request.headers.get("X-Bazarr-Signature-256") or ""
    if not header.startswith("sha256="):
        return False
    provided = header[7:].strip().lower()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _dispatch_plugin_webhook(plugin_id: str, hook_id: str):
    raw_body = request.stream.read(MAX_BODY_BYTES + 1)
    if len(raw_body) > MAX_BODY_BYTES:
        return _no_store_response(
            {"error": f"Request body exceeds {MAX_BODY_BYTES} bytes."}, 413
        )
    row = plugin_host.installation(plugin_id)
    if row is None:
        return _no_store_response({"error": "Plugin not found."}, 404)
    if not is_installation_active_and_enabled(plugin_id, row):
        return _no_store_response({"error": "Plugin is disabled or inactive."}, 403)
    hook = contributions.get_webhook(plugin_id, hook_id)
    if hook is None:
        return _no_store_response({"error": "Webhook not found."}, 404)
    if not hook.get("enabled"):
        return _no_store_response({"error": "Webhook is disabled."}, 403)
    retry_after = _check_rate_limit(
        plugin_id, hook_id, int(hook.get("rate_limit_per_minute", 30))
    )
    if retry_after is not None:
        return _no_store_response(
            {"error": "Rate limit exceeded."},
            429,
            {"Retry-After": str(retry_after)},
        )
    try:
        ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
    except plugin_host.PluginHostError as exc:
        return _no_store_response({"error": exc.message}, exc.status_code)
    if hook.get("require_signature"):
        secret_field = str(hook.get("secret_field") or "webhook_secret")
        if ctx is None or not _verify_signature(ctx, secret_field, raw_body, secrets):
            return _no_store_response({"error": "Invalid webhook signature."}, 401)
    try:
        parsed = (
            json.loads(
                raw_body.decode("utf-8"),
                parse_constant=lambda _t: (_ for _ in ()).throw(
                    ValueError("non-finite")
                ),
            )
            if raw_body
            else {}
        )
    except (UnicodeDecodeError, ValueError):
        return _no_store_response({"error": "Request body must be valid JSON."}, 400)
    if not isinstance(parsed, dict):
        return _no_store_response({"error": "Request body must be a JSON object."}, 400)

    body_sha256 = hashlib.sha256(raw_body).hexdigest()
    try:
        reply = plugin_host.call_plugin(
            plugin_id,
            "on_webhook",
            {
                "request": {
                    "hook_id": hook_id,
                    "body": parsed,
                    "body_sha256": body_sha256,
                },
                "config": cfg,
            },
            timeout=15.0,
            heavy=False,
            network=False,
            allow_video_path_from_params=False,
        )
    except plugin_host.PluginHostError as exc:
        return _no_store_response({"error": exc.message}, exc.status_code)
    if not isinstance(reply, Mapping):
        return _no_store_response({"ok": True}, 200)
    raw_status = reply.get("status", 200)
    status = (
        int(raw_status)
        if isinstance(raw_status, int) and 200 <= raw_status <= 599
        else 200
    )
    body = reply.get("body", reply if "status" not in reply else {})
    return _no_store_response(body, status)


@api_ns_webhooks_plugins.route("webhooks/plugins/<string:plugin_id>")
class PluginWebhookDefault(Resource):
    @_header_envelope_before_auth
    @authenticate_header_only
    def post(self, plugin_id: str):
        return _dispatch_plugin_webhook(plugin_id, "default")


@api_ns_webhooks_plugins.route("webhooks/plugins/<string:plugin_id>/<string:hook_id>")
class PluginWebhookNamed(Resource):
    @_header_envelope_before_auth
    @authenticate_header_only
    def post(self, plugin_id: str, hook_id: str):
        return _dispatch_plugin_webhook(plugin_id, hook_id)
