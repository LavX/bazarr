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
                    "fields": fields or [{"key": "note", "type": "text", "label": "Note", "default": ""}],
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
                                {"key": "tok", "type": "text", "label": "Tok", "host_only": True}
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
                            {"key": "hook_sec", "type": "secret", "label": "Hook", "host_only": True},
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
        out = plugin_host._secrets_for(ctx, "on_event", {"hook_sec": "topsecret", "api_key": "visible"})
        assert "hook_sec" not in out
        assert out.get("api_key") == "visible"

    def test_save_plugin_settings_runs_validate_outside_lock_and_handles_conflict(self, monkeypatch):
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
                            {"key": "note", "type": "text", "label": "Note", "default": ""},
                            {"key": "sec", "type": "secret", "label": "Sec", "host_only": True},
                        ],
                    }
                ],
            },
            plugin_id="ext1",
            kind_api="bazarr.extension.v1",
        )
        row = _make_live_row("ext1", "extension", kind_api="bazarr.extension.v1")
        ctx = SimpleNamespace(plugin_id="ext1", kind="extension", kind_api="bazarr.extension.v1", name="Ext1", row=row, page=page)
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
        monkeypatch.setattr(ext_kind, "on_config_saved", lambda pid: saved_calls.append(pid))
        monkeypatch.setattr(plugin_host, "context", lambda pid, **kw: ctx)
        monkeypatch.setattr(plugin_host, "load_stored", lambda _ctx: dict(stored))
        monkeypatch.setattr(plugin_host, "effective_config", lambda _ctx: ({"note": stored.get("note", "")}, {}))
        monkeypatch.setattr(plugin_host, "write_stored", lambda pid, data: stored.update(data))
        monkeypatch.setattr(plugin_host, "encrypt_secret", lambda v: f"enc:{v}")
        monkeypatch.setattr(plugin_host, "get_plugin_settings", lambda pid, **kw: {"config": dict(stored)})

        # Secret-only update skips validate_config
        plugin_host.save_plugin_settings("ext1", {"secrets": {"sec": "abc"}})
        assert validate_calls == []
        assert saved_calls == ["ext1"]

        # Config update runs validate_config outside _SETTINGS_LOCK
        plugin_host.save_plugin_settings("ext1", {"config": {"note": "v1"}})
        assert validate_calls == [{"note": "v1"}]
        assert lock_free_during_validate == [True]
        assert saved_calls == ["ext1", "ext1"]

        # Inactive plugin (503 from validate_config) saves without failing
        def inactive_validate(_ctx, _cfg):
            raise plugin_host.PluginHostError("not active", code="unavailable", status_code=503)

        monkeypatch.setattr(ext_kind, "validate_config", inactive_validate)
        plugin_host.save_plugin_settings("ext1", {"config": {"note": "v3"}})
        assert stored["note"] == "v3"

        # Concurrent modification on both attempts raises 409
        def colliding_validate(_ctx, _cfg):
            stored["note"] = f"raced-{time.monotonic_ns()}"

        monkeypatch.setattr(ext_kind, "validate_config", colliding_validate)
        with pytest.raises(plugin_host.PluginHostError) as exc_info:
            plugin_host.save_plugin_settings("ext1", {"config": {"note": "v2"}})
        assert exc_info.value.status_code == 409


class TestSpilloverAndCapabilities:
    def test_spillover_validation_rejects_traversal_symlink_and_oversize(self, tmp_path):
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
        assert validate_schedule({"type": "interval", "minutes": 15}) == {"type": "interval", "minutes": 15}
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
                    FakeJob("c1", "Cron General", CronTrigger.from_crontab("*/15 * * * mon-fri")),
                    FakeJob("c2", "Cron Builtin", CronTrigger(day_of_week="0", hour="4", minute="0", second="0")),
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
                    "plugin:p1:stale": SimpleNamespace(id="plugin:p1:stale", name="Old", trigger=IntervalTrigger(hours=1), next_run_time=datetime.now()),
                    "builtin_sync": SimpleNamespace(id="builtin_sync", name="Sync", trigger=IntervalTrigger(hours=2), next_run_time=datetime(2026, 1, 1, 1, 0)),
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
        monkeypatch.setattr(plugin_host, "load_installations", lambda: {"p1": {"manifest": {"name": "P1"}}})
        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {"p1": {"tasks": [{"id": "t1", "name": "Sweep", "schedule": {"type": "interval", "minutes": 30}}]}},
        )
        assert plugin_sched.configure_plugin_jobs(store, timezone.utc, no_tasks=False) is True
        assert "plugin:p1:stale" not in store.jobs
        assert "plugin:p1:t1" in store.jobs
        assert store.jobs["builtin_sync"].next_run_time == datetime(2026, 1, 1, 1, 0)
        # Idempotent second call returns False
        assert plugin_sched.configure_plugin_jobs(store, timezone.utc, no_tasks=False) is False
        # no_tasks=True clears next_run_time on plugin job only
        assert plugin_sched.configure_plugin_jobs(store, timezone.utc, no_tasks=True) is True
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
                            {"key": "webhook_secret", "type": "secret", "label": "Hook", "host_only": True},
                        ],
                    }
                ],
            },
            plugin_id="p1",
        )
        with pytest.raises(ValueError, match="host_only"):
            contributions.validate_contributions(
                "p1",
                {"webhooks": [{"id": "w1", "enabled": True, "require_signature": True, "secret_field": "plain_sec"}]},
                page=page,
            )
        with pytest.raises(ValueError, match="unsupported event"):
            contributions.validate_contributions("p1", {"events": ["bogus_event"]}, page=page)

        ok = contributions.validate_contributions(
            "p1",
            {
                "webhooks": [{"id": "w1", "enabled": True, "require_signature": True}],
                "events": [{"event": "subtitle_downloaded", "priority": 50}],
                "selectable_options": {"fallback_workflow": [{"id": "wf_a", "label": "WF A"}]},
            },
            page=page,
        )
        assert ok["webhooks"][0]["secret_field"] == "webhook_secret"

        monkeypatch.setattr(
            contributions,
            "all_contributions",
            lambda: {
                "p1": {"selectable_options": {"fallback_workflow": [{"plugin_id": "p1", "id": "shared", "label": "A", "description": ""}]}},
                "p2": {"selectable_options": {"fallback_workflow": [{"plugin_id": "p2", "id": "shared", "label": "B", "description": ""}]}},
            },
        )
        assert contributions.resolve_selectable_option("fallback_workflow", "shared")[0] == "ambiguous"
        assert contributions.resolve_selectable_option("fallback_workflow", "p1:shared")[0] == "ok"
        assert contributions.resolve_selectable_option("fallback_workflow", "missing")[0] == "missing_when_active"

    def test_validate_workflow_pin(self):
        from subtitles.language_profiles import WorkflowPinError, validate_workflow_pin

        assert validate_workflow_pin(None) is None
        assert validate_workflow_pin("   ") is None
        assert validate_workflow_pin("transcribe_repair") == "transcribe_repair"
        assert validate_workflow_pin("workflow:transcribe_repair") == "workflow:transcribe_repair"
        for bad in ("A", "1bad", "a/b", "a:b:c", "x" * 70, 123):
            with pytest.raises(WorkflowPinError):
                validate_workflow_pin(bad)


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

        monkeypatch.setattr(contributions, "list_subscribers", lambda ev: [(100, "wf", "workflow")])
        token = host_ops._ACTIVE_CALL_STACK.set(("caller",))
        try:
            assert events.emit_plugin_event("subtitle_missing", {"id": 1}) is False
        finally:
            host_ops._ACTIVE_CALL_STACK.reset(token)

        # Strips raw paths and attempted_transcriber_keys paths
        assert events.emit_plugin_event(
            "subtitle_missing",
            {
                "media_type": "movie",
                "id": 42,
                "video_path": "/secret/movie.mkv",
                "attempted_transcriber_keys": {("/secret/movie.mkv", "eng")},
            },
        ) is True
        sent = queued[-1]["kwargs"]["payload"]
        assert "video_path" not in sent
        assert sent["attempted_transcriber_languages"] == ["eng"]

        # host_workflow provider excludes workflow kind but allows post_processor kind
        monkeypatch.setattr(
            contributions,
            "list_subscribers",
            lambda ev: [(50, "ai_repair", "post_processor"), (100, "wf", "workflow")],
        )
        monkeypatch.setattr(
            events,
            "provider_traits",
            lambda _p: SimpleNamespace(generated_subtitle=True, skip_auto_translate=True, host_workflow=True),
        )
        queued.clear()
        assert events.enqueue_post_download_events(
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
        ) is True
        assert len(queued) == 1
        assert queued[0]["kwargs"]["plugin_ids"] == ["ai_repair"]
        assert queued[0]["kwargs"]["events"] == ["subtitle_downloaded", "subtitle_upgraded"]

    def test_host_plugins_call_guards_recursion_and_video_path(self, monkeypatch):
        from provider_hub import capabilities, host_ops, plugin_host
        from provider_hub.runtime.errors import HostCallError

        row = _make_live_row("target_p", "workflow", kind_api="bazarr.workflow.v1")
        monkeypatch.setattr(plugin_host, "installation", lambda pid: row if pid == "target_p" else None)
        monkeypatch.setattr(capabilities, "live_trust", lambda pid: True)
        monkeypatch.setattr(host_ops, "is_installation_active_and_enabled", lambda pid, r: r is not None)

        with pytest.raises(HostCallError, match="Recursive"):
            host_ops.host_plugins_call(
                {"op": "call", "plugin_id": "self_p", "target_op": "run", "request": {}},
                10.0,
                caller_id="self_p",
            )
        token = host_ops._ACTIVE_CALL_STACK.set(("a", "b"))
        try:
            with pytest.raises(HostCallError, match="depth"):
                host_ops.host_plugins_call(
                    {"op": "call", "plugin_id": "target_p", "target_op": "run", "request": {}},
                    10.0,
                    caller_id="c",
                )
        finally:
            host_ops._ACTIVE_CALL_STACK.reset(token)

        with pytest.raises(HostCallError, match="not callable"):
            host_ops.host_plugins_call(
                {"op": "call", "plugin_id": "target_p", "target_op": "on_webhook", "request": {}},
                10.0,
                caller_id="c",
            )

        with pytest.raises(HostCallError, match="video_path"):
            host_ops.host_plugins_call(
                {"op": "call", "plugin_id": "target_p", "target_op": "run", "request": {"video_path": "/etc/passwd"}},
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
        r = client.post("/api/webhooks/plugins/wf/h1", data="x=1", content_type="application/x-www-form-urlencoded")
        assert r.status_code == 415
        assert "no-store" in r.headers.get("Cache-Control", "")

        # 413 declared content length without API key
        r = client.post("/api/webhooks/plugins/wf/h1", data=b"{}" * 40000, content_type="application/json")
        assert r.status_code == 413
        assert "no-store" in r.headers.get("Cache-Control", "")

        # 401 when apikey passed in query string
        r = client.post("/api/webhooks/plugins/wf/h1?apikey=test-api-key", data="{}", content_type="application/json")
        assert r.status_code == 401

        page = parse_settings_page(
            {
                "slug": "wf",
                "title": "WF",
                "sections": [
                    {
                        "id": "s",
                        "title": "S",
                        "fields": [{"key": "webhook_secret", "type": "secret", "label": "Secret", "host_only": True}],
                    }
                ],
            },
            plugin_id="wf",
            kind_api="bazarr.workflow.v1",
        )
        row = _make_live_row("wf", "workflow", kind_api="bazarr.workflow.v1")
        ctx = SimpleNamespace(plugin_id="wf", kind="workflow", kind_api="bazarr.workflow.v1", page=page, row=row)
        monkeypatch.setattr(plugin_host, "installation", lambda pid: row if pid == "wf" else None)
        monkeypatch.setattr("api.webhooks.plugins.is_installation_active_and_enabled", lambda pid, r: True)
        monkeypatch.setattr(
            contributions,
            "get_webhook",
            lambda pid, hid: {"id": "h1", "enabled": True, "require_signature": True, "secret_field": "webhook_secret", "rate_limit_per_minute": 30} if hid == "h1" else None,
        )
        monkeypatch.setattr(plugin_host, "context", lambda pid: ctx)
        monkeypatch.setattr(plugin_host, "effective_config", lambda _ctx: ({"note": ""}, {"webhook_secret": "s3cr3t"}))
        seen_calls = []

        def fake_call(pid, op, params, **kw):
            seen_calls.append((pid, op, params, kw))
            return {"status": 202, "body": {"job_id": 99, "queued": 1}}

        monkeypatch.setattr(plugin_host, "call_plugin", fake_call)

        body = json.dumps({"media_type": "movie", "id": 1}).encode("utf-8")
        # Missing signature -> 401
        r = client.post("/api/webhooks/plugins/wf/h1", data=body, content_type="application/json", headers={"X-API-KEY": "test-api-key"})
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
        assert seen_calls[0][2]["request"]["body_sha256"] == hashlib.sha256(body).hexdigest()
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
                "selectable_options": {"fallback_workflow": [{"plugin_id": "pp1", "id": "wf1", "label": "WF1", "description": ""}]},
            }
        }
        monkeypatch.setattr(contributions, "all_contributions", lambda: contribs)
        monkeypatch.setattr(contributions, "get_plugin_contributions", lambda pid: contribs.get(pid, contributions.empty_contributions()))
        monkeypatch.setattr("api.subtitles.plugin_actions.has_enabled_workflow_provider", lambda: False)

        r = client.get("/api/subtitles/plugin-actions", headers={"X-API-KEY": "k"})
        assert r.status_code == 200
        data = r.get_json()
        assert len(data["subtitle_actions"]) == 1
        assert data["has_workflow_provider"] is False

        row = _make_live_row("pp1", "post_processor", kind_api="bazarr.post_processor.v1")
        monkeypatch.setattr(plugin_host, "installation", lambda pid: row if pid == "pp1" else None)
        monkeypatch.setattr("api.subtitles.plugin_actions.is_installation_active_and_enabled", lambda pid, r: True)
        ctx = SimpleNamespace(plugin_id="pp1", page=SimpleNamespace(fields={}), kind_api="bazarr.post_processor.v1")
        monkeypatch.setattr(plugin_host, "context", lambda pid: ctx)
        monkeypatch.setattr(plugin_host, "effective_config", lambda _ctx: ({}, {}))
        monkeypatch.setattr(plugin_host, "_secrets_for", lambda *a, **kw: {})
        monkeypatch.setattr(plugin_host, "call_plugin", lambda pid, op, params, **kw: {"summary": "1 fixed", "diff": [], "content": "hi"})

        r = client.post(
            "/api/subtitles/plugin-action/preview",
            json={"plugin_id": "pp1", "action_id": "repair", "content": "hello", "format": "srt", "language": "en"},
            headers={"X-API-KEY": "k"},
        )
        assert r.status_code == 200
        assert r.get_json()["summary"] == "1 fixed"

        # Invalid base64 -> 400
        r = client.post(
            "/api/subtitles/plugin-action/preview",
            json={"plugin_id": "pp1", "action_id": "repair", "content_b64": "!!!notb64!!!", "format": "srt"},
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
        monkeypatch.setattr("subtitles.tools.embedded_extract.log_extracted", lambda *a, **kw: None)
        monkeypatch.setattr("subtitles.tools.embedded_extract.reindex", lambda *a, **kw: None)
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
            host_jobs_call({"op": "enqueue", "target_op": "on_webhook", "request": {}}, 10.0)
        with pytest.raises(HostCallError, match="video_path"):
            host_jobs_call({"op": "enqueue", "target_op": "run", "request": {"video_path": "/x"}}, 10.0)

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
        monkeypatch.setattr("api.webhooks.plugins.is_installation_active_and_enabled", lambda pid, r: True)
        monkeypatch.setattr(contributions, "get_webhook", lambda pid, hid: {"id": hid, "enabled": False})
        r = client.post("/api/webhooks/plugins/wf/h1", data=b"{}", content_type="application/json", headers={"X-API-KEY": "k"})
        assert r.status_code == 403

        monkeypatch.setattr(contributions, "get_webhook", lambda pid, hid: {"id": hid, "enabled": True, "require_signature": False, "rate_limit_per_minute": 1})
        monkeypatch.setattr(plugin_host, "context", lambda pid: SimpleNamespace(page=SimpleNamespace(fields={})))
        monkeypatch.setattr(plugin_host, "effective_config", lambda _c: ({}, {}))
        monkeypatch.setattr(plugin_host, "call_plugin", lambda *a, **kw: {"status": 200, "body": {"ok": True}})
        assert client.post("/api/webhooks/plugins/wf/h1", data=b"{}", content_type="application/json", headers={"X-API-KEY": "k"}).status_code == 200
        limited = client.post("/api/webhooks/plugins/wf/h1", data=b"{}", content_type="application/json", headers={"X-API-KEY": "k"})
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers

    def test_worker_session_suspends_heartbeat_during_host_call_and_cancels_on_fail(self):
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



