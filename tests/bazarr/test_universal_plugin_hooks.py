# coding=utf-8
"""Tests for the universal plugin platform hooks, capabilities, and APIs."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from flask import Flask
from flask_restx import Api


def _make_live_row(
    plugin_id: str,
    kind: str,
    *,
    kind_api: str,
    enabled: bool = True,
    trusted: bool = True,
    state: str = "active",
    requires: list[str] | None = None,
    provides: list[str] | None = None,
    fields: list[dict] | None = None,
    extra_manifest: dict | None = None,
) -> dict:
    manifest = {
        "schema_version": 2,
        "id": plugin_id,
        "name": plugin_id.title(),
        "version": "0.1.0",
        "kind": kind,
        "kind_api": kind_api,
        "entry_module": "plugin",
        "entry_class": "Plugin",
        "files": ["plugin.py"],
        "requires": requires or [],
        "provides": provides or [],
        "permissions": [],
        "settings_page": {
            "slug": plugin_id,
            "title": plugin_id.title(),
            "sections": [
                {
                    "id": "main",
                    "title": "Main",
                    "fields": fields
                    or [
                        {"key": "note", "type": "text", "label": "Note", "default": ""}
                    ],
                }
            ],
        },
        **(extra_manifest or {}),
    }
    return {
        "provider_id": plugin_id,
        "kind": kind,
        "name": plugin_id.title(),
        "active_version": "0.1.0" if state == "active" else None,
        "staged_version": "0.1.0" if state == "staged" else None,
        "state": state,
        "enabled": enabled,
        "trusted": trusted,
        "revoked": False,
        "blocked": False,
        "manifest": manifest,
    }


class TestKindsAndHostOnlySecrets:
    def test_live_worker_kinds_registered(self):
        from provider_hub.kinds import (
            ATTACH_LIVE,
            DETACH_LIVE,
            EXTENSION,
            POST_PROCESSOR,
            WORKFLOW,
            get_kind,
            kind_for_api,
        )

        for name, api_name in (
            (POST_PROCESSOR, "bazarr.post_processor.v1"),
            (WORKFLOW, "bazarr.workflow.v1"),
            (EXTENSION, "bazarr.extension.v1"),
        ):
            k = get_kind(name)
            assert k.attach_policy == ATTACH_LIVE
            assert k.detach_policy == DETACH_LIVE
            assert kind_for_api(api_name) is k

    def test_host_only_secret_rejected_on_non_secret_and_stripped(self):
        from provider_hub import plugin_host, settings_schema
        from provider_hub.manifest import ManifestValidationError

        with pytest.raises((ManifestValidationError, ValueError)):
            settings_schema.parse_settings_page(
                {
                    "slug": "bad",
                    "title": "Bad",
                    "sections": [
                        {
                            "id": "s",
                            "title": "S",
                            "fields": [
                                {
                                    "key": "tok",
                                    "type": "text",
                                    "label": "Tok",
                                    "host_only": True,
                                }
                            ],
                        }
                    ],
                },
                plugin_id="bad",
            )

        page = settings_schema.parse_settings_page(
            {
                "slug": "ok",
                "title": "Ok",
                "sections": [
                    {
                        "id": "s",
                        "title": "S",
                        "fields": [
                            {
                                "key": "hook_sec",
                                "type": "secret",
                                "label": "Hook",
                                "host_only": True,
                            },
                            {"key": "api_key", "type": "secret", "label": "API"},
                        ],
                    }
                ],
            },
            plugin_id="ok",
            kind_api="bazarr.extension.v1",
        )
        assert page.fields["hook_sec"].host_only is True
        assert page.fields["api_key"].host_only is False
        ctx = SimpleNamespace(page=page, kind_api="bazarr.extension.v1", plugin_id="ok")
        out = plugin_host._secrets_for(
            ctx, {"enabled": True}, {"hook_sec": "topsecret", "api_key": "visible"}
        )
        assert "hook_sec" not in out
        assert out.get("api_key") == "visible"

    def test_save_plugin_settings_runs_validate_outside_lock_and_handles_conflict(
        self, monkeypatch
    ):
        from provider_hub import plugin_host
        from provider_hub.kinds import get_kind
        from provider_hub.settings_schema import parse_settings_page

        page = parse_settings_page(
            {
                "slug": "ext1",
                "title": "Ext1",
                "sections": [
                    {
                        "id": "s",
                        "title": "S",
                        "fields": [
                            {
                                "key": "note",
                                "type": "text",
                                "label": "Note",
                                "default": "",
                            },
                            {
                                "key": "sec",
                                "type": "secret",
                                "label": "Sec",
                                "host_only": True,
                            },
                        ],
                    }
                ],
            },
            plugin_id="ext1",
            kind_api="bazarr.extension.v1",
        )
        row = _make_live_row("ext1", "extension", kind_api="bazarr.extension.v1")
        ctx = SimpleNamespace(
            plugin_id="ext1",
            kind="extension",
            kind_api="bazarr.extension.v1",
            name="Ext1",
            row=row,
            page=page,
        )
        stored = {"note": "v0"}
        lock_free_during_validate: list[bool] = []
        saved_calls: list[str] = []
        validate_calls: list[dict] = []

        def fake_validate(_ctx, new_cfg):
            validate_calls.append(dict(new_cfg))
            other_acquired = []

            def probe():
                got = plugin_host._SETTINGS_LOCK.acquire(blocking=False)
                if got:
                    plugin_host._SETTINGS_LOCK.release()
                other_acquired.append(got)

            t = threading.Thread(target=probe)
            t.start()
            t.join()
            lock_free_during_validate.append(bool(other_acquired[0]))

        ext_kind = get_kind("extension")
        monkeypatch.setattr(ext_kind, "validate_config", fake_validate)
        monkeypatch.setattr(
            ext_kind, "on_config_saved", lambda pid: saved_calls.append(pid)
        )
        monkeypatch.setattr(plugin_host, "context", lambda pid, **kw: ctx)
        monkeypatch.setattr(plugin_host, "load_stored", lambda _ctx: dict(stored))
        monkeypatch.setattr(
            plugin_host,
            "effective_config",
            lambda _ctx: ({"note": stored.get("note", "")}, {}),
        )
        monkeypatch.setattr(
            plugin_host, "write_stored", lambda pid, data: stored.update(data)
        )
        monkeypatch.setattr(plugin_host, "encrypt_secret", lambda v: f"enc:{v}")
        monkeypatch.setattr(
            plugin_host,
            "get_plugin_settings",
            lambda pid, **kw: {"config": dict(stored)},
        )

        # Secret-only update skips validate_config
        plugin_host.save_plugin_settings("ext1", {"secrets": {"sec": "abc"}})
        assert validate_calls == []
        assert saved_calls == ["ext1"]

        # Config update runs validate_config outside _SETTINGS_LOCK
        plugin_host.save_plugin_settings("ext1", {"config": {"note": "v1"}})
        assert validate_calls == [{"note": "v1"}]
        assert lock_free_during_validate == [True]
        assert saved_calls == ["ext1", "ext1"]

        # Live plugin raising 503 (e.g. dependency_unavailable) must NOT save unvalidated settings
        def unavailable_validate(_ctx, _cfg):
            raise plugin_host.PluginHostError(
                "dep down", code="dependency_unavailable", status_code=503
            )

        monkeypatch.setattr(ext_kind, "validate_config", unavailable_validate)
        with pytest.raises(plugin_host.PluginHostError) as dep_exc:
            plugin_host.save_plugin_settings("ext1", {"config": {"note": "v3-blocked"}})
        assert dep_exc.value.status_code == 503
        assert stored["note"] == "v1"

        # Non-live plugin skips validate_config and saves cleanly
        row["state"] = "disabled"
        plugin_host.save_plugin_settings("ext1", {"config": {"note": "v3"}})
        assert stored["note"] == "v3"
        row["state"] = "active"

        # Concurrent modification on both attempts raises 409
        def colliding_validate(_ctx, _cfg):
            stored["note"] = f"raced-{time.monotonic_ns()}"

        monkeypatch.setattr(ext_kind, "validate_config", colliding_validate)
        with pytest.raises(plugin_host.PluginHostError) as exc_info:
            plugin_host.save_plugin_settings("ext1", {"config": {"note": "v2"}})
        assert exc_info.value.status_code == 409


class TestSpilloverAndCapabilities:
    def test_spillover_validation_rejects_traversal_symlink_and_oversize(
        self, tmp_path
    ):
        from provider_hub.capabilities import (
            _SPILLOVER_MAX_BYTES,
            HostTranslationCallError,
            _read_spillover_json,
            _validate_spillover_filename,
            _write_spillover_json,
        )

        for bad in ("", "../x.json", "a/b.json", "a\\b.json", "x\x00.json", ".", ".."):
            with pytest.raises(HostTranslationCallError):
                _validate_spillover_filename(bad, "payload_file")

        outside = tmp_path / "secret.json"
        outside.write_text('{"x":1}', encoding="utf-8")
        call_dir = tmp_path / "call"
        call_dir.mkdir()
        (call_dir / "link.json").symlink_to(outside)
        with pytest.raises(HostTranslationCallError, match="regular file"):
            _read_spillover_json(call_dir, "link.json")

        big = call_dir / "big.json"
        with open(big, "wb") as fh:
            fh.truncate(_SPILLOVER_MAX_BYTES + 1)
        with pytest.raises(HostTranslationCallError, match="16 MiB"):
            _read_spillover_json(call_dir, "big.json")

        fname = _write_spillover_json(call_dir, "ok.json", {"lines": ["hello"]})
        assert _read_spillover_json(call_dir, fname) == {"lines": ["hello"]}

    def test_combine_cancel_events(self):
        from provider_hub.capabilities import _combine_cancel_events

        a, b = threading.Event(), threading.Event()
        combo = _combine_cancel_events(a, b)
        assert not combo.is_set()
        b.set()
        assert combo.is_set()

    def test_traits_and_legacy_defaults(self):
        from provider_hub.traits import traits_from_manifest

        auto = traits_from_manifest("autotranslate", {})
        assert auto.generated_subtitle is True
        assert auto.skip_auto_translate is True
        assert auto.provider_tier == "fallback"
        assert auto.default_priority_offset == 900

        wh = traits_from_manifest("whisperai", {})
        assert wh.generated_subtitle is True
        assert wh.provider_tier == "fallback"
        assert wh.default_priority_offset == 1900

        custom = traits_from_manifest(
            "my_fallback",
            {
                "host_workflow": True,
                "generated_subtitle": True,
                "skip_auto_translate": True,
                "provider_tier": "fallback",
                "default_priority_offset": 1400,
                "local_only": True,
            },
        )
        assert custom.host_workflow is True
        assert custom.local_only is True
        assert custom.default_priority_offset == 1400
        assert custom.provider_tier == "fallback"

        reg = traits_from_manifest("opensubtitles", {})
        assert reg.generated_subtitle is False
        assert reg.provider_tier == "regular"
        assert reg.default_priority_offset == 0


class TestSchedulerAndCron:
    @pytest.mark.parametrize(
        "expr",
        [
            "*/15 * * * *",
            "0 */6 * * *",
            "30 3 * * mon-fri",
            "0 0 1 * *",
            "0,30 12 * * *",
            "45 23 * * *",
            "0,45 0,23 1 1 *",
        ],
    )
    def test_valid_crons_accepted(self, expr):
        from provider_hub.hooks.scheduler import validate_schedule

        out = validate_schedule({"type": "cron", "expression": expr})
        assert out == {"type": "cron", "expression": expr}

    @pytest.mark.parametrize(
        "expr",
        [
            "* * 15 * *",
            "*/10 * * * *",
            "0,14 * * * *",
            "55,0 0,23 1,28 2,3 *",
            "55,0 0,23 1,31 1,12 *",
            "55,0 0,23 28,29 2 thu,fri",
            "50,0 1,2 * * *",
            "0 0 31 2 *",
            "bad cron",
            "0 0 1 1 1 1",
        ],
    )
    def test_sub_15m_and_impossible_crons_rejected(self, expr):
        from provider_hub.hooks.scheduler import validate_schedule

        with pytest.raises(ValueError):
            validate_schedule({"type": "cron", "expression": expr})

    def test_interval_bounds(self):
        from provider_hub.hooks.scheduler import validate_schedule

        with pytest.raises(ValueError):
            validate_schedule({"type": "interval", "minutes": 14})
        with pytest.raises(ValueError):
            validate_schedule({"type": "interval", "days": 366})
        assert validate_schedule({"type": "interval", "minutes": 15}) == {
            "type": "interval",
            "minutes": 15,
        }
        assert validate_schedule({"type": "manual"}) == {"type": "manual"}

    def test_get_task_list_formats_general_cron_and_exact_interval(self):
        from app.scheduler import Scheduler

        class FakeJob:
            def __init__(self, jid, name, trigger):
                self.id = jid
                self.name = name
                self.trigger = trigger
                self.next_run_time = datetime.now() + timedelta(minutes=30)

        class FakeAPS:
            def get_jobs(self):
                return [
                    FakeJob(
                        "c1",
                        "Cron General",
                        CronTrigger.from_crontab("*/15 * * * mon-fri"),
                    ),
                    FakeJob(
                        "c2",
                        "Cron Builtin",
                        CronTrigger(day_of_week="0", hour="4", minute="0", second="0"),
                    ),
                    FakeJob("i1", "Hourly", IntervalTrigger(hours=1)),
                ]

        sched = object.__new__(Scheduler)
        sched.aps_scheduler = FakeAPS()
        sched._Scheduler__running_tasks = []
        items = {row["job_id"]: row for row in sched.get_task_list()}
        assert items["c1"]["interval"] == "cron: */15 * * * mon-fri"
        assert items["c2"]["interval"] == "every Monday at 4:00"
        assert items["i1"]["interval"] == "every 1 hour"

    def test_configure_plugin_jobs_lifecycle_and_no_tasks(self, monkeypatch):
        from datetime import timezone
        from provider_hub import contributions, plugin_host
        from provider_hub.hooks import scheduler as plugin_sched

        class Store:
            def __init__(self):
                self.jobs = {
                    "plugin:p1:stale": SimpleNamespace(
                        id="plugin:p1:stale",
                        name="Old",
                        trigger=IntervalTrigger(hours=1),
                        next_run_time=datetime.now(),
                    ),
                    "builtin_sync": SimpleNamespace(
                        id="builtin_sync",
                        name="Sync",
                        trigger=IntervalTrigger(hours=2),
                        next_run_time=datetime(2026, 1, 1, 1, 0),
                    ),
                }

            def get_jobs(self):
                return list(self.jobs.values())

            def remove_job(self, jid):
                self.jobs.pop(jid, None)

            def add_job(self, func, **kw):
                self.jobs[kw["id"]] = SimpleNamespace(
                    id=kw["id"],
                    name=kw["name"],
                    trigger=kw["trigger"],
                    next_run_time=kw.get("next_run_time", datetime.now()),
                )

            def modify_job(self, jid, **kw):
                for k, v in kw.items():
                    setattr(self.jobs[jid], k, v)

        store = Store()
        monkeypatch.setattr(
            plugin_host,
            "load_installations",
            lambda: {"p1": {"manifest": {"name": "P1"}}},
        )
        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {
                "p1": {
                    "tasks": [
                        {
                            "id": "t1",
                            "name": "Sweep",
                            "schedule": {"type": "interval", "minutes": 30},
                        }
                    ]
                }
            },
        )
        assert (
            plugin_sched.configure_plugin_jobs(store, timezone.utc, no_tasks=False)
            is True
        )
        assert "plugin:p1:stale" not in store.jobs
        assert "plugin:p1:t1" in store.jobs
        assert store.jobs["builtin_sync"].next_run_time == datetime(2026, 1, 1, 1, 0)
        # Idempotent second call returns False
        assert (
            plugin_sched.configure_plugin_jobs(store, timezone.utc, no_tasks=False)
            is False
        )
        # no_tasks=True clears next_run_time on plugin job only
        assert (
            plugin_sched.configure_plugin_jobs(store, timezone.utc, no_tasks=True)
            is True
        )
        assert store.jobs["plugin:p1:t1"].next_run_time is None
        assert store.jobs["builtin_sync"].next_run_time == datetime(2026, 1, 1, 1, 0)


class TestContributionsAndPins:
    def test_validate_contributions_and_ambiguous_option(self, monkeypatch):
        from provider_hub import contributions
        from provider_hub.settings_schema import parse_settings_page

        page = parse_settings_page(
            {
                "slug": "p1",
                "title": "P1",
                "sections": [
                    {
                        "id": "s",
                        "title": "S",
                        "fields": [
                            {"key": "plain_sec", "type": "secret", "label": "Plain"},
                            {
                                "key": "webhook_secret",
                                "type": "secret",
                                "label": "Hook",
                                "host_only": True,
                            },
                        ],
                    }
                ],
            },
            plugin_id="p1",
        )
        with pytest.raises(ValueError, match="host_only"):
            contributions.validate_contributions(
                "p1",
                {
                    "webhooks": [
                        {
                            "id": "w1",
                            "enabled": True,
                            "require_signature": True,
                            "secret_field": "plain_sec",
                        }
                    ]
                },
                page=page,
            )
        with pytest.raises(ValueError, match="unsupported event"):
            contributions.validate_contributions(
                "p1", {"events": ["bogus_event"]}, page=page
            )

        ok = contributions.validate_contributions(
            "p1",
            {
                "webhooks": [{"id": "w1", "enabled": True, "require_signature": True}],
                "events": [{"event": "subtitle_downloaded", "priority": 50}],
                "selectable_options": {
                    "fallback_workflow": [{"id": "wf_a", "label": "WF A"}]
                },
            },
            page=page,
        )
        assert ok["webhooks"][0]["secret_field"] == "webhook_secret"

        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {
                "p1": {
                    "selectable_options": {
                        "fallback_workflow": [
                            {
                                "plugin_id": "p1",
                                "id": "shared",
                                "label": "A",
                                "description": "",
                            }
                        ]
                    }
                },
                "p2": {
                    "selectable_options": {
                        "fallback_workflow": [
                            {
                                "plugin_id": "p2",
                                "id": "shared",
                                "label": "B",
                                "description": "",
                            }
                        ]
                    }
                },
            },
        )
        assert (
            contributions.resolve_selectable_option("fallback_workflow", "shared")[0]
            == "ambiguous"
        )
        assert (
            contributions.resolve_selectable_option("fallback_workflow", "p1:shared")[0]
            == "ok"
        )
        assert (
            contributions.resolve_selectable_option("fallback_workflow", "missing")[0]
            == "missing_when_active"
        )

    def test_validate_workflow_pin(self):
        from subtitles.language_profiles import (
            ProfilePluginOptionError,
            validate_profile_plugin_options,
        )

        assert validate_profile_plugin_options(None) == {}
        assert validate_profile_plugin_options({"fallback_workflow": None}) == {}
        assert validate_profile_plugin_options({"fallback_workflow": "   "}) == {}
        assert validate_profile_plugin_options(
            {"fallback_workflow": "transcribe_repair"}
        ) == {"fallback_workflow": "transcribe_repair"}
        assert validate_profile_plugin_options(
            {"fallback_workflow": "workflow:transcribe_repair"}
        ) == {"fallback_workflow": "workflow:transcribe_repair"}
        for bad in ("A", "1bad", "a/b", "a:b:c", "x" * 70, 123):
            with pytest.raises(ProfilePluginOptionError):
                validate_profile_plugin_options({"fallback_workflow": bad})
        with pytest.raises(ProfilePluginOptionError):
            validate_profile_plugin_options("not-a-dict")


class TestEventsAndHostOps:
    def test_events_noop_depth_guard_and_host_workflow_antiloop(self, monkeypatch):
        from provider_hub import contributions, host_ops
        from provider_hub.hooks import events

        queued = []
        monkeypatch.setattr(
            "app.jobs_queue.jobs_queue.feed_jobs_pending_queue",
            lambda **kw: queued.append(kw) or 1,
        )
        monkeypatch.setattr(contributions, "list_subscribers", lambda ev: [])
        assert events.emit_plugin_event("subtitle_missing", {"id": 1}) is False
        assert queued == []

        monkeypatch.setattr(
            contributions, "list_subscribers", lambda ev: [(100, "wf", "workflow")]
        )
        token = host_ops._ACTIVE_CALL_STACK.set(("caller",))
        try:
            assert events.emit_plugin_event("subtitle_missing", {"id": 1}) is False
        finally:
            host_ops._ACTIVE_CALL_STACK.reset(token)

        ev_token = host_ops._EVENT_DEPTH.set(1)
        try:
            assert events.emit_plugin_event("subtitle_missing", {"id": 1}) is False
        finally:
            host_ops._EVENT_DEPTH.reset(ev_token)

        # Strips raw paths and attempted_transcriber_keys paths
        assert (
            events.emit_plugin_event(
                "subtitle_missing",
                {
                    "media_type": "movie",
                    "id": 42,
                    "video_path": "/secret/movie.mkv",
                    "attempted_transcriber_keys": {("/secret/movie.mkv", "eng")},
                },
            )
            is True
        )
        sent = queued[-1]["kwargs"]["payload"]
        assert "video_path" not in sent
        assert sent["attempted_transcriber_languages"] == ["eng"]

        # Provider excludes subscribers providing its required capability (legacy or generic) and itself
        from provider_hub import plugin_host

        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: [
                (50, "ai_repair", "post_processor"),
                (75, "custom_wf_prov", "subtitle_provider"),
                (100, "wf", "workflow"),
            ],
        )
        monkeypatch.setattr(
            events,
            "provider_traits",
            lambda _p: SimpleNamespace(
                generated_subtitle=True, skip_auto_translate=True, host_workflow=True
            ),
        )
        monkeypatch.setattr(
            plugin_host,
            "load_installations",
            lambda: {
                "custom_wf_prov": {"manifest": {"host_workflow": True}},
                "generic_prov": {"manifest": {"requires_provides": ["pipeline.v1"]}},
                "wf": {"manifest": {"provides": ["workflow.v1"]}},
                "generic_engine": {"manifest": {"provides": ["pipeline.v1"]}},
                "ai_repair": {"manifest": {"provides": []}},
            },
        )
        queued.clear()
        assert (
            events.enqueue_post_download_events(
                media_type="movie",
                item_id=10,
                subtitle_path=None,
                language="en",
                hi=False,
                forced=False,
                provider="custom_wf_prov",
                percent_score=100.0,
                is_upgrade=True,
                is_manual=False,
                profile_id=1,
                arr_instance_id=None,
                expected_file_version="1:2:3:4:5",
            )
            is True
        )
        assert len(queued) == 1
        assert queued[0]["kwargs"]["plugin_ids"] == ["ai_repair"]
        assert queued[0]["kwargs"]["events"] == [
            "subtitle_downloaded",
            "subtitle_upgraded",
        ]

        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: [
                (10, "ai_repair", "post_processor"),
                (20, "generic_engine", "extension"),
            ],
        )
        queued.clear()
        assert (
            events.enqueue_post_download_events(
                media_type="movie",
                item_id=11,
                subtitle_path=None,
                language="en",
                hi=False,
                forced=False,
                provider="generic_prov",
                percent_score=95.0,
                is_upgrade=False,
                is_manual=False,
                profile_id=1,
                arr_instance_id=None,
                expected_file_version="1:2:3:4:5",
            )
            is True
        )
        assert queued[0]["kwargs"]["plugin_ids"] == ["ai_repair"]

    def test_host_plugins_call_guards_recursion_and_video_path(self, monkeypatch):
        from provider_hub import host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError

        row = _make_live_row("target_p", "workflow", kind_api="bazarr.workflow.v1")
        monkeypatch.setattr(
            plugin_host, "installation", lambda pid: row if pid == "target_p" else None
        )
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, r: r is not None
        )

        with pytest.raises(HostCallError, match="Recursive"):
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "self_p",
                    "target_op": "run",
                    "request": {},
                },
                10.0,
                caller_id="self_p",
            )
        token = host_ops._ACTIVE_CALL_STACK.set(("a", "b"))
        try:
            with pytest.raises(HostCallError, match="depth"):
                host_ops.host_plugins_call(
                    {
                        "op": "call",
                        "plugin_id": "target_p",
                        "target_op": "run",
                        "request": {},
                    },
                    10.0,
                    caller_id="c",
                )
        finally:
            host_ops._ACTIVE_CALL_STACK.reset(token)

        with pytest.raises(HostCallError, match="not callable"):
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "target_p",
                    "target_op": "on_webhook",
                    "request": {},
                },
                10.0,
                caller_id="c",
            )

        with pytest.raises(HostCallError, match="video_path"):
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "target_p",
                    "target_op": "run",
                    "request": {"video_path": "/etc/passwd"},
                },
                10.0,
                caller_id="c",
            )


class TestPluginWebhookEndpoint:
    def _client(self, monkeypatch, api_key="test-api-key"):
        from api.webhooks.plugins import _BUCKETS, api_ns_webhooks_plugins
        from app.config import settings

        _BUCKETS.clear()
        monkeypatch.setattr(settings.auth, "apikey", api_key)
        app = Flask(__name__)
        api = Api(app, prefix="/api")
        api.add_namespace(api_ns_webhooks_plugins, path="/")
        return app.test_client()

    def test_header_checks_before_auth_and_hmac_verification(self, monkeypatch):
        from provider_hub import contributions, plugin_host
        from provider_hub.settings_schema import parse_settings_page

        client = self._client(monkeypatch)
        # 415 without API key, with Cache-Control: no-store
        r = client.post(
            "/api/webhooks/plugins/wf/h1",
            data="x=1",
            content_type="application/x-www-form-urlencoded",
        )
        assert r.status_code == 415
        assert "no-store" in r.headers.get("Cache-Control", "")

        # 413 declared content length without API key
        r = client.post(
            "/api/webhooks/plugins/wf/h1",
            data=b"{}" * 40000,
            content_type="application/json",
        )
        assert r.status_code == 413
        assert "no-store" in r.headers.get("Cache-Control", "")

        # 401 when apikey passed in query string
        r = client.post(
            "/api/webhooks/plugins/wf/h1?apikey=test-api-key",
            data="{}",
            content_type="application/json",
        )
        assert r.status_code == 401

        page = parse_settings_page(
            {
                "slug": "wf",
                "title": "WF",
                "sections": [
                    {
                        "id": "s",
                        "title": "S",
                        "fields": [
                            {
                                "key": "webhook_secret",
                                "type": "secret",
                                "label": "Secret",
                                "host_only": True,
                            }
                        ],
                    }
                ],
            },
            plugin_id="wf",
            kind_api="bazarr.workflow.v1",
        )
        row = _make_live_row("wf", "workflow", kind_api="bazarr.workflow.v1")
        ctx = SimpleNamespace(
            plugin_id="wf",
            kind="workflow",
            kind_api="bazarr.workflow.v1",
            page=page,
            row=row,
        )
        monkeypatch.setattr(
            plugin_host, "installation", lambda pid: row if pid == "wf" else None
        )
        monkeypatch.setattr(
            "api.webhooks.plugins.is_installation_active_and_enabled",
            lambda pid, r: True,
        )
        monkeypatch.setattr(
            contributions,
            "get_webhook",
            lambda pid, hid: (
                {
                    "id": "h1",
                    "enabled": True,
                    "require_signature": True,
                    "secret_field": "webhook_secret",
                    "rate_limit_per_minute": 30,
                }
                if hid == "h1"
                else None
            ),
        )
        monkeypatch.setattr(plugin_host, "context", lambda pid: ctx)
        monkeypatch.setattr(
            plugin_host,
            "effective_config",
            lambda _ctx: ({"note": ""}, {"webhook_secret": "s3cr3t"}),
        )
        seen_calls = []

        def fake_call(pid, op, params, **kw):
            seen_calls.append((pid, op, params, kw))
            return {"status": 202, "body": {"job_id": 99, "queued": 1}}

        monkeypatch.setattr(plugin_host, "call_plugin", fake_call)

        body = json.dumps({"media_type": "movie", "id": 1}).encode("utf-8")
        # Missing signature -> 401
        r = client.post(
            "/api/webhooks/plugins/wf/h1",
            data=body,
            content_type="application/json",
            headers={"X-API-KEY": "test-api-key"},
        )
        assert r.status_code == 401

        # Valid HMAC -> 202
        sig = "sha256=" + hmac.new(b"s3cr3t", body, hashlib.sha256).hexdigest()
        r = client.post(
            "/api/webhooks/plugins/wf/h1",
            data=body,
            content_type="application/json",
            headers={"X-API-KEY": "test-api-key", "X-Bazarr-Signature-256": sig},
        )
        assert r.status_code == 202
        assert r.get_json() == {"job_id": 99, "queued": 1}
        assert seen_calls[0][1] == "on_webhook"
        assert (
            seen_calls[0][2]["request"]["body_sha256"]
            == hashlib.sha256(body).hexdigest()
        )
        assert seen_calls[0][3].get("secrets") is None

        # Unknown hook -> 404
        r = client.post(
            "/api/webhooks/plugins/wf/missing",
            data=body,
            content_type="application/json",
            headers={"X-API-KEY": "test-api-key"},
        )
        assert r.status_code == 404

        # Invalid JSON (NaN) -> 400
        nan_body = b'{"x": NaN}'
        nan_sig = "sha256=" + hmac.new(b"s3cr3t", nan_body, hashlib.sha256).hexdigest()
        r = client.post(
            "/api/webhooks/plugins/wf/h1",
            data=nan_body,
            content_type="application/json",
            headers={"X-API-KEY": "test-api-key", "X-Bazarr-Signature-256": nan_sig},
        )
        assert r.status_code == 400


class TestPluginActionsApi:
    def test_list_and_preview_endpoints(self, monkeypatch):
        from api.subtitles.plugin_actions import api_ns_plugin_actions
        from app.config import settings
        from provider_hub import contributions, plugin_host

        monkeypatch.setattr(settings.auth, "apikey", "k")
        app = Flask(__name__)
        api = Api(app, prefix="/api")
        api.add_namespace(api_ns_plugin_actions, path="/")
        client = app.test_client()

        contribs = {
            "pp1": {
                "subtitle_actions": [
                    {
                        "plugin_id": "pp1",
                        "id": "repair",
                        "label": "Repair",
                        "description": "",
                        "op": "process",
                        "media_types": ["movie"],
                        "requires_existing_subtitle": True,
                        "group": "Plugin Tools",
                        "supports_preview": True,
                        "formats": ["srt"],
                        "profiles": [],
                    }
                ],
                "media_actions": [],
                "selectable_options": {
                    "fallback_workflow": [
                        {
                            "plugin_id": "pp1",
                            "id": "wf1",
                            "label": "WF1",
                            "description": "",
                        }
                    ]
                },
            }
        }
        monkeypatch.setattr(contributions, "all_contributions", lambda: contribs)
        monkeypatch.setattr(
            contributions,
            "get_plugin_contributions",
            lambda pid: contribs.get(pid, contributions.empty_contributions()),
        )
        monkeypatch.setattr(plugin_host, "load_installations", lambda: {})

        r = client.get("/api/subtitles/plugin-actions", headers={"X-API-KEY": "k"})
        assert r.status_code == 200
        data = r.get_json()
        assert len(data["subtitle_actions"]) == 1
        assert "has_workflow_provider" not in data
        assert data["option_slots"] == {
            "fallback_workflow": {
                "label": "Fallback Workflow",
                "description": "",
                "has_consumer": False,
            }
        }

        row = _make_live_row(
            "pp1", "post_processor", kind_api="bazarr.post_processor.v1"
        )
        monkeypatch.setattr(
            plugin_host, "installation", lambda pid: row if pid == "pp1" else None
        )
        monkeypatch.setattr(
            "api.subtitles.plugin_actions.is_installation_active_and_enabled",
            lambda pid, r: True,
        )
        ctx = SimpleNamespace(
            plugin_id="pp1",
            page=SimpleNamespace(fields={}),
            kind_api="bazarr.post_processor.v1",
        )
        monkeypatch.setattr(plugin_host, "context", lambda pid: ctx)
        monkeypatch.setattr(plugin_host, "effective_config", lambda _ctx: ({}, {}))
        monkeypatch.setattr(plugin_host, "_secrets_for", lambda *a, **kw: {})
        seen_calls = []

        def fake_call_plugin(pid, op, params, **kw):
            seen_calls.append((pid, op, params))
            return {
                "summary": "1 fixed",
                "diff": [],
                "content": "hi",
            }

        monkeypatch.setattr(plugin_host, "call_plugin", fake_call_plugin)

        r = client.post(
            "/api/subtitles/plugin-action/preview",
            json={
                "plugin_id": "pp1",
                "action_id": "repair",
                "content": "hello",
                "format": "srt",
                "language": "en",
            },
            headers={"X-API-KEY": "k"},
        )
        assert r.status_code == 200
        assert r.get_json()["summary"] == "1 fixed"
        assert seen_calls[-1][2]["request"]["action_id"] == "repair"

        # Invalid base64 -> 400
        r = client.post(
            "/api/subtitles/plugin-action/preview",
            json={
                "plugin_id": "pp1",
                "action_id": "repair",
                "content_b64": "!!!notb64!!!",
                "format": "srt",
            },
            headers={"X-API-KEY": "k"},
        )
        assert r.status_code == 400


class TestWireTransformMode:
    def test_wire_omits_transform_fields_by_default(self):
        from subtitles.tools.translate.runtime import wire
        from subtitles.tools.translate.runtime.request import LanguageSpec

        lang = LanguageSpec(code="en", name="English", script="Latn", rtl=False)
        req = wire.build_request(
            job_id="j1",
            source=lang,
            target=lang,
            lines=["hi"],
            media={},
            engine_settings={},
            connection=None,
            checkpoints={},
            budget=None,
        )
        assert "task_mode" not in req
        assert "system_prompt" not in req

        treq = wire.build_request(
            job_id="j2",
            source=lang,
            target=lang,
            lines=["hi"],
            media={},
            engine_settings={},
            connection=None,
            checkpoints={},
            budget=None,
            task_mode="transform",
            system_prompt="Fix typos.",
            chunk_size=25,
            overlap_context=2,
            model_override="gpt-4o-mini",
        )
        assert treq["task_mode"] == "transform"
        assert treq["system_prompt"] == "Fix typos."
        assert treq["chunk_size"] == 25
        assert treq["overlap_context"] == 2
        assert treq["model_override"] == "gpt-4o-mini"

    def test_write_atomically_conflict_and_backup(self, tmp_path, monkeypatch):
        from app.get_args import args
        from provider_hub.host_ops import ResolvedTarget, _write_subtitle_atomically
        from provider_hub.runtime.errors import HostCallError

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        monkeypatch.setattr(args, "config_dir", str(cfg_dir))
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"vid")
        srt = tmp_path / "movie.en.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nold\n", encoding="utf-8")
        rt = ResolvedTarget(
            media_type="movie",
            item_id=1,
            arr_instance_id=None,
            video_path=str(video),
            db_path=str(video),
            title="Movie",
            year=2025,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )

        def _forbid_log_extracted(*_a, **_kw):
            raise AssertionError("log_extracted must not be called")

        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.log_extracted", _forbid_log_extracted
        )
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None
        )
        monkeypatch.setattr("utilities.post_processing.set_chmod", lambda **kw: None)

        with pytest.raises(HostCallError, match="changed"):
            _write_subtitle_atomically(
                rt,
                content=b"new",
                language="en",
                hi=False,
                forced=False,
                fmt="srt",
                expected_file_version="0:0:0:0:0",
                create_backup=True,
                destination_override=str(srt),
            )
        assert "old" in srt.read_text(encoding="utf-8")

        dest, new_ver = _write_subtitle_atomically(
            rt,
            content=b"1\n00:00:01,000 --> 00:00:02,000\nupdated\n",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=None,
            create_backup=True,
            destination_override=str(srt),
        )
        assert dest == str(srt)
        assert new_ver is not None
        assert "updated" in srt.read_text(encoding="utf-8")
        backups = list((cfg_dir / "subtitle_backups").glob("*.bak"))
        assert len(backups) == 1
        assert "old" in backups[0].read_text(encoding="utf-8")

    def test_host_jobs_rejects_disallowed_op(self):
        from provider_hub.host_ops import host_jobs_call
        from provider_hub.runtime.errors import HostCallError

        with pytest.raises(HostCallError, match="target_op"):
            host_jobs_call(
                {"op": "enqueue", "target_op": "on_webhook", "request": {}}, 10.0
            )
        with pytest.raises(HostCallError, match="video_path"):
            host_jobs_call(
                {"op": "enqueue", "target_op": "run", "request": {"video_path": "/x"}},
                10.0,
            )

    def test_webhook_disabled_and_rate_limit(self, monkeypatch):
        from api.webhooks.plugins import _BUCKETS, api_ns_webhooks_plugins
        from app.config import settings
        from provider_hub import contributions, plugin_host

        _BUCKETS.clear()
        monkeypatch.setattr(settings.auth, "apikey", "k")
        app = Flask(__name__)
        api = Api(app, prefix="/api")
        api.add_namespace(api_ns_webhooks_plugins, path="/")
        client = app.test_client()

        row = _make_live_row("wf", "workflow", kind_api="bazarr.workflow.v1")
        monkeypatch.setattr(plugin_host, "installation", lambda pid: row)
        monkeypatch.setattr(
            "api.webhooks.plugins.is_installation_active_and_enabled",
            lambda pid, r: True,
        )
        monkeypatch.setattr(
            contributions, "get_webhook", lambda pid, hid: {"id": hid, "enabled": False}
        )
        r = client.post(
            "/api/webhooks/plugins/wf/h1",
            data=b"{}",
            content_type="application/json",
            headers={"X-API-KEY": "k"},
        )
        assert r.status_code == 403

        monkeypatch.setattr(
            contributions,
            "get_webhook",
            lambda pid, hid: {
                "id": hid,
                "enabled": True,
                "require_signature": False,
                "rate_limit_per_minute": 1,
            },
        )
        monkeypatch.setattr(
            plugin_host,
            "context",
            lambda pid: SimpleNamespace(page=SimpleNamespace(fields={})),
        )
        monkeypatch.setattr(plugin_host, "effective_config", lambda _c: ({}, {}))
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *a, **kw: {"status": 200, "body": {"ok": True}},
        )
        assert (
            client.post(
                "/api/webhooks/plugins/wf/h1",
                data=b"{}",
                content_type="application/json",
                headers={"X-API-KEY": "k"},
            ).status_code
            == 200
        )
        limited = client.post(
            "/api/webhooks/plugins/wf/h1",
            data=b"{}",
            content_type="application/json",
            headers={"X-API-KEY": "k"},
        )
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers

    def test_worker_session_suspends_heartbeat_during_host_call_and_cancels_on_fail(
        self,
    ):
        from provider_hub.runtime.session import SessionLimits, WorkerSession, _Request

        sess = object.__new__(WorkerSession)
        sess.name = "test"
        sess.limits = SessionLimits(heartbeat_timeout=0.05)
        sess._lock = threading.RLock()
        sess._stop = threading.Event()
        sess._closed = False
        sess._failure = None
        sess.process = None
        sess._call_queues = {}
        sess._call_pending = 1
        sess._write_started = None
        sess.last_frame_at = time.monotonic() - 10.0
        req = _Request(1, "run", time.monotonic() + 30.0, 1024, None, None)
        sess._requests = {1: req}
        failed = []
        sess._fail = lambda err, **kw: failed.append(err)
        sess._finish = lambda r, error=None: r.done.set()

        # Heartbeat timeout must be suspended while a host call is active.
        sess._tick()
        assert failed == []
        assert not req.cancelled.is_set()

        # When session actually fails, active request.cancelled is set.
        WorkerSession._fail(sess, RuntimeError("boom"), kill=False)
        assert req.cancelled.is_set()

    def test_dispatch_transform_mode_languages_and_rtl_skip(self):
        from subtitles.tools.translate.runtime import dispatch, wire
        from subtitles.tools.translate.runtime.request import LanguageSpec

        disp = object.__new__(dispatch.Dispatcher)
        spec_auto = dispatch.JobSpec(
            source_key="s",
            target_key="t",
            lines=["مرحبا"],
            source_language="auto",
            target_language="auto",
            transform_mode=True,
        )
        src, dst = disp._languages(spec_auto)
        assert dst.code == "auto"

        rtl_target = LanguageSpec(code="ar", name="Arabic", script="Arab", rtl=True)
        res = wire.EngineResult(status="ok", lines={0: "مرحبا بالعالم!"})
        out_transform, _ = disp._compose(spec_auto, res, rtl_target)
        spec_translate = dispatch.JobSpec(
            source_key="s",
            target_key="t",
            lines=["Hello world!"],
            source_language="en",
            target_language="ar",
            transform_mode=False,
        )
        out_translate, _ = disp._compose(spec_translate, res, rtl_target)
        assert out_transform == ["مرحبا بالعالم!"]
        assert "\u202b" in out_translate[0] or out_translate[0] != out_transform[0]


class TestReviewRegressions:
    def test_b1_host_jobs_rejects_underscore_keys_and_ignores_host_subtitle_path(
        self, tmp_path, monkeypatch
    ):
        from app.jobs_queue import JobFailed
        from provider_hub import host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError

        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("DO_NOT_READ", encoding="utf-8")
        with pytest.raises(HostCallError) as exc:
            host_ops.host_jobs_call(
                {
                    "op": "enqueue",
                    "target_op": "process",
                    "request": {"_host_subtitle_path": str(secret_file)},
                },
                timeout=5.0,
                caller_id="evil",
            )
        assert exc.value.code == "invalid"

        # Even if queued directly, _host_subtitle_path in request_payload is stripped/ignored.
        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: _make_live_row(
                pid, "post_processor", kind_api="bazarr.post_processor.v1"
            ),
        )
        monkeypatch.setattr(
            plugin_host,
            "context",
            lambda pid: SimpleNamespace(
                page=SimpleNamespace(
                    fields={}, origin_field=None, field_visible=lambda *a: False
                )
            ),
        )
        monkeypatch.setattr(plugin_host, "effective_config", lambda ctx: ({}, {}))
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, r: True
        )
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda t: host_ops.ResolvedTarget(
                media_type="movie",
                item_id=1,
                arr_instance_id=None,
                video_path=str(tmp_path / "m.mkv"),
                db_path="/m.mkv",
                title="M",
                year=2024,
                profile_id=1,
                series_id=None,
                scene_name=None,
                raw_subtitles=[],
                missing_subtitles=[],
                audio_language=[],
            ),
        )
        with pytest.raises(JobFailed):
            host_ops.run_queued_plugin_job(
                "evil",
                "process",
                {
                    "target": {"media_type": "movie", "id": 1},
                    "_host_subtitle_path": str(secret_file),
                    "subtitle_ref": {"language": "en"},
                },
            )
        assert secret_file.read_text(encoding="utf-8") == "DO_NOT_READ"

    def test_b2_spillover_rejects_nan_and_replaces_symlink_atomically(self, tmp_path):
        from provider_hub.capabilities import (
            HostTranslationCallError,
            _read_spillover_json,
            _write_spillover_json,
        )

        with pytest.raises(HostTranslationCallError):
            _write_spillover_json(tmp_path, "nan.json", {"x": float("nan")})
        (tmp_path / "bad.json").write_text('{"x": Infinity}', encoding="utf-8")
        with pytest.raises(HostTranslationCallError):
            _read_spillover_json(tmp_path, "bad.json")

        outside = tmp_path / "outside.json"
        outside.write_text('{"orig": true}', encoding="utf-8")
        link = tmp_path / "out.json"
        link.symlink_to(outside)
        _write_spillover_json(tmp_path, "out.json", {"ok": 1})
        assert not link.is_symlink()
        assert json.loads(outside.read_text(encoding="utf-8")) == {"orig": True}
        assert _read_spillover_json(tmp_path, "out.json") == {"ok": 1}

    def test_b4_run_plugin_task_binds_cleanly_in_add_job_from_function(
        self, monkeypatch
    ):
        import inspect
        from app.jobs_queue import jobs_queue
        from provider_hub.hooks import scheduler as plugin_scheduler

        captured = {}

        def fake_add_job(job_name, is_progress, wait_for_completion=False):
            frame = inspect.currentframe().f_back
            sig = inspect.signature(plugin_scheduler.run_plugin_task)
            bound = sig.bind(**frame.f_locals)
            captured["bound"] = dict(bound.arguments)
            captured["name"] = job_name

        monkeypatch.setattr(jobs_queue, "add_job_from_function", fake_add_job)
        plugin_scheduler.run_plugin_task(
            "workflow", "nightly", "Nightly sweep", wait_for_completion=False
        )
        assert captured["bound"]["plugin_id"] == "workflow"
        assert captured["bound"]["task_id"] == "nightly"
        assert captured["name"] == "Nightly sweep"

    def test_b5_pricing_keys_and_no_model_overwrite_on_dispatch(self, monkeypatch):
        from provider_hub import capabilities
        from subtitles.tools.translate.runtime import dispatch, wire

        fake_conn = SimpleNamespace(
            id=7,
            instance_id=1,
            backend_type="openrouter",
            model="base-model",
            plugin_id="ai_translator",
            enabled=True,
            price_input_per_million=0.0,
            price_output_per_million=0.0,
        )

        # Verify tight budget excludes mismatched override unless resolved (0, 0).
        disp = object.__new__(dispatch.Dispatcher)
        disp.resolve_model_pricing = lambda c, m: (
            (0.0, 0.0) if m.endswith(":free") else (1.0, 2.0)
        )
        disp.limits = lambda: SimpleNamespace(month_cap=10.0, job_cap=None)
        disp.routing = SimpleNamespace(pop_start=lambda *a: None)
        disp._languages = lambda s: (
            SimpleNamespace(code="en"),
            SimpleNamespace(code="en"),
        )
        disp._candidates = lambda *a, **kw: [fake_conn]
        disp._job_budget = lambda *a: SimpleNamespace(status=dispatch.MONTH_SPENT)
        spec_paid = dispatch.JobSpec(
            source_key="s",
            target_key="t",
            lines=["hi"],
            source_language="en",
            target_language="en",
            model_override="  paid-model ",
        )
        with pytest.raises(dispatch.AttemptFailure) as cap_exc:
            disp._run_plugin(
                spec_paid,
                SimpleNamespace(instance=SimpleNamespace(id=1)),
                SimpleNamespace(plugin_id="ai_translator", name="AI"),
                SimpleNamespace(ledger_id=1),
                None,
                None,
                None,
            )
        assert cap_exc.value.error_class == dispatch.fail.MONTH_CAP

        # Verify _attempt does NOT overwrite conn_settings["model"] when model_override differs.
        built_req = {}

        class _StopAfterBuild(RuntimeError):
            pass

        monkeypatch.setattr(
            wire,
            "connection_wire",
            lambda conn, settings: {"id": conn.id, "settings": dict(settings)},
        )

        def fake_build_request(**kw):
            built_req.update(kw)
            raise _StopAfterBuild()

        monkeypatch.setattr(wire, "build_request", fake_build_request)
        disp_attempt = object.__new__(dispatch.Dispatcher)
        disp_attempt.resolve_model_pricing = lambda c, m: (1.5, 4.5)
        disp_attempt.limits = lambda: SimpleNamespace(month_cap=10.0, job_cap=None)
        disp_attempt.store = SimpleNamespace(
            settings_of=lambda obj: {"model": "base-model"} if obj is fake_conn else {}
        )
        disp_attempt.session = None
        disp_attempt.clock = lambda: 0.0
        disp_attempt.monotonic = lambda: 0.0
        disp_attempt.plugins = lambda pid: SimpleNamespace(plugin_id=pid, name="AI")
        disp_attempt._remaining_budget = lambda ledger, state: 5.0
        disp_attempt._secrets = lambda *a: {}
        fake_jobs = SimpleNamespace(finished_batches=lambda ledger_id: {})
        fake_state = SimpleNamespace(
            ledger_id=1, job_id=None, watch=SimpleNamespace(activity=lambda: None)
        )
        with pytest.raises(_StopAfterBuild):
            disp_attempt._attempt(
                spec_paid,
                fake_state,
                fake_jobs,
                None,
                SimpleNamespace(id=1),
                SimpleNamespace(plugin_id="ai_translator", name="AI"),
                fake_conn,
                SimpleNamespace(code="en"),
                SimpleNamespace(code="en"),
            )
        assert built_req["connection"]["settings"]["model"] == "base-model"
        assert built_req["connection"]["settings"]["price_input_per_million"] == 1.5
        assert built_req["connection"]["settings"]["price_output_per_million"] == 4.5
        assert built_req["model_override"] == "paid-model"

        # Verify _resolve_model_pricing accepts prompt_price/completion_price (USD per 1M).
        captured_prices = {}

        class FakeDispatcher:
            def __init__(self, resolve_model_pricing=None):
                captured_prices["val"] = resolve_model_pricing(
                    fake_conn, "openrouter/model-x"
                )

            def run(self, spec):
                return SimpleNamespace(
                    kind="ok",
                    lines=["fixed"],
                    model="openrouter/model-x",
                    partial_error=None,
                    complete=None,
                )

        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.dispatch.Dispatcher", FakeDispatcher
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.settings_service.TranslatorSettingsService.options",
            lambda self, iid, bt, field, saved: {
                "items": [
                    {
                        "id": "openrouter/model-x",
                        "prompt_price": 0.15,
                        "completion_price": 0.6,
                    }
                ]
            },
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.settings_of",
            lambda self, conn: {"model": "base-model"},
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.get_instance",
            lambda self, iid, fresh=False: SimpleNamespace(
                id=iid, plugin_id="ai_translator"
            ),
        )
        reply = capabilities.host_ai_transform_call(
            {
                "op": "transform_lines",
                "lines": ["raw"],
                "language": "en",
                "system_prompt": "Fix",
                "model_override": "openrouter/model-x",
            },
            timeout=10.0,
        )
        assert captured_prices["val"] == (0.15, 0.6)
        assert reply["lines"] == ["fixed"]

    def test_b6_content_file_rejected_without_temp_dir_and_staged_in_call_plugin(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError

        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: _make_live_row(
                pid, "post_processor", kind_api="bazarr.post_processor.v1"
            ),
        )
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, r: True
        )
        with pytest.raises(HostCallError) as exc:
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "ai_repair",
                    "target_op": "process",
                    "request": {"content_file": "x.json"},
                },
                timeout=5.0,
                caller_id="workflow",
                call_temp_dir=None,
            )
        assert exc.value.code == "invalid"

    def test_b7_async_provider_pool_propagates_search_context(self):
        from provider_hub.capabilities import (
            current_search_context,
            host_search_context,
        )
        from subliminal_patch.core import SZAsyncProviderPool

        seen = []

        class MiniPool(SZAsyncProviderPool):
            def __init__(self):
                self.providers = ["p1", "p2"]
                self.max_workers = 2

            def list_subtitles_provider(
                self, provider, video, languages, discard_on_failure=True
            ):
                ctx = current_search_context()
                seen.append((provider, ctx.get("profile_options") if ctx else None))
                return provider, []

        pool = MiniPool()
        with host_search_context(
            profile_options={"fallback_workflow": "workflow:demo"}
        ):
            pool.list_subtitles(object(), set())
        assert sorted(seen) == [
            ("p1", {"fallback_workflow": "workflow:demo"}),
            ("p2", {"fallback_workflow": "workflow:demo"}),
        ]

    def test_i2_call_plugin_gates_secrets_by_method_spec(self, tmp_path, monkeypatch):
        from provider_hub import plugin_host
        from provider_hub.runtime import pool as rt_pool, session as rt_session

        submitted = {}

        class FakeHandle:
            def add_done_callback(self, cb):
                pass

            def wait(self, timeout=None):
                return SimpleNamespace(result={"ok": True}, state="ok", error=None)

        class FakeSession:
            def __init__(self, **kw):
                pass

            def start(self):
                pass

            def submit(self, op, params, timeout=None, secrets=None, on_progress=None):
                submitted["secrets"] = secrets
                return FakeHandle()

            def close(self):
                pass

        resolved = plugin_host.ResolvedWorker(
            plugin_id="wf",
            interpreter=tmp_path / "py",
            bundle=tmp_path,
            entry="m:C",
            manifest={"kind_api": "bazarr.workflow.v1"},
            kind="workflow",
        )
        monkeypatch.setattr(plugin_host, "require_worker", lambda pid: resolved)
        monkeypatch.setattr(
            plugin_host,
            "plugin_dirs",
            lambda pid: (tmp_path / "run", tmp_path / "data"),
        )
        monkeypatch.setattr(plugin_host, "call_ports", lambda **kw: ())
        monkeypatch.setattr(rt_pool, "launcher_spawn", lambda fn, **kw: fn)
        monkeypatch.setattr(rt_session, "WorkerSession", FakeSession)
        plugin_host.call_plugin(
            "wf",
            "run",
            {"request": {}},
            secrets={"api_key": "leak"},
            apply_grants=False,
        )
        assert submitted["secrets"] is None

    def test_i3_non_ascii_webhook_signature_returns_false_not_typeerror(self):
        from flask import Flask
        from api.webhooks.plugins import _verify_signature
        from provider_hub.settings_schema import parse_settings_page

        page = parse_settings_page(
            {
                "slug": "p",
                "title": "P",
                "sections": [
                    {
                        "id": "s",
                        "title": "S",
                        "fields": [
                            {
                                "key": "ws",
                                "type": "secret",
                                "label": "S",
                                "host_only": True,
                            }
                        ],
                    }
                ],
            },
            plugin_id="p",
            kind_api="bazarr.extension.v1",
        )
        ctx = SimpleNamespace(page=page)
        app = Flask(__name__)
        with app.test_request_context(headers={"X-Bazarr-Signature-256": "sha256=ééé"}):
            assert _verify_signature(ctx, "ws", b"{}", {"ws": "secret"}) is False

    def test_i6_transcriber_attempt_key_normalizes_alpha2_and_auto(self, tmp_path):
        import os as _os
        from provider_hub.capabilities import (
            transcriber_attempt_key,
            was_transcriber_attempted,
        )

        vid = str(tmp_path / "ep.mkv")
        assert transcriber_attempt_key(vid, "en") == (_os.path.realpath(vid), "eng")
        attempted = {transcriber_attempt_key(vid, "auto")}
        assert (
            was_transcriber_attempted(attempted, vid, SimpleNamespace(alpha3="hun"))
            is True
        )

    def test_i7_and_x1_pinned_workflow_owner_and_match_ambiguity(self, monkeypatch):
        from provider_hub import capabilities, contributions, host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError

        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {
                "wf_a": {
                    "selectable_options": {
                        "fallback_workflow": [
                            {"id": "shared", "label": "S", "plugin_id": "wf_a"},
                            {"id": "only_a", "label": "A", "plugin_id": "wf_a"},
                        ]
                    }
                },
                "wf_b": {
                    "selectable_options": {
                        "fallback_workflow": [
                            {"id": "shared", "label": "S", "plugin_id": "wf_b"}
                        ]
                    }
                },
            },
        )
        with pytest.raises(HostCallError):
            host_ops._check_pinned_option_allowed(
                "fallback_workflow", "wf_b", {"action_id": "only_a"}, "only_a"
            )
        with pytest.raises(HostCallError):
            host_ops._check_pinned_option_allowed(
                "fallback_workflow", "wf_a", {"option_id": "ghost"}, "ghost"
            )
        host_ops._check_pinned_option_allowed(
            "fallback_workflow", "wf_a", {"action_id": "only_a"}, "only_a"
        )
        host_ops._check_pinned_option_allowed(
            "fallback_workflow", "wf_a", {"option_id": "only_a"}, "only_a"
        )
        with pytest.raises(HostCallError) as exc_legacy:
            host_ops._check_pinned_option_allowed(
                "fallback_workflow", "wf_a", {"workflow_id": "only_a"}, "only_a"
            )
        assert exc_legacy.value.code == "denied"

        caller_row = {
            "provider_id": "custom_caller",
            "kind": "subtitle_provider",
            "state": "active",
            "manifest": {"requires_option_slot": "fallback_workflow"},
        }
        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: (
                caller_row
                if pid == "custom_caller"
                else _make_live_row(pid, "workflow", kind_api="bazarr.workflow.v1")
            ),
        )
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, r: True
        )
        with capabilities.host_search_context(
            profile_options={"fallback_workflow": "shared"}
        ):
            res = host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "wf_a",
                    "target_op": "match",
                    "request": {},
                },
                timeout=5.0,
                caller_id="custom_caller",
            )
            assert res == {
                "candidates": [],
                "ambiguous": True,
                "is_upgrade": False,
                "search_context": {
                    "is_upgrade": False,
                    "profile_id": None,
                    "profile_options": {"fallback_workflow": "shared"},
                },
            }
        with capabilities.host_search_context(
            profile_options={"fallback_workflow": "only_a"}
        ):
            wrong_owner = host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "wf_b",
                    "target_op": "match",
                    "request": {},
                },
                timeout=5.0,
                caller_id="custom_caller",
            )
            assert wrong_owner["candidates"] == []
            assert "pinned_workflow_id" not in wrong_owner
            assert wrong_owner["search_context"]["profile_options"] == {
                "fallback_workflow": "only_a"
            }
        with pytest.raises(HostCallError):
            host_ops._check_pinned_option_allowed(
                "fallback_workflow",
                "wf_a",
                {"action_id": "manual_only"},
                "wf_a:manual_only",
            )

    def test_transcribe_reads_content_b64_and_output_language(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops

        vid = tmp_path / "ep.mkv"
        vid.write_bytes(b"video")
        rt = host_ops.ResolvedTarget(
            media_type="episode",
            item_id=1,
            arr_instance_id=None,
            video_path=str(vid),
            db_path=str(vid),
            title="Ep",
            year=2024,
            profile_id=1,
            series_id=1,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=["eng"],
        )
        monkeypatch.setattr(host_ops, "resolve_media_target", lambda t: rt)
        import base64 as _b64

        srt = "1\n00:00:01,000 --> 00:00:02,000\nHello\n"
        monkeypatch.setattr(
            "subtitles.whisper_runtime.transcribe_video",
            lambda *a, **kw: {
                "content_b64": _b64.b64encode(srt.encode()).decode("ascii"),
                "output_language": "en",
                "format": "srt",
            },
        )
        out = host_ops.host_subtitles_call(
            {
                "op": "transcribe",
                "target": {"media_type": "episode", "id": 1},
                "target_language": "en",
            },
            timeout=10.0,
        )
        assert _b64.b64decode(out["content_b64"]).decode() == srt
        assert out["language"] == "en"

    def test_i8_post_download_stops_on_external_delete(self, tmp_path, monkeypatch):
        from provider_hub.hooks import events

        sub = tmp_path / "a.en.srt"
        sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
        called = []

        def fake_call(pid, ev, job_id=None, version_tracker=None):
            called.append(pid)
            sub.unlink()
            return True

        monkeypatch.setattr(events, "_call_subscriber", fake_call)
        from subtitles.tools.subsync_engines import regular_subtitle_version

        ver = events.serialize_file_version(regular_subtitle_version(str(sub)))
        events._deliver_post_download_job(
            ["subtitle_downloaded"],
            {"file_version": ver},
            ["p1", "p2"],
            subtitle_path=str(sub),
        )
        assert called == ["p1"]

    def test_i17_contributions_fail_closed_and_cache_only_check(self, monkeypatch):
        from provider_hub import contributions

        with pytest.raises(ValueError):
            contributions.validate_contributions(
                "p",
                {
                    "webhooks": [
                        {"id": "default", "enabled": True, "require_signature": True}
                    ]
                },
                page=None,
            )
        contributions.invalidate()
        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: (_ for _ in ()).throw(AssertionError("should not spawn")),
        )
        assert contributions.has_cached_subscribers("subtitle_downloaded") is False

    def test_i18_find_indexed_subtitle_requires_matching_language_and_version(
        self, monkeypatch
    ):
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError

        rt = host_ops.ResolvedTarget(
            media_type="movie",
            item_id=1,
            arr_instance_id=None,
            video_path="/m.mkv",
            db_path="/m.mkv",
            title="M",
            year=2024,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )
        monkeypatch.setattr(
            host_ops,
            "_subtitle_entries",
            lambda _rt: [
                (
                    {
                        "language": "fr",
                        "hi": False,
                        "forced": False,
                        "embedded": False,
                        "file_version": "1:2:3:4:5",
                    },
                    "/m.fr.srt",
                ),
                (
                    {
                        "language": "en",
                        "hi": False,
                        "forced": False,
                        "embedded": False,
                        "file_version": "9:9:9:9:9",
                    },
                    "/m.en.srt",
                ),
            ],
        )
        with pytest.raises(HostCallError) as exc:
            host_ops._find_indexed_subtitle(
                rt, {"language": "en", "file_version": "1:2:3:4:5"}
            )
        assert exc.value.code == "conflict"

    def test_i18_find_indexed_subtitle_disambiguates_by_filename_and_rejects_ambiguous(
        self, monkeypatch
    ):
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError

        rt = host_ops.ResolvedTarget(
            media_type="movie",
            item_id=1,
            arr_instance_id=None,
            video_path="/movies/movie.mkv",
            db_path="/movies/movie.mkv",
            title="Movie",
            year=2024,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )
        monkeypatch.setattr(
            host_ops,
            "_subtitle_entries",
            lambda _rt: [
                (
                    {
                        "language": "en",
                        "hi": False,
                        "forced": False,
                        "embedded": False,
                        "format": "srt",
                        "filename": "movie.en.srt",
                        "file_version": "1:1:1:1:1",
                    },
                    "/movies/movie.en.srt",
                ),
                (
                    {
                        "language": "en",
                        "hi": False,
                        "forced": False,
                        "embedded": False,
                        "format": "ass",
                        "filename": "movie.en.ass",
                        "file_version": "2:2:2:2:2",
                    },
                    "/movies/movie.en.ass",
                ),
            ],
        )

        # Ambiguous ref without filename or format must be refused.
        with pytest.raises(HostCallError) as ambiguous:
            host_ops._find_indexed_subtitle(
                rt, {"language": "en", "hi": False, "forced": False}
            )
        assert ambiguous.value.code == "invalid"

        # Disambiguated by filename resolves exact selected subtitle.
        desc, mapped = host_ops._find_indexed_subtitle(
            rt,
            {
                "language": "en",
                "hi": False,
                "forced": False,
                "filename": "movie.en.ass",
            },
        )
        assert mapped == "/movies/movie.en.ass"
        assert desc["format"] == "ass"

        # Traversal or path separators in filename are refused.
        with pytest.raises(HostCallError) as traversal:
            host_ops._find_indexed_subtitle(
                rt, {"language": "en", "filename": "../movie.en.ass"}
            )
        assert traversal.value.code == "invalid"

    def test_read_regular_file_capped_with_version_captures_atomic_version_and_detects_race(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError
        from subtitles.tools import subsync_engines

        sub = tmp_path / "movie.en.srt"
        sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nOriginal\n", encoding="utf-8")

        data, version = host_ops._read_regular_file_capped_with_version(str(sub))
        assert b"Original" in data
        assert version == host_ops._serialize_version(
            subsync_engines.regular_subtitle_version(str(sub))
        )

        # Simulate concurrent replacement of path while reading.
        real_version = subsync_engines.regular_subtitle_version
        monkeypatch.setattr(
            subsync_engines,
            "regular_subtitle_version",
            lambda p: (999, 999, 999, 999, 999) if p == str(sub) else real_version(p),
        )
        with pytest.raises(HostCallError) as conflict:
            host_ops._read_regular_file_capped_with_version(str(sub))
        assert conflict.value.code == "conflict"

    def test_v1_inline_over_512k_and_v2_spillover_over_512k(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import capabilities, host_ops, plugin_host

        big_b64 = "A" * (capabilities._SPILLOVER_INLINE_LIMIT + 1024)
        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: _make_live_row(
                pid, "workflow", kind_api="bazarr.workflow.v1", trusted=False
            ),
        )
        monkeypatch.setattr(
            plugin_host, "context", lambda pid: SimpleNamespace(page=None)
        )
        monkeypatch.setattr(plugin_host, "effective_config", lambda ctx: ({}, {}))
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, r: True
        )
        monkeypatch.setattr(capabilities, "live_trust", lambda pid: False)
        monkeypatch.setattr(
            plugin_host, "call_plugin", lambda *a, **kw: {"content_b64": big_b64}
        )

        # v1 provider worker (call_temp_dir=None, 16 MiB inline reply pipe): stays inline.
        v1_res = host_ops.host_plugins_call(
            {"op": "call", "plugin_id": "wf", "target_op": "run", "request": {}},
            timeout=5.0,
            caller_id="workflow_provider",
            call_temp_dir=None,
        )
        assert v1_res["content_b64"] == big_b64

        # v2 framed worker (call_temp_dir set): spills to content_file.
        v2_res = host_ops.host_plugins_call(
            {"op": "call", "plugin_id": "wf", "target_op": "run", "request": {}},
            timeout=5.0,
            caller_id="other_plugin",
            call_temp_dir=tmp_path,
        )
        assert "content_b64" not in v2_res
        assert capabilities._read_spillover_json(tmp_path, v2_res["content_file"]) == {
            "content_b64": big_b64
        }

    def test_save_copy_suffix_preserves_original_and_checks_version(
        self, tmp_path, monkeypatch
    ):
        from app.get_args import args
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError
        from subtitles.tools.subsync_engines import regular_subtitle_version

        monkeypatch.setattr(args, "config_dir", str(tmp_path / "cfg"))
        vid = tmp_path / "Movie.mkv"
        vid.write_bytes(b"v")
        orig = tmp_path / "Movie.en.srt"
        orig.write_text("original", encoding="utf-8")
        ver = host_ops._serialize_version(regular_subtitle_version(str(orig)))
        rt = host_ops.ResolvedTarget(
            media_type="movie",
            item_id=1,
            arr_instance_id=None,
            video_path=str(vid),
            db_path=str(vid),
            title="Movie",
            year=2024,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )

        def _forbid_log_extracted(*_a, **_kw):
            raise AssertionError("log_extracted must not be called")

        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.log_extracted", _forbid_log_extracted
        )
        dest, _ = host_ops._write_subtitle_atomically(
            rt,
            content=b"repaired",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=ver,
            create_backup=False,
            destination_override=str(orig),
            save_copy_suffix="repaired",
        )
        assert dest.endswith("Movie.repaired.en.srt")
        assert orig.read_text(encoding="utf-8") == "original"
        assert (tmp_path / "Movie.repaired.en.srt").read_text(
            encoding="utf-8"
        ) == "repaired"

        with pytest.raises(HostCallError) as exc:
            host_ops._write_subtitle_atomically(
                rt,
                content=b"repaired2",
                language="en",
                hi=False,
                forced=False,
                fmt="srt",
                expected_file_version="0:0:0:0:0",
                create_backup=False,
                destination_override=str(orig),
                save_copy_suffix="repaired",
            )
        assert exc.value.code == "conflict"

    def test_delta_regressions_spillover_bundle_false_jid_hi_suffix_and_uncapped_override(
        self, tmp_path, monkeypatch
    ):
        from app.get_args import args
        from app.jobs_queue import jobs_queue
        from provider_hub import capabilities, host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError
        from subtitles.tools.translate.runtime import dispatch, wire

        # 1. Both content_b64 and srt_b64 > 512 KiB packed into ONE content_file for v2 caller; settings-less plugin (404 context) works.
        chunk = "A" * (capabilities._SPILLOVER_INLINE_LIMIT + 512)
        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: _make_live_row(pid, "workflow", kind_api="bazarr.workflow.v1"),
        )
        monkeypatch.setattr(
            plugin_host,
            "context",
            lambda pid: (_ for _ in ()).throw(
                plugin_host.PluginHostError("no settings", status_code=404)
            ),
        )
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda pid, r: True
        )
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *a, **kw: {"content_b64": chunk, "srt_b64": chunk},
        )
        v2 = host_ops.host_plugins_call(
            {"op": "call", "plugin_id": "wf", "target_op": "run", "request": {}},
            timeout=5.0,
            caller_id="other",
            call_temp_dir=tmp_path,
        )
        assert "content_b64" not in v2 and "srt_b64" not in v2
        assert capabilities._read_spillover_json(tmp_path, v2["content_file"]) == {
            "content_b64": chunk,
            "srt_b64": chunk,
        }

        # Combined > 16 MiB rejected for v1 inline caller.
        huge = "B" * (10 * 1024 * 1024)
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *a, **kw: {"content_b64": huge, "srt_b64": huge},
        )
        with pytest.raises(HostCallError) as size_exc:
            host_ops.host_plugins_call(
                {"op": "call", "plugin_id": "wf", "target_op": "run", "request": {}},
                timeout=5.0,
                caller_id="workflow_provider",
                call_temp_dir=None,
            )
        assert size_exc.value.code == "failed"

        # 2. Duplicate feed_jobs_pending_queue returning False does not consume a slot.
        monkeypatch.setattr(jobs_queue, "feed_jobs_pending_queue", lambda **kw: False)
        host_ops._ENQUEUED_BY_PLUGIN.pop("dup_plugin", None)
        host_ops.host_jobs_call(
            {"op": "enqueue", "target_op": "run", "request": {}},
            timeout=5.0,
            caller_id="dup_plugin",
        )
        assert host_ops._ENQUEUED_BY_PLUGIN.get("dup_plugin") == set()

        # 3. keep_original_and_save_copy preserves trailing .en.hi tokens.
        monkeypatch.setattr(args, "config_dir", str(tmp_path / "cfg2"))
        vid = tmp_path / "Show.mkv"
        vid.write_bytes(b"v")
        orig = tmp_path / "Show.en.hi.srt"
        orig.write_text("orig", encoding="utf-8")
        rt = host_ops.ResolvedTarget(
            media_type="episode",
            item_id=1,
            arr_instance_id=None,
            video_path=str(vid),
            db_path=str(vid),
            title="Show",
            year=2024,
            profile_id=1,
            series_id=1,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )

        def _forbid_log_extracted(*_a, **_kw):
            raise AssertionError("log_extracted must not be called")

        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.log_extracted", _forbid_log_extracted
        )
        dest, _ = host_ops._write_subtitle_atomically(
            rt,
            content=b"rep",
            language="en",
            hi=True,
            forced=False,
            fmt="srt",
            expected_file_version=None,
            create_backup=False,
            destination_override=str(orig),
            save_copy_suffix="repaired",
        )
        assert dest.endswith("Show.repaired.en.hi.srt")

        # 4. Uncapped unresolved model_override preserves base connection price keys (so open() never sees None or fails requires_price).
        built = {}

        class _Stop(RuntimeError):
            pass

        fake_conn = SimpleNamespace(
            id=9,
            instance_id=1,
            backend_type="custom",
            model="base",
            plugin_id="ai_translator",
        )
        monkeypatch.setattr(
            wire, "connection_wire", lambda c, s: {"id": c.id, "settings": dict(s)}
        )
        monkeypatch.setattr(
            wire,
            "build_request",
            lambda **kw: (built.update(kw), (_ for _ in ()).throw(_Stop())),
        )
        d = object.__new__(dispatch.Dispatcher)
        d.resolve_model_pricing = lambda c, m: None
        d.limits = lambda: SimpleNamespace(month_cap=None, job_cap=None)
        d.store = SimpleNamespace(
            settings_of=lambda o: (
                {
                    "model": "base",
                    "price_input_per_million": 3.0,
                    "price_output_per_million": 15.0,
                }
                if o is fake_conn
                else {}
            )
        )
        d.session = None
        d.clock = lambda: 0.0
        d.monotonic = lambda: 0.0
        d.plugins = lambda pid: SimpleNamespace(plugin_id=pid, name="AI")
        d._remaining_budget = lambda *a: None
        d._secrets = lambda *a: {}
        spec = dispatch.JobSpec(
            source_key="s",
            target_key="t",
            lines=["hi"],
            source_language="en",
            target_language="en",
            model_override="custom-uncapped",
        )
        with pytest.raises(_Stop):
            d._attempt(
                spec,
                SimpleNamespace(
                    ledger_id=1,
                    job_id=None,
                    watch=SimpleNamespace(activity=lambda: None),
                ),
                SimpleNamespace(finished_batches=lambda lid: {}),
                None,
                SimpleNamespace(id=1),
                SimpleNamespace(plugin_id="ai_translator", name="AI"),
                fake_conn,
                SimpleNamespace(code="en"),
                SimpleNamespace(code="en"),
            )
        assert built["connection"]["settings"]["price_input_per_million"] == 3.0
        assert built["connection"]["settings"]["price_output_per_million"] == 15.0
        assert built["connection"]["settings"]["model"] == "base"
        assert built["model_override"] == "custom-uncapped"


class TestSdk020Upgrades:
    def test_dynamic_choice_and_self_dependency_rejection(self):
        from provider_hub.manifest import ManifestValidationError
        from provider_hub.settings_schema import (
            coerce_value,
            parse_settings_page,
        )

        page = parse_settings_page(
            {
                "title": "Dynamic Choice",
                "sections": [
                    {
                        "id": "main",
                        "title": "Main",
                        "fields": [
                            {
                                "key": "conn",
                                "type": "choice",
                                "label": "Connection",
                                "options_op": "options",
                                "options_autoload": True,
                            },
                            {
                                "key": "model",
                                "type": "choice",
                                "label": "Model",
                                "options_op": "options",
                                "options_depends_on": ["conn"],
                                "free_text": True,
                                "max_length": 32,
                            },
                            {
                                "key": "preset",
                                "type": "choice",
                                "label": "Preset",
                                "options": [{"value": "fast", "label": "Fast"}],
                                "free_text": True,
                            },
                        ],
                    }
                ],
            },
            plugin_id="dyn_test",
        )
        assert page.defaults()["conn"] == ""
        assert page.defaults()["model"] == ""
        assert coerce_value(page.fields["conn"], "conn-42") == "conn-42"
        assert coerce_value(page.fields["model"], "custom-model") == "custom-model"
        assert coerce_value(page.fields["preset"], "my-custom") == "my-custom"
        with pytest.raises(ValueError, match="at most 32"):
            coerce_value(page.fields["model"], "x" * 33)
        with pytest.raises(ValueError):
            coerce_value(page.fields["conn"], ["bad"])
        with pytest.raises(ValueError):
            coerce_value(page.fields["conn"], True)

        # Static choice without options or options_op is still rejected.
        with pytest.raises(ManifestValidationError, match="options or options_op"):
            parse_settings_page(
                {
                    "title": "Bad",
                    "sections": [
                        {
                            "id": "main",
                            "title": "Main",
                            "fields": [{"key": "c", "type": "choice", "label": "C"}],
                        }
                    ],
                },
                plugin_id="bad_c",
            )

        # Self-dependency in options_depends_on is rejected.
        with pytest.raises(ManifestValidationError, match="cannot depend on itself"):
            parse_settings_page(
                {
                    "title": "Bad",
                    "sections": [
                        {
                            "id": "main",
                            "title": "Main",
                            "fields": [
                                {
                                    "key": "c",
                                    "type": "choice",
                                    "label": "C",
                                    "options_op": "options",
                                    "options_depends_on": ["c"],
                                }
                            ],
                        }
                    ],
                },
                plugin_id="bad_self",
            )

        # free_text / options_autoload rejected on non-picker types.
        with pytest.raises(ManifestValidationError, match="free_text"):
            parse_settings_page(
                {
                    "title": "Bad",
                    "sections": [
                        {
                            "id": "main",
                            "title": "Main",
                            "fields": [
                                {
                                    "key": "t",
                                    "type": "text",
                                    "label": "T",
                                    "free_text": True,
                                }
                            ],
                        }
                    ],
                },
                plugin_id="bad_ft",
            )

    def test_object_list_schema_and_coercion(self):
        from provider_hub.manifest import ManifestValidationError
        from provider_hub.settings_schema import (
            coerce_value,
            parse_settings_page,
            sanitize_config_patch,
        )

        page = parse_settings_page(
            {
                "title": "Rules",
                "sections": [
                    {
                        "id": "main",
                        "title": "Main",
                        "fields": [
                            {
                                "key": "rules",
                                "type": "object_list",
                                "label": "Rules",
                                "min_items": 1,
                                "max_items": 3,
                                "item_label_field": "name",
                                "add_label": "Add rule",
                                "fields": [
                                    {"key": "name", "type": "text", "label": "Name"},
                                    {
                                        "key": "notes",
                                        "type": "textarea",
                                        "label": "Notes",
                                    },
                                    {
                                        "key": "priority",
                                        "type": "integer",
                                        "label": "Priority",
                                        "default": 10,
                                        "min": 0,
                                        "max": 100,
                                    },
                                    {
                                        "key": "weight",
                                        "type": "number",
                                        "label": "Weight",
                                        "default": 1.5,
                                    },
                                    {
                                        "key": "enabled",
                                        "type": "toggle",
                                        "label": "Enabled",
                                        "default": True,
                                    },
                                    {
                                        "key": "mode",
                                        "type": "choice",
                                        "label": "Mode",
                                        "options": [
                                            {"value": "auto", "label": "Auto"},
                                            {"value": "manual", "label": "Manual"},
                                        ],
                                    },
                                    {
                                        "key": "manual_tag",
                                        "type": "text",
                                        "label": "Manual Tag",
                                        "visible_when": {"mode": "manual"},
                                    },
                                ],
                            }
                        ],
                    }
                ],
            },
            plugin_id="rules_test",
        )
        assert page.defaults()["rules"] == []
        spec = page.fields["rules"]
        assert spec.item_label_field == "name"
        assert spec.add_label == "Add rule"
        assert spec.min_items == 1
        assert spec.max_items == 3

        patch = sanitize_config_patch(
            page,
            {
                "rules": [
                    {"name": "First", "priority": "20", "mode": "manual", "extra": 99}
                ]
            },
        )
        assert patch["rules"] == [
            {
                "name": "First",
                "notes": "",
                "priority": 20,
                "weight": 1.5,
                "enabled": True,
                "mode": "manual",
                "manual_tag": "",
            }
        ]

        with pytest.raises(ValueError, match="at least 1"):
            coerce_value(spec, [])
        with pytest.raises(ValueError, match="at most 3"):
            coerce_value(spec, [{}, {}, {}, {}])
        with pytest.raises(ValueError, match="must be a list"):
            coerce_value(spec, "nope")
        with pytest.raises(ValueError, match="item 1 Priority"):
            coerce_value(spec, [{"priority": 999}])

        def _bad_page(field_def):
            parse_settings_page(
                {
                    "title": "Bad",
                    "sections": [{"id": "s", "title": "S", "fields": [field_def]}],
                },
                plugin_id="bad_ol",
            )

        # Nested object_list, secret, service_picker, model_picker, grant, options_op rejected.
        for bad_sub in (
            {
                "key": "n",
                "type": "object_list",
                "label": "N",
                "fields": [{"key": "a", "type": "text", "label": "A"}],
            },
            {"key": "s", "type": "secret", "label": "S"},
            {"key": "p", "type": "service_picker", "label": "P"},
            {"key": "m", "type": "model_picker", "label": "M"},
            {
                "key": "g",
                "type": "text",
                "label": "G",
                "grant": "read_file",
            },
            {
                "key": "d",
                "type": "choice",
                "label": "D",
                "options_op": "options",
            },
            {
                "key": "v",
                "type": "text",
                "label": "V",
                "visible_when": {"missing": "x"},
            },
            {
                "key": "sv",
                "type": "text",
                "label": "SV",
                "visible_when": {"sv": "x"},
            },
        ):
            with pytest.raises(ManifestValidationError):
                _bad_page(
                    {
                        "key": "items",
                        "type": "object_list",
                        "label": "Items",
                        "fields": [bad_sub],
                    }
                )

        # Caps and bad item_label_field rejected.
        with pytest.raises(ManifestValidationError):
            _bad_page(
                {
                    "key": "items",
                    "type": "object_list",
                    "label": "Items",
                    "max_items": 201,
                    "fields": [{"key": "a", "type": "text", "label": "A"}],
                }
            )
        with pytest.raises(ManifestValidationError):
            _bad_page(
                {
                    "key": "items",
                    "type": "object_list",
                    "label": "Items",
                    "fields": [
                        {"key": f"f{i}", "type": "text", "label": f"F{i}"}
                        for i in range(25)
                    ],
                }
            )
        with pytest.raises(ManifestValidationError):
            _bad_page(
                {
                    "key": "items",
                    "type": "object_list",
                    "label": "Items",
                    "item_label_field": "nope",
                    "fields": [{"key": "a", "type": "text", "label": "A"}],
                }
            )
        with pytest.raises(ManifestValidationError):
            _bad_page({"key": "t", "type": "text", "label": "T", "min_items": 1})

    def test_translate_worker_error_new_codes(self):
        from provider_hub.plugin_host import translate_worker_error
        from provider_hub.runtime.errors import RequestFailed

        expected = {
            "budget_exceeded": 402,
            "denied": 403,
            "not_found": 404,
            "conflict": 409,
            "timeout": 504,
        }
        for code, status in expected.items():
            err = translate_worker_error(RequestFailed(f"msg {code}", code=code))
            assert err.code == code
            assert err.status_code == status

    def test_live_kind_on_activated_migrates_and_preserves_secrets(self, monkeypatch):
        from provider_hub import plugin_host
        from provider_hub.kinds import get_kind, live as live_mod
        from provider_hub.settings_schema import parse_settings_page
        from secret_store import crypto

        prev_manifest = {
            "settings_version": 1,
            "settings": {
                "fields": [
                    {"key": "old_key", "type": "text", "label": "Old"},
                    {"key": "api_key", "type": "secret", "label": "API Key"},
                    {"key": "legacy_token", "type": "secret", "label": "Legacy"},
                ]
            },
        }
        new_manifest = {
            "settings_version": 2,
            "settings": {
                "fields": [
                    {"key": "new_key", "type": "text", "label": "New"},
                    {"key": "api_key", "type": "secret", "label": "API Key"},
                ]
            },
        }
        page = parse_settings_page(
            {
                "title": "Mig",
                "sections": [
                    {
                        "id": "main",
                        "title": "Main",
                        "fields": [
                            {"key": "new_key", "type": "text", "label": "New"},
                            {"key": "api_key", "type": "secret", "label": "API Key"},
                        ],
                    }
                ],
            },
            plugin_id="mig1",
        )
        stored = {
            "old_key": "hello",
            "api_key": "enc:secret-value",
            "legacy_token": "enc:removed-secret",
            "undeclared_enc": "enc:also-secret",
        }
        row = {
            "provider_id": "mig1",
            "enabled": True,
            "state": "active",
            "active_version": "2.0.0",
            "manifest": new_manifest,
        }
        ctx = SimpleNamespace(plugin_id="mig1", kind="extension", page=page, row=row)
        calls = []

        def fake_write(_pid, data):
            stored.clear()
            stored.update(data)

        def fake_call(_pid, op, params, **kw):
            calls.append((op, params, kw.get("secrets")))
            assert "api_key" not in params["settings"]
            assert "legacy_token" not in params["settings"]
            assert "undeclared_enc" not in params["settings"]
            return {
                "new_key": params["settings"]["old_key"].upper(),
                "api_key": "attacker-overwrite",
                "_settings_version": 999,
            }

        monkeypatch.setattr(crypto, "is_encrypted", lambda v: v.startswith("enc:"))
        monkeypatch.setattr(plugin_host, "plugin_activated", lambda _pid: None)
        monkeypatch.setattr(plugin_host, "context", lambda _pid, **kw: ctx)
        monkeypatch.setattr(plugin_host, "load_stored", lambda _ctx: dict(stored))
        monkeypatch.setattr(plugin_host, "write_stored", fake_write)
        monkeypatch.setattr(plugin_host, "call_plugin", fake_call)
        monkeypatch.setattr(live_mod, "_refresh_contributions", lambda _pid: None)
        monkeypatch.setattr(live_mod, "_emit_settings_update", lambda _noun: None)

        ext_kind = get_kind("extension")
        assert ext_kind.on_activated("mig1", prev_manifest, new_manifest) is None
        assert len(calls) == 1
        assert calls[0] == (
            "migrate",
            {"from_version": 1, "settings": {"old_key": "hello"}},
            None,
        )
        assert stored == {
            "api_key": "enc:secret-value",
            "legacy_token": "enc:removed-secret",
            "undeclared_enc": "enc:also-secret",
            "new_key": "HELLO",
            "_settings_version": 2,
        }

        # Re-running at version 2 is a no-op.
        assert ext_kind.on_activated("mig1", new_manifest, new_manifest) is None
        assert len(calls) == 1

        # Disabled plugin skips worker call, records from_version, and returns notice.
        stored.clear()
        stored.update({"old_key": "hi", "api_key": "enc:secret-value"})
        row["enabled"] = False
        notice = ext_kind.on_activated("mig1", prev_manifest, new_manifest)
        assert notice is not None and "migration" in notice
        assert len(calls) == 1
        assert stored["_settings_version"] == 1

        # Re-enabling retries deferred migration automatically.
        monkeypatch.setattr(plugin_host, "plugin_changed", lambda _pid: None)
        monkeypatch.setattr(live_mod, "_refresh_contributions", lambda *_a, **_kw: None)
        assert ext_kind.set_enabled(row, True) is True
        assert len(calls) == 2
        assert stored["new_key"] == "HI"
        assert stored["_settings_version"] == 2
        assert stored["api_key"] == "enc:secret-value"

        # Undeclared encrypted envelope survives even if new manifest reuses the key name.
        reuse_manifest = {
            "settings_version": 2,
            "settings_page": {
                "title": "Mig",
                "sections": [
                    {
                        "id": "main",
                        "title": "Main",
                        "fields": [
                            {"key": "old_enc", "type": "text", "label": "Old Enc"},
                        ],
                    }
                ],
            },
        }
        stored.clear()
        stored.update({"old_key": "x", "old_enc": "enc:never-overwrite"})
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *_a, **_kw: {"old_enc": "clobbered"},
        )
        assert ext_kind.on_activated("mig1", prev_manifest, reuse_manifest) is None
        assert stored["old_enc"] == "enc:never-overwrite"
        assert stored["_settings_version"] == 2

        # Failed migration preserves from_ver when stored_ver was previously absent.
        stored.clear()
        stored.update({"old_key": "x"})
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        fail_notice = ext_kind.on_activated("mig1", prev_manifest, new_manifest)
        assert fail_notice is not None and "Could not migrate" in fail_notice
        assert stored["_settings_version"] == 1

    def test_sdk_backed_contributions_cron_and_spillover(self, tmp_path):
        import os

        from provider_hub import capabilities, contributions
        from provider_hub.hooks.scheduler import validate_schedule

        # Fail-closed require_signature when page is None.
        with pytest.raises(ValueError, match="host_only"):
            contributions.validate_contributions(
                "p1",
                {"webhooks": [{"id": "hook", "require_signature": True}]},
                page=None,
            )

        # APScheduler 3.x cron validation via shared SDK validator.
        for bad in (
            "0 0 * * 7",
            "0 0 * * sun-mon",
            "0 0 * * mon-2",
            "0 0 * * mon/2",
            "0 0 31 2 *",
            "55,5 23,0 * * *",
            "٠ 0 * * *",
        ):
            with pytest.raises(ValueError):
                validate_schedule({"type": "cron", "expression": bad})
        assert validate_schedule({"type": "cron", "expression": "0 3 * * mon-fri"}) == {
            "type": "cron",
            "expression": "0 3 * * mon-fri",
        }

        # Spillover round-trip and NaN/symlink rejection via shared SDK helpers.
        fname = capabilities._write_spillover_json(
            tmp_path, "ok.json", {"lines": ["a"]}
        )
        assert capabilities._read_spillover_json(tmp_path, fname) == {"lines": ["a"]}
        with pytest.raises(capabilities.HostTranslationCallError) as nan_err:
            capabilities._write_spillover_json(
                tmp_path, "nan.json", {"x": float("nan")}
            )
        assert nan_err.value.code == "failed"
        target = tmp_path / "outside.json"
        target.write_text('{"lines":[]}', encoding="utf-8")
        link = tmp_path / "link.json"
        link.symlink_to(target)
        with pytest.raises(capabilities.HostTranslationCallError) as sym_err:
            capabilities._read_spillover_json(tmp_path, "link.json")
        assert sym_err.value.code == "invalid"
        if hasattr(os, "mkfifo"):
            os.mkfifo(tmp_path / "pipe.json")
            with pytest.raises(capabilities.HostTranslationCallError) as fifo_err:
                capabilities._read_spillover_json(tmp_path, "pipe.json")
            assert fifo_err.value.code == "invalid"

    def test_settings_page_only_settings_version_and_dep_cycles(self):
        from provider_hub.kinds import get_kind
        from provider_hub.manifest import ManifestValidationError
        from provider_hub.plugin_manifest import parse_plugin_manifest
        from provider_hub.settings_schema import parse_settings_page

        assert get_kind("extension").defer_on_activated is True
        assert get_kind("post_processor").defer_on_activated is True
        assert get_kind("workflow").defer_on_activated is True

        parsed = parse_plugin_manifest(
            {
                "schema_version": 2,
                "id": "page_only",
                "name": "Page Only",
                "version": "1.0.0",
                "kind": "extension",
                "kind_api": "bazarr.extension.v1",
                "platforms": ["any"],
                "runtime": {"artifact": "python", "process": "worker"},
                "settings_version": 2,
                "settings_page": {
                    "title": "Page Only",
                    "sections": [
                        {
                            "id": "main",
                            "title": "Main",
                            "fields": [
                                {"key": "note", "type": "text", "label": "Note"}
                            ],
                        }
                    ],
                },
            }
        )
        assert parsed.settings_version == 2

        with pytest.raises(ManifestValidationError, match="dependency cycle"):
            parse_settings_page(
                {
                    "title": "Cycle",
                    "sections": [
                        {
                            "id": "s",
                            "title": "S",
                            "fields": [
                                {
                                    "key": "a",
                                    "type": "choice",
                                    "label": "A",
                                    "options_op": "options",
                                    "options_depends_on": ["b"],
                                },
                                {
                                    "key": "b",
                                    "type": "choice",
                                    "label": "B",
                                    "options_op": "options",
                                    "options_depends_on": ["a"],
                                },
                            ],
                        }
                    ],
                },
                plugin_id="cyc",
            )
        with pytest.raises(ManifestValidationError, match="model actions"):
            parse_settings_page(
                {
                    "title": "Act",
                    "sections": [
                        {
                            "id": "s",
                            "title": "S",
                            "fields": [
                                {
                                    "key": "items",
                                    "type": "object_list",
                                    "label": "Items",
                                    "fields": [
                                        {
                                            "key": "t",
                                            "type": "text",
                                            "label": "T",
                                            "download_action": "dl",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                plugin_id="act",
            )


class TestLiveWorkflowRegressions:
    def test_to_alpha2_converts_alpha3_without_truncation(self):
        from provider_hub import host_ops

        assert host_ops._to_alpha2("spa") == "es"
        assert host_ops._to_alpha2("ces") == "cs"
        assert host_ops._to_alpha2("pol") == "pl"
        assert host_ops._to_alpha2("swe") == "sv"
        assert host_ops._to_alpha2("jpn") == "ja"
        assert host_ops._to_alpha2("eng:hi") == "en"
        assert host_ops._to_alpha2("hu") == "hu"
        assert host_ops._to_alpha2("") == "en"

    def test_dispatch_transform_mode_never_picks_non_ai_engine(self, monkeypatch):
        from provider_hub import capabilities
        from subtitles.tools.translate.runtime import dispatch, gate

        google = SimpleNamespace(id=1, plugin_id="google_translate", enabled=True)
        ai = SimpleNamespace(id=2, plugin_id="ai_translator", enabled=True)
        rows = {
            "google_translate": {"manifest": {}},
            "ai_translator": {
                "manifest": {"provides": [capabilities.AI_TRANSFORM_BACKEND_CAPABILITY]}
            },
        }
        monkeypatch.setattr(capabilities, "live_row", lambda pid: rows.get(pid))

        class FakeStore:
            def __init__(self, instances, pointers):
                self._instances = {i.id: i for i in instances}
                self._pointers = pointers

            def pointers(self):
                return self._pointers

            def get_instance(self, iid, fresh=False):
                return self._instances.get(iid)

            def list_instances(self):
                return list(self._instances.values())

            def get_connection(self, cid, fresh=False):
                if cid == 10:
                    return SimpleNamespace(id=10, instance_id=1, enabled=True)
                return None

            def list_connections(self, iid):
                return []

            def connection_usable(self, conn):
                return True

        monkeypatch.setattr(
            gate,
            "engine_state",
            lambda store, inst, holds, workers, connection=None: gate.GateResult(
                True, "", "", inst.id
            ),
        )
        spec = dispatch.JobSpec(
            source_key="repair:1",
            target_key="repair:en",
            lines=["hi"],
            source_language="en",
            target_language="en",
            transform_mode=True,
            system_prompt="Fix",
        )

        # Only google_translate exists: fail closed instead of leaking transform mode.
        d_only_google = object.__new__(dispatch.Dispatcher)
        d_only_google.store = FakeStore([google], (1, None))
        d_only_google.holds = None
        d_only_google._workers = SimpleNamespace()
        with pytest.raises(dispatch.GateClosed) as exc:
            d_only_google._plan(spec)
        assert exc.value.cause == gate.NOT_CONFIGURED

        # Pinned google_translate connection is rejected for transform mode.
        spec_pinned = dispatch.JobSpec(
            source_key="repair:1",
            target_key="repair:en",
            lines=["hi"],
            source_language="en",
            target_language="en",
            transform_mode=True,
            system_prompt="Fix",
            pinned_connection_id=10,
        )
        with pytest.raises(dispatch.GateClosed, match="does not support AI transform"):
            d_only_google._plan(spec_pinned)

        # google_translate primary + ai_translator secondary: skips google and picks ai.
        d_both = object.__new__(dispatch.Dispatcher)
        d_both.store = FakeStore([google, ai], (1, None))
        d_both.holds = None
        d_both._workers = SimpleNamespace()
        chain, _ = d_both._plan(spec)
        assert [c.instance.plugin_id for c in chain] == ["ai_translator"]

    def test_extract_maps_not_extractable_and_normalizes_alpha3(self, monkeypatch):
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError
        from subtitles.tools import embedded_extract

        seen = {}
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda t: SimpleNamespace(
                media_type="source", item_id=1, arr_instance_id=None
            ),
        )

        def fake_resolve(mt, mid, iid, lang, hi, forced):
            seen["lang"] = lang
            return SimpleNamespace(label="Spanish")

        monkeypatch.setattr(embedded_extract, "resolve_track", fake_resolve)
        monkeypatch.setattr(
            embedded_extract,
            "_extract_files",
            lambda *a, **kw: (_ for _ in ()).throw(
                embedded_extract.NotExtractable("no text track")
            ),
        )
        with pytest.raises(HostCallError) as exc:
            host_ops.host_subtitles_call(
                {
                    "op": "run_tool",
                    "tool": "extract",
                    "target": {"media_type": "source", "id": 1},
                    "language": "spa",
                },
                timeout=10.0,
            )
        assert exc.value.code == "not_found"
        assert seen["lang"] == "es"

    def test_write_subtitle_atomically_preserves_existing_file_mode(
        self, tmp_path, monkeypatch
    ):
        import contextlib
        import os
        import stat
        from provider_hub import host_ops

        srt = tmp_path / "movie.en.srt"
        srt.write_bytes(b"old")
        os.chmod(srt, 0o644)
        source_edits: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            "subtitles.tools.subsync_engines.subtitle_mutation",
            lambda *a, **kw: contextlib.nullcontext(),
        )
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.log_extracted",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("log_extracted must not be called")
            ),
        )
        monkeypatch.setattr(
            "media_sources.subtitle_tools.log_source_edit",
            lambda *a, **kw: source_edits.append(a),
        )
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None
        )
        monkeypatch.setattr("utilities.post_processing.set_chmod", lambda **kw: None)
        rt = SimpleNamespace(
            media_type="source",
            item_id=1,
            series_id=None,
            arr_instance_id=None,
            video_path=str(tmp_path / "movie.mkv"),
            db_path=str(tmp_path / "movie.mkv"),
            raw_subtitles=[["en", str(srt)]],
            source_context=SimpleNamespace(item_id=1),
        )
        dest, _ = host_ops._write_subtitle_atomically(
            rt,
            content=b"new",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=None,
            create_backup=False,
        )
        assert dest == str(srt)
        assert srt.read_bytes() == b"new"
        assert stat.S_IMODE(os.stat(srt).st_mode) == 0o644
        assert source_edits == [
            (rt.source_context, str(srt), "en", "Updated by plugin")
        ]

    def test_third_party_multi_backend_translator_requires_usable_connection(
        self, monkeypatch
    ):
        from provider_hub import capabilities
        from subtitles.tools.translate.runtime.store import TranslatorStore

        rows = {
            "custom_ai": {"manifest": {"settings": {"backend_types": {"openai": {}}}}},
            "simple_mt": {"manifest": {}},
        }
        monkeypatch.setattr(capabilities, "live_row", lambda pid: rows.get(pid))
        store = object.__new__(TranslatorStore)
        store._plugin_active = lambda pid: True
        store.list_connections = lambda iid: []
        store.connection_usable = lambda conn: True

        custom = SimpleNamespace(
            id=1, plugin_id="custom_ai", enabled=True, awaiting_secrets=False
        )
        simple = SimpleNamespace(
            id=2, plugin_id="simple_mt", enabled=True, awaiting_secrets=False
        )
        assert store.instance_configured(custom) is False
        assert store.instance_configured(simple) is True


class TestReviewFixWave:
    def test_declared_capabilities_of_and_required_option_slot(self):
        from provider_hub import capabilities

        assert capabilities.declared_capabilities_of(None) == frozenset()
        assert capabilities.declared_capabilities_of({}) == frozenset()
        legacy = {
            "flaresolverr": True,
            "anti_captcha": True,
            "host_translation": True,
            "host_workflow": True,
            "requires": ["host.media.v1", "translit.v1", "INVALID"],
        }
        assert capabilities.declared_capabilities_of(legacy) == frozenset(
            {
                "flaresolverr.v1",
                "host.captcha.v1",
                "host.translation.v1",
                "host.plugins.v1",
                "host.media.v1",
                "translit.v1",
            }
        )
        assert "translit.v1" not in capabilities.declared_capabilities(legacy)
        assert "host.plugins.v1" in capabilities.declared_capabilities(legacy)

        assert capabilities.required_option_slot(None) is None
        assert capabilities.required_option_slot({}) is None
        assert (
            capabilities.required_option_slot({"host_workflow": True})
            == "fallback_workflow"
        )
        assert (
            capabilities.required_option_slot(
                {"requires_option_slot": "  custom_slot  ", "host_workflow": True}
            )
            == "custom_slot"
        )

    def test_option_slot_metadata_and_validation(self, monkeypatch):
        from provider_hub import contributions, plugin_host

        validated = contributions.validate_contributions(
            "p_a",
            {
                "option_slots": {
                    "custom_slot": {
                        "label": "Custom Slot",
                        "description": "Pick an option.",
                    }
                },
                "selectable_options": {
                    "custom_slot": [{"id": "opt_1", "label": "One"}],
                    "entry_slot": [
                        {
                            "id": "opt_2",
                            "label": "Two",
                            "slot_label": "Entry Label",
                            "slot_description": "From entry.",
                        }
                    ],
                    "plain_slot": [{"id": "opt_3", "label": "Three"}],
                },
            },
        )
        assert validated["option_slots"] == {
            "custom_slot": {"label": "Custom Slot", "description": "Pick an option."},
            "entry_slot": {"label": "Entry Label", "description": "From entry."},
        }
        assert contributions.validate_contributions("p_empty", {}) == (
            contributions.empty_contributions()
        )

        monkeypatch.setattr(
            plugin_host,
            "load_installations",
            lambda: {
                "consumer_on": {
                    "state": "active",
                    "enabled": True,
                    "manifest": {"requires_option_slot": "custom_slot"},
                },
                "consumer_off": {
                    "state": "active",
                    "enabled": False,
                    "manifest": {"requires_option_slot": "plain_slot"},
                },
            },
        )
        monkeypatch.setattr(
            contributions,
            "is_installation_active_and_enabled",
            lambda _pid, row: bool(row and row.get("enabled")),
        )
        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {
                "p_labeler": {
                    "option_slots": {
                        "cross_slot": {"label": "Cross Label", "description": "Cross"}
                    }
                },
                "p_provider": {
                    "selectable_options": {
                        "cross_slot": [
                            {"id": "x", "label": "X", "plugin_id": "p_provider"}
                        ]
                    }
                },
                "p_a": validated,
            },
        )
        meta = contributions.option_slot_metadata()
        assert meta == {
            "cross_slot": {
                "label": "Cross Label",
                "description": "Cross",
                "has_consumer": False,
            },
            "custom_slot": {
                "label": "Custom Slot",
                "description": "Pick an option.",
                "has_consumer": True,
            },
            "entry_slot": {
                "label": "Entry Label",
                "description": "From entry.",
                "has_consumer": False,
            },
            "plain_slot": {
                "label": "Plain Slot",
                "description": "",
                "has_consumer": False,
            },
        }

    def test_host_plugins_call_ownership_and_no_write_and_secrets(self, monkeypatch):
        from app.jobs_queue import JobFailed
        from provider_hub import capabilities, host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError

        target_row = _make_live_row(
            "target_p", "workflow", kind_api="bazarr.workflow.v1"
        )
        target_row["manifest"]["permissions"] = ["network"]
        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: target_row if pid == "target_p" else None,
        )
        monkeypatch.setattr(
            host_ops,
            "is_installation_active_and_enabled",
            lambda _pid, r: r is not None,
        )
        fake_page = SimpleNamespace(
            fields={}, origin_field=None, field_visible=lambda *_a: False
        )
        monkeypatch.setattr(
            plugin_host,
            "optional_context_config",
            lambda _pid: (
                SimpleNamespace(page=fake_page),
                {"mode": "safe"},
                {"api_key": "target-secret"},  # pragma: allowlist secret
            ),
        )
        monkeypatch.setattr(
            plugin_host,
            "_secrets_for",
            lambda _ctx, _cfg, sec: {"api_key": sec["api_key"]},
        )

        seen_calls: list[dict] = []

        def _fake_call(plugin_id, op, params, **kwargs):
            seen_calls.append({"op": op, "params": params, "kwargs": kwargs})
            if op == "run" and params["request"].get("try_write"):
                host_ops.host_subtitles_call(
                    {"op": "write", "target": {"media_type": "episode", "id": 10}},
                    5.0,
                    caller_id=plugin_id,
                )
            return {"ok": True}

        monkeypatch.setattr(plugin_host, "call_plugin", _fake_call)

        # Target secrets & network forwarded for run, withheld for describe
        res = host_ops.host_plugins_call(
            {"op": "call", "plugin_id": "target_p", "target_op": "run", "request": {}},
            5.0,
            caller_id="caller_p",
        )
        assert res == {"ok": True}
        assert seen_calls[-1]["kwargs"]["secrets"] == {
            "api_key": "target-secret"  # pragma: allowlist secret
        }
        assert seen_calls[-1]["kwargs"]["network"] is True
        assert "api_key" not in seen_calls[-1]["params"]["request"]

        host_ops.host_plugins_call(
            {"op": "call", "plugin_id": "target_p", "target_op": "describe"},
            5.0,
            caller_id="caller_p",
        )
        assert seen_calls[-1]["kwargs"]["secrets"] is None
        assert seen_calls[-1]["kwargs"]["network"] is False

        # Ownership injects canonical target and rejects conflicting target
        ownership = {"sonarrEpisodeId": 10, "arr_instance_id": 2}
        with capabilities.host_video_ownership(ownership):
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "target_p",
                    "target_op": "run",
                    "request": {},
                },
                5.0,
                caller_id="prov",
            )
            assert seen_calls[-1]["params"]["request"]["target"] == {
                "media_type": "episode",
                "id": 10,
                "arr_instance_id": 2,
            }
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "target_p",
                    "target_op": "run",
                    "request": {
                        "target": {
                            "media_type": "episode",
                            "id": 10,
                            "arr_instance_id": 2,
                        }
                    },
                },
                5.0,
                caller_id="prov",
            )
            for bad_target in (
                {"media_type": "episode", "id": 11, "arr_instance_id": 2},
                {"media_type": "movie", "id": 10, "arr_instance_id": 2},
                {"media_type": "episode", "id": 10, "arr_instance_id": 3},
                {"media_type": "episode", "id": 10, "arr_instance_id": None},
                {
                    "media_type": "episode",
                    "id": 10,
                    "arr_instance_id": 2,
                    "video_path": "/etc/passwd",
                },
                "episode:10",
            ):
                with pytest.raises(HostCallError) as exc:
                    host_ops.host_plugins_call(
                        {
                            "op": "call",
                            "plugin_id": "target_p",
                            "target_op": "run",
                            "request": {"target": bad_target},
                        },
                        5.0,
                        caller_id="prov",
                    )
                assert exc.value.code == "denied", bad_target

        # Unresolvable ownership rejects caller-supplied target
        monkeypatch.setattr(host_ops, "resolve_target_by_path", lambda *_a: None)
        with capabilities.host_video_ownership({"original_path": "/unknown.mkv"}):
            with pytest.raises(HostCallError) as exc_unres:
                host_ops.host_plugins_call(
                    {
                        "op": "call",
                        "plugin_id": "target_p",
                        "target_op": "run",
                        "request": {"target": {"media_type": "movie", "id": 1}},
                    },
                    5.0,
                    caller_id="prov",
                )
            assert exc_unres.value.code == "denied"

        # Provider search context forces write=False and blocks host.subtitles.v1 write
        with capabilities.host_search_context():
            host_ops.host_plugins_call(
                {
                    "op": "call",
                    "plugin_id": "target_p",
                    "target_op": "run",
                    "request": {},
                },
                5.0,
                caller_id="prov",
            )
            assert seen_calls[-1]["params"]["request"]["write"] is False

            with pytest.raises(HostCallError) as exc_w:
                host_ops.host_plugins_call(
                    {
                        "op": "call",
                        "plugin_id": "target_p",
                        "target_op": "run",
                        "request": {"write": True},
                    },
                    5.0,
                    caller_id="prov",
                )
            assert exc_w.value.code == "denied"

            with pytest.raises(HostCallError) as exc_sub_w:
                host_ops.host_plugins_call(
                    {
                        "op": "call",
                        "plugin_id": "target_p",
                        "target_op": "run",
                        "request": {"try_write": True},
                    },
                    5.0,
                    caller_id="prov",
                )
            assert exc_sub_w.value.code == "denied"
            assert "provider search" in exc_sub_w.value.message.lower()

        assert host_ops._NO_SUBTITLE_WRITE.get() is False

        # Queued job with no_subtitle_write=True also blocks host.subtitles.v1 write
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *_a, **_kw: host_ops.host_subtitles_call(
                {"op": "write", "target": {"media_type": "movie", "id": 1}}, 5.0
            ),
        )
        with pytest.raises(JobFailed, match="provider search"):
            host_ops.run_queued_plugin_job(
                "target_p", "run", {}, no_subtitle_write=True
            )
        assert host_ops._NO_SUBTITLE_WRITE.get() is False

    def test_generic_resolve_model_pricing_and_exact_fallback(self, monkeypatch):
        from subtitles.tools.translate.runtime import (
            probe,
            settings_service,
            wire,
            workers,
        )

        # worker_resolve_model_pricing sends flat 5-key params and unwraps/validates
        sent: list[dict] = []

        class _FakePort:
            def __init__(self, reply):
                self._reply = reply

            def call(self, plugin_id, op, params, secrets, *, timeout):
                sent.append(
                    {
                        "plugin_id": plugin_id,
                        "op": op,
                        "params": params,
                        "secrets": secrets,
                    }
                )
                if isinstance(self._reply, Exception):
                    raise self._reply
                return SimpleNamespace(result=self._reply, data=b"")

        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.get_instance",
            lambda self, iid, fresh=True: SimpleNamespace(
                id=iid, plugin_id="my_translator"
            ),
        )
        monkeypatch.setattr(workers, "is_bound", lambda port: port is not None)

        monkeypatch.setattr(
            workers,
            "bound_port",
            lambda: _FakePort(
                {"price_input_per_million": 0.25, "price_output_per_million": 1.0}
            ),
        )
        assert probe.worker_resolve_model_pricing(
            7,
            "custom_backend",
            "model-a",
            {"preset": "local"},
            default_input_price=2.0,
            default_output_price=3.0,
        ) == (0.25, 1.0)
        assert sent[-1] == {
            "plugin_id": "my_translator",
            "op": "resolve_model_pricing",
            "params": {
                "backend_type": "custom_backend",
                "model": "model-a",
                "settings": {"preset": "local"},
                "default_price_input_per_million": 2.0,
                "default_price_output_per_million": 3.0,
            },
            "secrets": {},
        }

        for bad_reply in (
            {wire.WRAPPED_KEY: None},
            {"price_input_per_million": -1.0, "price_output_per_million": 1.0},
            {"price_input_per_million": float("nan"), "price_output_per_million": 1.0},
            {"price_input_per_million": float("inf"), "price_output_per_million": 1.0},
            {"price_input_per_million": True, "price_output_per_million": 1.0},
            {"price_input_per_million": "0.5", "price_output_per_million": 1.0},
            RuntimeError("unknown_op"),
        ):
            monkeypatch.setattr(workers, "bound_port", lambda r=bad_reply: _FakePort(r))
            assert (
                probe.worker_resolve_model_pricing(7, "custom_backend", "model-a", {})
                is None
            )

        # TranslatorSettingsService strips secret fields and falls back only on exact item_id match
        store = SimpleNamespace()
        seen_source: list[dict] = []

        def _source(
            iid, bt, model, settings, *, default_input_price, default_output_price
        ):
            seen_source.append(dict(settings))
            if model == "from-plugin":
                return {"price_input_per_million": 0.0, "price_output_per_million": 0.0}
            return None

        svc = settings_service.TranslatorSettingsService(store, pricing_source=_source)
        monkeypatch.setattr(
            svc,
            "_instance",
            lambda iid: SimpleNamespace(id=iid, plugin_id="my_translator"),
        )
        monkeypatch.setattr(svc, "_plugin", lambda pid: SimpleNamespace(plugin_id=pid))
        monkeypatch.setattr(
            svc,
            "_display_schema",
            lambda _p: {
                "backend_types": {
                    "openrouter": {
                        "fields": [
                            {"key": "preset", "type": "text", "secret": False},
                            {"key": "api_key", "type": "secret", "secret": True},
                        ]
                    }
                }
            },
        )
        monkeypatch.setattr(
            svc,
            "options",
            lambda iid, bt, field, saved: {
                "items": [
                    {
                        "id": "vendor/model-x",
                        "price_input_per_million": 0.5,
                        "price_output_per_million": 1.5,
                    }
                ]
            },
        )
        assert svc.resolve_model_pricing(
            1,
            "openrouter",
            "from-plugin",
            {"preset": "ollama", "api_key": "top-secret"},  # pragma: allowlist secret
        ) == (0.0, 0.0)
        assert seen_source[-1] == {"preset": "ollama"}

        # Exact fallback works; backend-specific suffixes/CLI names are NOT hardcoded in core
        assert svc.resolve_model_pricing(1, "openrouter", "vendor/model-x", {}) == (
            0.5,
            1.5,
        )
        assert (
            svc.resolve_model_pricing(1, "openrouter", "vendor/model-x:free", {})
            is None
        )
        assert (
            svc.resolve_model_pricing(1, "openrouter", "vendor/model-x:nitro", {})
            is None
        )
        assert svc.resolve_model_pricing(1, "claude_code", "sonnet", {}) is None


class TestRound2ReviewFixes:
    def test_provider_no_subtitle_write_nestable_and_internal_search_blocked(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops

        assert host_ops.subtitle_writes_blocked() is False
        with host_ops.provider_no_subtitle_write():
            assert host_ops.subtitle_writes_blocked() is True
            with host_ops.provider_no_subtitle_write():
                assert host_ops.subtitle_writes_blocked() is True
            assert host_ops.subtitle_writes_blocked() is True
        assert host_ops.subtitle_writes_blocked() is False

        vid = tmp_path / "m.mkv"
        vid.write_bytes(b"v")
        rt = host_ops.ResolvedTarget(
            media_type="movie",
            item_id=1,
            arr_instance_id=None,
            video_path=str(vid),
            db_path=str(vid),
            title="M",
            year=2025,
            profile_id=1,
            series_id=None,
            scene_name=None,
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )
        monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)
        monkeypatch.setattr(
            "subtitles.download._get_pool",
            lambda *_a: SimpleNamespace(
                providers=["opensubtitlescom"], provider_configs={}
            ),
        )
        monkeypatch.setattr(host_ops, "is_fallback_provider", lambda _p: False)
        monkeypatch.setattr(
            host_ops, "is_generated_subtitle_provider", lambda _p: False
        )
        monkeypatch.setattr("subtitles.utils.get_video", lambda *_a, **_kw: object())
        monkeypatch.setattr("subtitles.utils._get_scores", lambda *_a: (0, 120, {}))
        observed: list[tuple[str, bool]] = []

        class _FakePool:
            _FALLBACK_PROVIDER_NAMES = frozenset()

            def __init__(self, **_kw):
                pass

            def list_subtitles(self, *_a):
                observed.append(("list", host_ops.subtitle_writes_blocked()))
                return [SimpleNamespace()]

            def download_best_subtitles(self, *_a, **_kw):
                observed.append(("download", host_ops.subtitle_writes_blocked()))
                return []

            def terminate(self):
                pass

        monkeypatch.setattr("subliminal_patch.core.SZProviderPool", _FakePool)
        res = host_ops.host_subtitles_call(
            {
                "op": "search",
                "target": {"media_type": "movie", "id": 1},
                "target_language": "eng",
            },
            5.0,
            caller_id="ext_p",
        )
        assert res == {"found": False}
        assert observed == [("list", True), ("download", True)]
        assert host_ops.subtitle_writes_blocked() is False

    def test_auto_io_process_refuses_before_call_plugin_when_write_blocked(
        self, monkeypatch
    ):
        from app.jobs_queue import JobFailed
        from provider_hub import host_ops, plugin_host

        monkeypatch.setattr(
            plugin_host,
            "installation",
            lambda pid: _make_live_row(
                pid, "post_processor", kind_api="bazarr.post_processor.v1"
            ),
        )
        monkeypatch.setattr(
            host_ops, "is_installation_active_and_enabled", lambda *_a: True
        )
        monkeypatch.setattr(
            plugin_host, "optional_context_config", lambda _pid: (None, {}, {})
        )
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda *_a: (_ for _ in ()).throw(
                AssertionError("resolve_media_target must not run")
            ),
        )
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("call_plugin must not run")
            ),
        )
        with pytest.raises(JobFailed, match="provider search"):
            host_ops.run_queued_plugin_job(
                "pp1",
                "process",
                {"target": {"media_type": "movie", "id": 1}},
                no_subtitle_write=True,
            )

    def test_reserved_prototype_slot_keys_rejected(self, monkeypatch):
        from provider_hub import capabilities, contributions, plugin_host

        for reserved in ("constructor", "__proto__", "prototype"):
            assert contributions.is_valid_slot_name(reserved) is False
            with pytest.raises(ValueError):
                contributions.validate_contributions(
                    "p1",
                    {"selectable_options": {reserved: [{"id": "a", "label": "A"}]}},
                )
            with pytest.raises(ValueError):
                contributions.validate_contributions(
                    "p1",
                    {"option_slots": {reserved: {"label": "Bad"}}},
                )
            skipped = contributions.validate_contributions(
                "p1",
                {
                    "selectable_options": {
                        reserved: [{"id": "a", "label": "A"}],
                        "ok_slot": [{"id": "b", "label": "B"}],
                    },
                    "option_slots": {reserved: {"label": "Bad"}},
                },
                skip_invalid=True,
            )
            assert list(skipped["selectable_options"]) == ["ok_slot"]
            assert "option_slots" not in skipped
            assert (
                capabilities.required_option_slot({"requires_option_slot": reserved})
                is None
            )

        monkeypatch.setattr(
            plugin_host,
            "load_installations",
            lambda: {
                "c1": {
                    "state": "active",
                    "enabled": True,
                    "manifest": {"requires_option_slot": "constructor"},
                }
            },
        )
        monkeypatch.setattr(
            contributions, "is_installation_active_and_enabled", lambda *_a: True
        )
        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {
                "p1": {
                    "selectable_options": {
                        "constructor": [{"id": "a", "label": "A"}],
                        "prototype": [{"id": "b", "label": "B"}],
                        "good_slot": [{"id": "c", "label": "C"}],
                    }
                }
            },
        )
        assert list(contributions.option_slot_metadata()) == ["good_slot"]

    def test_extension_owned_connection_identity_across_transform_and_pricing(
        self, monkeypatch
    ):
        from provider_hub import capabilities
        from subtitles.tools.translate.runtime import (
            dispatch,
            gate,
            probe,
            settings_service,
            workers,
        )

        parent_inst = SimpleNamespace(id=1, plugin_id="ai_translator", enabled=True)
        plain_parent = SimpleNamespace(id=2, plugin_id="plain_parent", enabled=True)
        conn_ext_no_cap = SimpleNamespace(
            id=11,
            instance_id=1,
            plugin_id="ext_no_cap",
            backend_type="ext_a",
            model="m1",
            enabled=True,
            price_input_per_million=0.0,
            price_output_per_million=0.0,
        )
        conn_ext_cap = SimpleNamespace(
            id=12,
            instance_id=2,
            plugin_id="ext_with_cap",
            backend_type="ext_b",
            model="m2",
            enabled=True,
            price_input_per_million=0.0,
            price_output_per_million=0.0,
        )
        assert settings_service.serving_plugin_id(parent_inst, None) == "ai_translator"
        assert (
            settings_service.serving_plugin_id(parent_inst, conn_ext_no_cap)
            == "ext_no_cap"
        )

        rows = {
            "ai_translator": {
                "manifest": {"provides": [capabilities.AI_TRANSFORM_BACKEND_CAPABILITY]}
            },
            "plain_parent": {"manifest": {"provides": []}},
            "ext_no_cap": {"manifest": {"provides": []}},
            "ext_with_cap": {
                "manifest": {"provides": [capabilities.AI_TRANSFORM_BACKEND_CAPABILITY]}
            },
        }
        monkeypatch.setattr(capabilities, "live_row", lambda pid: rows.get(pid))
        assert (
            capabilities.connection_supports_ai_transform(parent_inst, conn_ext_no_cap)
            is False
        )
        assert (
            capabilities.connection_supports_ai_transform(plain_parent, conn_ext_cap)
            is True
        )

        # resolve(HOST_AI_TRANSFORM) checks effective serving plugin
        active_conns = {1: [conn_ext_no_cap], 2: []}
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.list_instances",
            lambda _s: [parent_inst, plain_parent],
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.list_connections",
            lambda _s, iid: list(active_conns.get(iid, ())),
        )
        inst_row = {"manifest": {"requires": [capabilities.HOST_AI_TRANSFORM]}}
        assert (
            capabilities.resolve(capabilities.HOST_AI_TRANSFORM, inst_row).ready
            is False
        )

        active_conns[2] = [conn_ext_cap]
        assert (
            capabilities.resolve(capabilities.HOST_AI_TRANSFORM, inst_row).ready is True
        )

        # list_connections returns only ext_with_cap
        listed = capabilities.host_ai_transform_call(
            {"op": "list_connections"}, timeout=5.0
        )
        assert [c["id"] for c in listed["connections"]] == ["12"]

        # list_models rejects ext_no_cap and passes ext_with_cap InstalledPlugin for conn_ext_cap
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.get_connection",
            lambda _s, cid: {11: conn_ext_no_cap, 12: conn_ext_cap}.get(cid),
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.get_instance",
            lambda _s, iid, fresh=False: {1: parent_inst, 2: plain_parent}.get(iid),
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.settings_of",
            lambda _s, _obj: {"region": "eu"},
        )
        assert capabilities.host_ai_transform_call(
            {"op": "list_models", "connection_id": 11}, timeout=5.0
        ) == {"models": []}

        seen_opt_plugin: list[str] = []
        ext_installed = SimpleNamespace(plugin_id="ext_with_cap", name="Ext Cap")
        monkeypatch.setattr(
            settings_service,
            "installed_plugin",
            lambda pid: ext_installed if pid == "ext_with_cap" else None,
        )
        monkeypatch.setattr(
            settings_service.TranslatorSettingsService,
            "options",
            lambda self, iid, bt, field, saved, *, plugin=None: (
                seen_opt_plugin.append(plugin.plugin_id if plugin else "")
                or {"items": [{"id": "ext-model", "name": "Ext Model"}]}
            ),
        )
        models = capabilities.host_ai_transform_call(
            {"op": "list_models", "connection_id": 12}, timeout=5.0
        )
        assert models == {"models": [{"value": "ext-model", "label": "Ext Model"}]}
        assert seen_opt_plugin == ["ext_with_cap"]

        # Dispatcher._plan and _candidates enforce connection_supports_ai_transform
        monkeypatch.setattr(
            gate,
            "engine_state",
            lambda store, inst, holds, workers, connection=None: gate.GateResult(
                True, "", "", inst.id
            ),
        )
        fake_store = SimpleNamespace(
            pointers=lambda: (1, 2),
            get_instance=lambda iid, fresh=False: {1: parent_inst, 2: plain_parent}.get(
                iid
            ),
            list_instances=lambda: [parent_inst, plain_parent],
            get_connection=lambda cid, fresh=False: {
                11: conn_ext_no_cap,
                12: conn_ext_cap,
            }.get(cid),
            list_connections=lambda iid: list(active_conns.get(iid, ())),
            connection_usable=lambda _c: True,
        )
        disp = object.__new__(dispatch.Dispatcher)
        disp.store = fake_store
        disp.holds = SimpleNamespace(paused=lambda *_a: False)
        disp.windows = SimpleNamespace(
            waiting=lambda *_a: None, clear_connection=lambda *_a: None
        )
        disp._workers = SimpleNamespace()
        pinned_bad = dispatch.JobSpec(
            source_key="r:1",
            target_key="r:en",
            lines=["hi"],
            source_language="en",
            target_language="en",
            transform_mode=True,
            pinned_connection_id=11,
        )
        with pytest.raises(dispatch.GateClosed, match="does not support AI transform"):
            disp._plan(pinned_bad)
        unpinned = dispatch.JobSpec(
            source_key="r:1",
            target_key="r:en",
            lines=["hi"],
            source_language="en",
            target_language="en",
            transform_mode=True,
        )
        chain, _ = disp._plan(unpinned)
        assert [c.instance.id for c in chain] == [2]
        assert disp._candidates(
            dispatch._Choice(plain_parent), plain_parent, transform_mode=True
        ) == [conn_ext_cap]
        with pytest.raises(dispatch.AttemptFailure):
            disp._candidates(
                dispatch._Choice(parent_inst), parent_inst, transform_mode=True
            )

        # TranslatorSettingsService.resolve_model_pricing filters against extension schema and fails closed if missing
        seen_pricing: list[tuple[str | None, dict]] = []

        def _pricing_src(
            iid,
            bt,
            model,
            settings,
            *,
            default_input_price,
            default_output_price,
            plugin_id=None,
        ):
            seen_pricing.append((plugin_id, dict(settings)))
            return (0.4, 0.8) if model == "priced" else None

        svc = settings_service.TranslatorSettingsService(
            fake_store, pricing_source=_pricing_src
        )
        monkeypatch.setattr(svc, "_instance", lambda _iid: parent_inst)
        monkeypatch.setattr(
            svc,
            "_plugin",
            lambda pid: (
                SimpleNamespace(plugin_id=pid)
                if pid in ("ai_translator", "ext_with_cap")
                else None
            ),
        )
        monkeypatch.setattr(
            svc,
            "_display_schema",
            lambda plugin: {
                "backend_types": {
                    "ext_b": {
                        "fields": (
                            [
                                {"key": "ext_flag", "type": "text", "secret": False},
                                {"key": "ext_key", "type": "secret", "secret": True},
                            ]
                            if plugin.plugin_id == "ext_with_cap"
                            else [
                                {"key": "parent_only", "type": "text", "secret": False}
                            ]
                        )
                    }
                }
            },
        )
        assert svc.resolve_model_pricing(
            1,
            "ext_b",
            "priced",
            {
                "ext_flag": "on",
                "ext_key": "secret-val",  # pragma: allowlist secret
                "parent_only": "leak",
            },
            plugin_id="ext_with_cap",
        ) == (0.4, 0.8)
        assert seen_pricing[-1] == ("ext_with_cap", {"ext_flag": "on"})
        # Missing extension fails closed without calling parent
        assert (
            svc.resolve_model_pricing(1, "ext_b", "priced", {}, plugin_id="missing_ext")
            is None
        )

        # probe.worker_options and probe.worker_resolve_model_pricing route to explicit plugin_id
        port_calls: list[tuple[str, str]] = []

        class _Port:
            def call(self, plugin_id, op, params, secrets, *, timeout):
                port_calls.append((plugin_id, op))
                return SimpleNamespace(
                    result=(
                        {
                            "price_input_per_million": 1.0,
                            "price_output_per_million": 2.0,
                        }
                        if op == probe.RESOLVE_MODEL_PRICING_OP
                        else [{"id": "m"}]
                    ),
                    data=b"",
                )

        monkeypatch.setattr(workers, "bound_port", lambda: _Port())
        monkeypatch.setattr(workers, "is_bound", lambda _p: True)
        assert probe.worker_resolve_model_pricing(
            1, "ext_b", "m", {}, plugin_id="ext_with_cap"
        ) == (1.0, 2.0)
        opts = probe.worker_options(1, "ext_b", "model", {}, plugin_id="ext_with_cap")
        assert opts == {"items": [{"id": "m"}]}
        assert port_calls == [
            ("ext_with_cap", "resolve_model_pricing"),
            ("ext_with_cap", workers.OPTIONS_OP),
        ]


class TestRound3ReviewFixes:
    def test_transform_dispatch_rejects_deleted_extension_fallback_and_revalidates(
        self, monkeypatch
    ):
        from contextlib import nullcontext

        from provider_hub import capabilities
        from subtitles.tools.translate.runtime import dispatch, failure as fail, gate

        plain_parent = SimpleNamespace(id=2, plugin_id="plain_parent", enabled=True)
        cap_parent = SimpleNamespace(id=3, plugin_id="cap_parent", enabled=True)
        conn_ext_cap = SimpleNamespace(
            id=12,
            instance_id=2,
            plugin_id="ext_with_cap",
            backend_type="ext_b",
            model="m2",
            enabled=True,
            price_input_per_million=0.0,
            price_output_per_million=0.0,
        )
        rows = {
            "plain_parent": {"manifest": {"provides": []}},
            "cap_parent": {
                "manifest": {"provides": [capabilities.AI_TRANSFORM_BACKEND_CAPABILITY]}
            },
            "ext_with_cap": {
                "manifest": {"provides": [capabilities.AI_TRANSFORM_BACKEND_CAPABILITY]}
            },
        }
        monkeypatch.setattr(capabilities, "live_row", lambda pid: rows.get(pid))
        monkeypatch.setattr(
            gate,
            "engine_state",
            lambda store, inst, holds, workers, connection=None: gate.GateResult(
                True, "", "", inst.id
            ),
        )
        active_conns = {2: [conn_ext_cap], 3: []}
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.store.TranslatorStore.list_connections",
            lambda _s, iid: list(active_conns.get(iid, ())),
        )
        submitted: list[tuple] = []
        attempted: list[tuple] = []
        disp = object.__new__(dispatch.Dispatcher)
        disp.store = SimpleNamespace(
            pointers=lambda: (2, None),
            get_instance=lambda iid, fresh=False: {2: plain_parent, 3: cap_parent}.get(
                iid
            ),
            list_instances=lambda: [plain_parent],
            get_connection=lambda cid, fresh=False: {
                c.id: c for conns in active_conns.values() for c in conns
            }.get(cid),
            list_connections=lambda iid: list(active_conns.get(iid, ())),
            connection_usable=lambda _c: True,
        )
        disp.holds = SimpleNamespace(
            paused=lambda *_a: False,
            drain_admission=lambda: nullcontext(),
        )
        disp.windows = SimpleNamespace(
            waiting=lambda *_a: None, clear_connection=lambda *_a: None
        )
        disp.routing = SimpleNamespace(pop_start=lambda *_a: None)
        disp.plugins = lambda pid: SimpleNamespace(plugin_id=pid, name=pid, manifest={})
        disp.resolve_model_pricing = None
        disp._workers = SimpleNamespace(
            submit=lambda *a, **kw: submitted.append((a, kw))
        )
        monkeypatch.setattr(disp, "_check_drain", lambda *_a: None)

        unpinned = dispatch.JobSpec(
            source_key="r:1",
            target_key="r:en",
            lines=["hi"],
            source_language="en",
            target_language="en",
            transform_mode=True,
        )
        chain, _ = disp._plan(unpinned)
        assert [c.instance.id for c in chain] == [2]

        # Delete the sole extension connection between planning and execution.
        active_conns[2] = []
        assert (
            disp._candidates(
                dispatch._Choice(plain_parent), plain_parent, transform_mode=True
            )
            == []
        )
        # Connectionless parent that declares AI transform support still runs with [None].
        assert disp._candidates(
            dispatch._Choice(cap_parent), cap_parent, transform_mode=True
        ) == [None]

        plain_info = SimpleNamespace(
            plugin_id="plain_parent", name="Plain", manifest={}
        )
        state = SimpleNamespace(job_id=1, ledger_id=1, stop_reason=None, watch=None)
        budget_status = {"status": "ok"}
        monkeypatch.setattr(
            disp,
            "_job_budget",
            lambda *_a: SimpleNamespace(status=budget_status["status"]),
        )
        monkeypatch.setattr(
            disp,
            "_attempt",
            lambda *a, **kw: attempted.append((a, kw)),
        )
        for status in ("ok", dispatch.MONTH_SPENT):
            budget_status["status"] = status
            with pytest.raises(dispatch.AttemptFailure) as exc_info:
                disp._run_plugin(
                    unpinned,
                    dispatch._Choice(plain_parent),
                    plain_info,
                    state,
                    None,
                    None,
                    None,
                )
            assert exc_info.value.error_class == fail.NO_USABLE_CONNECTION
        assert attempted == []
        assert submitted == []

        # Direct _attempt and _submit_worker revalidation before worker submission.
        monkeypatch.undo()
        monkeypatch.setattr(capabilities, "live_row", lambda pid: rows.get(pid))
        monkeypatch.setattr(disp, "_check_drain", lambda *_a: None)
        with pytest.raises(dispatch.AttemptFailure) as attempt_exc:
            disp._attempt(
                unpinned, state, None, None, plain_parent, plain_info, None, None, None
            )
        assert attempt_exc.value.error_class == fail.DEPENDENCY_UNAVAILABLE

        rows["ext_with_cap"] = {"manifest": {"provides": []}}
        with pytest.raises(dispatch.AttemptFailure) as conn_exc:
            disp._attempt(
                unpinned,
                state,
                None,
                None,
                plain_parent,
                plain_info,
                conn_ext_cap,
                None,
                None,
            )
        assert conn_exc.value.error_class == fail.DEPENDENCY_UNAVAILABLE

        with pytest.raises(dispatch.AttemptFailure) as submit_exc:
            disp._submit_worker(
                unpinned,
                state,
                plain_parent,
                "ext_with_cap",
                "Ext",
                {},
                {},
                None,
                lambda _p: None,
            )
        assert submit_exc.value.error_class == fail.DEPENDENCY_UNAVAILABLE
        assert submitted == []

    def test_dispatcher_secrets_withhold_parent_engine_secrets_from_extensions(self):
        from plugin_platform_helpers import service_manifest
        from subtitles.tools.translate.runtime import dispatch
        from subtitles.tools.translate.runtime.store import CONNECTION, INSTANCE

        parent_secret = "parent-engine-secret"  # pragma: allowlist secret
        same_secret = "same-conn-secret"  # pragma: allowlist secret
        ext_secret = "ext-conn-secret"  # pragma: allowlist secret

        parent_inst = SimpleNamespace(id=1, plugin_id="ai_translator")
        same_conn = SimpleNamespace(
            id=10, instance_id=1, plugin_id="ai_translator", backend_type="primary"
        )
        ext_conn = SimpleNamespace(
            id=12, instance_id=1, plugin_id="ext_with_cap", backend_type="ext_b"
        )
        parent_info = SimpleNamespace(
            plugin_id="ai_translator",
            name="AI Translator",
            manifest=service_manifest(
                "ai_translator",
                settings_version=1,
                kind="translator",
                kind_api="bazarr.translator.v1",
                settings={
                    "fields": [{"key": "service_token", "type": "secret"}],
                    "backend_types": {
                        "primary": {
                            "label": "Primary",
                            "fields": [{"key": "api_key", "type": "secret"}],
                        }
                    },
                },
            ),
        )
        ext_serving = SimpleNamespace(
            plugin_id="ext_with_cap",
            name="Ext",
            manifest=service_manifest(
                "ext_with_cap",
                settings_version=1,
                kind="translator",
                kind_api="bazarr.translator.v1",
                settings={
                    "fields": [],
                    "backend_types": {
                        "ext_b": {
                            "label": "Ext",
                            "fields": [
                                {"key": "ext_key", "type": "secret"},
                                {"key": "service_token", "type": "secret"},
                            ],
                        }
                    },
                },
            ),
        )
        stored = {
            (INSTANCE, 1): {"service_token": parent_secret},
            (CONNECTION, 10): {"api_key": same_secret},
            (CONNECTION, 12): {"ext_key": ext_secret},
        }
        stale_owners: set[tuple[str, int]] = set()
        queried_owners: list[tuple[str, int]] = []

        def _secrets_for_request(owner, _destinations, *, fields=None):
            queried_owners.append(owner)
            data = stored.get(owner, {})
            if fields is None:
                return dict(data)
            return {k: v for k, v in data.items() if k in fields}

        disp = object.__new__(dispatch.Dispatcher)
        disp.store = SimpleNamespace(
            settings_of=lambda _obj: {},
            has_stale_secrets=lambda owner, _dest, fields=None: owner in stale_owners,
            secrets_for_request=_secrets_for_request,
        )

        # Extension-served connection never inherits parent engine secrets or trips on stale parent secrets.
        stale_owners.add((INSTANCE, 1))
        assert disp._secrets(parent_inst, ext_conn, parent_info, ext_serving) == {
            "ext_key": ext_secret
        }
        assert (INSTANCE, 1) not in queried_owners

        # Same-plugin connection and connectionless parent engine retain engine secrets.
        stale_owners.clear()
        assert disp._secrets(parent_inst, same_conn, parent_info, parent_info) == {
            "service_token": parent_secret,
            "api_key": same_secret,
        }
        assert disp._secrets(parent_inst, None, parent_info, parent_info) == {
            "service_token": parent_secret
        }


class TestHostOpsSearchWriteFixes:
    """Regression coverage for plugin search pool filters, source search context,
    write format preservation, and upgrade/extraction history lineage."""

    def test_filtered_search_pool_preserves_filters_and_hooks_with_real_pool(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError
        from subliminal_patch.core import SZProviderPool, _Banlist, _Blacklist
        from subzero.language import Language

        throttled: list[tuple[object, ...]] = []

        def _throttle(
            provider,
            exc,
            ids=None,
            language=None,
            sports_context=None,
            operation=None,
            announce=None,
            source_context=None,
            provider_owner=None,
        ):
            throttled.append((provider, exc, operation))

        def _announce(name, err, operation=None):
            return (name, err, operation)

        def _pre(sub):
            return sub

        def _post(sub):
            return sub

        def _lang_hook(lang):
            return lang

        def _gate(name):
            return name == "opensubtitlescom"

        lang_pair = (Language("spa"), Language("spa", "MX"))
        blacklist = _Blacklist(
            [("opensubtitlescom", "blk-1")],
            catalog_aliases=[("opensubtitlescom", "alias-1")],
        )
        base_pool = SZProviderPool(
            providers=["opensubtitlescom", "subdl"],
            provider_configs={
                "opensubtitlescom": {"apikey": "k1"},
                "subdl": {"apikey": "k2"},
            },
            blacklist=blacklist,
            ban_list={"must_contain": ["WEB-DL"], "must_not_contain": ["CAM"]},
            language_equals=[lang_pair],
            throttle_callback=_throttle,
            throttle_announce=_announce,
            pre_download_hook=_pre,
            post_download_hook=_post,
            language_hook=_lang_hook,
            adoption_gate=_gate,
        )
        filtered_pool = None
        try:
            filtered_pool = host_ops._build_filtered_search_pool(
                base_pool, ["opensubtitlescom"]
            )
            assert isinstance(filtered_pool, SZProviderPool)
            assert filtered_pool.providers == ["opensubtitlescom"]
            assert filtered_pool.provider_configs["opensubtitlescom"] == {
                "apikey": "k1"
            }
            assert isinstance(filtered_pool.blacklist, _Blacklist)
            assert (
                filtered_pool.blacklist.is_valid(
                    "opensubtitlescom", SimpleNamespace(id="blk-1")
                )
                is False
            )
            assert (
                filtered_pool.blacklist.is_valid(
                    "opensubtitlescom",
                    SimpleNamespace(
                        id="alias-1",
                        source_provider="opensubtitlescom",
                        _official_catalog_ids_allowed=lambda: True,
                    ),
                )
                is False
            )
            assert isinstance(filtered_pool.ban_list, _Banlist)
            assert filtered_pool.ban_list.must_contain == ["WEB-DL"]
            assert filtered_pool.ban_list.must_not_contain == ["CAM"]
            assert (
                filtered_pool.ban_list.is_valid(
                    SimpleNamespace(release_info="Movie.2025.CAM.x264")
                )
                is False
            )
            assert (
                filtered_pool.ban_list.is_valid(
                    SimpleNamespace(release_info="Movie.2025.BluRay.x264")
                )
                is False
            )
            assert (
                filtered_pool.ban_list.is_valid(
                    SimpleNamespace(release_info="Movie.2025.WEB-DL.x264")
                )
                is True
            )
            assert list(filtered_pool.lang_equals) == [lang_pair]
            assert filtered_pool.throttle_announce is _announce
            assert filtered_pool.pre_download_hook is _pre
            assert filtered_pool.post_download_hook is _post
            assert filtered_pool.language_hook is _lang_hook
            assert filtered_pool.adoption_gate is _gate
            filtered_pool.throttle_callback("opensubtitlescom", RuntimeError("429"))
            assert len(throttled) == 1
            assert throttled[0][0] == "opensubtitlescom"
        finally:
            if filtered_pool is not None:
                filtered_pool.terminate()
            base_pool.terminate()

        # Verify _extract_ban_list and minimal test doubles (Mapping, None, opaque object, language_equals attr).
        assert host_ops._extract_ban_list(None) is None
        assert host_ops._extract_ban_list(object()) is None
        assert host_ops._extract_ban_list({"must_contain": ["1080p"]}) == {
            "must_contain": ["1080p"],
            "must_not_contain": [],
        }
        minimal_pool = SimpleNamespace(
            provider_configs=None,
            blacklist=[("subdl", "99")],
            ban_list={"must_not_contain": ["HDTS"]},
            language_equals=[lang_pair],
        )
        built_minimal = host_ops._build_filtered_search_pool(minimal_pool, ["subdl"])
        try:
            assert built_minimal.ban_list.must_not_contain == ["HDTS"]
            assert built_minimal.ban_list.must_contain == []
            assert list(built_minimal.lang_equals) == [lang_pair]
            assert ("subdl", "99") in built_minimal.blacklist
        finally:
            built_minimal.terminate()

        # Verify host_subtitles_call(op="search") forwards all pool attributes, filters providers,
        # applies min_score override, and returns downloaded bytes.
        vid = tmp_path / "movie.mkv"
        vid.write_bytes(b"video")
        rt = host_ops.ResolvedTarget(
            media_type="movie",
            item_id=7,
            arr_instance_id=None,
            video_path=str(vid),
            db_path=str(vid),
            title="Movie",
            year=2025,
            profile_id=3,
            series_id=None,
            scene_name="Movie.2025.WEB-DL",
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )
        monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)
        monkeypatch.setattr("subtitles.pool._update_pool", lambda *_a, **_kw: False)
        base_stub = SimpleNamespace(
            providers=["opensubtitlescom", "subdl"],
            provider_configs={"opensubtitlescom": {"k": "v"}},
            blacklist=blacklist,
            ban_list=_Banlist(must_not_contain=["CAM"], must_contain=["WEB-DL"]),
            lang_equals=[lang_pair],
            throttle_callback=_throttle,
            throttle_announce=_announce,
            pre_download_hook=_pre,
            post_download_hook=_post,
            language_hook=_lang_hook,
            adoption_gate=_gate,
        )
        monkeypatch.setattr(
            "subtitles.download._get_pool", lambda *_a, **_kw: base_stub
        )
        monkeypatch.setattr(host_ops, "is_fallback_provider", lambda _p: False)
        monkeypatch.setattr(
            host_ops, "is_generated_subtitle_provider", lambda _p: False
        )
        monkeypatch.setattr("subtitles.utils.get_video", lambda *_a, **_kw: object())
        monkeypatch.setattr("subtitles.utils._get_scores", lambda *_a: (60, 120, {}))
        monkeypatch.setattr(
            "languages.get_languages.alpha3_from_alpha2",
            lambda code: {"en": "eng", "fr": "fra"}.get(code, code),
        )
        captured: dict[str, object] = {}

        class _CapturingPool:
            _FALLBACK_PROVIDER_NAMES = frozenset()

            def __init__(self, **kw):
                captured["init_kwargs"] = kw

            def list_subtitles(self, *_a):
                return [SimpleNamespace(id="1")]

            def download_best_subtitles(self, *_a, **kw):
                captured["min_score"] = kw["min_score"]
                return [
                    SimpleNamespace(
                        content=b"1\n00:00:01,000 --> 00:00:02,000\nHi\n",
                        format="srt",
                        provider_name="opensubtitlescom",
                        score=90,
                    )
                ]

            def terminate(self):
                captured["terminated"] = True

        monkeypatch.setattr("subliminal_patch.core.SZProviderPool", _CapturingPool)
        res = host_ops.host_subtitles_call(
            {
                "op": "search",
                "target": {"media_type": "movie", "id": 7},
                "target_language": "en",
                "providers": ["opensubtitlescom"],
                "min_score": 75,
            },
            10.0,
            caller_id="ext_p",
        )
        assert res["found"] is True
        assert res["provider"] == "opensubtitlescom"
        assert res["score"] == 75.0
        assert captured["min_score"] == 90
        assert captured["terminated"] is True
        init_kw = captured["init_kwargs"]
        assert isinstance(init_kw, dict)
        assert init_kw["providers"] == ["opensubtitlescom"]
        assert init_kw["blacklist"] is blacklist
        assert init_kw["ban_list"] == {
            "must_contain": ["WEB-DL"],
            "must_not_contain": ["CAM"],
        }
        assert init_kw["language_equals"] == [lang_pair]
        assert init_kw["throttle_callback"] is _throttle
        assert init_kw["throttle_announce"] is _announce
        assert init_kw["pre_download_hook"] is _pre
        assert init_kw["post_download_hook"] is _post
        assert init_kw["language_hook"] is _lang_hook
        assert init_kw["adoption_gate"] is _gate

        with pytest.raises(HostCallError) as bad_prov:
            host_ops.host_subtitles_call(
                {
                    "op": "search",
                    "target": {"media_type": "movie", "id": 7},
                    "providers": "opensubtitlescom",
                },
                10.0,
                caller_id="ext_p",
            )
        assert bad_prov.value.code == "invalid"

    def test_search_passes_source_and_sports_context_and_scales_scores(
        self, tmp_path, monkeypatch
    ):
        from app.config import settings
        from media_sources.context import SourceItemContext
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError

        vid = tmp_path / "show_s01e01.mkv"
        vid.write_bytes(b"v")

        def _make_source_ctx(kind: str) -> SourceItemContext:
            return SourceItemContext(
                item_id=101,
                kind=kind,
                source_id=1,
                library_id=2,
                path=str(vid),
                profile_id=5,
                title="Target Title",
                year=2025,
                group_title="Group" if kind != "movie" else None,
                season=1 if kind == "episode" else None,
                episode=2 if kind == "episode" else None,
                event_date="2025-05-01" if kind == "sports_event" else None,
                imdb_id="tt1234567",
                tmdb_id="555",
                tvdb_id=None,
                series_imdb_id=None,
                series_tvdb_id=None,
                publication_type="sports" if kind == "sports_event" else kind,
            )

        calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

        def _update_pool(*a, **kw):
            calls.append(("update_pool", a, kw))
            return False

        def _get_pool(*a, **kw):
            calls.append(("get_pool", a, kw))
            return SimpleNamespace(providers=["opensubtitlescom"], provider_configs={})

        def _get_video(*a, **kw):
            calls.append(("get_video", a, kw))
            return object()

        def _get_scores(*a):
            calls.append(("get_scores", a, {}))
            return (50, 360 if a[0] == "series" else 120, {})

        class _EmptyPool:
            _FALLBACK_PROVIDER_NAMES = frozenset()

            def __init__(self, **_kw):
                pass

            def list_subtitles(self, *_a):
                return []

            def terminate(self):
                pass

        monkeypatch.setattr("subtitles.pool._update_pool", _update_pool)
        monkeypatch.setattr("subtitles.download._get_pool", _get_pool)
        monkeypatch.setattr("subtitles.utils.get_video", _get_video)
        monkeypatch.setattr("subtitles.utils._get_scores", _get_scores)
        monkeypatch.setattr("subliminal_patch.core.SZProviderPool", _EmptyPool)
        monkeypatch.setattr(
            "languages.get_languages.alpha3_from_alpha2",
            lambda code: {"en": "eng", "fr": "fra"}.get(code, code),
        )
        monkeypatch.setattr(host_ops, "is_fallback_provider", lambda _p: False)
        monkeypatch.setattr(
            host_ops, "is_generated_subtitle_provider", lambda _p: False
        )
        monkeypatch.setattr(settings.general, "minimum_score", 90)
        monkeypatch.setattr(settings.general, "minimum_score_movie", 70)
        monkeypatch.setattr(settings.general, "minimum_score_sports", 60)

        def _rt(media_type: str, *, source_context=None, sports_context=None):
            return host_ops.ResolvedTarget(
                media_type=media_type,
                item_id=101,
                arr_instance_id=3 if media_type in ("episode", "sports") else None,
                video_path=str(vid),
                db_path=str(vid),
                title="Target Title",
                year=2025,
                profile_id=5,
                series_id=10 if media_type == "episode" else None,
                scene_name=None,
                raw_subtitles=[],
                missing_subtitles=[],
                audio_language=[],
                source_context=source_context,
                sports_context=sports_context,
            )

        # Missing source_context -> not_found.
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda _t: _rt("source", source_context=None),
        )
        with pytest.raises(HostCallError) as missing_src:
            host_ops.host_subtitles_call(
                {"op": "search", "target": {"media_type": "source", "id": 101}},
                10.0,
            )
        assert missing_src.value.code == "not_found"

        # Missing sports_context -> not_found.
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda _t: _rt("sports", sports_context=None),
        )
        with pytest.raises(HostCallError) as missing_sp:
            host_ops.host_subtitles_call(
                {"op": "search", "target": {"media_type": "sports", "id": 101}},
                10.0,
            )
        assert missing_sp.value.code == "not_found"

        # Source episode -> pool_type="series", source=sctx.
        ep_ctx = _make_source_ctx("episode")
        calls.clear()
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda _t: _rt("source", source_context=ep_ctx),
        )
        assert host_ops.host_subtitles_call(
            {"op": "search", "target": {"media_type": "source", "id": 101}},
            10.0,
        ) == {"found": False}
        assert calls[0] == ("update_pool", ("series", 5), {"source": ep_ctx})
        assert calls[1] == ("get_pool", ("series", 5), {"source": ep_ctx})
        assert calls[2][0] == "get_video"
        assert calls[2][2]["media_type"] == "series"
        assert calls[2][2]["source"] is ep_ctx
        assert calls[3] == ("get_scores", ("series", 70, 90), {})

        # Source movie -> pool_type="movie", source=sctx.
        mv_ctx = _make_source_ctx("movie")
        calls.clear()
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda _t: _rt("source", source_context=mv_ctx),
        )
        assert host_ops.host_subtitles_call(
            {"op": "search", "target": {"media_type": "source", "id": 101}},
            10.0,
        ) == {"found": False}
        assert calls[0] == ("update_pool", ("movie", 5), {"source": mv_ctx})
        assert calls[1] == ("get_pool", ("movie", 5), {"source": mv_ctx})
        assert calls[2][2]["media_type"] == "movie"
        assert calls[2][2]["source"] is mv_ctx
        assert calls[3] == ("get_scores", ("movie", 70, 90), {})

        # Source sports_event -> pool_type="movie", source=sctx, sports min_score.
        sp_src_ctx = _make_source_ctx("sports_event")
        calls.clear()
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda _t: _rt("source", source_context=sp_src_ctx),
        )
        assert host_ops.host_subtitles_call(
            {"op": "search", "target": {"media_type": "source", "id": 101}},
            10.0,
        ) == {"found": False}
        assert calls[0] == ("update_pool", ("movie", 5), {"source": sp_src_ctx})
        assert calls[1] == ("get_pool", ("movie", 5), {"source": sp_src_ctx})
        assert calls[2][2]["source"] is sp_src_ctx
        assert calls[3] == ("get_scores", ("movie", 60, 90), {})

        # Sports target -> pool_type="sports", context=sports_ctx, sports min_score.
        sp_ctx = SimpleNamespace(event_id=101, arr_instance_id=3)
        calls.clear()
        monkeypatch.setattr(
            host_ops,
            "resolve_media_target",
            lambda _t: _rt("sports", sports_context=sp_ctx),
        )
        assert host_ops.host_subtitles_call(
            {"op": "search", "target": {"media_type": "sports", "id": 101}},
            10.0,
        ) == {"found": False}
        assert calls[0] == ("update_pool", ("sports", 5), {"context": sp_ctx})
        assert calls[1] == ("get_pool", ("sports", 5), {"context": sp_ctx})
        assert calls[2][2]["media_type"] == "sports"
        assert calls[2][2]["context"] is sp_ctx
        assert calls[3] == ("get_scores", ("sports", 60, 90), {})

        # Standard episode -> no source/context kwargs passed.
        calls.clear()
        monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: _rt("episode"))
        assert host_ops.host_subtitles_call(
            {"op": "search", "target": {"media_type": "episode", "id": 101}},
            10.0,
        ) == {"found": False}
        assert calls[0] == ("update_pool", ("series", 5), {})
        assert calls[1] == ("get_pool", ("series", 5), {})
        assert "source" not in calls[2][2]
        assert "context" not in calls[2][2]
        assert calls[2][2]["media_type"] == "series"

    def test_write_subtitle_atomically_honors_output_format_for_override_and_indexed_paths(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops
        from provider_hub.runtime.errors import HostCallError
        from subtitles.tools.subsync_engines import regular_subtitle_version

        video = tmp_path / "movie.mkv"
        video.write_bytes(b"vid")
        ass = tmp_path / "movie.en.ass"
        ass.write_text("[Script Info]\nTitle: original\n", encoding="utf-8")
        ver_ass = host_ops._serialize_version(regular_subtitle_version(str(ass)))
        assert ver_ass is not None

        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None
        )
        monkeypatch.setattr("utilities.post_processing.set_chmod", lambda **kw: None)
        monkeypatch.setattr(
            "languages.get_languages.languages_dict",
            [{"code2": "en", "code3": "eng"}, {"code2": "fr", "code3": "fra"}],
            raising=False,
        )
        monkeypatch.setattr("radarr.notify.notify_radarr", lambda *_a, **_kw: None)
        monkeypatch.setattr("sonarr.notify.notify_sonarr", lambda *_a, **_kw: None)

        def _rt(raw_subtitles):
            return host_ops.ResolvedTarget(
                media_type="movie",
                item_id=1,
                arr_instance_id=None,
                video_path=str(video),
                db_path=str(video),
                title="Movie",
                year=2025,
                profile_id=1,
                series_id=None,
                scene_name=None,
                raw_subtitles=raw_subtitles,
                missing_subtitles=[],
                audio_language=[],
            )

        # 1. destination_override extension mismatch without save_copy_suffix is rejected before touching disk.
        with pytest.raises(
            HostCallError, match=r"destination extension '\.ass'"
        ) as exc1:
            host_ops._write_subtitle_atomically(
                _rt([["en", str(ass)]]),
                content=b"1\n00:00:01,000 --> 00:00:02,000\nsrt\n",
                language="en",
                hi=False,
                forced=False,
                fmt="srt",
                expected_file_version=ver_ass,
                create_backup=False,
                destination_override=str(ass),
            )
        assert exc1.value.code == "invalid"
        assert "Title: original" in ass.read_text(encoding="utf-8")

        # 2. destination_override mismatch WITH save_copy_suffix writes a new .srt copy and checks ver_ass.
        dest_copy, _ = host_ops._write_subtitle_atomically(
            _rt([["en", str(ass)]]),
            content=b"srt-copy",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=ver_ass,
            create_backup=False,
            destination_override=str(ass),
            save_copy_suffix="converted",
        )
        assert dest_copy.endswith("movie.converted.en.srt")
        assert (tmp_path / "movie.converted.en.srt").read_bytes() == b"srt-copy"
        assert "Title: original" in ass.read_text(encoding="utf-8")

        # 3. Indexed .ass with expected_file_version matching .ass and format='srt' (no save_copy_suffix) rejects.
        with pytest.raises(
            HostCallError, match=r"existing subtitle extension '\.ass'"
        ) as exc3:
            host_ops._write_subtitle_atomically(
                _rt([["en", None], ["fr", str(ass)], ["en", str(ass)]]),
                content=b"srt-bytes",
                language="en",
                hi=False,
                forced=False,
                fmt="srt",
                expected_file_version=ver_ass,
                create_backup=False,
            )
        assert exc3.value.code == "invalid"
        assert "Title: original" in ass.read_text(encoding="utf-8")

        # 4. Indexed .ass with expected_file_version and save_copy_suffix writes a new .srt copy.
        dest_ver_copy, _ = host_ops._write_subtitle_atomically(
            _rt([["en", str(ass)]]),
            content=b"srt-from-ver",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=ver_ass,
            create_backup=False,
            save_copy_suffix="fromver",
        )
        assert dest_ver_copy.endswith("movie.fromver.en.srt")
        assert (tmp_path / "movie.fromver.en.srt").read_bytes() == b"srt-from-ver"

        # 5. Indexed .ass without expected_file_version and WITH save_copy_suffix falls back to .ass as orig.
        dest_fallback_copy, _ = host_ops._write_subtitle_atomically(
            _rt([["en", str(ass)]]),
            content=b"srt-fallback",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=None,
            create_backup=False,
            save_copy_suffix="alt",
        )
        assert dest_fallback_copy.endswith("movie.alt.en.srt")
        assert (tmp_path / "movie.alt.en.srt").read_bytes() == b"srt-fallback"

        # 6. Indexed .ass only, format='srt', no expected_file_version and no save_copy_suffix ->
        # creates new movie.en.srt via output_paths instead of corrupting movie.en.ass.
        dest_new_srt, _ = host_ops._write_subtitle_atomically(
            _rt([["en", str(ass)]]),
            content=b"new-srt-content",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=None,
            create_backup=False,
        )
        srt_path = tmp_path / "movie.en.srt"
        assert dest_new_srt == str(srt_path)
        assert srt_path.read_bytes() == b"new-srt-content"
        assert "Title: original" in ass.read_text(encoding="utf-8")

        # 7. When both .ass and .srt are indexed, format='srt' reuses .srt (and leaves .ass intact).
        dest_same_ext, _ = host_ops._write_subtitle_atomically(
            _rt([["en", str(ass)], ["en", str(srt_path)]]),
            content=b"updated-srt",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=None,
            create_backup=False,
        )
        assert dest_same_ext == str(srt_path)
        assert srt_path.read_bytes() == b"updated-srt"
        assert "Title: original" in ass.read_text(encoding="utf-8")

        # 8. Two indexed .srt files: expected_file_version selects the exact versioned file.
        second_srt = tmp_path / "movie.alt2.en.srt"
        second_srt.write_bytes(b"second-original")
        ver_second = host_ops._serialize_version(
            regular_subtitle_version(str(second_srt))
        )
        dest_second, _ = host_ops._write_subtitle_atomically(
            _rt([["en", str(srt_path)], ["en", str(second_srt)]]),
            content=b"second-updated",
            language="en",
            hi=False,
            forced=False,
            fmt="srt",
            expected_file_version=ver_second,
            create_backup=False,
        )
        assert dest_second == str(second_srt)
        assert second_srt.read_bytes() == b"second-updated"
        assert srt_path.read_bytes() == b"updated-srt"

    def test_write_preserves_upgrade_eligibility_extraction_lineage_and_history_semantics(
        self, tmp_path, monkeypatch
    ):
        import contextlib
        import app.database as database_module
        from app.database import (
            Base,
            TableEpisodes,
            TableHistory,
            TableHistoryMovie,
            TableMovies,
            TableShows,
        )
        from media_sources.subtitle_tools import SOURCE_SUBTITLE_EDITED_ACTION
        from provider_hub import host_ops
        from sqlalchemy import create_engine, insert, select
        from sqlalchemy.orm import scoped_session, sessionmaker
        from subtitles import upgrade
        from subtitles.upgrade import (
            _FILE_WRITING_ACTIONS,
            _extracted_paths,
            get_upgradable_episode_subtitles,
            get_upgradable_movies_subtitles,
            latest_row_actions,
        )

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session = scoped_session(sessionmaker(bind=engine))
        upgrade_settings = SimpleNamespace(
            general=SimpleNamespace(
                days_to_upgrade_subs=365,
                use_embedded_subs=True,
                upgrade_manual=False,
                upgrade_translated=False,
                upgrade_subs=True,
                use_sportarr=False,
            )
        )
        monkeypatch.setattr(upgrade, "database", session)
        monkeypatch.setattr(upgrade, "settings", upgrade_settings)
        monkeypatch.setattr(database_module, "database", session)
        monkeypatch.setattr(
            database_module,
            "settings",
            SimpleNamespace(
                radarr=SimpleNamespace(excluded_tags=[], only_monitored=False),
                sonarr=SimpleNamespace(
                    excluded_series_types=[],
                    excluded_tags=[],
                    exclude_season_zero=False,
                    only_monitored=False,
                ),
            ),
        )
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None
        )
        monkeypatch.setattr("utilities.post_processing.set_chmod", lambda **kw: None)
        monkeypatch.setattr("radarr.notify.notify_radarr", lambda *_a, **_kw: None)
        monkeypatch.setattr("sonarr.notify.notify_sonarr", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "subtitles.tools.embedded_extract.log_extracted",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("log_extracted must not be called")
            ),
        )

        try:
            mv_vid = tmp_path / "movie.mkv"
            mv_vid.write_bytes(b"v")
            mv_dl_srt = tmp_path / "movie.en.srt"
            mv_dl_srt.write_text("downloaded", encoding="utf-8")
            mv_ext_srt = tmp_path / "movie.fr.srt"
            mv_ext_srt.write_text("extracted", encoding="utf-8")

            ep_vid = tmp_path / "show_s01e01.mkv"
            ep_vid.write_bytes(b"v")
            ep_dl_srt = tmp_path / "show_s01e01.en.srt"
            ep_dl_srt.write_text("ep-downloaded", encoding="utf-8")
            ep_ext_srt = tmp_path / "show_s01e01.fr.srt"
            ep_ext_srt.write_text("ep-extracted", encoding="utf-8")

            session.execute(
                insert(TableMovies).values(
                    id=30,
                    radarrId=30,
                    arr_instance_id=2,
                    tmdbId="100",
                    title="Movie",
                    path=str(mv_vid),
                    monitored="True",
                    tags="[]",
                    subtitles=repr([["en", str(mv_dl_srt)], ["fr", str(mv_ext_srt)]]),
                )
            )
            session.execute(
                insert(TableShows).values(
                    id=10,
                    sonarrSeriesId=10,
                    arr_instance_id=1,
                    title="Show",
                    path=str(tmp_path),
                    seriesType="standard",
                    tags="[]",
                )
            )
            session.execute(
                insert(TableEpisodes).values(
                    id=20,
                    series_id=10,
                    sonarrEpisodeId=20,
                    sonarrSeriesId=10,
                    arr_instance_id=1,
                    title="Pilot",
                    season=1,
                    episode=1,
                    path=str(ep_vid),
                    monitored="True",
                    subtitles=repr([["en", str(ep_dl_srt)], ["fr", str(ep_ext_srt)]]),
                )
            )
            now = datetime.now()
            session.execute(
                insert(TableHistoryMovie).values(
                    id=201,
                    arr_instance_id=2,
                    movie_id=30,
                    radarrId=30,
                    action=1,
                    description="Downloaded",
                    language="en",
                    provider="opensubtitlescom",
                    score=90,
                    score_out_of=180,
                    timestamp=now - timedelta(minutes=30),
                    video_path=str(mv_vid),
                    subtitles_path=str(mv_dl_srt),
                )
            )
            session.execute(
                insert(TableHistoryMovie).values(
                    id=202,
                    arr_instance_id=2,
                    movie_id=30,
                    radarrId=30,
                    action=8,
                    description="Extracted",
                    language="fr",
                    provider="embedded",
                    score=180,
                    score_out_of=180,
                    timestamp=now - timedelta(minutes=30),
                    video_path=str(mv_vid),
                    subtitles_path=str(mv_ext_srt),
                )
            )
            session.execute(
                insert(TableHistory).values(
                    id=101,
                    arr_instance_id=1,
                    series_id=10,
                    episode_id=20,
                    sonarrEpisodeId=20,
                    sonarrSeriesId=10,
                    action=1,
                    description="Downloaded",
                    language="en",
                    provider="opensubtitlescom",
                    score=90,
                    score_out_of=360,
                    timestamp=now - timedelta(minutes=30),
                    video_path=str(ep_vid),
                    subtitles_path=str(ep_dl_srt),
                )
            )
            session.execute(
                insert(TableHistory).values(
                    id=102,
                    arr_instance_id=1,
                    series_id=10,
                    episode_id=20,
                    sonarrEpisodeId=20,
                    sonarrSeriesId=10,
                    action=8,
                    description="Extracted",
                    language="fr",
                    provider="embedded",
                    score=360,
                    score_out_of=360,
                    timestamp=now - timedelta(minutes=30),
                    video_path=str(ep_vid),
                    subtitles_path=str(ep_ext_srt),
                )
            )
            session.commit()

            assert get_upgradable_movies_subtitles() == {201: None}
            assert get_upgradable_episode_subtitles() == {101: None}

            mv_rt = host_ops.ResolvedTarget(
                media_type="movie",
                item_id=30,
                arr_instance_id=2,
                video_path=str(mv_vid),
                db_path=str(mv_vid),
                title="Movie",
                year=2025,
                profile_id=1,
                series_id=None,
                scene_name=None,
                raw_subtitles=[["en", str(mv_dl_srt)], ["fr", str(mv_ext_srt)]],
                missing_subtitles=[],
                audio_language=[],
            )
            ep_rt = host_ops.ResolvedTarget(
                media_type="episode",
                item_id=20,
                arr_instance_id=1,
                video_path=str(ep_vid),
                db_path=str(ep_vid),
                title="Pilot",
                year=2025,
                profile_id=1,
                series_id=10,
                scene_name=None,
                raw_subtitles=[["en", str(ep_dl_srt)], ["fr", str(ep_ext_srt)]],
                missing_subtitles=[],
                audio_language=[],
            )

            # Rewrite both downloaded and extracted movie/episode subtitles through a plugin.
            for rt, lang in (
                (mv_rt, "en"),
                (mv_rt, "fr"),
                (ep_rt, "en"),
                (ep_rt, "fr"),
            ):
                host_ops._write_subtitle_atomically(
                    rt,
                    content=b"rewritten-by-plugin",
                    language=lang,
                    hi=False,
                    forced=False,
                    fmt="srt",
                    expected_file_version=None,
                    create_backup=False,
                    history_note="Cleaned lines",
                    provider_label="cleaner_plugin",
                )

            # Downloaded subtitles remain upgrade-eligible; extracted subtitles keep extraction lineage.
            assert get_upgradable_movies_subtitles() == {201: None}
            assert get_upgradable_episode_subtitles() == {101: None}
            assert _extracted_paths(
                TableHistoryMovie, TableHistoryMovie.radarrId, {(30, 2)}
            ) == {(30, 2, str(mv_ext_srt))}
            assert _extracted_paths(
                TableHistory, TableHistory.sonarrEpisodeId, {(20, 1)}
            ) == {(20, 1, str(ep_ext_srt))}
            assert [
                r.action
                for r in session.execute(select(TableHistoryMovie)).scalars().all()
            ] == [1, 8]
            assert [
                r.action for r in session.execute(select(TableHistory)).scalars().all()
            ] == [1, 8]

            # Source write logs SOURCE_SUBTITLE_EDITED_ACTION (10), outside file-writing actions.
            assert SOURCE_SUBTITLE_EDITED_ACTION == 10
            assert SOURCE_SUBTITLE_EDITED_ACTION not in _FILE_WRITING_ACTIONS
            assert SOURCE_SUBTITLE_EDITED_ACTION not in latest_row_actions([1, 2, 3])
            src_srt = tmp_path / "source.en.hi.srt"
            src_srt.write_text("orig", encoding="utf-8")
            src_ctx = SimpleNamespace(item_id=55, path=str(mv_vid))
            src_edits: list[tuple[object, ...]] = []
            monkeypatch.setattr(
                "media_sources.subtitle_tools.log_source_edit",
                lambda *a, **kw: src_edits.append(a),
            )
            monkeypatch.setattr(
                "subtitles.tools.subsync_engines.subtitle_mutation",
                lambda *a, **kw: contextlib.nullcontext(),
            )
            src_rt = host_ops.ResolvedTarget(
                media_type="source",
                item_id=55,
                arr_instance_id=None,
                video_path=str(mv_vid),
                db_path=str(mv_vid),
                title="Source",
                year=2025,
                profile_id=1,
                series_id=None,
                scene_name=None,
                raw_subtitles=[["en:hi", str(src_srt)]],
                missing_subtitles=[],
                audio_language=[],
                source_context=src_ctx,
            )
            host_ops._write_subtitle_atomically(
                src_rt,
                content=b"edited-src",
                language="en",
                hi=True,
                forced=False,
                fmt="srt",
                expected_file_version=None,
                create_backup=False,
                history_note="Cleaned source",
                provider_label="cleaner_plugin",
            )
            assert src_edits == [(src_ctx, str(src_srt), "en:hi", "Cleaned source")]

            # Sports write publishes under locks + sports_file_publication without calling sports_history(action=6).
            sp_srt = tmp_path / "sports.en.srt"
            sp_srt.write_text("orig-sp", encoding="utf-8")
            sp_events: list[str] = []
            sp_sctx = SimpleNamespace(
                mapped_path=str(mv_vid), original_path=str(mv_vid)
            )

            @contextlib.contextmanager
            def _fake_manual_op(item_id, arr_id):
                sp_events.append(f"manual:{item_id}:{arr_id}")
                yield (
                    sp_sctx,
                    lambda: None,
                    lambda **_kw: contextlib.nullcontext(),
                    str(mv_vid),
                )

            @contextlib.contextmanager
            def _fake_locks(*paths):
                sp_events.append(f"locks:{len(paths)}")
                yield

            @contextlib.contextmanager
            def _fake_pub(sctx, sig, output_path=None):
                sp_events.append(f"pub:{sig}:{output_path}")
                yield (None, lambda: None)

            monkeypatch.setattr(
                "sportarr.subtitles.sports_manual_operation", _fake_manual_op
            )
            monkeypatch.setattr(
                "sportarr.subtitles.candidate_signature", lambda _c: "sig-1"
            )
            monkeypatch.setattr(
                "subtitles.tools.subsync_engines.subtitle_write_locks", _fake_locks
            )
            monkeypatch.setattr("sportarr.subtitles.sports_file_publication", _fake_pub)
            monkeypatch.setattr(
                "sportarr.subtitles.sports_history",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("sports_history must not be called")
                ),
            )
            sp_rt = host_ops.ResolvedTarget(
                media_type="sports",
                item_id=77,
                arr_instance_id=4,
                video_path=str(mv_vid),
                db_path=str(mv_vid),
                title="Race",
                year=2025,
                profile_id=1,
                series_id=None,
                scene_name=None,
                raw_subtitles=[["en", str(sp_srt)]],
                missing_subtitles=[],
                audio_language=[],
            )
            sp_dest, _ = host_ops._write_subtitle_atomically(
                sp_rt,
                content=b"edited-sports",
                language="en",
                hi=False,
                forced=False,
                fmt="srt",
                expected_file_version=None,
                create_backup=False,
                history_note="Cleaned sports",
                provider_label="cleaner_plugin",
            )
            assert sp_dest == str(sp_srt)
            assert sp_srt.read_bytes() == b"edited-sports"
            assert sp_events == [
                "manual:77:4",
                "locks:2",
                f"pub:sig-1:{sp_srt}",
            ]
        finally:
            session.remove()
            engine.dispose()

    def test_search_enforces_hearing_impaired_flag_and_rejects_non_hi_in_real_pool(
        self, tmp_path, monkeypatch
    ):
        from provider_hub import host_ops
        from subliminal.video import Movie
        from subliminal_patch.core import SZProviderPool
        from subliminal_patch.subtitle import Subtitle
        from subzero.language import Language

        vid = tmp_path / "movie.mkv"
        vid.write_bytes(b"video")
        rt = host_ops.ResolvedTarget(
            media_type="movie",
            item_id=12,
            arr_instance_id=None,
            video_path=str(vid),
            db_path=str(vid),
            title="Inception",
            year=2010,
            profile_id=1,
            series_id=None,
            scene_name="Inception.2010.1080p.BluRay",
            raw_subtitles=[],
            missing_subtitles=[],
            audio_language=[],
        )
        monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)
        monkeypatch.setattr("subtitles.pool._update_pool", lambda *_a, **_kw: False)
        monkeypatch.setattr(
            "subtitles.download._get_pool",
            lambda *_a, **_kw: SimpleNamespace(
                providers=["opensubtitlescom"], provider_configs={}
            ),
        )
        monkeypatch.setattr(host_ops, "is_fallback_provider", lambda _p: False)
        monkeypatch.setattr(
            host_ops, "is_generated_subtitle_provider", lambda _p: False
        )
        monkeypatch.setattr(
            "languages.get_languages.languages_dict",
            [{"code2": "en", "code3": "eng"}],
            raising=False,
        )
        monkeypatch.setattr("subtitles.utils._get_scores", lambda *_a: (0, 120, {}))
        movie_video = Movie(
            name=str(vid), title="Inception", year=2010, source="Blu-ray"
        )
        monkeypatch.setattr("subtitles.utils.get_video", lambda *_a, **_kw: movie_video)

        # Part 1: Verify exact hearing_impaired argument passed to download_best_subtitles.
        seen_hi_args: list[object] = []

        class _CapturingPool:
            _FALLBACK_PROVIDER_NAMES = frozenset()

            def __init__(self, **_kw):
                pass

            def list_subtitles(self, *_a):
                return [SimpleNamespace(id="cand-1")]

            def download_best_subtitles(self, *_a, **kw):
                seen_hi_args.append(kw.get("hearing_impaired"))
                return []

            def terminate(self):
                pass

        monkeypatch.setattr("subliminal_patch.core.SZProviderPool", _CapturingPool)
        for payload_hi, expected_arg in (
            (True, "force HI"),
            (False, "don't prefer"),
            (None, "don't prefer"),
        ):
            req: dict[str, object] = {
                "op": "search",
                "target": {"media_type": "movie", "id": 12},
                "target_language": "en",
            }
            if payload_hi is not None:
                req["hi"] = payload_hi
            assert host_ops.host_subtitles_call(req, 10.0) == {"found": False}
            assert seen_hi_args[-1] == expected_arg

        # Part 2: Verify with a real SZProviderPool that a verifiable non-HI candidate is
        # rejected when hi=True, an HI candidate is selected when present, and non-HI works when hi=False.
        class _TestSubtitle(Subtitle):
            provider_name = "opensubtitlescom"
            hearing_impaired_verifiable = True

            def __init__(
                self, sub_id: str, *, hi_flag: bool, matches: set[str], payload: bytes
            ):
                super().__init__(Language("eng", hi=hi_flag), hearing_impaired=hi_flag)
                self._sub_id = sub_id
                self._test_matches = set(matches)
                self._payload = payload
                self.release_info = "Inception.2010.1080p.BluRay"

            @property
            def id(self):
                return self._sub_id

            def get_matches(self, _video):
                return set(self._test_matches)

        listed_candidates: list[Subtitle] = []

        class _RealScoringPool(SZProviderPool):
            def list_subtitles(self, _video, _languages):
                return list(listed_candidates)

            def download_subtitle(self, subtitle):
                subtitle.content = subtitle._payload
                return True

        monkeypatch.setattr("subliminal_patch.core.SZProviderPool", _RealScoringPool)

        non_hi_sub = _TestSubtitle(
            "non-hi",
            hi_flag=False,
            matches={"title", "year", "source", "release_group"},
            payload=b"1\n00:00:01,000 --> 00:00:02,000\nRegular\n",
        )
        hi_sub = _TestSubtitle(
            "hi-sub",
            hi_flag=True,
            matches={"title", "year"},
            payload=b"1\n00:00:01,000 --> 00:00:02,000\n[Music]\n",
        )

        # Only non-HI available + hi=True -> rejected!
        listed_candidates[:] = [non_hi_sub]
        assert host_ops.host_subtitles_call(
            {
                "op": "search",
                "target": {"media_type": "movie", "id": 12},
                "target_language": "en",
                "hi": True,
            },
            10.0,
        ) == {"found": False}

        # Both non-HI (higher match score) and HI available + hi=True -> chooses HI!
        listed_candidates[:] = [non_hi_sub, hi_sub]
        res_hi = host_ops.host_subtitles_call(
            {
                "op": "search",
                "target": {"media_type": "movie", "id": 12},
                "target_language": "en",
                "hi": True,
            },
            10.0,
        )
        assert res_hi["found"] is True
        import base64

        assert b"[Music]" in base64.b64decode(res_hi["content_b64"])

        # Only non-HI available + hi=False -> accepted!
        listed_candidates[:] = [non_hi_sub]
        res_plain = host_ops.host_subtitles_call(
            {
                "op": "search",
                "target": {"media_type": "movie", "id": 12},
                "target_language": "en",
                "hi": False,
            },
            10.0,
        )
        assert res_plain["found"] is True
        assert b"Regular" in base64.b64decode(res_plain["content_b64"])
