"""A stand-in for the Bazarr+ host, for plugin tests and the conformance suite.

:class:`LoopbackHost` serves the plugin on threads of the current process over
two pipes. :class:`ProcessHost` starts a real worker process the way the host
does (``python -I``, frames on the original stdin and stdout). Both are a
:class:`Host`: it answers the handshake, runs the host calls a worker makes
(backed by :func:`default_host_calls` and an in-memory :class:`FakeHostState`,
which you can override per capability), passes ``granted_capabilities`` (the
non-accounting keys of ``host_calls`` unless supplied explicitly), records
every incoming host call in ``recorded_host_calls``, exposes lifecycle hook
helpers, and collects each request's progress, result and error.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import itertools
import json
import os
import subprocess
import sys
import threading
import time

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, cast

from .._protocol import frames
from .._result import IN_DATA, WRAPPED
from ..context import ENV_HOST_CALLS, parse_host_calls_env
from ..contributions import PLUGIN_EVENT_SHORT_RE
from ..host import (
    HOST_AI_TRANSFORM,
    HOST_EGRESS,
    HOST_EVENTS,
    HOST_JOBS,
    HOST_MANAGED_SERVICE,
    HOST_MEDIA,
    HOST_PLUGINS,
    HOST_SUBTITLES,
)

HostCallHandler = Callable[[Mapping[str, Any]], "Mapping[str, Any] | None"]

_ACCOUNTING_CALLS = frozenset({"reserve", "usage", "checkpoint"})
_ALLOWED_SUBTITLE_TOOLS = frozenset({"sync", "mods", "extract", "ocr"})
_MAX_EVENT_PAYLOAD_BYTES = 32768

MediaKey = tuple[str, int, int | None]
SubtitleKey = tuple[str, int, int | None, str, bool, bool]


class HostFailure(Exception):
    """The worker did something a host would refuse, or never did what it must.

    A host call handler may raise it to answer the worker with an error ack
    of that ``code``.
    """

    def __init__(self, message: str, code: str = frames.Codes.PROTOCOL_ERROR, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


class Response:
    """What came back for one request."""

    def __init__(self, req_id: int, op: str) -> None:
        self.id = req_id
        self.op = op
        self.result: dict[str, Any] = {}
        self.data = b""
        self.error: dict[str, Any] | None = None
        self.progress: list[dict[str, Any]] = []
        self.done = threading.Event()
        self.cancel_sent_at: float | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def code(self) -> str | None:
        return None if self.error is None else self.error.get("code")

    @property
    def value(self) -> Any:
        """The method's return value, unwrapped only where the runner marked it (see ``_result``).

        An ordinary result, even one with a ``value`` or ``json_in_data`` field, comes back as it is.
        """
        if self.result.get(IN_DATA) is True:
            return json.loads(self.data.decode("utf-8"))
        if set(self.result) == {WRAPPED}:
            return self.result[WRAPPED]
        return self.result

    def wait(self, timeout: float = 10.0) -> "Response":
        if not self.done.wait(timeout):
            raise HostFailure(f"no response to {self.op} within {timeout}s", frames.Codes.TIMEOUT)
        return self


@dataclass
class FakeHostState:
    """In-memory backing store shared by the stateful handlers in :func:`default_host_calls`."""

    media: dict[MediaKey, dict[str, Any]] = field(default_factory=dict)
    instances: dict[tuple[str, str], int] = field(default_factory=dict)
    subtitles: dict[SubtitleKey, dict[str, Any]] = field(default_factory=dict)
    search_results: list[dict[str, Any]] = field(default_factory=list)
    ai_connections: list[dict[str, Any]] = field(default_factory=list)
    ai_models: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    ai_default_model: str = "fake-model"
    ai_transform_fn: Callable[[list[str], Mapping[str, Any]], Sequence[str]] | None = None
    transcribe_output: bytes = b"1\n00:00:00,000 --> 00:00:01,000\nTranscribed\n"
    translate_fn: Callable[[bytes, str, Mapping[str, Any]], bytes] | None = None
    plugins: list[dict[str, Any]] = field(default_factory=list)
    builtin_tools: list[str] = field(default_factory=lambda: ["sync", "mods", "extract"])
    regular_providers: list[str] = field(default_factory=list)
    plugin_call_handlers: dict[str | tuple[str, str], HostCallHandler] = field(default_factory=dict)
    jobs: dict[int, dict[str, Any]] = field(default_factory=dict)
    session: str = "fake-session"
    emitted_events: list[dict[str, Any]] = field(default_factory=list)
    event_subscribers: dict[str, int | list[str]] = field(default_factory=dict)
    egress_state: dict[str, Any] = field(
        default_factory=lambda: {
            "state": "disabled",
            "active_plugin_id": None,
            "mode": "disabled",
            "kill_switch": True,
            "router_bound": False,
            "proxied_count": 0,
            "bypassed_count": 0,
            "blocked_count": 0,
            "bypass_rules": [],
            "companions": [],
        }
    )
    egress_applied_routes: list[dict[str, Any]] = field(default_factory=list)
    egress_local_targets: list[dict[str, Any]] = field(default_factory=list)
    egress_probe_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    managed_service_capabilities: dict[str, Any] = field(
        default_factory=lambda: {
            "managed_containers_enabled": True,
            "docker_available": True,
            "tun_device_available": True,
            "net_admin_supported": True,
            "platform": "linux-x86_64",
            "reason": None,
        }
    )
    managed_services: dict[str, dict[str, Any]] = field(default_factory=dict)
    managed_service_logs: dict[str, list[str]] = field(default_factory=dict)
    reservations: list[dict[str, Any]] = field(default_factory=list)
    usage: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[Any] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_media(self, item: Mapping[str, Any]) -> dict[str, Any]:
        """Insert or replace a media item and return the stored copy."""
        target = item.get("target")
        key = _target_key(target)
        stored = copy.deepcopy(dict(item))
        stored["target"] = {
            "media_type": key[0],
            "id": key[1],
            "arr_instance_id": key[2],
        }
        stored.setdefault("title", f"{key[0]}-{key[1]}")
        stored.setdefault("has_file", True)
        stored.setdefault("audio_languages", [])
        stored.setdefault("subtitles", [])
        stored.setdefault("missing_subtitles", [])
        with self.lock:
            self.media[key] = stored
        return copy.deepcopy(stored)

    def add_subtitle(
        self,
        target: Mapping[str, Any],
        language: str,
        content: bytes | str,
        *,
        hi: bool = False,
        forced: bool = False,
        fmt: str = "srt",
        file_version: str = "v1",
    ) -> dict[str, Any]:
        """Insert or replace a subtitle for ``target`` and sync its media item's descriptor list."""
        media_key = _target_key(target)
        raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        lang = _norm_lang(language)
        sub_key: SubtitleKey = (media_key[0], media_key[1], media_key[2], lang, bool(hi), bool(forced))
        descriptor = {
            "language": lang,
            "hi": bool(hi),
            "forced": bool(forced),
            "embedded": False,
            "format": fmt.lstrip(".").lower() or "srt",
            "file_version": file_version,
        }
        entry = {**descriptor, "content": raw}
        with self.lock:
            self.subtitles[sub_key] = entry
            _sync_media_subtitle(self.media, media_key, descriptor)
        return dict(descriptor)


def _target_key(target: Any) -> MediaKey:
    if not isinstance(target, Mapping):
        raise HostFailure("target must be an object.", code="invalid")
    media_type = target.get("media_type")
    item_id = target.get("id")
    if not isinstance(media_type, str) or not media_type:
        raise HostFailure("target.media_type must be a non-empty string.", code="invalid")
    if isinstance(item_id, bool) or not isinstance(item_id, int):
        raise HostFailure("target.id must be an integer.", code="invalid")
    arr_id = target.get("arr_instance_id")
    if arr_id is not None and (isinstance(arr_id, bool) or not isinstance(arr_id, int)):
        raise HostFailure("target.arr_instance_id must be an integer or null.", code="invalid")
    return (media_type, item_id, arr_id)


def _norm_lang(value: Any, default: str = "en") -> str:
    text = str(value or default).strip().lower()
    return text.split(":", 1)[0] or default


def _lookup_media_key(media: Mapping[MediaKey, Any], key: MediaKey) -> MediaKey | None:
    if key in media:
        return key
    if key[2] is None:
        for candidate in media:
            if candidate[0] == key[0] and candidate[1] == key[1]:
                return candidate
    return None


def _lookup_subtitle_key(subtitles: Mapping[SubtitleKey, Any], key: SubtitleKey) -> SubtitleKey | None:
    if key in subtitles:
        return key
    if key[2] is None:
        for candidate in subtitles:
            if (candidate[0], candidate[1], candidate[3], candidate[4], candidate[5]) == (
                key[0],
                key[1],
                key[3],
                key[4],
                key[5],
            ):
                return candidate
    return None


def _sync_media_subtitle(
    media: dict[MediaKey, dict[str, Any]], media_key: MediaKey, descriptor: Mapping[str, Any]
) -> None:
    matched = _lookup_media_key(media, media_key)
    if matched is None:
        return
    subs = list(media[matched].get("subtitles") or [])
    subs = [
        item
        for item in subs
        if not (
            item.get("language") == descriptor["language"]
            and bool(item.get("hi", False)) == descriptor["hi"]
            and bool(item.get("forced", False)) == descriptor["forced"]
        )
    ]
    subs.append(dict(descriptor))
    media[matched]["subtitles"] = subs


def _decode_subtitle_bytes(params: Mapping[str, Any], *, required: bool) -> bytes:
    if isinstance(params.get("content_b64"), str):
        try:
            return base64.b64decode(params["content_b64"].encode("ascii"), validate=True)
        except (ValueError, binascii.Error, UnicodeEncodeError):
            raise HostFailure("content_b64 is not valid base64.", code="invalid") from None
    if isinstance(params.get("content"), str):
        return params["content"].encode("utf-8")
    if required:
        raise HostFailure("content or content_b64 is required.", code="invalid")
    return b""


def _encode_b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def default_host_calls(
    state: FakeHostState | None = None,
    *,
    plugin_id: str = "test_plugin",
) -> dict[str, HostCallHandler]:
    """Build stateful in-memory fake handlers for accounting and all standard ``host.*.v1`` capabilities."""
    store = state if state is not None else FakeHostState()
    hold_counter = itertools.count(1)
    sub_version_counter = itertools.count(1)
    job_counter = itertools.count(1)

    def handle_reserve(params: Mapping[str, Any]) -> dict[str, Any]:
        with store.lock:
            hold = f"hold-{next(hold_counter)}"
            store.reservations.append({"hold": hold, **dict(params)})
            return {"hold": hold}

    def handle_usage(params: Mapping[str, Any]) -> dict[str, Any]:
        with store.lock:
            store.usage.append(dict(params))
        return {}

    def handle_checkpoint(params: Mapping[str, Any]) -> dict[str, Any]:
        with store.lock:
            store.checkpoints.append(copy.deepcopy(params.get("data")))
        return {}

    def handle_media(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op == "resolve_instance":
            media_type = str(params.get("media_type") or "")
            arr_id = params.get("arr_instance_id")
            if arr_id is not None:
                return {"arr_instance_id": arr_id}
            key = params.get("arr_instance_key")
            with store.lock:
                if isinstance(key, str) and (media_type, key) in store.instances:
                    return {"arr_instance_id": store.instances[(media_type, key)]}
            return {"arr_instance_id": 1 if media_type in ("episode", "movie", "sports") else None}
        if op == "get_item":
            key = _target_key(params.get("target"))
            with store.lock:
                matched = _lookup_media_key(store.media, key)
                if matched is None:
                    raise HostFailure("Media item not found.", code="not_found")
                return {"item": copy.deepcopy(store.media[matched])}
        if op == "list_items":
            media_types = params.get("media_types")
            if media_types is not None and not isinstance(media_types, list):
                raise HostFailure("media_types must be a list.", code="invalid")
            type_set = set(media_types) if media_types else None
            raw_limit = params.get("limit", 100)
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
                raise HostFailure("limit must be a positive integer.", code="invalid")
            raw_offset = params.get("offset", 0)
            if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
                raise HostFailure("offset must be a non-negative integer.", code="invalid")
            profile_ids = params.get("profile_ids")
            pid_set = set(profile_ids) if isinstance(profile_ids, list) else None
            missing_only = bool(params.get("missing_only", False))
            with store.lock:
                items = list(store.media.values())
            filtered = [
                copy.deepcopy(item)
                for item in items
                if (type_set is None or item.get("target", {}).get("media_type") in type_set)
                and (pid_set is None or item.get("profile_id") in pid_set)
                and (not missing_only or bool(item.get("missing_subtitles")))
            ]
            return {"items": filtered[raw_offset : raw_offset + raw_limit]}
        raise HostFailure(f"Unsupported host.media.v1 operation: {op!r}", code="unsupported")

    def handle_subtitles(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        media_key = _target_key(params.get("target"))
        if op == "read":
            ref = params.get("subtitle_ref")
            if not isinstance(ref, Mapping):
                raise HostFailure("subtitle_ref must be an object.", code="invalid")
            lang = _norm_lang(ref.get("language"))
            hi = bool(ref.get("hi", False))
            forced = bool(ref.get("forced", False))
            wanted_ver = ref.get("file_version")
            sub_key: SubtitleKey = (media_key[0], media_key[1], media_key[2], lang, hi, forced)
            with store.lock:
                matched = _lookup_subtitle_key(store.subtitles, sub_key)
                if matched is None:
                    raise HostFailure("Matching subtitle was not found.", code="not_found")
                entry = store.subtitles[matched]
                if wanted_ver is not None and entry.get("file_version") != wanted_ver:
                    raise HostFailure("Subtitle file version no longer matches.", code="conflict")
                return {
                    "content_b64": _encode_b64(entry["content"]),
                    "format": entry["format"],
                    "language": entry["language"],
                    "hi": entry["hi"],
                    "forced": entry["forced"],
                    "file_version": entry["file_version"],
                }
        if op == "write":
            raw = _decode_subtitle_bytes(params, required=True)
            lang = _norm_lang(params.get("language"))
            hi = bool(params.get("hi", False))
            forced = bool(params.get("forced", False))
            fmt = str(params.get("format") or "srt").lstrip(".").lower() or "srt"
            expected_ver = params.get("expected_file_version")
            if expected_ver is not None and not isinstance(expected_ver, str):
                raise HostFailure("expected_file_version must be a string.", code="invalid")
            sub_key = (media_key[0], media_key[1], media_key[2], lang, hi, forced)
            with store.lock:
                matched = _lookup_subtitle_key(store.subtitles, sub_key)
                existing = store.subtitles[matched] if matched is not None else None
                if expected_ver is not None:
                    if existing is None or existing.get("file_version") != expected_ver:
                        raise HostFailure("Subtitle file version no longer matches.", code="conflict")
                target_key = matched if matched is not None else sub_key
                prev_ver = existing.get("file_version") if existing is not None else None
                new_ver = f"v{next(sub_version_counter)}"
                while new_ver == prev_ver:
                    new_ver = f"v{next(sub_version_counter)}"
                descriptor = {
                    "language": lang,
                    "hi": hi,
                    "forced": forced,
                    "embedded": False,
                    "format": fmt,
                    "file_version": new_ver,
                }
                store.subtitles[target_key] = {**descriptor, "content": raw}
                _sync_media_subtitle(store.media, media_key, descriptor)
            return {
                "file_version": new_ver,
                "language": lang,
                "hi": hi,
                "forced": forced,
                "format": fmt,
            }
        if op == "transcribe":
            lang = str(params.get("target_language") or "en").strip() or "en"
            return {
                "content_b64": _encode_b64(store.transcribe_output),
                "format": "srt",
                "language": lang,
            }
        if op == "translate":
            dst_lang = str(params.get("target_language") or "").strip()
            if not dst_lang:
                raise HostFailure("target_language is required.", code="invalid")
            raw = _decode_subtitle_bytes(params, required=False)
            fmt = str(params.get("format") or "srt").lstrip(".").lower() or "srt"
            out = store.translate_fn(raw, dst_lang, params) if store.translate_fn is not None else raw
            return {
                "content_b64": _encode_b64(out),
                "format": fmt,
                "language": dst_lang,
            }
        if op == "run_tool":
            tool = str(params.get("tool") or "").strip().lower()
            if tool not in _ALLOWED_SUBTITLE_TOOLS:
                raise HostFailure(f"Unsupported built-in tool '{tool}'.", code="unsupported")
            fmt = str(params.get("format") or "srt").lstrip(".").lower() or "srt"
            raw = _decode_subtitle_bytes(params, required=False)
            return {
                "content_b64": _encode_b64(raw),
                "format": "srt" if tool == "ocr" else fmt,
            }
        if op == "search":
            wanted_lang = params.get("target_language")
            wanted_providers = set(params["providers"]) if isinstance(params.get("providers"), list) else None
            with store.lock:
                candidates = list(store.search_results)
            for candidate in candidates:
                if (
                    wanted_lang
                    and candidate.get("language")
                    and _norm_lang(candidate["language"]) != _norm_lang(wanted_lang)
                ):
                    continue
                if wanted_providers is not None and candidate.get("provider") not in wanted_providers:
                    continue
                result = copy.deepcopy(candidate)
                result.setdefault("found", True)
                return result
            return {"found": False}
        raise HostFailure(f"Unsupported host.subtitles.v1 operation: {op!r}", code="unsupported")

    def handle_ai_transform(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op == "list_connections":
            with store.lock:
                return {"connections": copy.deepcopy(store.ai_connections)}
        if op == "list_models":
            conn_id = params.get("connection_id")
            if conn_id in (None, ""):
                return {"models": []}
            with store.lock:
                return {"models": copy.deepcopy(store.ai_models.get(str(conn_id), []))}
        if op == "transform_lines":
            lines = list(params.get("lines") or [])
            out_lines = list(store.ai_transform_fn(lines, params)) if store.ai_transform_fn is not None else lines
            return {
                "model": str(params.get("model_override") or store.ai_default_model),
                "partial_error": None,
                "lines": out_lines,
            }
        raise HostFailure(f"Unsupported host.ai_transform.v1 operation: {op!r}", code="unsupported")

    def handle_plugins(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op == "catalog":
            with store.lock:
                return {
                    "plugins": copy.deepcopy(store.plugins),
                    "builtin_tools": list(store.builtin_tools),
                    "regular_providers": list(store.regular_providers),
                }
        if op == "list":
            want_kind = params.get("kind")
            want_provides = params.get("provides")
            with store.lock:
                entries = copy.deepcopy(store.plugins)
            if want_kind:
                entries = [entry for entry in entries if entry.get("kind") == want_kind]
            if want_provides:
                entries = [entry for entry in entries if want_provides in (entry.get("provides") or ())]
            return {"plugins": entries}
        if op == "call":
            target_plugin = str(params.get("plugin_id") or "").strip()
            target_op = str(params.get("target_op") or "").strip()
            if not target_plugin or not target_op:
                raise HostFailure("plugin_id and target_op are required.", code="invalid")
            with store.lock:
                handler = store.plugin_call_handlers.get((target_plugin, target_op)) or store.plugin_call_handlers.get(
                    target_plugin
                )
                known = any(entry.get("id") == target_plugin for entry in store.plugins)
            if handler is not None:
                return dict(handler(params) or {})
            if known:
                return {"ok": True}
            raise HostFailure(f"Plugin '{target_plugin}' is not active.", code="not_found")
        raise HostFailure(f"Unsupported host.plugins.v1 operation: {op!r}", code="unsupported")

    def handle_jobs(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op == "enqueue":
            with store.lock:
                job_id = next(job_counter)
                req = params.get("request")
                store.jobs[job_id] = {
                    "job_id": job_id,
                    "target_op": str(params.get("target_op") or "run"),
                    "request": copy.deepcopy(dict(req)) if isinstance(req, Mapping) else {},
                    "job_name": params.get("job_name"),
                    "status": "queued",
                }
                return {"job_id": job_id, "session": store.session}
        if op == "status":
            job_id = params.get("job_id")
            if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id < 1:
                raise HostFailure("job_id must be a positive integer.", code="invalid")
            with store.lock:
                job = store.jobs.get(job_id)
                if job is None:
                    raise HostFailure(f"Job {job_id} was not found.", code="not_found")
                return {"job_id": job_id, "status": str(job["status"])}
        raise HostFailure(f"Unsupported host.jobs.v1 operation: {op!r}", code="unsupported")

    def handle_events(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op != "emit":
            raise HostFailure(f"Unsupported host.events.v1 operation: {op!r}", code="unsupported")
        short_name = params.get("event")
        if not isinstance(short_name, str) or PLUGIN_EVENT_SHORT_RE.match(short_name) is None:
            raise HostFailure(f"Invalid event name: {short_name!r}", code="invalid")
        if "payload" in params:
            raw_payload = params["payload"]
            if not isinstance(raw_payload, Mapping):
                raise HostFailure("Event payload must be a JSON object.", code="invalid")
        else:
            raw_payload = {}
        try:
            encoded = json.dumps(
                dict(raw_payload),
                allow_nan=False,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise HostFailure(
                "Event payload must be a JSON-serializable object without NaN or Infinity.",
                code="invalid",
            ) from None
        if len(encoded) > _MAX_EVENT_PAYLOAD_BYTES:
            raise HostFailure(f"Event payload exceeds {_MAX_EVENT_PAYLOAD_BYTES} bytes.", code="invalid")
        clean_payload = json.loads(encoded.decode("utf-8"))
        full_event = f"plugin.{plugin_id}.{short_name}"
        with store.lock:
            store.emitted_events.append(
                {
                    "event": full_event,
                    "short_name": short_name,
                    "source_plugin": plugin_id,
                    "payload": clean_payload,
                }
            )
            subs = store.event_subscribers.get(full_event, 0)
            if isinstance(subs, list):
                queued = sum(1 for item in subs if item != plugin_id)
            elif isinstance(subs, int) and not isinstance(subs, bool):
                queued = subs
            else:
                queued = 0
        return {"event": full_event, "queued": int(queued)}

    def handle_egress(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op == "get_state":
            with store.lock:
                return copy.deepcopy(store.egress_state)
        if op == "apply_route":
            route = params.get("route")
            if not isinstance(route, Mapping):
                raise HostFailure("route must be an object.", code="invalid")
            mode = str(route.get("mode") or "").strip()
            if mode not in ("managed_service", "external_proxy", "monitor_only", "disabled"):
                raise HostFailure(f"Unsupported egress route mode: {mode!r}", code="invalid")
            kill_switch = bool(route.get("kill_switch", True))
            next_state = "disabled" if mode == "disabled" else "active"
            with store.lock:
                store.egress_applied_routes.append(copy.deepcopy(dict(route)))
                store.egress_state["mode"] = mode
                store.egress_state["state"] = next_state
                store.egress_state["kill_switch"] = kill_switch
                store.egress_state["active_plugin_id"] = None if mode == "disabled" else plugin_id
                store.egress_state["router_bound"] = mode in ("managed_service", "external_proxy")
                if isinstance(route.get("bypass_rules"), list):
                    store.egress_state["bypass_rules"] = [str(r) for r in route["bypass_rules"]]
            return {"applied": True, "state": next_state, "mode": mode, "kill_switch": kill_switch}
        if op == "list_local_targets":
            with store.lock:
                return {"targets": copy.deepcopy(store.egress_local_targets)}
        if op == "probe_through_proxy":
            url = params.get("url")
            if not isinstance(url, str) or not url.strip():
                raise HostFailure("url must be a non-empty string.", code="invalid")
            if store.egress_probe_fn is not None:
                return dict(store.egress_probe_fn(params))
            return {
                "ok": True,
                "status_code": 200,
                "body": '{"ip":"198.51.100.42"}',
                "json": {"ip": "198.51.100.42"},
                "latency_ms": 25,
                "via": "egress_router",
            }
        raise HostFailure(f"Unsupported host.egress.v1 operation: {op!r}", code="unsupported")

    def handle_managed_service(params: Mapping[str, Any]) -> dict[str, Any]:
        op = params.get("op")
        if op == "host_capabilities":
            with store.lock:
                return copy.deepcopy(store.managed_service_capabilities)
        service_id = params.get("service_plugin_id")
        if not isinstance(service_id, str) or not service_id.strip():
            raise HostFailure("service_plugin_id must be a non-empty string.", code="invalid")
        if op == "reconcile":
            env = params.get("env")
            secret_files = params.get("secret_files")
            if env is not None and not isinstance(env, Mapping):
                raise HostFailure("env must be an object.", code="invalid")
            if secret_files is not None and not isinstance(secret_files, Mapping):
                raise HostFailure("secret_files must be an object.", code="invalid")
            start = bool(params.get("start", True))
            with store.lock:
                entry = store.managed_services.setdefault(
                    service_id,
                    {
                        "service_plugin_id": service_id,
                        "installed": True,
                        "state": "stopped",
                        "running": False,
                        "healthy": False,
                        "env": {},
                        "secret_files": {},
                    },
                )
                entry["env"] = dict(env) if env is not None else {}
                entry["secret_files"] = dict(secret_files) if secret_files is not None else {}
                entry["running"] = start
                entry["healthy"] = start
                entry["state"] = "running" if start else "stopped"
                entry.setdefault("proxy_endpoint", "http://127.0.0.1:18888")
                entry.setdefault("control_endpoint", "http://127.0.0.1:18000")
                return {
                    "ok": True,
                    "service_plugin_id": service_id,
                    "state": entry["state"],
                    "recreated": bool(params.get("force_recreate", False)),
                    "proxy_endpoint": entry["proxy_endpoint"],
                    "control_endpoint": entry["control_endpoint"],
                }
        if op == "status":
            with store.lock:
                entry = store.managed_services.get(service_id)
                if entry is None:
                    return {
                        "service_plugin_id": service_id,
                        "state": "not_installed",
                        "installed": False,
                        "running": False,
                        "healthy": False,
                    }
                return {
                    "service_plugin_id": service_id,
                    "state": str(entry.get("state", "stopped")),
                    "installed": bool(entry.get("installed", True)),
                    "running": bool(entry.get("running", False)),
                    "healthy": bool(entry.get("healthy", False)),
                    "proxy_endpoint": entry.get("proxy_endpoint"),
                    "control_endpoint": entry.get("control_endpoint"),
                }
        if op == "restart":
            with store.lock:
                entry = store.managed_services.get(service_id)
                if entry is None:
                    raise HostFailure(f"Managed service '{service_id}' is not installed.", code="not_found")
                entry["running"] = True
                entry["healthy"] = True
                entry["state"] = "running"
            return {"ok": True, "service_plugin_id": service_id, "state": "running"}
        if op == "stop":
            with store.lock:
                entry = store.managed_services.get(service_id)
                if entry is None:
                    raise HostFailure(f"Managed service '{service_id}' is not installed.", code="not_found")
                entry["running"] = False
                entry["healthy"] = False
                entry["state"] = "stopped"
                if params.get("wipe_secrets"):
                    entry["secret_files"] = {}
            return {"ok": True, "service_plugin_id": service_id, "state": "stopped"}
        if op == "logs":
            tail = params.get("tail", 200)
            if isinstance(tail, bool) or not isinstance(tail, int) or tail < 1:
                raise HostFailure("tail must be a positive integer.", code="invalid")
            with store.lock:
                lines = list(store.managed_service_logs.get(service_id, []))
            truncated = len(lines) > tail
            return {
                "service_plugin_id": service_id,
                "lines": lines[-tail:],
                "truncated": truncated,
            }
        raise HostFailure(f"Unsupported host.managed_service.v1 operation: {op!r}", code="unsupported")

    return {
        "reserve": handle_reserve,
        "usage": handle_usage,
        "checkpoint": handle_checkpoint,
        HOST_MEDIA: handle_media,
        HOST_SUBTITLES: handle_subtitles,
        HOST_AI_TRANSFORM: handle_ai_transform,
        HOST_PLUGINS: handle_plugins,
        HOST_JOBS: handle_jobs,
        HOST_EVENTS: handle_events,
        HOST_EGRESS: handle_egress,
        HOST_MANAGED_SERVICE: handle_managed_service,
    }


def _resolve_granted_capabilities(
    host_calls: Mapping[str, HostCallHandler | None],
    granted_capabilities: Iterable[str] | None,
) -> frozenset[str]:
    if granted_capabilities is not None:
        return frozenset(cap for cap in granted_capabilities if isinstance(cap, str) and cap)
    return frozenset(
        name
        for name, handler in host_calls.items()
        if handler is not None and isinstance(name, str) and name and name not in _ACCOUNTING_CALLS
    )


def _prepare_host_calls(
    state: FakeHostState | None,
    plugin_id: str,
    host_calls: Mapping[str, HostCallHandler | None] | None,
    granted_capabilities: Iterable[str] | None,
) -> tuple[FakeHostState, dict[str, HostCallHandler | None], frozenset[str]]:
    resolved_state = state if state is not None else FakeHostState()
    merged: dict[str, HostCallHandler | None] = {
        **default_host_calls(resolved_state, plugin_id=plugin_id),
        **(host_calls or {}),
    }
    return resolved_state, merged, _resolve_granted_capabilities(merged, granted_capabilities)


class Host:
    """The host end of one worker pipe."""

    def __init__(
        self,
        to_worker: BinaryIO,
        from_worker: BinaryIO,
        *,
        kind: str = "translator",
        kind_versions: Sequence[tuple[int, int]] = ((1, 0),),
        heartbeat_interval: float = 15.0,
        max_in_flight: int = 4,
        host_calls: Mapping[str, HostCallHandler | None] | None = None,
        granted_capabilities: Iterable[str] | None = None,
        state: FakeHostState | None = None,
        plugin_id: str = "test_plugin",
        _host_calls_merged: bool = False,
    ) -> None:
        self._writer = frames.FrameWriter(to_worker, sender="host")
        self._reader = frames.FrameReader(
            from_worker,
            {frames.FRAME_CONTROL: frames.HANDSHAKE_CONTROL_BYTES, frames.FRAME_DATA: frames.MAX_DATA_BYTES},
        )
        self.kind = kind
        self._kind_versions = tuple(kind_versions)
        self._heartbeat_interval = heartbeat_interval
        self._max_in_flight = max_in_flight
        if _host_calls_merged:
            self.state = state if state is not None else FakeHostState()
            self.host_calls: dict[str, HostCallHandler | None] = dict(host_calls or {})
            self.granted_capabilities = _resolve_granted_capabilities(self.host_calls, granted_capabilities)
        else:
            self.state, self.host_calls, self.granted_capabilities = _prepare_host_calls(
                state, plugin_id, host_calls, granted_capabilities
            )
        self.hello: dict[str, Any] = {}
        self.welcome: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []
        self.calls: list[tuple[float, str, dict[str, Any]]] = []
        self.recorded_host_calls: list[tuple[str, dict[str, Any]]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.blocked: list[dict[str, Any]] = []
        self.failure: BaseException | None = None
        self.bye = threading.Event()
        self.closed = threading.Event()
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._responses: dict[int, Response] = {}
        self._chunks: dict[int, list[bytes]] = {}
        self._thread = threading.Thread(target=self._read_loop, name="host-reader", daemon=True)
        self._thread.start()

    # conversation

    def wait_ready(self, timeout: float = 10.0) -> dict[str, Any]:
        if not self._ready.wait(timeout):
            raise HostFailure("the worker never said hello", frames.Codes.HANDSHAKE_FAILED)
        if self.failure is not None and not self.welcome:
            raise HostFailure(str(self.failure), frames.Codes.HANDSHAKE_FAILED)
        return self.welcome

    def submit(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        secrets: Mapping[str, Any] | None = None,
        *,
        max_result_bytes: int = frames.DEFAULT_MAX_RESULT_BYTES,
        timeout: float | None = None,
    ) -> Response:
        req_id = next(self._ids)
        response = Response(req_id, op)
        with self._lock:
            self._responses[req_id] = response
        message: dict[str, Any] = {
            "t": frames.REQ,
            "id": req_id,
            "op": op,
            "params": dict(params or {}),
            "max_result_bytes": max_result_bytes,
        }
        if timeout is not None:
            message["deadline_ms"] = int(timeout * 1000)
        if secrets:
            message["secrets"] = dict(secrets)
        self._writer.write_control(message)
        return response

    def request(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        secrets: Mapping[str, Any] | None = None,
        *,
        wait: float = 10.0,
        **kwargs: Any,
    ) -> Response:
        return self.submit(op, params, secrets, **kwargs).wait(wait)

    # lifecycle hook helpers

    def install(self, *, wait: float = 10.0, **kwargs: Any) -> Response:
        """Invoke the plugin's optional ``on_install`` lifecycle hook without secrets."""
        return self.request("on_install", wait=wait, **kwargs)

    def upgrade(self, from_version: str, *, wait: float = 10.0, **kwargs: Any) -> Response:
        """Invoke the plugin's optional ``on_upgrade`` lifecycle hook without secrets."""
        return self.request("on_upgrade", {"from_version": from_version}, wait=wait, **kwargs)

    def uninstall(self, *, wait: float = 10.0, **kwargs: Any) -> Response:
        """Invoke the plugin's optional ``on_uninstall`` lifecycle hook without secrets."""
        return self.request("on_uninstall", wait=wait, **kwargs)

    def enable(self, *, wait: float = 10.0, **kwargs: Any) -> Response:
        """Invoke the plugin's optional ``on_enable`` lifecycle hook without secrets."""
        return self.request("on_enable", wait=wait, **kwargs)

    def disable(self, *, wait: float = 10.0, **kwargs: Any) -> Response:
        """Invoke the plugin's optional ``on_disable`` lifecycle hook without secrets."""
        return self.request("on_disable", wait=wait, **kwargs)

    def cancel(self, response: Response, reason: str = "cancelled") -> None:
        response.cancel_sent_at = time.monotonic()
        self._writer.write_control({"t": frames.CANCEL, "id": response.id, "reason": reason})

    def send(self, message: Mapping[str, Any]) -> None:
        self._writer.write_control(message)

    def shutdown(self, grace_ms: int = 2000) -> None:
        try:
            self._writer.write_control({"t": frames.SHUTDOWN, "grace_ms": grace_ms})
        except (OSError, ValueError):
            pass

    # reading

    def _read_loop(self) -> None:
        try:
            while True:
                frame = self._reader.read_frame()
                if frame is None:
                    break
                ftype, body = frame
                if ftype == frames.FRAME_DATA:
                    op_id, chunk = frames.split_data(body)
                    with self._lock:
                        self._chunks.setdefault(op_id, []).append(chunk)
                else:
                    self._on_message(frames.decode_control(body, "worker"))
        except (frames.FrameError, OSError, ValueError) as error:
            self.failure = error
        finally:
            self.closed.set()
            self._ready.set()
            with self._lock:
                pending = list(self._responses.values())
                self._responses.clear()
            for response in pending:
                if response.error is None:
                    response.error = frames.error_object(
                        frames.Codes.WORKER_EXITED, str(self.failure or "the worker closed the pipe")
                    )
                response.done.set()

    def _on_message(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        kind = message["t"]
        if kind == frames.HELLO:
            self._on_hello(message)
        elif kind == frames.HB:
            self.heartbeats.append(message)
        elif kind == frames.PROGRESS:
            with self._lock:
                response = self._responses.get(message["id"])
            if response is not None:
                response.progress.append(message)
        elif kind == frames.SANDBOX_BLOCKED:
            self.blocked.append(message)
        elif kind == frames.CALL:
            threading.Thread(target=self._answer_call, args=(message,), daemon=True).start()
        elif kind == frames.RES:
            self._on_result(message)
        elif kind == frames.BYE:
            self.bye.set()

    def _on_hello(self, hello: dict[str, Any]) -> None:
        self.hello = hello
        protocol = frames.negotiate_protocol(hello["protocols"])
        kind = frames.negotiate_kind(hello["kinds"], self.kind, self._kind_versions)
        if protocol is None or kind is None:
            self._writer.write_control(
                {"t": frames.REJECT, "code": frames.Codes.VERSION_MISMATCH, "message": "no common protocol or kind"}
            )
            self.failure = HostFailure("version mismatch", frames.Codes.VERSION_MISMATCH)
            self._ready.set()
            return
        self.welcome = {
            "t": frames.WELCOME,
            "protocol": {"major": protocol[0], "minor": protocol[1]},
            "kind": kind,
            "limits": {
                "heartbeat_interval_ms": int(self._heartbeat_interval * 1000),
                "max_in_flight": self._max_in_flight,
                "max_result_bytes": frames.DEFAULT_MAX_RESULT_BYTES,
            },
            "session": f"test-{os.getpid()}",
        }
        self._writer.write_control(self.welcome)
        self._reader.caps[frames.FRAME_CONTROL] = frames.MAX_CONTROL_BYTES
        self._ready.set()

    def _answer_call(self, message: dict[str, Any]) -> None:
        name = str(message["name"])
        params = message["params"]
        params_dict = dict(params) if isinstance(params, Mapping) else params
        recorded_payload = copy.deepcopy(params_dict) if isinstance(params_dict, dict) else params_dict
        with self._lock:
            self.calls.append((time.monotonic(), name, params_dict))
            self.recorded_host_calls.append((name, recorded_payload))
        handler = self.host_calls.get(name)
        if handler is None:
            ack = {
                "t": frames.ACK,
                "cid": message["cid"],
                "ok": False,
                "error": frames.error_object(frames.Codes.UNKNOWN_CALL, f"no host call named {name}"),
            }
        else:
            try:
                ack = {"t": frames.ACK, "cid": message["cid"], "ok": True, "result": dict(handler(params) or {})}
            except HostFailure as failure:
                ack = {
                    "t": frames.ACK,
                    "cid": message["cid"],
                    "ok": False,
                    "error": frames.error_object(failure.code, failure.message, retryable=failure.retryable),
                }
        try:
            self._writer.write_control(ack)
        except (OSError, ValueError):
            pass

    def _on_result(self, message: dict[str, Any]) -> None:
        with self._lock:
            response = self._responses.pop(message["id"], None)
            chunks = self._chunks.pop(message["id"], [])
        if response is None:
            return
        if message["ok"]:
            data = b"".join(chunks)
            if message.get("bytes") is not None and message["bytes"] != len(data):
                response.error = frames.error_object(frames.Codes.PROTOCOL_ERROR, "byte count mismatch")
            elif message.get("sha256") is not None and message["sha256"] != hashlib.sha256(data).hexdigest():
                response.error = frames.error_object(frames.Codes.PROTOCOL_ERROR, "checksum mismatch")
            response.result = message.get("result") or {}
            response.data = data
        else:
            response.error = message["error"]
        response.done.set()


class LoopbackHost(Host):
    """Serves the plugin on threads of this process. No file descriptor of the process changes."""

    def __init__(
        self,
        plugin_class: type,
        *,
        kind: str | None = None,
        heartbeat_interval: float = 15.0,
        max_in_flight: int = 4,
        host_calls: Mapping[str, HostCallHandler | None] | None = None,
        granted_capabilities: Iterable[str] | None = None,
        state: FakeHostState | None = None,
        plugin_id: str = "test_plugin",
        kind_versions: Sequence[tuple[int, int]] = ((1, 0),),
        wait_grace: float = 2.0,
    ) -> None:
        from ..runner import PluginWorker, build_plugin

        resolved_state, merged_calls, resolved_granted = _prepare_host_calls(
            state, plugin_id, host_calls, granted_capabilities
        )
        to_worker_r, to_worker_w = os.pipe()
        from_worker_r, from_worker_w = os.pipe()
        # Unbuffered: a reader thread may be blocked in a read when a file is closed, and a
        # buffered file would make the close wait for it.
        self._files = [
            os.fdopen(to_worker_r, "rb", buffering=0),
            os.fdopen(to_worker_w, "wb", buffering=0),
            os.fdopen(from_worker_r, "rb", buffering=0),
            os.fdopen(from_worker_w, "wb", buffering=0),
        ]
        plugin, spec = build_plugin(plugin_class)
        self.worker = PluginWorker(
            plugin,
            spec,
            stdin=self._files[0],
            stdout=self._files[3],
            redirect_stdout=False,
            wait_grace=wait_grace,
            granted_capabilities=resolved_granted,
        )
        self.exit_code: int | None = None
        self._worker_thread = threading.Thread(target=self._run, name="loopback-worker", daemon=True)
        self._worker_thread.start()
        super().__init__(
            self._files[1],
            self._files[2],
            kind=spec.wire_kind if kind is None else kind,
            heartbeat_interval=heartbeat_interval,
            max_in_flight=max_in_flight,
            host_calls=merged_calls,
            granted_capabilities=resolved_granted,
            state=resolved_state,
            plugin_id=plugin_id,
            kind_versions=kind_versions,
            _host_calls_merged=True,
        )

    def _run(self) -> None:
        self.exit_code = self.worker.run()

    def close(self, timeout: float = 5.0) -> int | None:
        self.shutdown()
        # The host's write end first: it gives the worker's reader thread its end of input.
        self._close_file(1)
        self._worker_thread.join(timeout)
        self._close_file(3)
        self._thread.join(timeout)
        self._close_file(0)
        self._close_file(2)
        return self.exit_code

    def _close_file(self, index: int) -> None:
        try:
            self._files[index].close()
        except OSError:
            pass

    def __enter__(self) -> "LoopbackHost":
        self.wait_ready()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class ProcessHost(Host):
    """Starts a worker process as the host does and talks to it over its stdin and stdout."""

    def __init__(
        self,
        entry: str,
        *,
        paths: Sequence[str | os.PathLike[str]] = (),
        python: str | None = None,
        sdk_root: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        host_calls: Mapping[str, HostCallHandler | None] | None = None,
        granted_capabilities: Iterable[str] | None = None,
        state: FakeHostState | None = None,
        plugin_id: str = "test_plugin",
        **host_options: Any,
    ) -> None:
        resolved_state, merged_calls, resolved_granted = _prepare_host_calls(
            state, plugin_id, host_calls, granted_capabilities
        )
        proc_env = dict(env) if env is not None else {"PATH": os.environ.get("PATH", "")}
        if granted_capabilities is None and ENV_HOST_CALLS in proc_env:
            resolved_granted = parse_host_calls_env(proc_env[ENV_HOST_CALLS])
        else:
            proc_env[ENV_HOST_CALLS] = json.dumps(sorted(resolved_granted))
        bootstrap = Path(__file__).resolve().parent.parent / "_bootstrap.py"
        if sdk_root is not None:
            bootstrap = Path(sdk_root) / "bazarr_plugin_sdk" / "_bootstrap.py"
        argv = [python or sys.executable, "-I", str(bootstrap), "--entry", entry]
        for path in paths:
            argv += ["--path", os.fspath(path)]
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=proc_env,
            cwd=cwd,
        )
        assert self.process.stdin is not None and self.process.stdout is not None and self.process.stderr is not None
        self.stderr_text = ""
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()
        super().__init__(
            cast(BinaryIO, self.process.stdin),
            cast(BinaryIO, self.process.stdout),
            host_calls=merged_calls,
            granted_capabilities=resolved_granted,
            state=resolved_state,
            plugin_id=plugin_id,
            _host_calls_merged=True,
            **host_options,
        )

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        lines: list[str] = []
        for line in iter(self.process.stderr.readline, b""):
            lines.append(line.decode("utf-8", "replace"))
            self.stderr_text = "".join(lines)

    def close(self, timeout: float = 5.0) -> int:
        self.shutdown()
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except OSError:
            pass
        try:
            code = self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            code = self.process.wait()
        self._stderr_thread.join(2)
        return code

    def __enter__(self) -> "ProcessHost":
        self.wait_ready()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = [
    "FakeHostState",
    "Host",
    "HostCallHandler",
    "HostFailure",
    "LoopbackHost",
    "ProcessHost",
    "Response",
    "default_host_calls",
]
