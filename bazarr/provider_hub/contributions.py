# coding=utf-8
"""Universal cached contribution registry for live-worker plugins.

Plugins declare tasks, event subscriptions, inbound webhooks, subtitle and media
UI actions, and selectable options (such as fallback workflow pins) via a single
pure, zero-secret ``contributions(config)`` call. The host validates host-safety
invariants (schedule cadence, ``host_only`` webhook secrets, canonical event
names) and caches the normalized snapshot until the plugin changes.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Mapping

from . import plugin_host
from .kinds import get_kind, kind_of
from .sdk_dist.bazarr_plugin_sdk import contributions as _sdk_contributions
from .traits import is_installation_active_and_enabled

logger = logging.getLogger(__name__)

CANONICAL_EVENTS = _sdk_contributions.CANONICAL_EVENTS
MEDIA_TYPES = _sdk_contributions.MEDIA_TYPES
_MAX_ACTIONS = _sdk_contributions.MAX_ACTIONS
_MAX_TASKS = _sdk_contributions.MAX_TASKS
_MAX_EVENTS = _sdk_contributions.MAX_EVENTS
_MAX_WEBHOOKS = _sdk_contributions.MAX_WEBHOOKS
_MAX_OPTIONS_PER_SLOT = _sdk_contributions.MAX_OPTIONS_PER_SLOT

_LOCK = threading.RLock()
_CACHE: dict[str, dict[str, Any]] = {}

empty_contributions = _sdk_contributions.empty_contributions


def invalidate(plugin_id: str | None = None) -> None:
    with _LOCK:
        if plugin_id is None:
            _CACHE.clear()
        else:
            _CACHE.pop(str(plugin_id), None)


def validate_contributions(
    plugin_id: str,
    raw: Mapping[str, Any] | None,
    *,
    page: Any = None,
    skip_invalid: bool = False,
) -> dict[str, Any]:
    """Validate and normalize a plugin's ``contributions`` payload."""
    from .hooks.scheduler import _validate_cron_expression

    host_only_secret_fields = (
        frozenset(
            key for key, spec in page.fields.items() if spec.secret and spec.host_only
        )
        if page is not None
        else frozenset()
    )
    normalized = _sdk_contributions.validate_contributions(
        plugin_id,
        raw,
        host_only_secret_fields=host_only_secret_fields,
        skip_invalid=skip_invalid,
        on_warning=lambda msg: logger.warning("Plugin %s: %s", plugin_id, msg),
    )
    checked_tasks: list[dict[str, Any]] = []
    for task in normalized["tasks"]:
        sched = task.get("schedule") or {}
        if sched.get("type") == "cron":
            try:
                _validate_cron_expression(str(sched.get("expression") or ""))
            except ValueError as exc:
                if skip_invalid:
                    logger.warning(
                        "Plugin %s: skipping invalid task %s cron: %s",
                        plugin_id,
                        task.get("id"),
                        exc,
                    )
                    continue
                raise
        checked_tasks.append(task)
    normalized["tasks"] = checked_tasks
    return normalized


def _supports_contributions(row: Mapping[str, Any]) -> bool:
    try:
        kind = get_kind(kind_of(row))
    except Exception:
        return False
    return bool(getattr(kind, "supports_contributions", False))


def get_plugin_contributions(plugin_id: str) -> dict[str, Any]:
    with _LOCK:
        cached = _CACHE.get(plugin_id)
        if cached is not None:
            return cached
    row = plugin_host.installation(plugin_id)
    if not is_installation_active_and_enabled(
        plugin_id, row
    ) or not _supports_contributions(row or {}):
        return empty_contributions()
    try:
        ctx, cfg, _ = plugin_host.optional_context_config(plugin_id)
        page = ctx.page if ctx is not None else None
        raw = plugin_host.call_plugin(
            plugin_id,
            "contributions",
            {"config": cfg},
            timeout=15.0,
            heavy=False,
            network=False,
        )
        normalized = validate_contributions(
            plugin_id,
            raw if isinstance(raw, Mapping) else {},
            page=page,
            skip_invalid=True,
        )
    except Exception:
        logger.warning(
            "Could not load contributions from plugin %s", plugin_id, exc_info=True
        )
        return empty_contributions()
    with _LOCK:
        _CACHE[plugin_id] = normalized
    return normalized


def all_contributions() -> dict[str, dict[str, Any]]:
    installations = plugin_host.load_installations()
    out: dict[str, dict[str, Any]] = {}
    for plugin_id in sorted(installations):
        row = installations[plugin_id]
        if is_installation_active_and_enabled(
            plugin_id, row
        ) and _supports_contributions(row):
            out[plugin_id] = get_plugin_contributions(plugin_id)
    return out


def has_cached_subscribers(event_type: str) -> bool:
    """Fast cache-only check for subscribers without spawning worker processes."""
    if event_type not in CANONICAL_EVENTS:
        return False
    with _LOCK:
        for contribs in _CACHE.values():
            for ev in contribs.get("events") or ():
                if ev.get("event") == event_type:
                    return True
    return False


def list_subscribers(event_type: str) -> list[tuple[int, str, str]]:
    """Return sorted ``(priority, plugin_id, kind)`` for enabled subscribers of ``event_type``."""
    if event_type not in CANONICAL_EVENTS:
        return []
    installations = plugin_host.load_installations()
    subs: list[tuple[int, str, str]] = []
    for plugin_id, row in installations.items():
        if not (
            is_installation_active_and_enabled(plugin_id, row)
            and _supports_contributions(row)
        ):
            continue
        contribs = get_plugin_contributions(plugin_id)
        for ev in contribs.get("events") or ():
            if ev.get("event") == event_type:
                subs.append((int(ev.get("priority", 100)), plugin_id, kind_of(row)))
                break
    subs.sort(key=lambda item: (item[0], item[1]))
    return subs


def get_webhook(plugin_id: str, hook_id: str) -> dict[str, Any] | None:
    contribs = get_plugin_contributions(plugin_id)
    for hook in contribs.get("webhooks") or ():
        if hook.get("id") == hook_id:
            return hook
    return None


def resolve_selectable_option(slot: str, value: str) -> tuple[str, str]:
    """Validate a bare slug or ``<plugin_id>:<id>`` against active plugins for ``slot``."""
    status, reason, _owner = resolve_selectable_option_owner(slot, value)
    return (status, reason)


def resolve_selectable_option_owner(
    slot: str, value: str
) -> tuple[str, str, str | None]:
    """Like ``resolve_selectable_option``, also returning the owning plugin ID when resolved."""
    all_c = all_contributions()
    providers = [
        pid for pid, c in all_c.items() if slot in (c.get("selectable_options") or {})
    ]
    if not providers:
        return ("missing_no_plugins", "", None)
    if ":" in value:
        target_pid, target_id = value.split(":", 1)
        opts = (all_c.get(target_pid) or {}).get("selectable_options", {}).get(
            slot
        ) or []
        if any(o["id"] == target_id for o in opts):
            return ("ok", "", target_pid)
        return ("missing_when_active", f"'{value}' is not an active option.", None)
    matches = [
        pid
        for pid in providers
        if any(
            o["id"] == value for o in all_c[pid]["selectable_options"].get(slot) or []
        )
    ]
    if len(matches) == 1:
        return ("ok", "", matches[0])
    if len(matches) > 1:
        return (
            "ambiguous",
            f"'{value}' matches multiple active plugins ({', '.join(matches)}); use '<plugin_id>:{value}'.",
            None,
        )
    return ("missing_when_active", f"'{value}' is not an active option.", None)


def has_selectable_option(slot: str) -> tuple[bool, str]:
    all_c = all_contributions()
    for contribs in all_c.values():
        if contribs.get("selectable_options", {}).get(slot):
            return (True, "")
    return (False, "")
