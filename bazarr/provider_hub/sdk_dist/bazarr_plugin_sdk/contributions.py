"""Canonical validation and normalization for plugin ``contributions()`` and task schedules.

Matches APScheduler 3.x 5-field crontab semantics (Monday=0 through Sunday=6)
and enforces a date-independent 15-minute minimum cadence across a full 28-year
Gregorian cycle, including midnight wraps. Standard library only.
"""

from __future__ import annotations

import datetime
import re

from collections.abc import Callable, Collection, Mapping
from typing import Any

CANONICAL_EVENTS = frozenset(
    {
        "subtitle_downloaded",
        "subtitle_upgraded",
        "media_imported",
        "subtitle_missing",
    }
)
MEDIA_TYPES = frozenset({"episode", "movie", "sports", "source"})
MIN_INTERVAL_MINUTES = 15
MAX_INTERVAL_DAYS = 365
MAX_ACTIONS = 64
MAX_TASKS = 32
MAX_EVENTS = 16
MAX_WEBHOOKS = 32
MAX_OPTIONS_PER_SLOT = 64

_GREGORIAN_CYCLE_YEARS = 28
_SLUG_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
_SLOT_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
RESERVED_OPTION_SLOTS = frozenset({"constructor", "__proto__", "prototype"})
_OP_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
PLUGIN_EVENT_RE = re.compile(r"\Aplugin\.[a-z][a-z0-9_-]{0,63}\.[a-z][a-z0-9_.-]{0,63}\Z")
PLUGIN_EVENT_SHORT_RE = re.compile(r"\A[a-z][a-z0-9_.-]{0,63}\Z")
_MONTH_NAMES = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
# APScheduler 3.x CronTrigger.from_crontab uses Monday=0..Sunday=6 and rejects 7.
_DOW_NAMES = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


def is_valid_event_name(event_name: Any) -> bool:
    """Return True for a canonical core event or a valid ``plugin.<id>.<event>`` subscription."""
    return isinstance(event_name, str) and (
        event_name in CANONICAL_EVENTS or PLUGIN_EVENT_RE.match(event_name) is not None
    )


def empty_contributions() -> dict[str, Any]:
    """Return an empty normalized contributions dictionary."""
    return {
        "subtitle_actions": [],
        "media_actions": [],
        "tasks": [],
        "events": [],
        "webhooks": [],
        "selectable_options": {},
    }


def _parse_cron_atom(token: str, low: int, high: int, names: Mapping[str, int] | None) -> tuple[int, bool]:
    cleaned = token.strip().lower()
    if names and cleaned in names:
        return names[cleaned], True
    if not (cleaned.isascii() and cleaned.isdigit()):
        raise ValueError(f"invalid cron value {token!r}")
    num = int(cleaned)
    if not (low <= num <= high):
        raise ValueError(f"cron value {num} out of range {low}..{high}")
    return num, False


def _expand_cron_field(
    field: str,
    low: int,
    high: int,
    *,
    names: Mapping[str, int] | None = None,
) -> list[int]:
    values: set[int] = set()
    for part in field.split(","):
        if not part:
            raise ValueError("empty cron list item")
        has_step = "/" in part
        step = 1
        base = part
        if has_step:
            pieces = part.split("/")
            if len(pieces) != 2 or not (pieces[1].isascii() and pieces[1].isdigit()):
                raise ValueError(f"invalid cron step in {part!r}")
            step = int(pieces[1])
            if step <= 0:
                raise ValueError(f"cron step must be positive in {part!r}")
            base = pieces[0]
        if base == "*":
            start, end = low, high
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2:
                raise ValueError(f"invalid cron range in {part!r}")
            start, start_named = _parse_cron_atom(bounds[0], low, high, names)
            end, end_named = _parse_cron_atom(bounds[1], low, high, names)
            if start_named != end_named:
                raise ValueError(f"cron range cannot mix names and numbers in {part!r}")
            if start_named and has_step:
                raise ValueError(f"named cron range does not accept a step in {part!r}")
            if start > end:
                raise ValueError(f"cron range start exceeds end in {part!r}")
        else:
            start, start_named = _parse_cron_atom(base, low, high, names)
            if start_named and has_step:
                raise ValueError(f"named cron value does not accept a step in {part!r}")
            end = high if has_step else start
        if has_step and step > (end - start):
            raise ValueError(f"cron step {step} exceeds range in {part!r}")
        for val in range(start, end + 1, step):
            values.add(val)
    if not values:
        raise ValueError(f"cron field {field!r} matches no values")
    return sorted(values)


def validate_cron_expression(expression: str) -> str:
    """Validate a 5-field APScheduler 3.x crontab string and enforce the 15-minute minimum gap."""
    if not isinstance(expression, str):
        raise ValueError("cron expression must be a non-empty 5-field crontab string")
    expr = expression.strip()
    if not expr or len(expr) > 256 or "\x00" in expr:
        raise ValueError("cron expression must be a non-empty 5-field crontab string")
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("cron expression must have exactly 5 whitespace-separated fields")
    minutes = _expand_cron_field(fields[0], 0, 59)
    hours = _expand_cron_field(fields[1], 0, 23)
    doms = set(_expand_cron_field(fields[2], 1, 31))
    months = set(_expand_cron_field(fields[3], 1, 12, names=_MONTH_NAMES))
    dows = set(_expand_cron_field(fields[4], 0, 6, names=_DOW_NAMES))

    # Reject impossible calendar combinations like Feb 31.
    has_valid_date = False
    cur = datetime.date(2024, 1, 1)
    end_leap = datetime.date(2024, 12, 31)
    one_day = datetime.timedelta(days=1)
    while cur <= end_leap:
        if cur.month in months and cur.day in doms:
            has_valid_date = True
            break
        cur += one_day
    if not has_valid_date:
        raise ValueError(f"cron expression '{expr}' never matches any calendar date")

    for prev_m, next_m in zip(minutes, minutes[1:]):
        if next_m - prev_m < MIN_INTERVAL_MINUTES:
            raise ValueError(f"cron expression '{expr}' fires more often than every {MIN_INTERVAL_MINUTES} minutes")

    if minutes[0] + 60 - minutes[-1] < MIN_INTERVAL_MINUTES:
        for prev_h, next_h in zip(hours, hours[1:]):
            if next_h - prev_h == 1:
                raise ValueError(
                    f"cron expression '{expr}' fires more often than every {MIN_INTERVAL_MINUTES} minutes "
                    f"across hour boundary {prev_h:02d}->{next_h:02d}"
                )
        if 23 in hours and 0 in hours:
            start_year = datetime.date.today().year
            day = datetime.date(start_year, 1, 1)
            end = datetime.date(start_year + _GREGORIAN_CYCLE_YEARS, 1, 1) + one_day
            prev_matched = False
            while day <= end:
                # APScheduler 3.x day_of_week matches Python weekday(): Monday=0..Sunday=6.
                matched = day.month in months and day.day in doms and day.weekday() in dows
                if matched and prev_matched:
                    raise ValueError(
                        f"cron expression '{expr}' fires more often than every {MIN_INTERVAL_MINUTES} minutes "
                        "across midnight"
                    )
                prev_matched = matched
                day += one_day
    return expr


def validate_schedule(schedule: Any) -> dict[str, Any]:
    """Validate and normalize a plugin task schedule (``manual``, ``interval``, or ``cron``)."""
    if not isinstance(schedule, Mapping):
        raise ValueError("task schedule must be an object")
    kind = schedule.get("type")
    if kind == "manual":
        return {"type": "manual"}
    if kind == "interval":
        units = {k: schedule[k] for k in ("minutes", "hours", "days") if schedule.get(k) is not None}
        if len(units) != 1:
            raise ValueError("interval schedule must set exactly one of minutes, hours, or days")
        unit, raw_val = next(iter(units.items()))
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val <= 0:
            raise ValueError(f"interval.{unit} must be a positive integer")
        try:
            delta = datetime.timedelta(**{unit: raw_val})
        except OverflowError:
            raise ValueError(f"interval must be at most {MAX_INTERVAL_DAYS} days") from None
        if delta < datetime.timedelta(minutes=MIN_INTERVAL_MINUTES):
            raise ValueError(f"interval must be at least {MIN_INTERVAL_MINUTES} minutes")
        if delta > datetime.timedelta(days=MAX_INTERVAL_DAYS):
            raise ValueError(f"interval must be at most {MAX_INTERVAL_DAYS} days")
        return {"type": "interval", unit: raw_val}
    if kind == "cron":
        expr = schedule.get("expression")
        if not isinstance(expr, str):
            raise ValueError("cron schedule requires an expression string")
        return {"type": "cron", "expression": validate_cron_expression(expr)}
    raise ValueError("schedule.type must be 'manual', 'interval', or 'cron'")


def _check_slug(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SLUG_RE.match(value):
        raise ValueError(f"{label} must match ^[a-z][a-z0-9_-]{{0,63}}$")
    return value


def _check_str(value: Any, label: str, *, max_len: int = 256, allow_empty: bool = False) -> str:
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
        cleaned = _check_str(item, f"{label}[]", max_len=64)
        if allowed is not None and cleaned not in allowed:
            raise ValueError(f"{label} contains unsupported value '{cleaned}'")
        if cleaned not in out:
            out.append(cleaned)
    return out


def validate_contributions(
    plugin_id: str,
    raw: Any,
    *,
    host_only_secret_fields: Collection[str] | None = None,
    skip_invalid: bool = False,
    on_warning: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Validate and normalize a plugin's ``contributions`` payload.

    When ``host_only_secret_fields`` is provided (including an empty collection
    for a plugin with no settings page), every webhook with
    ``require_signature=True`` must reference a field in that collection. When
    ``host_only_secret_fields`` is ``None``, only the manifest cross-check is
    skipped while ``secret_field`` shape is still validated.
    """
    if raw is None:
        return empty_contributions()
    if not isinstance(raw, Mapping):
        raise ValueError("contributions must be an object")

    def _warn(msg: str) -> None:
        if on_warning is not None:
            on_warning(msg)

    result = empty_contributions()

    def _handle_list(
        key: str, limit: int, parser: Callable[[Any, int, set[str]], dict[str, Any]]
    ) -> list[dict[str, Any]]:
        items = raw.get(key)
        if items is None:
            return []
        if not isinstance(items, list) or len(items) > limit:
            msg = f"contributions.{key} must be a list of at most {limit} entries"
            if skip_invalid:
                _warn(msg)
                return []
            raise ValueError(msg)
        parsed: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(items):
            try:
                entry = parser(item, idx, seen_ids)
            except ValueError as exc:
                if skip_invalid:
                    _warn(f"skipping invalid contributions.{key}[{idx}]: {exc}")
                    continue
                raise
            parsed.append(entry)
        return parsed

    def _parse_action(item: Any, idx: int, seen: set[str], *, subtitle: bool) -> dict[str, Any]:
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
            "requires_existing_subtitle": bool(item.get("requires_existing_subtitle", subtitle)),
            "group": _check_str(
                item.get("group") or ("Plugin Tools" if subtitle else "Workflows"),
                f"action[{idx}].group",
                max_len=64,
            ),
        }
        if subtitle:
            entry["supports_preview"] = bool(item.get("supports_preview", False))
            entry["formats"] = _check_str_list(item.get("formats"), f"action[{idx}].formats")
            profiles = item.get("profiles")
            if isinstance(profiles, list):
                entry["profiles"] = [
                    {
                        "id": _check_str(p.get("id"), "profile.id", max_len=64),
                        "label": _check_str(p.get("label") or p.get("id"), "profile.label", max_len=128),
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
            event_name: Any = item
            priority = 100
        elif isinstance(item, Mapping):
            event_name = item.get("event")
            raw_prio = item.get("priority", 100)
            if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or raw_prio < -1000 or raw_prio > 10000:
                raise ValueError(f"events[{idx}].priority must be an integer between -1000 and 10000")
            priority = raw_prio
        else:
            raise ValueError(f"events[{idx}] must be a string or object")
        if not is_valid_event_name(event_name):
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
        if require_sig and host_only_secret_fields is not None and secret_field not in host_only_secret_fields:
            raise ValueError(
                f"webhook '{hid}' require_signature requires '{secret_field}' to be a host_only secret field"
            )
        rate_limit = item.get("rate_limit_per_minute", 30)
        if isinstance(rate_limit, bool) or not isinstance(rate_limit, int) or rate_limit < 1 or rate_limit > 120:
            raise ValueError(f"webhooks[{idx}].rate_limit_per_minute must be between 1 and 120")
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
        MAX_ACTIONS,
        lambda i, n, s: _parse_action(i, n, s, subtitle=True),
    )
    result["media_actions"] = _handle_list(
        "media_actions",
        MAX_ACTIONS,
        lambda i, n, s: _parse_action(i, n, s, subtitle=False),
    )
    result["tasks"] = _handle_list("tasks", MAX_TASKS, _parse_task)
    result["events"] = _handle_list("events", MAX_EVENTS, _parse_event)
    result["webhooks"] = _handle_list("webhooks", MAX_WEBHOOKS, _parse_webhook)

    raw_opts = raw.get("selectable_options")
    if raw_opts is not None:
        if not isinstance(raw_opts, Mapping):
            msg = "contributions.selectable_options must be an object"
            if not skip_invalid:
                raise ValueError(msg)
            _warn(msg)
        else:
            for slot, entries in raw_opts.items():
                if (
                    not isinstance(slot, str)
                    or not _SLOT_RE.match(slot)
                    or slot in RESERVED_OPTION_SLOTS
                    or not isinstance(entries, list)
                ):
                    msg = f"invalid selectable_options slot '{slot}'"
                    if not skip_invalid:
                        raise ValueError(msg)
                    _warn(msg)
                    continue
                slot_list: list[dict[str, str]] = []
                seen_opt: set[str] = set()
                for entry in entries[:MAX_OPTIONS_PER_SLOT]:
                    if not isinstance(entry, Mapping):
                        msg = f"selectable_options.{slot} entries must be objects"
                        if not skip_invalid:
                            raise ValueError(msg)
                        _warn(msg)
                        continue
                    try:
                        oid = _check_slug(entry.get("id"), f"selectable_options.{slot}.id")
                        label = _check_str(entry.get("label") or oid, f"selectable_options.{slot}.label", max_len=128)
                        desc = _check_str(
                            entry.get("description") or "",
                            f"selectable_options.{slot}.description",
                            max_len=256,
                            allow_empty=True,
                        )
                    except ValueError as exc:
                        if not skip_invalid:
                            raise
                        _warn(f"skipping invalid selectable_options.{slot} entry: {exc}")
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

    raw_slots = raw.get("option_slots")
    if raw_slots is not None:
        if not isinstance(raw_slots, Mapping):
            msg = "contributions.option_slots must be an object"
            if not skip_invalid:
                raise ValueError(msg)
            _warn(msg)
        else:
            parsed_slots: dict[str, dict[str, str]] = {}

            def _clean_slot_text(value: Any, max_len: int, field: str) -> str | None:
                if value is None:
                    return None
                try:
                    return _check_str(value, field, max_len=max_len, allow_empty=True)
                except ValueError as exc:
                    if not skip_invalid:
                        raise
                    _warn(f"skipping invalid contributions.{field}: {exc}")
                    return None

            for slot, entry in raw_slots.items():
                if (
                    not isinstance(slot, str)
                    or not _SLOT_RE.match(slot)
                    or slot in RESERVED_OPTION_SLOTS
                    or not isinstance(entry, Mapping)
                ):
                    msg = f"invalid option_slots entry '{slot}'"
                    if not skip_invalid:
                        raise ValueError(msg)
                    _warn(msg)
                    continue
                label = _clean_slot_text(entry.get("label"), 128, f"option_slots.{slot}.label")
                desc = _clean_slot_text(entry.get("description"), 256, f"option_slots.{slot}.description")
                slot_info: dict[str, str] = {}
                if label:
                    slot_info["label"] = label
                if desc:
                    slot_info["description"] = desc
                if slot_info:
                    parsed_slots[slot] = slot_info
            if parsed_slots:
                result["option_slots"] = parsed_slots

    return result


__all__ = [
    "CANONICAL_EVENTS",
    "MAX_ACTIONS",
    "MAX_EVENTS",
    "MAX_INTERVAL_DAYS",
    "MAX_OPTIONS_PER_SLOT",
    "MAX_TASKS",
    "MAX_WEBHOOKS",
    "MEDIA_TYPES",
    "MIN_INTERVAL_MINUTES",
    "PLUGIN_EVENT_RE",
    "PLUGIN_EVENT_SHORT_RE",
    "RESERVED_OPTION_SLOTS",
    "empty_contributions",
    "is_valid_event_name",
    "validate_contributions",
    "validate_cron_expression",
    "validate_schedule",
]
