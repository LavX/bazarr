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
import re
import threading
from typing import Any, Mapping

from . import plugin_host
from .kinds import get_kind, kind_of
from .traits import is_installation_active_and_enabled

logger = logging.getLogger(__name__)

CANONICAL_EVENTS = frozenset(
    {
        "subtitle_downloaded",
        "subtitle_upgraded",
        "media_imported",
        "subtitle_missing",
    }
)
MEDIA_TYPES = frozenset({"episode", "movie", "sports", "source"})
_SLUG_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
_SLOT_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
_OP_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
_MAX_ACTIONS = 64
_MAX_TASKS = 32
_MAX_EVENTS = 16
_MAX_WEBHOOKS = 32
_MAX_OPTIONS_PER_SLOT = 64

_LOCK = threading.RLock()
_CACHE: dict[str, dict[str, Any]] = {}


def empty_contributions() -> dict[str, Any]:
    return {
        "subtitle_actions": [],
        "media_actions": [],
        "tasks": [],
        "events": [],
        "webhooks": [],
        "selectable_options": {},
    }


def invalidate(plugin_id: str | None = None) -> None:
    with _LOCK:
        if plugin_id is None:
            _CACHE.clear()
        else:
            _CACHE.pop(str(plugin_id), None)


def _check_slug(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SLUG_RE.match(value):
        raise ValueError(f"{label} must match ^[a-z][a-z0-9_-]{{0,63}}$")
    return value


def _check_str(
    value: Any, label: str, *, max_len: int = 256, allow_empty: bool = False
) -> str:
    if not isinstance(value, str) or len(value) > max_len or "\x00" in value:
        raise ValueError(f"{label} must be a string up to {max_len} characters")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"{label} is required")
    return cleaned


def _check_str_list(
    value: Any,
    label: str,
    *,
    allowed: frozenset[str] | None = None,
    max_items: int = 64,
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise ValueError(f"{label} must be a list of at most {max_items} strings")
    out: list[str] = []
    for item in value:
        s = _check_str(item, f"{label}[]", max_len=64)
        if allowed is not None and s not in allowed:
            raise ValueError(f"{label} contains unsupported value '{s}'")
        if s not in out:
            out.append(s)
    return out


def validate_contributions(
    plugin_id: str,
    raw: Mapping[str, Any] | None,
    *,
    page: Any = None,
    skip_invalid: bool = False,
) -> dict[str, Any]:
    """Validate and normalize a plugin's ``contributions`` payload."""
    from .hooks.scheduler import validate_schedule

    if raw is None:
        return empty_contributions()
    if not isinstance(raw, Mapping):
        raise ValueError("contributions must be an object")

    result = empty_contributions()

    def _handle_list(key: str, limit: int, parser) -> list[dict[str, Any]]:
        items = raw.get(key)
        if items is None:
            return []
        if not isinstance(items, list) or len(items) > limit:
            msg = f"contributions.{key} must be a list of at most {limit} entries"
            if skip_invalid:
                logger.warning("Plugin %s: %s", plugin_id, msg)
                return []
            raise ValueError(msg)
        parsed: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(items):
            try:
                entry = parser(item, idx, seen_ids)
            except ValueError as exc:
                if skip_invalid:
                    logger.warning(
                        "Plugin %s: skipping invalid contributions.%s[%d]: %s",
                        plugin_id,
                        key,
                        idx,
                        exc,
                    )
                    continue
                raise
            parsed.append(entry)
        return parsed

    def _parse_action(
        item: Any, idx: int, seen: set[str], *, subtitle: bool
    ) -> dict[str, Any]:
        if not isinstance(item, Mapping):
            raise ValueError(f"action[{idx}] must be an object")
        aid = _check_slug(item.get("id"), f"action[{idx}].id")
        if aid in seen:
            raise ValueError(f"duplicate action id '{aid}'")
        seen.add(aid)
        label = _check_str(item.get("label"), f"action[{idx}].label", max_len=128)
        desc = _check_str(
            item.get("description") or "",
            f"action[{idx}].description",
            max_len=512,
            allow_empty=True,
        )
        op = item.get("op") or ("process" if subtitle else "run")
        if not isinstance(op, str) or not _OP_RE.match(op):
            raise ValueError(f"action[{idx}].op is invalid")
        entry: dict[str, Any] = {
            "plugin_id": plugin_id,
            "id": aid,
            "label": label,
            "description": desc,
            "op": op,
            "media_types": _check_str_list(
                item.get("media_types"),
                f"action[{idx}].media_types",
                allowed=MEDIA_TYPES,
            )
            or sorted(MEDIA_TYPES),
            "requires_existing_subtitle": bool(
                item.get("requires_existing_subtitle", subtitle)
            ),
            "group": _check_str(
                item.get("group") or ("Plugin Tools" if subtitle else "Workflows"),
                f"action[{idx}].group",
                max_len=64,
            ),
        }
        if subtitle:
            entry["supports_preview"] = bool(item.get("supports_preview", False))
            entry["formats"] = _check_str_list(
                item.get("formats"), f"action[{idx}].formats"
            )
            profiles = item.get("profiles")
            if isinstance(profiles, list):
                entry["profiles"] = [
                    {
                        "id": _check_str(p.get("id"), "profile.id", max_len=64),
                        "label": _check_str(
                            p.get("label") or p.get("id"), "profile.label", max_len=128
                        ),
                    }
                    for p in profiles[:64]
                    if isinstance(p, Mapping) and p.get("id")
                ]
            else:
                entry["profiles"] = []
        return entry

    def _parse_task(item: Any, idx: int, seen: set[str]) -> dict[str, Any]:
        if not isinstance(item, Mapping):
            raise ValueError(f"tasks[{idx}] must be an object")
        tid = _check_slug(item.get("id"), f"tasks[{idx}].id")
        if tid in seen:
            raise ValueError(f"duplicate task id '{tid}'")
        seen.add(tid)
        name = _check_str(item.get("name"), f"tasks[{idx}].name", max_len=160)
        schedule = validate_schedule(item.get("schedule"))
        return {"plugin_id": plugin_id, "id": tid, "name": name, "schedule": schedule}

    def _parse_event(item: Any, idx: int, seen: set[str]) -> dict[str, Any]:
        if isinstance(item, str):
            event_name, priority = item, 100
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
        if not isinstance(event_name, str) or event_name not in CANONICAL_EVENTS:
            raise ValueError(f"unsupported event '{event_name}'")
        if event_name in seen:
            raise ValueError(f"duplicate event subscription '{event_name}'")
        seen.add(event_name)
        return {"event": event_name, "priority": priority}

    def _parse_webhook(item: Any, idx: int, seen: set[str]) -> dict[str, Any]:
        if not isinstance(item, Mapping):
            raise ValueError(f"webhooks[{idx}] must be an object")
        hid = _check_slug(item.get("id"), f"webhooks[{idx}].id")
        if hid in seen:
            raise ValueError(f"duplicate webhook id '{hid}'")
        seen.add(hid)
        enabled = bool(item.get("enabled", False))
        require_sig = bool(item.get("require_signature", False))
        secret_field = _check_str(
            item.get("secret_field") or "webhook_secret",
            f"webhooks[{idx}].secret_field",
            max_len=64,
        )
        if require_sig:
            if page is None:
                raise ValueError(
                    f"webhook '{hid}' require_signature requires a settings page with host_only secret '{secret_field}'"
                )
            spec = page.fields.get(secret_field)
            if spec is None or not spec.secret or not spec.host_only:
                raise ValueError(
                    f"webhook '{hid}' require_signature requires '{secret_field}' to be a host_only secret field"
                )
        rate_limit = item.get("rate_limit_per_minute", 30)
        if (
            isinstance(rate_limit, bool)
            or not isinstance(rate_limit, int)
            or rate_limit < 1
            or rate_limit > 120
        ):
            raise ValueError(
                f"webhooks[{idx}].rate_limit_per_minute must be between 1 and 120"
            )
        return {
            "plugin_id": plugin_id,
            "id": hid,
            "enabled": enabled,
            "require_signature": require_sig,
            "secret_field": secret_field,
            "rate_limit_per_minute": rate_limit,
        }

    result["subtitle_actions"] = _handle_list(
        "subtitle_actions",
        _MAX_ACTIONS,
        lambda i, n, s: _parse_action(i, n, s, subtitle=True),
    )
    result["media_actions"] = _handle_list(
        "media_actions",
        _MAX_ACTIONS,
        lambda i, n, s: _parse_action(i, n, s, subtitle=False),
    )
    result["tasks"] = _handle_list("tasks", _MAX_TASKS, _parse_task)
    result["events"] = _handle_list("events", _MAX_EVENTS, _parse_event)
    result["webhooks"] = _handle_list("webhooks", _MAX_WEBHOOKS, _parse_webhook)

    raw_opts = raw.get("selectable_options")
    if raw_opts is not None:
        if not isinstance(raw_opts, Mapping):
            if not skip_invalid:
                raise ValueError("contributions.selectable_options must be an object")
        else:
            for slot, entries in raw_opts.items():
                if (
                    not isinstance(slot, str)
                    or not _SLOT_RE.match(slot)
                    or not isinstance(entries, list)
                ):
                    if not skip_invalid:
                        raise ValueError(f"invalid selectable_options slot '{slot}'")
                    continue
                slot_list: list[dict[str, str]] = []
                seen_opt: set[str] = set()
                for entry in entries[:_MAX_OPTIONS_PER_SLOT]:
                    if not isinstance(entry, Mapping):
                        continue
                    try:
                        oid = _check_slug(
                            entry.get("id"), f"selectable_options.{slot}.id"
                        )
                        label = _check_str(
                            entry.get("label") or oid,
                            f"selectable_options.{slot}.label",
                            max_len=128,
                        )
                        desc = _check_str(
                            entry.get("description") or "",
                            f"selectable_options.{slot}.description",
                            max_len=256,
                            allow_empty=True,
                        )
                    except ValueError:
                        if not skip_invalid:
                            raise
                        continue
                    if oid not in seen_opt:
                        seen_opt.add(oid)
                        slot_list.append(
                            {
                                "plugin_id": plugin_id,
                                "id": oid,
                                "label": label,
                                "description": desc,
                            }
                        )
                if slot_list:
                    result["selectable_options"][slot] = slot_list

    return result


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
