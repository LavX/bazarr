# coding=utf-8
"""Universal cached contribution registry for live-worker plugins.

Plugins declare tasks, event subscriptions, inbound webhooks, subtitle and media
UI actions, and selectable options (such as per-profile option pins) via a single
pure, zero-secret ``contributions(config)`` call. The host validates host-safety
invariants (schedule cadence, ``host_only`` webhook secrets, canonical event
names) and caches the normalized snapshot until the plugin changes.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, Mapping

from . import plugin_host
from .kinds import get_kind, kind_of
from .sdk_dist.bazarr_plugin_sdk import contributions as _sdk_contributions
from .traits import is_installation_active_and_enabled

logger = logging.getLogger(__name__)

CANONICAL_EVENTS = _sdk_contributions.CANONICAL_EVENTS
CUSTOM_EVENT_RE = re.compile(
    r"\Aplugin\.[a-z][a-z0-9_-]{0,63}\.[a-z][a-z0-9_.-]{0,63}\Z"
)
MEDIA_TYPES = _sdk_contributions.MEDIA_TYPES
_MAX_ACTIONS = _sdk_contributions.MAX_ACTIONS
_MAX_TASKS = _sdk_contributions.MAX_TASKS
_MAX_EVENTS = _sdk_contributions.MAX_EVENTS
_MAX_WEBHOOKS = _sdk_contributions.MAX_WEBHOOKS
_MAX_OPTIONS_PER_SLOT = _sdk_contributions.MAX_OPTIONS_PER_SLOT
_SLOT_RE = _sdk_contributions._SLOT_RE
RESERVED_SLOT_KEYS = frozenset({"constructor", "__proto__", "prototype"})

_LOCK = threading.RLock()
_CACHE: dict[str, dict[str, Any]] = {}

empty_contributions = _sdk_contributions.empty_contributions


def is_valid_event_name(event_name: Any) -> bool:
    """Return True for a core canonical event or a namespaced plugin event."""
    return isinstance(event_name, str) and (
        event_name in CANONICAL_EVENTS or bool(CUSTOM_EVENT_RE.fullmatch(event_name))
    )


def _validate_events(
    plugin_id: str,
    items: Any,
    *,
    skip_invalid: bool,
) -> list[dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > _MAX_EVENTS:
        msg = f"contributions.events must be a list of at most {_MAX_EVENTS} entries"
        if skip_invalid:
            logger.warning("Plugin %s: %s", plugin_id, msg)
            return []
        raise ValueError(msg)
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(items):
        try:
            if isinstance(item, str):
                event_name: Any = item
                priority = 100
            elif isinstance(item, Mapping):
                event_name = item.get("event")
                raw_prio = item.get("priority", 100)
                if (
                    isinstance(raw_prio, bool)
                    or not isinstance(raw_prio, int)
                    or raw_prio < -1000
                    or raw_prio > 10000
                ):
                    raise ValueError(
                        f"events[{idx}].priority must be an integer between -1000 and 10000"
                    )
                priority = raw_prio
            else:
                raise ValueError(f"events[{idx}] must be a string or object")
            if not is_valid_event_name(event_name):
                raise ValueError(f"unsupported event '{event_name}'")
            if event_name in seen:
                raise ValueError(f"duplicate event subscription '{event_name}'")
            seen.add(event_name)
            parsed.append({"event": event_name, "priority": priority})
        except ValueError as exc:
            if skip_invalid:
                logger.warning(
                    "Plugin %s: skipping invalid contributions.events[%d]: %s",
                    plugin_id,
                    idx,
                    exc,
                )
                continue
            raise
    return parsed


def is_valid_slot_name(slot: Any) -> bool:
    """Return True for a valid option slot identifier that is not a reserved JS key."""
    return (
        isinstance(slot, str)
        and bool(_SLOT_RE.match(slot))
        and slot not in RESERVED_SLOT_KEYS
    )


def _extract_option_slots(
    raw: Mapping[str, Any],
    *,
    skip_invalid: bool,
    plugin_id: str,
) -> dict[str, dict[str, str]]:
    """Extract optional slot label and description metadata from raw contributions."""
    meta: dict[str, dict[str, str]] = {}

    def _clean_text(value: Any, max_len: int, field: str) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > max_len or "\x00" in value:
            msg = f"{field} must be a string up to {max_len} characters"
            if skip_invalid:
                logger.warning("Plugin %s: %s", plugin_id, msg)
                return None
            raise ValueError(msg)
        return value.strip()

    raw_slots = raw.get("option_slots")
    if raw_slots is not None:
        if not isinstance(raw_slots, Mapping):
            msg = "contributions.option_slots must be an object"
            if skip_invalid:
                logger.warning("Plugin %s: %s", plugin_id, msg)
            else:
                raise ValueError(msg)
        else:
            for slot, entry in raw_slots.items():
                if not is_valid_slot_name(slot) or not isinstance(entry, Mapping):
                    msg = f"invalid option_slots entry '{slot}'"
                    if skip_invalid:
                        logger.warning("Plugin %s: %s", plugin_id, msg)
                        continue
                    raise ValueError(msg)
                label = _clean_text(
                    entry.get("label"), 128, f"option_slots.{slot}.label"
                )
                desc = _clean_text(
                    entry.get("description"), 256, f"option_slots.{slot}.description"
                )
                slot_info: dict[str, str] = {}
                if label:
                    slot_info["label"] = label
                if desc is not None and desc:
                    slot_info["description"] = desc
                if slot_info:
                    meta[slot] = slot_info

    raw_opts = raw.get("selectable_options")
    if isinstance(raw_opts, Mapping):
        for slot, entries in raw_opts.items():
            if not is_valid_slot_name(slot) or not isinstance(entries, list):
                continue
            for entry in entries[:_MAX_OPTIONS_PER_SLOT]:
                if not isinstance(entry, Mapping):
                    continue
                if "slot_label" not in entry and "slot_description" not in entry:
                    continue
                slot_info = meta.setdefault(slot, {})
                if not slot_info.get("label") and "slot_label" in entry:
                    label = _clean_text(
                        entry.get("slot_label"),
                        128,
                        f"selectable_options.{slot}.slot_label",
                    )
                    if label:
                        slot_info["label"] = label
                if not slot_info.get("description") and "slot_description" in entry:
                    desc = _clean_text(
                        entry.get("slot_description"),
                        256,
                        f"selectable_options.{slot}.slot_description",
                    )
                    if desc:
                        slot_info["description"] = desc
            if slot in meta and not meta[slot]:
                meta.pop(slot, None)

    return meta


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
    raw_for_sdk: Mapping[str, Any] | None = raw
    has_events = isinstance(raw, Mapping) and "events" in raw
    option_slots: dict[str, dict[str, str]] = {}
    if isinstance(raw, Mapping):
        option_slots = _extract_option_slots(
            raw, skip_invalid=skip_invalid, plugin_id=plugin_id
        )
        if has_events or "option_slots" in raw:
            raw_for_sdk = {
                k: v for k, v in raw.items() if k not in ("events", "option_slots")
            }
        raw_sel = raw.get("selectable_options")
        if isinstance(raw_sel, Mapping):
            reserved_slots = [
                slot
                for slot in raw_sel
                if isinstance(slot, str) and slot in RESERVED_SLOT_KEYS
            ]
            if reserved_slots:
                if not skip_invalid:
                    raise ValueError(
                        f"reserved selectable_options slot '{reserved_slots[0]}'"
                    )
                for bad_slot in reserved_slots:
                    logger.warning(
                        "Plugin %s: skipping reserved selectable_options slot '%s'",
                        plugin_id,
                        bad_slot,
                    )
                base_raw = dict(raw_for_sdk) if isinstance(raw_for_sdk, Mapping) else {}
                base_raw["selectable_options"] = {
                    k: v
                    for k, v in raw_sel.items()
                    if not (isinstance(k, str) and k in RESERVED_SLOT_KEYS)
                }
                raw_for_sdk = base_raw
    normalized = _sdk_contributions.validate_contributions(
        plugin_id,
        raw_for_sdk,
        host_only_secret_fields=host_only_secret_fields,
        skip_invalid=skip_invalid,
        on_warning=lambda msg: logger.warning("Plugin %s: %s", plugin_id, msg),
    )
    sel_out = normalized.get("selectable_options")
    if isinstance(sel_out, dict):
        for bad_slot in RESERVED_SLOT_KEYS:
            sel_out.pop(bad_slot, None)
    if has_events:
        assert isinstance(raw, Mapping)
        normalized["events"] = _validate_events(
            plugin_id, raw.get("events"), skip_invalid=skip_invalid
        )
    if option_slots:
        normalized["option_slots"] = option_slots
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
    if not is_valid_event_name(event_type):
        return False
    with _LOCK:
        for contribs in _CACHE.values():
            for ev in contribs.get("events") or ():
                if ev.get("event") == event_type:
                    return True
    return False


def list_subscribers(event_type: str) -> list[tuple[int, str, str]]:
    """Return sorted ``(priority, plugin_id, kind)`` for enabled subscribers of ``event_type``."""
    if not is_valid_event_name(event_type):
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


def _default_slot_label(slot: str) -> str:
    return slot.replace("_", " ").replace("-", " ").strip().title()


def option_slot_metadata() -> dict[str, dict[str, Any]]:
    """Return ``{slot: {"label": str, "description": str, "has_consumer": bool}}`` for known slots."""
    from .capabilities import required_option_slot

    installations = plugin_host.load_installations()
    consumers: set[str] = set()
    for plugin_id, row in installations.items():
        if not is_installation_active_and_enabled(plugin_id, row):
            continue
        manifest = row.get("manifest") if isinstance(row, Mapping) else None
        slot = required_option_slot(manifest)
        if slot and is_valid_slot_name(slot):
            consumers.add(slot)

    all_c = all_contributions()
    slots: set[str] = set(consumers)
    contributed_meta: dict[str, dict[str, str]] = {}
    for plugin_id in sorted(all_c):
        contribs = all_c[plugin_id]
        if not isinstance(contribs, Mapping):
            continue
        sel = contribs.get("selectable_options") or {}
        if isinstance(sel, Mapping):
            for slot in sel:
                if is_valid_slot_name(slot):
                    slots.add(slot)
    for plugin_id in sorted(all_c):
        contribs = all_c[plugin_id]
        if not isinstance(contribs, Mapping):
            continue
        meta_map = contribs.get("option_slots")
        if isinstance(meta_map, Mapping):
            for slot, meta in sorted(meta_map.items()):
                if not isinstance(slot, str) or not isinstance(meta, Mapping):
                    continue
                if slot in slots:
                    existing = contributed_meta.setdefault(slot, {})
                    raw_lbl = meta.get("label")
                    if (
                        not existing.get("label")
                        and isinstance(raw_lbl, str)
                        and raw_lbl.strip()
                    ):
                        existing["label"] = raw_lbl.strip()[:128]
                    raw_desc = meta.get("description")
                    if (
                        not existing.get("description")
                        and isinstance(raw_desc, str)
                        and raw_desc.strip()
                    ):
                        existing["description"] = raw_desc.strip()[:256]
        sel = contribs.get("selectable_options") or {}
        if isinstance(sel, Mapping):
            for slot in sorted(k for k in sel if isinstance(k, str) and k):
                entries = sel.get(slot)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    existing = contributed_meta.setdefault(slot, {})
                    raw_lbl = entry.get("slot_label")
                    if (
                        not existing.get("label")
                        and isinstance(raw_lbl, str)
                        and raw_lbl.strip()
                    ):
                        existing["label"] = raw_lbl.strip()[:128]
                    raw_desc = entry.get("slot_description")
                    if (
                        not existing.get("description")
                        and isinstance(raw_desc, str)
                        and raw_desc.strip()
                    ):
                        existing["description"] = raw_desc.strip()[:256]

    result: dict[str, dict[str, Any]] = {}
    for slot in sorted(slots):
        meta = contributed_meta.get(slot) or {}
        result[slot] = {
            "label": meta.get("label") or _default_slot_label(slot),
            "description": meta.get("description") or "",
            "has_consumer": slot in consumers,
        }
    return result
