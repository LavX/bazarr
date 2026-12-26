# coding=utf-8
"""Tests for host.events.v1 custom plugin events and schema-2 SDK subtitle providers."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from subliminal.exceptions import AuthenticationError, ServiceUnavailable
from subliminal.video import Episode, Movie
from subliminal_patch.core import (
    ProviderCallInterruptedError,
    ProviderExcludedWhileQueuedError,
)
from subliminal_patch.exceptions import TooManyRequests
from subzero.language import Language

from plugin_platform_helpers import (
    bundle_digest,
    provider_manifest_v1,
    provider_manifest_v2,
    sha256_hex,
)


def _sdk_provider_manifest(
    plugin_id: str = "sdk_subs",
    *,
    payloads: dict[str, bytes] | None = None,
    use_runtime_entry: bool = False,
    omit_config_schema: bool = True,
    omit_supported_media: bool = True,
    languages: list[str] | None = None,
    permissions: list[str] | None = None,
    **overrides,
) -> dict:
    if payloads is None:
        payloads = {"provider.py": b"class SdkSubs:\n    pass\n"}
    manifest: dict = {
        "schema_version": 2,
        "id": plugin_id,
        "name": "SDK Subs",
        "version": "0.1.0",
        "kind": "subtitle_provider",
        "kind_api": "bazarr.subtitle_provider.v1",
        "platforms": ["any"],
        "python_tags": ["py3"],
        "runtime": {"artifact": "python", "process": "worker"},
        "files": {path: sha256_hex(content) for path, content in payloads.items()},
        "bundle_sha256": bundle_digest(payloads),
        "source": {"type": "local"},
        "dependencies": {"requirements": []},
    }
    if use_runtime_entry:
        manifest["runtime"]["entry"] = "provider:SdkSubs"
    else:
        manifest["entry_module"] = "provider"
        manifest["entry_class"] = "SdkSubs"
    if not omit_config_schema:
        manifest["config_schema"] = {
            "type": "object",
            "properties": {
                "api_key": {"type": "string"},
                "region": {"type": "string"},
            },
        }
        manifest["secret_fields"] = ["api_key"]
    if not omit_supported_media:
        manifest["supported_media"] = ["movie"]
    if languages is not None:
        manifest["languages"] = languages
    if permissions is not None:
        manifest["permissions"] = permissions
    manifest.update(overrides)
    return manifest


class TestHostEventsCapability:
    def test_host_events_declared_resolved_and_wired(self, monkeypatch):
        from provider_hub import capabilities, host_ops
        from provider_hub.runtime.errors import HostCallError

        assert capabilities.HOST_EVENTS == "host.events.v1"
        assert (
            capabilities.CAPABILITIES[capabilities.HOST_EVENTS]
            == capabilities.DELIVERY_CALL
        )

        inst = {
            "provider_id": "emitter_a",
            "trusted": False,
            "manifest": {"requires": [capabilities.HOST_EVENTS]},
        }
        assert capabilities._eligible(capabilities.HOST_EVENTS, inst) is True
        binding = capabilities.resolve(capabilities.HOST_EVENTS, inst)
        assert (binding.source, binding.ready) == (capabilities.SOURCE_HOST, True)

        undeclared = {"provider_id": "emitter_a", "trusted": True, "manifest": {}}
        assert capabilities._eligible(capabilities.HOST_EVENTS, undeclared) is False
        assert capabilities.resolve(capabilities.HOST_EVENTS, undeclared).ready is False

        seen: list[dict] = []
        active = {"ok": True}
        monkeypatch.setattr(capabilities, "live_active", lambda pid: active["ok"])
        monkeypatch.setattr(
            host_ops,
            "host_events_call",
            lambda payload, timeout, cancelled, *, allowed=None, caller_id="plugin": (
                seen.append(
                    {"payload": payload, "caller_id": caller_id, "allowed": allowed()}
                )
                or (
                    {"event": "plugin.emitter_a.done", "queued": 1}
                    if allowed()
                    else (_ for _ in ()).throw(HostCallError("denied", "disabled"))
                )
            ),
        )
        handlers = capabilities.host_call_handlers(inst)
        assert capabilities.HOST_EVENTS in handlers
        res = handlers[capabilities.HOST_EVENTS](
            {"op": "emit", "event": "done", "payload": {}}, 10.0, threading.Event()
        )
        assert res == {"event": "plugin.emitter_a.done", "queued": 1}
        assert seen[-1]["caller_id"] == "emitter_a"
        assert seen[-1]["allowed"] is True

        active["ok"] = False
        with pytest.raises(HostCallError) as exc_info:
            handlers[capabilities.HOST_EVENTS](
                {"op": "emit", "event": "done", "payload": {}}, 10.0, threading.Event()
            )
        assert exc_info.value.code == "denied"


class TestHostEventsValidationAndDispatch:
    def test_host_events_call_validation_and_utf8_cap(self, monkeypatch):
        from provider_hub import host_ops
        from provider_hub.hooks import events
        from provider_hub.runtime.errors import HostCallError

        emitted: list[tuple[str, dict, str, int]] = []
        monkeypatch.setattr(
            events,
            "emit_custom_plugin_event",
            lambda ev, payload, *, caller_id, depth=1, no_subtitle_write=None: (
                emitted.append((ev, dict(payload), caller_id, depth)) or 2
            ),
        )

        # Guards: denied, cancelled, timeout
        with pytest.raises(HostCallError) as e_denied:
            host_ops.host_events_call(
                {"op": "emit", "event": "ok"}, 5.0, allowed=lambda: False
            )
        assert e_denied.value.code == "denied"

        cancel = threading.Event()
        cancel.set()
        with pytest.raises(HostCallError) as e_cancel:
            host_ops.host_events_call({"op": "emit", "event": "ok"}, 5.0, cancel)
        assert e_cancel.value.code == "cancelled"

        with pytest.raises(HostCallError) as e_timeout:
            host_ops.host_events_call({"op": "emit", "event": "ok"}, 0.0)
        assert e_timeout.value.code == "timeout"

        with pytest.raises(HostCallError) as e_op:
            host_ops.host_events_call({"op": "list", "event": "ok"}, 5.0)
        assert e_op.value.code == "unsupported"

        for bad_caller in ("", "Bad", "a.b", "a/b", "a\n"):
            with pytest.raises(HostCallError) as e_caller:
                host_ops.host_events_call(
                    {"op": "emit", "event": "ok"}, 5.0, caller_id=bad_caller
                )
            assert e_caller.value.code == "denied"

        for bad_event in (
            None,
            123,
            "",
            "Upper",
            "1start",
            "_under",
            "has space",
            "a/b",
            "ok\n",
            "a" * 65,
        ):
            with pytest.raises(HostCallError) as e_name:
                host_ops.host_events_call(
                    {"op": "emit", "event": bad_event}, 5.0, caller_id="alpha"
                )
            assert e_name.value.code == "invalid"

        for bad_payload in (
            None,
            [],
            "text",
            42,
            {"x": float("nan")},
            {"x": float("inf")},
            {"x": float("-inf")},
            {"x": object()},
            {"x": "\ud800"},
        ):
            with pytest.raises(HostCallError) as e_pay:
                host_ops.host_events_call(
                    {"op": "emit", "event": "ok", "payload": bad_payload},
                    5.0,
                    caller_id="alpha",
                )
            assert e_pay.value.code == "invalid"

        # Omitted payload defaults to {}
        res = host_ops.host_events_call(
            {"op": "emit", "event": "sync.done-1_a"}, 5.0, caller_id="alpha"
        )
        assert res == {"event": "plugin.alpha.sync.done-1_a", "queued": 2}
        assert emitted[-1] == ("plugin.alpha.sync.done-1_a", {}, "alpha", 1)

        # Exact 32768 UTF-8 byte boundary with multi-byte character (2 bytes each)
        overhead = len(b'{"k":""}')
        exact_pairs = (host_ops.MAX_EVENT_PAYLOAD_BYTES - overhead) // 2
        exact_payload = {"k": "\u00e9" * exact_pairs}
        assert (
            len(
                json.dumps(
                    exact_payload, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            )
            == host_ops.MAX_EVENT_PAYLOAD_BYTES
        )
        ok_res = host_ops.host_events_call(
            {"op": "emit", "event": "boundary", "payload": exact_payload},
            5.0,
            caller_id="alpha",
        )
        assert ok_res["queued"] == 2

        over_payload = {"k": "\u00e9" * exact_pairs + "x"}
        with pytest.raises(HostCallError) as e_big:
            host_ops.host_events_call(
                {"op": "emit", "event": "boundary", "payload": over_payload},
                5.0,
                caller_id="alpha",
            )
        assert e_big.value.code == "invalid"

        # Depth cap uses _EVENT_DEPTH (not _ACTIVE_CALL_STACK)
        token = host_ops._EVENT_DEPTH.set(host_ops.MAX_EVENT_DEPTH)
        try:
            with pytest.raises(HostCallError) as e_depth:
                host_ops.host_events_call(
                    {"op": "emit", "event": "deep"}, 5.0, caller_id="alpha"
                )
            assert e_depth.value.code == "denied"
        finally:
            host_ops._EVENT_DEPTH.reset(token)

        # Dropped count is forwarded only when non-zero
        monkeypatch.setattr(
            events,
            "emit_custom_plugin_event",
            lambda ev, payload, *, caller_id, depth=1, no_subtitle_write=None: {
                "queued": 0,
                "dropped": 2,
            },
        )
        drop_res = host_ops.host_events_call(
            {"op": "emit", "event": "dropped"}, 5.0, caller_id="alpha"
        )
        assert drop_res == {
            "event": "plugin.alpha.dropped",
            "queued": 0,
            "dropped": 2,
        }

    def test_contributions_accept_core_and_custom_events(self, monkeypatch):
        from provider_hub import contributions, plugin_host

        valid = contributions.validate_contributions(
            "listener",
            {
                "events": [
                    "subtitle_downloaded",
                    {"event": "plugin.alpha-1.job_done.v1", "priority": 10},
                ]
            },
        )
        assert valid["events"] == [
            {"event": "subtitle_downloaded", "priority": 100},
            {"event": "plugin.alpha-1.job_done.v1", "priority": 10},
        ]

        for bad in (
            "unknown_event",
            "plugin.Bad.ok",
            "plugin..ok",
            "plugin.a.",
            "plugin.a.ok\n",
            "plugin.a.b/c",
            "other.a.ok",
        ):
            with pytest.raises(ValueError):
                contributions.validate_contributions("listener", {"events": [bad]})

        with pytest.raises(ValueError, match="duplicate"):
            contributions.validate_contributions(
                "listener", {"events": ["plugin.a.x", "plugin.a.x"]}
            )

        with pytest.raises(ValueError, match="priority"):
            contributions.validate_contributions(
                "listener", {"events": [{"event": "plugin.a.x", "priority": True}]}
            )

        skipped = contributions.validate_contributions(
            "listener",
            {"events": ["plugin.Bad.x", "plugin.a.ok", "subtitle_missing"]},
            skip_invalid=True,
        )
        assert [e["event"] for e in skipped["events"]] == [
            "plugin.a.ok",
            "subtitle_missing",
        ]

        installations = {
            "active_lo": {"kind": "extension", "state": "active", "enabled": True},
            "active_hi": {"kind": "extension", "state": "active", "enabled": True},
            "disabled": {"kind": "extension", "state": "active", "enabled": False},
        }
        monkeypatch.setattr(plugin_host, "load_installations", lambda: installations)
        monkeypatch.setattr(
            contributions,
            "is_installation_active_and_enabled",
            lambda pid, row: bool(row and row.get("enabled")),
        )
        monkeypatch.setattr(
            contributions,
            "get_plugin_contributions",
            lambda pid: {
                "active_lo": {"events": [{"event": "plugin.a.ok", "priority": 50}]},
                "active_hi": {"events": [{"event": "plugin.a.ok", "priority": 10}]},
                "disabled": {"events": [{"event": "plugin.a.ok", "priority": 1}]},
            }[pid],
        )
        assert contributions.list_subscribers("plugin.a.ok") == [
            (10, "active_hi", "extension"),
            (50, "active_lo", "extension"),
        ]
        assert contributions.list_subscribers("plugin.Bad.ok") == []

        contributions.invalidate()
        try:
            with contributions._LOCK:
                contributions._CACHE["active_hi"] = {
                    "events": [{"event": "plugin.a.ok", "priority": 10}]
                }
            assert contributions.has_cached_subscribers("plugin.a.ok") is True
            assert contributions.has_cached_subscribers("plugin.a.nope") is False
            assert contributions.has_cached_subscribers("plugin.Bad.ok") is False
        finally:
            contributions.invalidate()

    def test_custom_event_self_loop_cycle_and_async_depth_cap(self, monkeypatch):
        from provider_hub import contributions, host_ops, plugin_host
        from provider_hub.hooks import events
        from provider_hub.runtime.errors import HostCallError

        with events._PENDING_EVENTS_LOCK:
            events._PENDING_EVENTS_BY_PLUGIN.clear()
            events._PENDING_EVENTS_GLOBAL.clear()

        queued: list[dict] = []
        monkeypatch.setattr(
            "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
            lambda **kw: queued.append(kw) or len(queued),
        )

        # Rejects core event, spoofing, and excessive depth
        assert events.emit_custom_plugin_event(
            "subtitle_downloaded", {}, caller_id="a", depth=1
        ) == {"queued": 0, "dropped": 0}
        assert events.emit_custom_plugin_event(
            "plugin.b.x", {}, caller_id="a", depth=1
        ) == {"queued": 0, "dropped": 0}
        assert events.emit_custom_plugin_event(
            "plugin.a.x", {}, caller_id="a", depth=host_ops.MAX_EVENT_DEPTH + 1
        ) == {"queued": 0, "dropped": 0}

        subscribers_by_event = {
            "plugin.a.one": [
                (10, "a", "extension"),
                (20, "b", "extension"),
            ],
            "plugin.b.two": [
                (10, "a", "extension"),
                (20, "c", "extension"),
            ],
            "plugin.c.three": [(10, "d", "extension")],
        }
        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: list(subscribers_by_event.get(ev, ())),
        )
        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: {
                "provider_id": pid,
                "kind": "post_processor" if pid == "sync_helper" else "extension",
                "state": "active",
                "enabled": True,
                "manifest": {"permissions": []},
            },
        )
        monkeypatch.setattr(
            events, "is_installation_active_and_enabled", lambda pid, row: True
        )
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, row: True
        )
        monkeypatch.setattr(
            plugin_host, "optional_context_config", lambda pid: (None, {}, {})
        )

        delivered: list[tuple[str, dict, int, tuple[str, ...], tuple[str, ...]]] = []
        c_error: list[str] = []
        c_sync_ok: list[bool] = []

        def fake_call_plugin(pid, op, params, **kwargs):
            if op == "describe" and pid == "sync_helper":
                return {"ok": True}
            assert op == "on_event"
            delivered.append(
                (
                    pid,
                    params["event"],
                    host_ops._EVENT_DEPTH.get(),
                    host_ops._EVENT_ANCESTORS.get(),
                    host_ops._ACTIVE_CALL_STACK.get(),
                )
            )
            if pid == "b":
                hop2 = host_ops.host_events_call(
                    {"op": "emit", "event": "two", "payload": {"n": 2}},
                    5.0,
                    caller_id="b",
                )
                # 'a' is skipped by cycle guard; only 'c' is queued
                assert hop2 == {"event": "plugin.b.two", "queued": 1}
            elif pid == "c":
                # Even on event hop 2, bounded sync host.plugins.v1 call still succeeds.
                sync_res = host_ops.host_plugins_call(
                    {
                        "op": "call",
                        "plugin_id": "sync_helper",
                        "target_op": "describe",
                    },
                    5.0,
                    caller_id="c",
                )
                c_sync_ok.append(sync_res == {"ok": True})
                try:
                    host_ops.host_events_call(
                        {"op": "emit", "event": "three", "payload": {"n": 3}},
                        5.0,
                        caller_id="c",
                    )
                except HostCallError as exc:
                    c_error.append(exc.code)
            return {"handled": True}

        monkeypatch.setattr(plugin_host, "call_plugin", fake_call_plugin)

        hop1 = host_ops.host_events_call(
            {"op": "emit", "event": "one", "payload": {"n": 1}}, 5.0, caller_id="a"
        )
        # 'a' is skipped (no self-loop); only 'b' is queued
        assert hop1 == {"event": "plugin.a.one", "queued": 1}
        assert len(queued) == 1
        assert queued[0]["func"] == "_deliver_custom_event_job"
        assert queued[0]["kwargs"]["plugin_ids"] == ["b"]
        assert queued[0]["kwargs"]["depth"] == 1
        assert queued[0]["kwargs"]["ancestors"] == ["a"]
        hop1_event_id = queued[0]["kwargs"]["event_id"]
        assert isinstance(hop1_event_id, str) and len(hop1_event_id) == 32

        # Simulate async execution of hop 1 on a clean worker thread
        assert host_ops._EVENT_DEPTH.get() == 0
        assert host_ops._ACTIVE_CALL_STACK.get() == ()
        events._deliver_custom_event_job(**queued[0]["kwargs"])
        assert host_ops._EVENT_DEPTH.get() == 0
        assert host_ops._EVENT_ANCESTORS.get() == ()
        assert host_ops._ACTIVE_CALL_STACK.get() == ()
        assert delivered[0] == (
            "b",
            {
                "event": "plugin.a.one",
                "type": "plugin.a.one",
                "source_plugin": "a",
                "payload": {"n": 1},
                "event_id": hop1_event_id,
            },
            1,
            ("a",),
            (),
        )
        assert len(queued) == 2
        assert queued[1]["kwargs"]["plugin_ids"] == ["c"]
        assert queued[1]["kwargs"]["depth"] == 2
        assert queued[1]["kwargs"]["ancestors"] == ["a", "b"]

        # Simulate async execution of hop 2; c can call sync plugin op, but cannot emit hop 3
        events._deliver_custom_event_job(**queued[1]["kwargs"])
        assert host_ops._EVENT_DEPTH.get() == 0
        assert host_ops._EVENT_ANCESTORS.get() == ()
        assert delivered[1][0] == "c"
        assert delivered[1][2] == 2
        assert delivered[1][3] == ("a", "b")
        assert delivered[1][4] == ()
        assert c_sync_ok == [True]
        assert c_error == ["denied"]
        assert len(queued) == 2

        # Direct emit with depth=2 restores _EVENT_DEPTH=2 without polluting _ACTIVE_CALL_STACK
        queued.clear()
        events.emit_custom_plugin_event("plugin.a.one", {}, caller_id="a", depth=2)
        assert len(queued) == 1
        assert queued[0]["kwargs"]["depth"] == 2
        seen_depth: list[tuple[int, int]] = []
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *_a, **_kw: (
                seen_depth.append(
                    (
                        host_ops._EVENT_DEPTH.get(),
                        len(host_ops._ACTIVE_CALL_STACK.get()),
                    )
                )
                or {"handled": True}
            ),
        )
        events._deliver_custom_event_job(**queued[0]["kwargs"])
        assert seen_depth == [(2, 0)]

        with events._PENDING_EVENTS_LOCK:
            assert events._PENDING_EVENTS_GLOBAL == set()
            assert events._PENDING_EVENTS_BY_PLUGIN == {}

    def test_custom_event_caps_non_coalescing_dropped_and_job_depth_carry(
        self, monkeypatch
    ):
        from app.jobs_queue import JobsQueue
        from provider_hub import contributions, host_ops, plugin_host
        from provider_hub.hooks import events
        from provider_hub.runtime.errors import HostCallError

        with events._PENDING_EVENTS_LOCK:
            events._PENDING_EVENTS_BY_PLUGIN.clear()
            events._PENDING_EVENTS_GLOBAL.clear()
        try:
            monkeypatch.setattr(
                contributions,
                "list_subscribers",
                lambda ev: (
                    [(10, "listener", "extension")]
                    if ev.endswith(".ping")
                    else [(10, "a", "extension"), (20, "c", "extension")]
                ),
            )
            # Identical emissions get distinct event_ids and are NOT coalesced by JobsQueue.
            assert events.MAX_PENDING_EVENTS_PER_PLUGIN == 32
            assert events.MAX_PENDING_EVENTS_GLOBAL == 256
            monkeypatch.setattr("app.jobs_queue._job_event", lambda *_a, **_kw: None)
            monkeypatch.setattr("app.jobs_queue.event_stream", lambda *_a, **_kw: None)
            real_q = JobsQueue()
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
                real_q.feed_jobs_pending_queue,
            )
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.set_pending_remove_callback",
                real_q.set_pending_remove_callback,
            )
            r1 = host_ops.host_events_call(
                {"op": "emit", "event": "ping", "payload": {"k": 1}},
                5.0,
                caller_id="alpha",
            )
            r2 = host_ops.host_events_call(
                {"op": "emit", "event": "ping", "payload": {"k": 1}},
                5.0,
                caller_id="alpha",
            )
            assert r1 == {"event": "plugin.alpha.ping", "queued": 1}
            assert r2 == {"event": "plugin.alpha.ping", "queued": 1}
            assert len(real_q.jobs_pending_queue) == 2
            ids = {j.kwargs["event_id"] for j in real_q.jobs_pending_queue}
            assert len(ids) == 2

            # Removing pending job runs callback and releases reservation.
            first_job = real_q.jobs_pending_queue[0]
            real_q.remove_job_from_pending_queue(first_job.job_id)
            assert len(events._PENDING_EVENTS_BY_PLUGIN["alpha"]) == 1
            second_job = real_q.jobs_pending_queue[0]
            real_q.remove_job_from_pending_queue(second_job.job_id)
            assert "alpha" not in events._PENDING_EVENTS_BY_PLUGIN

            # Rejected feed_jobs_pending_queue (False) reports dropped and frees slot.
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.feed_jobs_pending_queue", lambda **_kw: False
            )
            rej = host_ops.host_events_call(
                {"op": "emit", "event": "ping", "payload": {}}, 5.0, caller_id="alpha"
            )
            assert rej == {"event": "plugin.alpha.ping", "queued": 0, "dropped": 1}
            assert events._PENDING_EVENTS_GLOBAL == set()

            # Per-plugin cap (default 32) and release on delivery.
            monkeypatch.setattr(events, "MAX_PENDING_EVENTS_PER_PLUGIN", 2)
            monkeypatch.setattr(events, "MAX_PENDING_EVENTS_GLOBAL", 3)
            captured_kwargs: list[dict] = []
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
                lambda **kw: (
                    captured_kwargs.append(kw["kwargs"]) or len(captured_kwargs)
                ),
            )
            events.emit_custom_plugin_event("plugin.alpha.ping", {}, caller_id="alpha")
            events.emit_custom_plugin_event("plugin.alpha.ping", {}, caller_id="alpha")
            with pytest.raises(HostCallError) as exc_plugin:
                host_ops.host_events_call(
                    {"op": "emit", "event": "ping"}, 5.0, caller_id="alpha"
                )
            assert exc_plugin.value.code == "rate_limited"

            # Global cap (3) across plugins.
            events.emit_custom_plugin_event("plugin.beta.ping", {}, caller_id="beta")
            with pytest.raises(HostCallError) as exc_global:
                events.emit_custom_plugin_event(
                    "plugin.gamma.ping", {}, caller_id="gamma"
                )
            assert exc_global.value.code == "rate_limited"

            # Running delivery releases slot even if subscriber raises.
            monkeypatch.setattr(
                events,
                "_call_subscriber",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
            )
            with pytest.raises(RuntimeError):
                events._deliver_custom_event_job(**captured_kwargs[0])
            events.emit_custom_plugin_event("plugin.alpha.ping", {}, caller_id="alpha")

            # host.jobs.v1 captures and run_queued_plugin_job restores _EVENT_DEPTH/_EVENT_ANCESTORS.
            job_enqueues: list[dict] = []
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
                lambda **kw: job_enqueues.append(kw["kwargs"]) or len(job_enqueues),
            )
            host_ops._ENQUEUED_BY_PLUGIN.pop("b", None)
            dt = host_ops._EVENT_DEPTH.set(1)
            at = host_ops._EVENT_ANCESTORS.set(("a",))
            try:
                host_ops.host_jobs_call(
                    {"op": "enqueue", "target_op": "run", "request": {}},
                    5.0,
                    caller_id="b",
                )
            finally:
                host_ops._EVENT_ANCESTORS.reset(at)
                host_ops._EVENT_DEPTH.reset(dt)
            assert job_enqueues[-1]["event_depth"] == 1
            assert job_enqueues[-1]["event_ancestors"] == ["a"]

            seen_in_job: list[tuple[int, tuple[str, ...]]] = []
            monkeypatch.setattr(
                plugin_host,
                "installation",
                lambda pid: {
                    "provider_id": pid,
                    "kind": "extension",
                    "state": "active",
                    "enabled": True,
                    "manifest": {"permissions": []},
                },
            )
            monkeypatch.setattr(
                host_ops, "is_installation_active_and_enabled", lambda *_a: True
            )
            monkeypatch.setattr(
                plugin_host, "optional_context_config", lambda _pid: (None, {}, {})
            )
            monkeypatch.setattr(events, "MAX_PENDING_EVENTS_PER_PLUGIN", 32)
            monkeypatch.setattr(events, "MAX_PENDING_EVENTS_GLOBAL", 256)

            def _job_call(_pid, _op, _params, **_kw):
                seen_in_job.append(
                    (host_ops._EVENT_DEPTH.get(), host_ops._EVENT_ANCESTORS.get())
                )
                return host_ops.host_events_call(
                    {"op": "emit", "event": "next"}, 5.0, caller_id="b"
                )

            monkeypatch.setattr(plugin_host, "call_plugin", _job_call)
            out = host_ops.run_queued_plugin_job(**job_enqueues[-1])
            # 'a' is an ancestor so only 'c' is queued at depth 2.
            assert out == {"event": "plugin.b.next", "queued": 1}
            assert job_enqueues[-1]["plugin_ids"] == ["c"]
            assert job_enqueues[-1]["depth"] == 2
            assert seen_in_job == [(1, ("a",))]
            assert host_ops._EVENT_DEPTH.get() == 0
            assert host_ops._EVENT_ANCESTORS.get() == ()
        finally:
            host_ops._ENQUEUED_BY_PLUGIN.pop("b", None)
            with events._PENDING_EVENTS_LOCK:
                events._PENDING_EVENTS_BY_PLUGIN.clear()
                events._PENDING_EVENTS_GLOBAL.clear()

    def test_custom_event_no_write_and_atomic_terminal_cleanup(self, monkeypatch):
        from app.jobs_queue import JobsQueue
        from provider_hub import contributions, host_ops, plugin_host
        from provider_hub.hooks import events
        from provider_hub.runtime.errors import HostCallError

        monkeypatch.setattr("app.jobs_queue._job_event", lambda *_a, **_kw: None)
        monkeypatch.setattr("app.jobs_queue.event_stream", lambda *_a, **_kw: None)
        with events._PENDING_EVENTS_LOCK:
            events._PENDING_EVENTS_BY_PLUGIN.clear()
            events._PENDING_EVENTS_GLOBAL.clear()
        host_ops._ENQUEUED_BY_PLUGIN.pop("alpha", None)
        try:
            monkeypatch.setattr(
                contributions,
                "list_subscribers",
                lambda _ev: [(10, "sub_a", "extension")],
            )
            captured_events: list[dict] = []
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
                lambda **kw: captured_events.append(kw) or len(captured_events),
            )
            with host_ops.provider_no_subtitle_write():
                host_ops.host_events_call(
                    {"op": "emit", "event": "ro", "payload": {}},
                    5.0,
                    caller_id="alpha",
                )
            assert captured_events[0]["kwargs"]["no_subtitle_write"] is True
            assert callable(captured_events[0]["on_terminal"])

            monkeypatch.setattr(
                plugin_host,
                "installation",
                lambda pid: {
                    "provider_id": pid,
                    "kind": "extension",
                    "state": "active",
                    "enabled": True,
                    "manifest": {"permissions": []},
                },
            )
            monkeypatch.setattr(
                events, "is_installation_active_and_enabled", lambda *_a: True
            )
            monkeypatch.setattr(
                plugin_host, "optional_context_config", lambda _pid: (None, {}, {})
            )
            write_errors: list[str] = []

            def _sub_call(_pid, _op, _params, **_kw):
                try:
                    host_ops.host_subtitles_call(
                        {"op": "write", "target": {"media_type": "movie", "id": 1}},
                        5.0,
                        caller_id="sub_a",
                    )
                except HostCallError as exc:
                    write_errors.append(exc.code)
                host_ops.host_jobs_call(
                    {"op": "enqueue", "target_op": "run", "request": {}},
                    5.0,
                    caller_id="sub_a",
                )
                return {"ok": True}

            monkeypatch.setattr(plugin_host, "call_plugin", _sub_call)
            host_ops._ENQUEUED_BY_PLUGIN.pop("sub_a", None)
            events._deliver_custom_event_job(**captured_events[0]["kwargs"])
            assert write_errors == ["denied"]
            assert captured_events[1]["kwargs"]["no_subtitle_write"] is True
            assert host_ops.subtitle_writes_blocked() is False
            # Firing on_terminal after _deliver_custom_event_job is idempotent and safe.
            captured_events[0]["on_terminal"]()
            captured_events[0]["on_terminal"]()
            assert events._PENDING_EVENTS_GLOBAL == set()

            # Atomic registration with real JobsQueue across empty, cancel, thread-start failure, and import failure.
            real_q = JobsQueue()
            monkeypatch.setattr(
                "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
                real_q.feed_jobs_pending_queue,
            )

            # empty_jobs_queue("pending")
            events.emit_custom_plugin_event("plugin.alpha.a", {}, caller_id="alpha")
            host_ops.host_jobs_call(
                {"op": "enqueue", "target_op": "run", "request": {"i": 1}},
                5.0,
                caller_id="alpha",
            )
            assert len(events._PENDING_EVENTS_BY_PLUGIN["alpha"]) == 1
            assert len(host_ops._ENQUEUED_BY_PLUGIN["alpha"]) == 1
            assert all(callable(j.on_terminal) for j in real_q.jobs_pending_queue)
            real_q.empty_jobs_queue("pending")
            assert "alpha" not in events._PENDING_EVENTS_BY_PLUGIN
            assert host_ops._ENQUEUED_BY_PLUGIN["alpha"] == set()

            # cancel_running_job_matches
            events.emit_custom_plugin_event("plugin.alpha.b", {}, caller_id="alpha")
            real_q.cancel_running_job_matches(
                "provider_hub.hooks.events",
                "_deliver_custom_event_job",
                lambda _a, kw: kw.get("source_plugin") == "alpha",
            )
            assert events._PENDING_EVENTS_GLOBAL == set()

            # Thread-start failure in _start_job_thread
            events.emit_custom_plugin_event("plugin.alpha.c", {}, caller_id="alpha")
            host_ops.host_jobs_call(
                {"op": "enqueue", "target_op": "run", "request": {"i": 2}},
                5.0,
                caller_id="alpha",
            )

            class _BrokenThread:
                def __init__(self, **_kw):
                    self.daemon = False

                def start(self):
                    raise RuntimeError("can't start new thread")

            monkeypatch.setattr("app.jobs_queue.Thread", _BrokenThread)
            for pending in list(real_q.jobs_pending_queue):
                real_q.jobs_pending_queue.remove(pending)
                real_q.jobs_running_queue.append(pending)
                assert real_q._start_job_thread(pending) is False
            assert events._PENDING_EVENTS_GLOBAL == set()
            assert host_ops._ENQUEUED_BY_PLUGIN["alpha"] == set()

            # Pre-worker import failure in _run_job fires both on_terminal and on_pending_remove once.
            fired: list[str] = []
            jid = real_q.feed_jobs_pending_queue(
                job_name="broken import",
                module="nonexistent_module_for_test_xyz",
                func="missing",
                on_terminal=lambda: fired.append("terminal"),
            )
            assert real_q.set_pending_remove_callback(
                jid, lambda: fired.append("pending_remove")
            )
            job = real_q.jobs_pending_queue.popleft()
            real_q.jobs_running_queue.append(job)
            assert real_q._run_job(job) is False
            assert sorted(fired) == ["pending_remove", "terminal"]
            real_q._fire_terminal(job)
            assert len(fired) == 2

            # Raising callback is swallowed and never double-fired.
            calls = {"n": 0}

            def _boom_cb():
                calls["n"] += 1
                raise RuntimeError("cb boom")

            jid2 = real_q.feed_jobs_pending_queue(
                job_name="boom cb",
                module="m",
                func="f",
                on_terminal=_boom_cb,
            )
            assert real_q.remove_job_from_pending_queue(jid2) is True
            assert calls["n"] == 1
        finally:
            host_ops._ENQUEUED_BY_PLUGIN.pop("alpha", None)
            host_ops._ENQUEUED_BY_PLUGIN.pop("sub_a", None)
            host_ops._JOB_RELEASE.clear()
            with events._PENDING_EVENTS_LOCK:
                events._PENDING_EVENTS_BY_PLUGIN.clear()
                events._PENDING_EVENTS_GLOBAL.clear()

    def test_enqueue_media_imported_batch(self, tmp_path: Path, monkeypatch):
        from app.jobs_queue import JobCancelled
        from provider_hub import contributions
        from provider_hub.hooks import events

        queued: list[dict] = []
        monkeypatch.setattr(
            "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
            lambda **kw: queued.append(kw) or len(queued),
        )
        monkeypatch.setattr(contributions, "list_subscribers", lambda _ev: [])
        assert events.enqueue_media_imported_batch([]) == 0
        assert (
            events.enqueue_media_imported_batch([{"media_type": "source", "id": 1}])
            == 0
        )

        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: (
                [(10, "p1", "extension"), (20, "p2", "extension")]
                if ev == "media_imported"
                else []
            ),
        )
        monkeypatch.setattr(
            "subtitles.tools.subsync_engines.subtitle_source_version",
            lambda _p: (1, 2, 3, 4, 5),
        )
        items = []
        for idx in range(1, 6):
            fpath = tmp_path / f"v{idx}.mkv"
            fpath.write_bytes(b"data")
            items.append(
                {
                    "media_type": "source",
                    "id": idx,
                    "arr_instance_id": None,
                    "video_path": str(fpath),
                }
            )
        items.append(
            {
                "media_type": "source",
                "id": 99,
                "arr_instance_id": None,
                "video_path": str(tmp_path / "missing.mkv"),
            }
        )
        assert events.enqueue_media_imported_batch(items, chunk_size=2) == 3
        assert [len(q["kwargs"]["payloads"]) for q in queued] == [2, 2, 1]
        first = queued[0]["kwargs"]["payloads"][0]
        assert "video_path" not in first
        assert first["source_version"] == "1:2:3:4:5"
        assert first["target"] == {
            "media_type": "source",
            "id": 1,
            "arr_instance_id": None,
        }

        delivered: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            events,
            "_call_subscriber",
            lambda pid, ev_obj, **_kw: delivered.append((pid, ev_obj)) or True,
        )
        events._deliver_event_batch_job(**queued[0]["kwargs"])
        assert len(delivered) == 4
        assert delivered[0] == ("p1", {"type": "media_imported", "payload": first})
        assert delivered[2][1]["payload"]["id"] == 2

        monkeypatch.setattr(events, "_call_subscriber", lambda *_a, **_kw: False)
        with pytest.raises(JobCancelled):
            events._deliver_event_batch_job(**queued[0]["kwargs"], job_id=7)

    def test_jobs_queue_notification_failure_keeps_job_id_and_admission(
        self, monkeypatch
    ):
        from app.jobs_queue import JobsQueue
        from provider_hub import contributions, host_ops
        from provider_hub.hooks import events

        real_q = JobsQueue()
        fail_notify = {"on": True, "calls": 0}

        def _boom_event(*_a, **_kw):
            if fail_notify["on"]:
                fail_notify["calls"] += 1
                raise RuntimeError("socket down")

        monkeypatch.setattr("app.jobs_queue._job_event", _boom_event)
        monkeypatch.setattr("app.jobs_queue.event_stream", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
            real_q.feed_jobs_pending_queue,
        )
        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda _ev: [(10, "sub_a", "extension")],
        )
        with events._PENDING_EVENTS_LOCK:
            events._PENDING_EVENTS_BY_PLUGIN.clear()
            events._PENDING_EVENTS_GLOBAL.clear()
        host_ops._ENQUEUED_BY_PLUGIN.pop("alpha", None)
        try:
            jid = real_q.feed_jobs_pending_queue(job_name="plain", module="m", func="f")
            assert isinstance(jid, int) and not isinstance(jid, bool)
            jid_pair = real_q.feed_jobs_pending_queue(
                job_name="plain2", module="m", func="f2", return_created=True
            )
            assert jid_pair[1] is True and isinstance(jid_pair[0], int)

            emit_res = host_ops.host_events_call(
                {"op": "emit", "event": "notify_fail", "payload": {}},
                5.0,
                caller_id="alpha",
            )
            assert emit_res == {"event": "plugin.alpha.notify_fail", "queued": 1}
            assert len(events._PENDING_EVENTS_BY_PLUGIN["alpha"]) == 1
            assert len(events._PENDING_EVENTS_GLOBAL) == 1

            job_res = host_ops.host_jobs_call(
                {"op": "enqueue", "target_op": "run", "request": {}},
                5.0,
                caller_id="alpha",
            )
            assert isinstance(job_res["job_id"], int)
            assert len(host_ops._ENQUEUED_BY_PLUGIN["alpha"]) == 1
            assert fail_notify["calls"] == 4

            fail_notify["on"] = False
            assert real_q.remove_job_from_pending_queue(jid) is True
            assert real_q.remove_job_from_pending_queue(jid_pair[0]) is True
            real_q.empty_jobs_queue("pending")
            assert "alpha" not in events._PENDING_EVENTS_BY_PLUGIN
            assert events._PENDING_EVENTS_GLOBAL == set()
            assert host_ops._ENQUEUED_BY_PLUGIN["alpha"] == set()
        finally:
            host_ops._ENQUEUED_BY_PLUGIN.pop("alpha", None)
            host_ops._JOB_RELEASE.clear()
            with events._PENDING_EVENTS_LOCK:
                events._PENDING_EVENTS_BY_PLUGIN.clear()
                events._PENDING_EVENTS_GLOBAL.clear()

    def test_enqueue_media_imported_batch_isolates_item_and_chunk_failures(
        self, monkeypatch
    ):
        from provider_hub import contributions
        from provider_hub.hooks import events

        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: [(10, "p1", "extension")] if ev == "media_imported" else [],
        )

        def _fake_prepare(_event_type, item):
            if item.get("boom"):
                raise RuntimeError("boom")
            return {"id": item["id"]}

        monkeypatch.setattr(events, "_prepare_event_payload", _fake_prepare)

        calls = {"n": 0}
        queued_chunks: list[list[int]] = []

        def _fake_feed(**kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("queue blip")
            queued_chunks.append([p["id"] for p in kw["kwargs"]["payloads"]])
            return calls["n"]

        monkeypatch.setattr(
            "app.jobs_queue.jobs_queue.feed_jobs_pending_queue", _fake_feed
        )
        items = [
            "bad",
            {"id": 1},
            {"id": 99, "boom": True},
            {"id": 2},
            {"id": 3},
            {"id": 4},
            {"id": 5},
            {"id": 6},
        ]
        assert events.enqueue_media_imported_batch(items, chunk_size=2) == 2
        assert queued_chunks == [[1, 2], [5, 6]]


class TestSchema2SdkSubtitleProvider:
    def test_detection_and_validation(self, monkeypatch):
        from provider_hub.kinds.subtitle_provider import (
            SubtitleProviderKind,
            is_sdk_subtitle_provider,
            validate_sdk_subtitle_provider_manifest,
        )
        from provider_hub.manifest import ManifestValidationError

        assert is_sdk_subtitle_provider(provider_manifest_v1("legacy1")) is False
        assert is_sdk_subtitle_provider(provider_manifest_v2("legacy2")) is False
        archive_v2 = provider_manifest_v2(
            "archive2",
            runtime={
                "artifact": "archive",
                "process": "worker",
            },
        )
        assert is_sdk_subtitle_provider(archive_v2) is False
        assert (
            is_sdk_subtitle_provider(
                {
                    "schema_version": 2,
                    "kind": "extension",
                    "kind_api": "bazarr.extension.v1",
                }
            )
            is False
        )
        assert is_sdk_subtitle_provider(_sdk_provider_manifest()) is True
        assert (
            is_sdk_subtitle_provider(_sdk_provider_manifest(use_runtime_entry=True))
            is True
        )

        # Validation with defaults (no config_schema, no supported_media, no languages)
        m_default = _sdk_provider_manifest("sdk_defaults", use_runtime_entry=True)
        validated = validate_sdk_subtitle_provider_manifest(
            m_default, built_in_provider_ids={"opensubtitles"}, allow_local_source=True
        )
        assert validated.provider_id == "sdk_defaults"
        assert validated.schema_version == 2
        assert validated.kind == "subtitle_provider"
        assert validated.api_version == "bazarr.subtitle_provider.v1"
        assert validated.entry_module == "provider"
        assert validated.entry_class == "SdkSubs"
        assert validated.supported_media == ("movie", "episode")
        assert validated.languages == ()
        assert validated.config_schema == {"type": "object", "properties": {}}
        assert validated.raw["entry_module"] == "provider"
        assert validated.raw["entry_class"] == "SdkSubs"
        assert validated.raw["provider_id"] == "sdk_defaults"

        # Dotted module path in runtime.entry
        dotted = _sdk_provider_manifest(
            "sdk_dotted",
            payloads={"pkg/sub.py": b"class Impl: pass\n"},
            runtime={
                "artifact": "python",
                "process": "worker",
                "entry": "pkg.sub:Impl",
            },
        )
        dotted.pop("entry_module", None)
        dotted.pop("entry_class", None)
        v_dotted = validate_sdk_subtitle_provider_manifest(
            dotted, built_in_provider_ids=set(), allow_local_source=True
        )
        assert (v_dotted.entry_module, v_dotted.entry_class) == ("pkg.sub", "Impl")

        # Built-in shadowing refused
        with pytest.raises(ManifestValidationError, match="shadows"):
            validate_sdk_subtitle_provider_manifest(
                _sdk_provider_manifest("opensubtitles"),
                built_in_provider_ids={"opensubtitles"},
                allow_local_source=True,
            )

        # Missing entry file, mismatched runtime.entry, bad syntax, bad media, orphan secret
        with pytest.raises(ManifestValidationError, match="declared file"):
            validate_sdk_subtitle_provider_manifest(
                _sdk_provider_manifest(entry_module="missing"),
                built_in_provider_ids=set(),
                allow_local_source=True,
            )
        with pytest.raises(ManifestValidationError, match="match runtime.entry"):
            validate_sdk_subtitle_provider_manifest(
                _sdk_provider_manifest(
                    use_runtime_entry=True, entry_module="other", entry_class="SdkSubs"
                ),
                built_in_provider_ids=set(),
                allow_local_source=True,
            )
        with pytest.raises(ManifestValidationError, match="module:Class"):
            bad_entry = _sdk_provider_manifest(use_runtime_entry=True)
            bad_entry["runtime"]["entry"] = "provider_only"
            validate_sdk_subtitle_provider_manifest(
                bad_entry, built_in_provider_ids=set(), allow_local_source=True
            )
        with pytest.raises(ManifestValidationError, match="supported_media"):
            validate_sdk_subtitle_provider_manifest(
                _sdk_provider_manifest(supported_media=["sports"]),
                built_in_provider_ids=set(),
                allow_local_source=True,
            )
        with pytest.raises(ManifestValidationError, match="secret_fields"):
            validate_sdk_subtitle_provider_manifest(
                _sdk_provider_manifest(secret_fields=["api_key"]),
                built_in_provider_ids=set(),
                allow_local_source=True,
            )

        # SubtitleProviderKind.validate_manifest keeps schema-1 and legacy v2 on validate_manifest
        kind = SubtitleProviderKind()
        monkeypatch.setattr(
            "provider_hub.service._validation_built_in_provider_ids",
            lambda _m, _t: set(),
        )
        legacy_calls: list[str] = []
        import provider_hub.manifest as manifest_mod

        orig_validate = manifest_mod.validate_manifest

        def spy_validate(m, *a, **kw):
            legacy_calls.append(str(m.get("id") or m.get("provider_id")))
            return orig_validate(m, *a, **kw)

        monkeypatch.setattr(manifest_mod, "validate_manifest", spy_validate)
        kind.validate_manifest(provider_manifest_v1("leg1"), trusted=False)
        kind.validate_manifest(provider_manifest_v2("leg2"), trusted=False)
        assert legacy_calls == ["leg1", "leg2"]
        v_sdk = kind.validate_manifest(
            _sdk_provider_manifest("sdk1"), trusted=False, allow_local_source=True
        )
        assert v_sdk.provider_id == "sdk1"
        assert legacy_calls == ["leg1", "leg2"]

    def test_smoke_test_and_lifecycle_routing(self, tmp_path: Path, monkeypatch):
        from provider_hub import plugin_host, registry, service
        from provider_hub.kinds.subtitle_provider import (
            SubtitleProviderKind,
            validate_sdk_subtitle_provider_manifest,
        )
        from provider_hub.manifest import validate_manifest

        kind = SubtitleProviderKind()
        sdk_manifest = _sdk_provider_manifest("sdk_smoke")
        v_sdk = validate_sdk_subtitle_provider_manifest(
            sdk_manifest, built_in_provider_ids=set(), allow_local_source=True
        )
        v_leg = validate_manifest(
            provider_manifest_v1("leg_smoke"), built_in_provider_ids=set()
        )

        sdk_smoke_calls: list[tuple[str, str]] = []
        leg_smoke_calls: list[str] = []
        monkeypatch.setattr(
            plugin_host,
            "smoke_test_worker",
            lambda v, bp, pp, **kw: sdk_smoke_calls.append((v.provider_id, kw["kind"])),
        )
        monkeypatch.setattr(
            service,
            "_smoke_validate_worker",
            lambda v, bp, pp, **kw: leg_smoke_calls.append(v.provider_id),
        )
        kind.smoke_test(v_sdk, tmp_path, tmp_path / "python")
        kind.smoke_test(v_leg, tmp_path, tmp_path / "python")
        assert sdk_smoke_calls == [("sdk_smoke", "subtitle_provider")]
        assert leg_smoke_calls == ["leg_smoke"]

        events_seen: list[tuple[str, str]] = []
        monkeypatch.setattr(
            plugin_host,
            "load_installations",
            lambda: {
                "sdk_smoke": {"state": "removed", "manifest": sdk_manifest},
                "leg_smoke": {"state": "active", "manifest": v_leg.raw},
            },
        )
        monkeypatch.setattr(
            plugin_host,
            "plugin_detached",
            lambda pid: events_seen.append(("detached", pid)) or [],
        )
        monkeypatch.setattr(
            plugin_host,
            "plugin_changed",
            lambda pid: events_seen.append(("changed", pid)),
        )
        monkeypatch.setattr(
            plugin_host,
            "plugin_activated",
            lambda pid: events_seen.append(("activated", pid)),
        )
        monkeypatch.setattr(
            registry,
            "unregister_provider_class",
            lambda pid: registry.Unregistered(removed=False),
        )
        monkeypatch.setattr(registry, "revoke_host_calls_of", lambda pid: 0)
        monkeypatch.setattr(registry, "retire_provider_instances", lambda *a, **kw: [])
        monkeypatch.setattr(registry, "register_provider_class", lambda pid: True)
        monkeypatch.setattr("compat.service.reset_compat_pool", lambda: None)

        kind.detach("sdk_smoke", withdraw=True)
        kind.detach("sdk_smoke", withdraw=False)
        kind.detach("leg_smoke", withdraw=True)
        kind.on_attached_live("sdk_smoke", None, sdk_manifest)
        kind.on_attached_live("leg_smoke", None, v_leg.raw)
        assert events_seen == [
            ("detached", "sdk_smoke"),
            ("changed", "sdk_smoke"),
            ("activated", "sdk_smoke"),
        ]

    def test_sdk_proxy_provider_search_download_and_registration(self, monkeypatch):
        from provider_hub import plugin_host, registry
        from provider_hub.kinds.subtitle_provider import (
            validate_sdk_subtitle_provider_manifest,
        )
        from provider_hub.manifest import validate_manifest
        from provider_hub.plugin_host import PluginHostError
        from provider_hub.worker import WorkerError
        from subliminal_patch.extensions import provider_registry

        raw_sdk = _sdk_provider_manifest(
            "sdk_proxy_demo",
            omit_config_schema=False,
            omit_supported_media=False,
            languages=["eng"],
            permissions=["network"],
        )
        v_sdk = validate_sdk_subtitle_provider_manifest(
            raw_sdk, built_in_provider_ids=set(), allow_local_source=True
        )
        v_leg = validate_manifest(
            provider_manifest_v1("leg_proxy_demo"), built_in_provider_ids=set()
        )

        sdk_cls = registry._make_provider_class(v_sdk)
        leg_cls = registry._make_provider_class(v_leg)
        assert issubclass(sdk_cls, registry.SdkHubProxyProvider)
        assert issubclass(sdk_cls, registry.HubProxyProvider)
        assert not issubclass(leg_cls, registry.SdkHubProxyProvider)
        assert sdk_cls.video_types == (Movie,)
        assert Language("eng") in sdk_cls.languages
        assert sdk_cls.pooled_worker is False

        monkeypatch.setattr(
            plugin_host, "optional_context_config", lambda pid: (None, {}, {})
        )
        calls: list[dict] = []
        srt_text = "1\n00:00:01,000 --> 00:00:02,000\nHello\n"

        def fake_call_plugin(pid, op, params, **kwargs):
            calls.append({"pid": pid, "op": op, "params": params, "kwargs": kwargs})
            if op == "search":
                return [
                    {
                        "id": "sub-1",
                        "language": {"alpha3": "eng", "hi": False, "forced": False},
                        "provider_payload": {"token": "abc"},
                        "release_info": "Movie.2024.1080p",
                    }
                ]
            if op == "download":
                return {"content": srt_text, "format": "srt"}
            raise AssertionError(op)

        monkeypatch.setattr(plugin_host, "call_plugin", fake_call_plugin)
        provider = sdk_cls(api_key="topsecret", region="eu")  # pragma: allowlist secret
        movie = Movie(name="Movie.2024.mkv", title="Movie", year=2024)
        subs = provider.list_subtitles(movie, {Language("eng")})
        assert len(subs) == 1
        assert subs[0].worker_id == "sub-1"
        assert calls[0]["op"] == "search"
        assert calls[0]["params"]["config"] == {"region": "eu"}
        assert calls[0]["kwargs"]["secrets"] == {
            "api_key": "topsecret"
        }  # pragma: allowlist secret
        assert calls[0]["kwargs"]["network"] is True
        assert calls[0]["kwargs"]["allow_video_path_from_params"] is False

        assert provider.download_subtitle(subs[0]) is True
        assert subs[0].content == srt_text.encode("utf-8")
        assert calls[1]["op"] == "download"
        assert calls[1]["params"]["subtitle"] == {
            "id": "sub-1",
            "provider": "sdk_proxy_demo",
            "provider_payload": {"token": "abc"},
            "language": calls[0]["params"]["languages"][0],
        }

        # Dict {"candidates": [...]} response with string language + omitted provider_payload,
        # plus content_b64 and None download
        raw_bytes = b"1\n00:00:00,000 --> 00:00:01,000\nHi\n"
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda pid, op, params, **kw: (
                {
                    "candidates": [
                        {
                            "id": "sub-2",
                            "language": "en",
                        }
                    ]
                }
                if op == "search"
                else {
                    "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                    "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                }
            ),
        )
        subs2 = provider.list_subtitles(movie, {Language("eng")})
        assert len(subs2) == 1
        assert subs2[0].language.alpha3 == "eng"
        assert subs2[0].provider_payload == {}
        assert provider.download_subtitle(subs2[0]) is True
        assert subs2[0].content == raw_bytes

        monkeypatch.setattr(plugin_host, "call_plugin", lambda *a, **kw: None)
        assert provider.download_subtitle(subs2[0]) is True
        assert subs2[0].content == b""

        # Without network permission, network=False
        raw_offline = _sdk_provider_manifest("sdk_offline", languages=["eng"])
        offline_cls = registry._make_provider_class(
            validate_sdk_subtitle_provider_manifest(
                raw_offline, built_in_provider_ids=set(), allow_local_source=True
            )
        )
        assert offline_cls.video_types == (Movie, Episode)
        net_flags: list[bool] = []
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *a, **kw: net_flags.append(kw["network"]) or [],
        )
        assert offline_cls().list_subtitles(movie, {Language("eng")}) == []
        assert net_flags == [False]

        # Admit refusal
        gated = offline_cls()
        gated.admit = lambda: False
        with pytest.raises(ProviderExcludedWhileQueuedError):
            gated.list_subtitles(movie, {Language("eng")})

        # Hybrid manifest (settings_page + secret_fields): secret_fields stripped from config,
        # and only _secrets_for output is forwarded in secrets
        hybrid_calls: list[dict] = []
        monkeypatch.setattr(
            plugin_host,
            "optional_context_config",
            lambda pid: (
                SimpleNamespace(plugin_id=pid),
                {"region": "us"},
                {"page_token": "tok"},  # pragma: allowlist secret
            ),
        )
        monkeypatch.setattr(
            plugin_host,
            "_secrets_for",
            lambda _ctx, _cfg, sec: {"page_token": sec["page_token"]},
        )
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda pid, op, params, **kw: (
                hybrid_calls.append(
                    {"config": params["config"], "secrets": kw["secrets"]}
                )
                or []
            ),
        )
        assert provider.list_subtitles(movie, {Language("eng")}) == []
        assert hybrid_calls == [
            {
                "config": {"region": "us"},
                "secrets": {"page_token": "tok"},  # pragma: allowlist secret
            }
        ]
        assert "api_key" not in hybrid_calls[0]["config"]
        monkeypatch.setattr(
            plugin_host, "optional_context_config", lambda pid: (None, {}, {})
        )

        # Error code mapping
        for code, exc_cls in (
            ("cancelled", ProviderCallInterruptedError),
            ("auth_required", AuthenticationError),
            ("rate_limited", TooManyRequests),
            ("dependency_unavailable", ServiceUnavailable),
            ("unavailable", ServiceUnavailable),
            ("not_configured", ServiceUnavailable),
            ("internal", WorkerError),
        ):
            monkeypatch.setattr(
                plugin_host,
                "call_plugin",
                lambda *a, _c=code, **kw: (_ for _ in ()).throw(
                    PluginHostError("boom", code=_c)
                ),
            )
            with pytest.raises(exc_cls):
                offline_cls().list_subtitles(movie, {Language("eng")})

        # register_active_provider_classes integration
        inst = SimpleNamespace(
            provider_id="sdk_reg_demo",
            manifest=_sdk_provider_manifest(
                "sdk_reg_demo", use_runtime_entry=True, languages=["eng"]
            ),
            trusted=False,
            origin="local",
            source_id=None,
            active_path=None,
            python_path=None,
            active_data_key=None,
            active_signed_seed=False,
        )
        try:
            registered = registry.register_active_provider_classes(installations=[inst])
            assert registered == ["sdk_reg_demo"]
            assert issubclass(
                provider_registry["sdk_reg_demo"], registry.SdkHubProxyProvider
            )
        finally:
            registry.unregister_provider_class("sdk_reg_demo")
