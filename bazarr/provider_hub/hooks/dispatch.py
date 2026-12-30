# coding=utf-8
"""Generic, plugin-agnostic dispatch helpers for pluggable pipeline kinds.

Core Bazarr+ routes work to plugins strictly by ``kind`` using the shared
``plugin_host.call_plugin`` worker bridge. No plugin-specific logic lives here.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from .. import kinds as plugin_kinds
from .. import plugin_host, state
from ..traits import is_installation_active_and_enabled

logger = logging.getLogger(__name__)


def list_active_plugins_by_kind(kind: str) -> list[dict[str, Any]]:
    """Return enabled, active installation rows for ``kind`` sorted by id."""
    try:
        rows = state.active_installations(kind=kind)
    except Exception:
        logger.debug("Could not list installations for kind %s", kind, exc_info=True)
        return []
    active: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        plugin_id = str(row.get("provider_id") or "")
        if not plugin_id:
            continue
        if is_installation_active_and_enabled(plugin_id, row):
            active.append(dict(row))
    active.sort(key=lambda r: str(r.get("provider_id") or ""))
    return active


def has_active_plugins_of_kind(kind: str) -> bool:
    """Return True if at least one enabled active plugin of ``kind`` is installed."""
    return bool(list_active_plugins_by_kind(kind))


def _call_kind_op(
    plugin_id: str,
    kind: str,
    op: str,
    request: Mapping[str, Any],
    *,
    timeout: float,
    heavy: bool,
) -> dict[str, Any]:
    row = plugin_host.installation(plugin_id)
    if not is_installation_active_and_enabled(plugin_id, row):
        raise plugin_host.PluginHostError(
            f"Plugin {plugin_id} is not active and enabled.",
            code="plugin_inactive",
            status_code=409,
        )
    if plugin_kinds.kind_of(row) != kind:
        raise plugin_host.PluginHostError(
            f"Plugin {plugin_id} is not of kind {kind}.",
            code="wrong_kind",
            status_code=400,
        )
    ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
    manifest = row.get("manifest") if isinstance(row, Mapping) else {}
    allow_network = plugin_host.manifest_has_permission(manifest, "network")
    call_secrets = (
        plugin_host._secrets_for(ctx, cfg, secrets)
        if ctx is not None and getattr(ctx, "page", None) is not None
        else (dict(secrets) if isinstance(secrets, Mapping) else None)
    )
    payload = dict(request)
    payload.setdefault("config", dict(cfg) if isinstance(cfg, Mapping) else {})
    result = plugin_host.call_plugin(
        plugin_id,
        op,
        {"request": payload},
        secrets=call_secrets,
        timeout=timeout,
        heavy=heavy,
        network=allow_network,
    )
    if not isinstance(result, Mapping):
        raise plugin_host.PluginHostError(
            f"Plugin {plugin_id} returned a non-object {op} response.",
            code="invalid_response",
            status_code=502,
        )
    return dict(result)


def dispatch_notifier_plugins(
    title: str,
    message: str,
    *,
    event: str = "notification",
    media: Mapping[str, Any] | None = None,
    links: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """Fan out a Bazarr+ notification to every enabled ``notifier`` plugin.

    Failures in individual notifier plugins are logged and isolated so one
    failing channel never blocks Apprise or other notifier plugins.
    """
    plugins = list_active_plugins_by_kind(plugin_kinds.NOTIFIER)
    if not plugins:
        return []
    outcomes: list[dict[str, Any]] = []
    formatted_links = [{"label": str(label), "url": str(url)} for label, url in links]
    for row in plugins:
        plugin_id = str(row["provider_id"])
        request: dict[str, Any] = {
            "event": event,
            "title": title,
            "message": message,
            "media": dict(media) if isinstance(media, Mapping) else {},
            "links": formatted_links,
        }
        try:
            result = _call_kind_op(
                plugin_id,
                plugin_kinds.NOTIFIER,
                "send",
                request,
                timeout=timeout,
                heavy=False,
            )
            outcomes.append(
                {
                    "plugin_id": plugin_id,
                    "ok": bool(result.get("ok", True)),
                    "result": result,
                }
            )
        except Exception as exc:
            logger.warning("Notifier plugin %s failed: %s", plugin_id, exc)
            outcomes.append({"plugin_id": plugin_id, "ok": False, "error": str(exc)})
    return outcomes


def run_sync_engine(
    plugin_id: str,
    request: Mapping[str, Any],
    *,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Invoke ``sync`` on an enabled ``sync_engine`` plugin."""
    return _call_kind_op(
        plugin_id,
        plugin_kinds.SYNC_ENGINE,
        "sync",
        request,
        timeout=timeout,
        heavy=True,
    )


def run_ocr_engine(
    plugin_id: str,
    request: Mapping[str, Any],
    *,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Invoke ``recognize`` on an enabled ``ocr_engine`` plugin."""
    return _call_kind_op(
        plugin_id,
        plugin_kinds.OCR_ENGINE,
        "recognize",
        request,
        timeout=timeout,
        heavy=True,
    )


def run_media_source(
    plugin_id: str,
    request: Mapping[str, Any] | None = None,
    *,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Invoke ``list_items`` on an enabled ``media_source`` plugin."""
    return _call_kind_op(
        plugin_id,
        plugin_kinds.MEDIA_SOURCE,
        "list_items",
        request or {},
        timeout=timeout,
        heavy=False,
    )
