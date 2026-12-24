# coding=utf-8
"""Universal asynchronous internal event bus for subscribed plugins.

Keeps ``app.event_handler.event_stream()`` strictly for Socket.IO UI updates.
``emit_plugin_event`` is a best-effort no-op when no active plugin subscribes
to ``event_type`` and never raises into callers. Filtering, deduplication,
cooldowns, and burst capping stay inside each subscribing plugin.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from typing import Any, Mapping, Sequence

from .. import contributions, plugin_host
from ..runtime.errors import HostCallError
from ..traits import is_installation_active_and_enabled, provider_traits

logger = logging.getLogger(__name__)

EVENT_TIMEOUT_SECONDS = 1800.0
DEFAULT_MEDIA_IMPORTED_BATCH_SIZE = 50
MAX_PENDING_EVENTS_PER_PLUGIN = 32
MAX_PENDING_EVENTS_GLOBAL = 256

_PENDING_EVENTS_LOCK = threading.Lock()
_PENDING_EVENTS_BY_PLUGIN: dict[str, set[str]] = {}
_PENDING_EVENTS_GLOBAL: set[str] = set()
_UNSET = object()


def _release_pending_event(source_plugin: str, event_id: str | None) -> None:
    if not event_id:
        return
    with _PENDING_EVENTS_LOCK:
        _PENDING_EVENTS_GLOBAL.discard(event_id)
        bucket = _PENDING_EVENTS_BY_PLUGIN.get(source_plugin)
        if bucket is not None:
            bucket.discard(event_id)
            if not bucket:
                _PENDING_EVENTS_BY_PLUGIN.pop(source_plugin, None)


def serialize_file_version(version: Sequence[Any] | None) -> str | None:
    if version is None or len(version) != 5:
        return None
    return ":".join(str(int(part)) for part in version)


def _call_subscriber(
    plugin_id: str,
    event_payload: dict[str, Any],
    *,
    job_id: int | None,
    version_tracker: dict[str, str | None] | None = None,
) -> bool:
    """Invoke one plugin's ``on_event``. Returns False if cancelled."""
    from app.jobs_queue import JobCancelled, jobs_queue
    from .. import host_ops

    row = plugin_host.installation(plugin_id)
    if not is_installation_active_and_enabled(plugin_id, row):
        return True
    try:
        ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
    except Exception:
        logger.debug(
            "Skipping event delivery to unavailable plugin %s", plugin_id, exc_info=True
        )
        return True

    manifest = row.get("manifest") if isinstance(row, Mapping) else {}
    perms = manifest.get("permissions") if isinstance(manifest, Mapping) else ()
    allow_network = isinstance(perms, list) and "network" in perms
    call_secrets = (
        plugin_host._secrets_for(ctx, cfg, secrets)
        if ctx is not None and getattr(ctx, "page", _UNSET) is not None
        else None
    )

    delivery_event = dict(event_payload)
    raw_sub_payload = delivery_event.get("payload")
    sub_payload = (
        dict(raw_sub_payload) if isinstance(raw_sub_payload, Mapping) else None
    )
    if sub_payload is not None:
        sub_payload.pop("video_path", None)
        sub_payload.pop("subtitle_path", None)
        delivery_event["payload"] = sub_payload

    mw_video_path: str | None = None
    mw_extra_reads: list[str] = []
    allow_media_write = False
    if (
        sub_payload is not None
        and isinstance(sub_payload.get("target"), Mapping)
        and not host_ops.subtitle_writes_blocked()
        and plugin_host.manifest_has_permission(manifest, "media_write")
    ):
        try:
            rt = host_ops.resolve_media_target(sub_payload["target"])
        except HostCallError:
            rt = None
        if rt is not None:
            host_subtitle_path = (
                version_tracker.get("subtitle_path") or version_tracker.get("path")
                if isinstance(version_tracker, Mapping)
                else None
            )
            mw_video_path, mw_sub_path, mw_extra_reads = (
                host_ops._resolve_media_write_paths(
                    rt,
                    host_subtitle_path=host_subtitle_path,
                    subtitle_ref=sub_payload.get("subtitle"),
                )
            )
            if mw_video_path is not None:
                allow_media_write = True
                sub_payload["video_path"] = mw_video_path
                if mw_sub_path is not None:
                    sub_payload["subtitle_path"] = mw_sub_path

    def _is_cancelled() -> bool:
        if job_id is None:
            return False
        try:
            jobs_queue.raise_if_cancelled(job_id)
        except JobCancelled:
            return True
        return False

    try:
        with host_ops.host_version_tracker(version_tracker):
            plugin_host.call_plugin(
                plugin_id,
                "on_event",
                {"event": delivery_event, "config": cfg},
                secrets=call_secrets or None,
                timeout=EVENT_TIMEOUT_SECONDS,
                video_path=mw_video_path,
                heavy=True,
                network=allow_network,
                job_id=job_id,
                cancel_check=_is_cancelled,
                allow_video_path_from_params=False,
                allow_media_write=allow_media_write,
                extra_read_files=mw_extra_reads,
            )
    except plugin_host.PluginHostError as exc:
        if exc.code == "cancelled":
            return False
        logger.warning(
            "Plugin %s failed handling event %s: %s",
            plugin_id,
            event_payload.get("type") or event_payload.get("event"),
            exc.message,
        )
    except JobCancelled:
        return False
    except Exception:
        logger.warning(
            "Plugin %s raised while handling event %s",
            plugin_id,
            event_payload.get("type") or event_payload.get("event"),
            exc_info=True,
        )
    return True


def _deliver_event_job(
    event_type: str,
    payload: dict[str, Any],
    plugin_ids: list[str],
    job_id: int | None = None,
) -> None:
    from app.jobs_queue import JobCancelled

    event_obj = {"type": event_type, "payload": payload}
    for plugin_id in plugin_ids:
        if not _call_subscriber(plugin_id, event_obj, job_id=job_id):
            raise JobCancelled("Cancelled", job_id=job_id)


def _deliver_event_batch_job(
    event_type: str,
    payloads: list[dict[str, Any]],
    plugin_ids: list[str],
    job_id: int | None = None,
) -> None:
    from app.jobs_queue import JobCancelled

    for payload in payloads:
        event_obj = {"type": event_type, "payload": payload}
        for plugin_id in plugin_ids:
            if not _call_subscriber(plugin_id, event_obj, job_id=job_id):
                raise JobCancelled("Cancelled", job_id=job_id)


def _deliver_custom_event_job(
    event_name: str,
    source_plugin: str,
    payload: dict[str, Any],
    plugin_ids: list[str],
    ancestors: Sequence[str] = (),
    call_stack: Sequence[str] = (),
    depth: int = 1,
    event_id: str | None = None,
    no_subtitle_write: bool = False,
    job_id: int | None = None,
) -> None:
    from app.jobs_queue import JobCancelled
    from .. import host_ops

    try:
        raw_ancestors = ancestors if ancestors else call_stack
        restored: list[str] = []
        for item in raw_ancestors:
            if isinstance(item, str) and item and item not in restored:
                restored.append(item)
        if source_plugin and source_plugin not in restored:
            restored.append(source_plugin)
        target_depth = (
            max(1, depth)
            if isinstance(depth, int) and not isinstance(depth, bool)
            else 1
        )
        event_obj: dict[str, Any] = {
            "event": event_name,
            "type": event_name,
            "source_plugin": source_plugin,
            "payload": payload,
        }
        if event_id:
            event_obj["event_id"] = event_id
        depth_token = host_ops._EVENT_DEPTH.set(target_depth)
        ancestors_token = host_ops._EVENT_ANCESTORS.set(tuple(restored))
        no_write_token = host_ops._NO_SUBTITLE_WRITE.set(
            bool(no_subtitle_write or host_ops._NO_SUBTITLE_WRITE.get())
        )
        try:
            for plugin_id in plugin_ids:
                if not _call_subscriber(plugin_id, event_obj, job_id=job_id):
                    raise JobCancelled("Cancelled", job_id=job_id)
        finally:
            host_ops._NO_SUBTITLE_WRITE.reset(no_write_token)
            host_ops._EVENT_ANCESTORS.reset(ancestors_token)
            host_ops._EVENT_DEPTH.reset(depth_token)
    finally:
        _release_pending_event(source_plugin, event_id)


def _deliver_post_download_job(
    events: list[str],
    payload: dict[str, Any],
    plugin_ids: list[str],
    subtitle_path: str | None = None,
    job_id: int | None = None,
) -> None:
    from app.jobs_queue import JobCancelled
    from subtitles.tools.subsync_engines import regular_subtitle_version

    tracker: dict[str, str | None] = {
        "file_version": payload.get("file_version"),
        "path": os.path.realpath(subtitle_path) if subtitle_path else None,
        "subtitle_path": subtitle_path,
    }
    current_payload = dict(payload)
    for plugin_id in plugin_ids:
        expected = tracker.get("file_version")
        if subtitle_path and expected is not None:
            actual = serialize_file_version(regular_subtitle_version(subtitle_path))
            if actual != expected:
                logger.info(
                    "Stopping post-download plugin chain before %s: subtitle changed externally",
                    plugin_id,
                )
                break
        current_payload["file_version"] = expected
        event_obj = {
            "type": events[-1],
            "events": list(events),
            "payload": dict(current_payload),
        }
        if not _call_subscriber(
            plugin_id, event_obj, job_id=job_id, version_tracker=tracker
        ):
            raise JobCancelled("Cancelled", job_id=job_id)


def _prepare_event_payload(
    event_type: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Normalize a canonical event payload, returning None when the item should be skipped."""
    clean_payload = dict(payload)
    video_path = clean_payload.pop("video_path", None)
    clean_payload.pop("subtitle_path", None)
    if "attempted_transcriber_keys" in clean_payload:
        raw_keys = clean_payload.pop("attempted_transcriber_keys") or ()
        langs = sorted(
            {
                str(k[1]).lower()
                for k in raw_keys
                if isinstance(k, (tuple, list)) and len(k) >= 2 and k[1]
            }
        )
        clean_payload["attempted_transcriber_languages"] = langs
    if video_path:
        from subtitles.tools.subsync_engines import subtitle_source_version
        from .. import host_ops

        if not os.path.isfile(str(video_path)) and event_type == "media_imported":
            return None
        if clean_payload.get("source_version") is None:
            clean_payload["source_version"] = serialize_file_version(
                subtitle_source_version(str(video_path))
            )
        if (
            clean_payload.get("target") is None
            and clean_payload.get("id") is None
            and clean_payload.get("media_type")
        ):
            resolved = host_ops.resolve_target_by_path(
                str(clean_payload["media_type"]),
                str(video_path),
                clean_payload.get("arr_instance_id"),
            )
            if resolved is not None:
                clean_payload["target"] = resolved
                clean_payload["id"] = resolved["id"]
                clean_payload["arr_instance_id"] = resolved["arr_instance_id"]
    if (
        clean_payload.get("target") is None
        and clean_payload.get("id") is not None
        and clean_payload.get("media_type")
    ):
        mtype = str(clean_payload["media_type"])
        clean_payload["target"] = {
            "media_type": "episode" if mtype == "series" else mtype,
            "id": clean_payload["id"],
            "arr_instance_id": clean_payload.get("arr_instance_id"),
        }
    return clean_payload


def emit_plugin_event(event_type: str, payload: Mapping[str, Any]) -> bool:
    """Enqueue an async event notification if any active plugin subscribes."""
    try:
        if event_type not in contributions.CANONICAL_EVENTS:
            return False
        if event_type == "subtitle_missing":
            from .. import host_ops

            if host_ops.active_call_depth() > 0 or host_ops.event_depth() > 0:
                return False
        subs = contributions.list_subscribers(event_type)
        if not subs:
            return False
        plugin_ids = [pid for _, pid, _ in subs]
        clean_payload = _prepare_event_payload(event_type, payload)
        if clean_payload is None:
            return False
        from app.jobs_queue import jobs_queue

        jobs_queue.feed_jobs_pending_queue(
            job_name=f"Plugin event: {event_type}",
            module="provider_hub.hooks.events",
            func="_deliver_event_job",
            kwargs={
                "event_type": event_type,
                "payload": clean_payload,
                "plugin_ids": plugin_ids,
            },
            is_progress=False,
        )
        return True
    except Exception:
        logger.debug("Could not emit plugin event %s", event_type, exc_info=True)
        return False


def enqueue_media_imported_batch(
    items: Sequence[Mapping[str, Any]],
    *,
    chunk_size: int = DEFAULT_MEDIA_IMPORTED_BATCH_SIZE,
) -> int:
    """Enqueue ``media_imported`` notifications in chunked jobs preserving per-item delivery.

    Returns the number of queued batch jobs.
    """
    try:
        if not items:
            return 0
        size = (
            chunk_size
            if isinstance(chunk_size, int)
            and not isinstance(chunk_size, bool)
            and chunk_size > 0
            else DEFAULT_MEDIA_IMPORTED_BATCH_SIZE
        )
        subs = contributions.list_subscribers("media_imported")
        if not subs:
            return 0
        plugin_ids = [pid for _, pid, _ in subs]
        prepared: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                logger.warning(
                    "Skipping non-mapping media_imported item at index %d", idx
                )
                continue
            try:
                clean = _prepare_event_payload("media_imported", item)
            except Exception:
                logger.warning(
                    "Skipping malformed media_imported item at index %d",
                    idx,
                    exc_info=True,
                )
                continue
            if clean is not None:
                prepared.append(clean)
        if not prepared:
            return 0
        from app.jobs_queue import jobs_queue

        queued_jobs = 0
        for offset in range(0, len(prepared), size):
            chunk = prepared[offset : offset + size]
            try:
                raw_jid = jobs_queue.feed_jobs_pending_queue(
                    job_name=f"Plugin event: media_imported ({len(chunk)} items)",
                    module="provider_hub.hooks.events",
                    func="_deliver_event_batch_job",
                    kwargs={
                        "event_type": "media_imported",
                        "payloads": chunk,
                        "plugin_ids": plugin_ids,
                    },
                    is_progress=False,
                )
            except Exception:
                logger.warning(
                    "Could not enqueue media_imported batch chunk at offset %d (%d items)",
                    offset,
                    len(chunk),
                    exc_info=True,
                )
                continue
            if isinstance(raw_jid, int) and not isinstance(raw_jid, bool):
                queued_jobs += 1
        return queued_jobs
    except Exception:
        logger.debug("Could not enqueue media_imported batch", exc_info=True)
        return 0


def emit_custom_plugin_event(
    event_name: str,
    payload: Mapping[str, Any],
    *,
    caller_id: str,
    depth: int = 1,
    no_subtitle_write: bool | None = None,
) -> dict[str, int]:
    """Enqueue an async custom plugin event for matching active subscribers."""
    try:
        from .. import host_ops

        if not isinstance(caller_id, str) or not caller_id:
            return {"queued": 0, "dropped": 0}
        if not isinstance(
            event_name, str
        ) or not contributions.CUSTOM_EVENT_RE.fullmatch(event_name):
            return {"queued": 0, "dropped": 0}
        if not event_name.startswith(f"plugin.{caller_id}."):
            return {"queued": 0, "dropped": 0}
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            return {"queued": 0, "dropped": 0}
        if depth > host_ops.MAX_EVENT_DEPTH:
            return {"queued": 0, "dropped": 0}
        active_depth = host_ops.event_depth()
        if active_depth >= host_ops.MAX_EVENT_DEPTH:
            return {"queued": 0, "dropped": 0}
        active_ancestors = host_ops.event_ancestors()
        next_ancestors = (
            active_ancestors
            if caller_id in active_ancestors
            else (*active_ancestors, caller_id)
        )
        ancestors = set(next_ancestors)
        subs = contributions.list_subscribers(event_name)
        if not subs:
            return {"queued": 0, "dropped": 0}
        plugin_ids = [
            pid
            for _prio, pid, _kind in subs
            if pid != caller_id and pid not in ancestors
        ]
        if not plugin_ids:
            return {"queued": 0, "dropped": 0}

        event_id = uuid.uuid4().hex
        released_event = threading.Event()

        def _discard_pending(owner: str = caller_id, eid: str = event_id) -> None:
            with _PENDING_EVENTS_LOCK:
                if released_event.is_set():
                    return
                released_event.set()
                _PENDING_EVENTS_GLOBAL.discard(eid)
                b = _PENDING_EVENTS_BY_PLUGIN.get(owner)
                if b is not None:
                    b.discard(eid)
                    if not b:
                        _PENDING_EVENTS_BY_PLUGIN.pop(owner, None)

        with _PENDING_EVENTS_LOCK:
            if len(_PENDING_EVENTS_GLOBAL) >= MAX_PENDING_EVENTS_GLOBAL:
                raise HostCallError(
                    "rate_limited", "Too many pending plugin events globally."
                )
            bucket = _PENDING_EVENTS_BY_PLUGIN.get(caller_id)
            if bucket is not None and len(bucket) >= MAX_PENDING_EVENTS_PER_PLUGIN:
                raise HostCallError(
                    "rate_limited", "Too many pending events for this plugin."
                )
            _PENDING_EVENTS_GLOBAL.add(event_id)
            _PENDING_EVENTS_BY_PLUGIN.setdefault(caller_id, set()).add(event_id)

        from app.jobs_queue import jobs_queue

        blocked_writes = bool(no_subtitle_write) or host_ops.subtitle_writes_blocked()
        job_kwargs: dict[str, Any] = {
            "event_id": event_id,
            "event_name": event_name,
            "source_plugin": caller_id,
            "payload": dict(payload),
            "plugin_ids": plugin_ids,
            "ancestors": list(next_ancestors),
            "depth": max(depth, active_depth + 1),
        }
        if blocked_writes:
            job_kwargs["no_subtitle_write"] = True

        try:
            raw_jid = jobs_queue.feed_jobs_pending_queue(
                job_name=f"Plugin event: {event_name}",
                module="provider_hub.hooks.events",
                func="_deliver_custom_event_job",
                kwargs=job_kwargs,
                is_progress=False,
                on_terminal=_discard_pending,
            )
        except Exception:
            _discard_pending()
            raise
        jid: int | None = (
            raw_jid
            if isinstance(raw_jid, int) and not isinstance(raw_jid, bool)
            else None
        )
        if jid is None:
            _discard_pending()
            return {"queued": 0, "dropped": len(plugin_ids)}
        return {"queued": len(plugin_ids), "dropped": 0}
    except HostCallError:
        raise
    except Exception:
        logger.debug("Could not emit custom plugin event %s", event_name, exc_info=True)
        return {"queued": 0, "dropped": 0}


def enqueue_post_download_events(
    *,
    media_type: str,
    item_id: int | None,
    subtitle_path: str | None,
    language: str,
    hi: bool,
    forced: bool,
    provider: str | None,
    percent_score: float | None,
    is_upgrade: bool,
    is_manual: bool,
    profile_id: int | None,
    arr_instance_id: int | None,
    expected_file_version: Sequence[Any] | str | None = None,
    source_version: str | None = None,
) -> bool:
    """Queue one sequential async job running all matching post-download subscribers."""
    try:
        events = (
            ["subtitle_downloaded", "subtitle_upgraded"]
            if is_upgrade
            else ["subtitle_downloaded"]
        )
        merged: dict[str, tuple[int, str]] = {}
        for ev in events:
            for prio, pid, kind in contributions.list_subscribers(ev):
                if pid not in merged or prio < merged[pid][0]:
                    merged[pid] = (prio, kind)
        if not merged:
            return False
        traits = provider_traits(provider or "")
        provider_name = str(provider or "").strip()
        provider_requires: frozenset[str] = frozenset()
        installations: Mapping[str, Any] = {}
        if provider_name:
            from ..capabilities import required_provided_capabilities

            installations = plugin_host.load_installations()
            provider_row = installations.get(provider_name)
            provider_manifest = (
                provider_row.get("manifest")
                if isinstance(provider_row, Mapping)
                else None
            )
            provider_requires = required_provided_capabilities(provider_manifest)

        def _is_producing_plugin(pid: str) -> bool:
            if provider_name and pid == provider_name:
                return True
            if not provider_requires:
                return False
            sub_row = installations.get(pid)
            sub_manifest = (
                sub_row.get("manifest") if isinstance(sub_row, Mapping) else None
            )
            if not isinstance(sub_manifest, Mapping):
                return False
            provides = sub_manifest.get("provides")
            return isinstance(provides, (list, tuple)) and any(
                isinstance(item, str) and item in provider_requires for item in provides
            )

        ordered = sorted(merged.items(), key=lambda kv: (kv[1][0], kv[0]))
        plugin_ids = [pid for pid, _ in ordered if not _is_producing_plugin(pid)]
        if not plugin_ids:
            return False

        normalized_media = "episode" if media_type == "series" else media_type
        file_ver = (
            expected_file_version
            if isinstance(expected_file_version, str)
            else serialize_file_version(expected_file_version)
        )
        if file_ver is None and subtitle_path:
            from subtitles.tools.subsync_engines import regular_subtitle_version

            file_ver = serialize_file_version(regular_subtitle_version(subtitle_path))
        if profile_id is None and item_id is not None:
            try:
                from .. import host_ops

                rt = host_ops.resolve_media_target(
                    {
                        "media_type": normalized_media,
                        "id": item_id,
                        "arr_instance_id": arr_instance_id,
                    }
                )
                profile_id = rt.profile_id
            except Exception:
                pass

        payload: dict[str, Any] = {
            "target": {
                "media_type": normalized_media,
                "id": item_id,
                "arr_instance_id": arr_instance_id,
            },
            "subtitle": {
                "language": str(language or "").split(":", 1)[0],
                "hi": bool(hi),
                "forced": bool(forced),
            },
            "provider": str(provider or ""),
            "provider_traits": {
                "generated_subtitle": traits.generated_subtitle,
                "skip_auto_translate": traits.skip_auto_translate,
                # Legacy schema-1 compatibility trait; remove when schema-1 host_workflow support ends.
                "host_workflow": traits.host_workflow,
            },
            "percent_score": percent_score,
            "is_upgrade": bool(is_upgrade),
            "is_manual": bool(is_manual),
            "profile_id": profile_id,
            "file_version": file_ver,
            "source_version": source_version,
        }
        filename = (
            os.path.basename(subtitle_path)
            if subtitle_path
            else f"{normalized_media}:{item_id}"
        )
        from app.jobs_queue import jobs_queue

        jobs_queue.feed_jobs_pending_queue(
            job_name=f"Post-download plugin actions for {filename}",
            module="provider_hub.hooks.events",
            func="_deliver_post_download_job",
            kwargs={
                "events": events,
                "payload": payload,
                "plugin_ids": plugin_ids,
                "subtitle_path": subtitle_path,
            },
            is_progress=True,
        )
        return True
    except Exception:
        logger.debug("Could not enqueue post-download plugin events", exc_info=True)
        return False
