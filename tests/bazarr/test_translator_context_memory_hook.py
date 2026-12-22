# coding=utf-8
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from app.config import settings
from app.jobs_queue import JobCancelled
from subtitles.tools.translate.runtime.dispatch import Dispatcher, JobSpec
from subtitles.tools.translate.runtime.jobs import line_digest
from subtitles.tools.translate.runtime.service import _resolve_optional_context_prompt


def test_translator_use_context_memory_defaults_true():
    assert settings.translator.use_context_memory is True


def test_resolve_optional_context_prompt_respects_setting_off(monkeypatch):
    monkeypatch.setattr(settings.translator, "use_context_memory", False)
    called = []

    def _boom(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("must not call plugin host when disabled")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _boom)

    res = _resolve_optional_context_prompt(
        media_type="movie",
        radarr_id=10,
        sonarr_episode_id=None,
        arr_instance_id=1,
        sports_operation=None,
        source=None,
        media={"type": "movie", "title": "The Matrix"},
        source_language="en",
        target_language="hu",
        lines=["Hello"],
    )
    assert res is None
    assert called == []


def test_resolve_optional_context_prompt_returns_none_when_not_installed(monkeypatch):
    monkeypatch.setattr(settings.translator, "use_context_memory", True)
    monkeypatch.setattr(
        "provider_hub.host_ops.host_plugins_call",
        lambda payload, timeout=5.0, **kwargs: {"plugins": []},
    )

    res = _resolve_optional_context_prompt(
        media_type="movie",
        radarr_id=10,
        sonarr_episode_id=None,
        arr_instance_id=1,
        sports_operation=None,
        source=None,
        media={"type": "movie", "title": "The Matrix"},
        source_language="en",
        target_language="hu",
        lines=["Hello"],
    )
    assert res is None


def test_resolve_optional_context_prompt_skips_empty_context_pack(monkeypatch):
    monkeypatch.setattr(settings.translator, "use_context_memory", True)

    def _fake_call(payload, timeout=5.0, **kwargs):
        if payload["op"] == "list":
            return {"plugins": [{"id": "context_memory"}]}
        return {
            "ok": True,
            "context_pack": {
                "version": 1,
                "token_budget": 550,
                "estimated_tokens": 0,
                "characters": [],
                "glossary": [],
                "relationships": [],
                "notes": [],
            },
            "system_prompt_preview": "PROMPT",
        }

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _fake_call)

    res = _resolve_optional_context_prompt(
        media_type="source",
        radarr_id=None,
        sonarr_episode_id=None,
        arr_instance_id=None,
        sports_operation=None,
        source=SimpleNamespace(item_id=7),
        media={"type": "episode", "title": "Altered Carbon"},
        source_language="en",
        target_language="hu",
        lines=["Hello"],
    )
    assert res is None


def test_resolve_optional_context_prompt_returns_prompt_when_active(monkeypatch):
    monkeypatch.setattr(settings.translator, "use_context_memory", True)
    calls = []

    def _fake_call(payload, timeout=5.0, **kwargs):
        calls.append(payload)
        if payload["op"] == "list":
            return {"plugins": [{"id": "context_memory"}]}
        return {
            "ok": True,
            "context_pack": {
                "version": 1,
                "token_budget": 550,
                "estimated_tokens": 42,
                "characters": [{"canonical_name": "Takeshi Kovacs"}],
                "glossary": [],
                "relationships": [],
                "notes": [],
            },
            "system_prompt_preview": "SYSTEM PROMPT WITH CONTEXT",
        }

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _fake_call)

    res = _resolve_optional_context_prompt(
        media_type="source",
        radarr_id=None,
        sonarr_episode_id=None,
        arr_instance_id=None,
        sports_operation=None,
        source=SimpleNamespace(item_id=7),
        media={"type": "episode", "title": "Altered Carbon"},
        source_language="en",
        target_language="hu",
        lines=["He replaces the sleeves."],
    )
    assert res == "SYSTEM PROMPT WITH CONTEXT"
    assert calls[1]["plugin_id"] == "context_memory"
    assert calls[1]["request"]["dry_run"] is True
    assert calls[1]["request"]["target"] == {"media_type": "source", "id": 7}


def test_resolve_optional_context_prompt_reraises_cancel_and_swallows_errors(
    monkeypatch,
):
    from provider_hub.host_ops import HostCallError

    monkeypatch.setattr(settings.translator, "use_context_memory", True)

    def _cancel(*args, **kwargs):
        raise JobCancelled("cancelled")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _cancel)
    with pytest.raises(JobCancelled):
        _resolve_optional_context_prompt(
            media_type="movie",
            radarr_id=10,
            sonarr_episode_id=None,
            arr_instance_id=1,
            sports_operation=None,
            source=None,
            media={},
            source_language="en",
            target_language="hu",
            lines=["Hi"],
            job_id=77,
        )

    def _host_cancel(*args, **kwargs):
        raise HostCallError("cancelled", "Stopped")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _host_cancel)
    with pytest.raises(JobCancelled):
        _resolve_optional_context_prompt(
            media_type="movie",
            radarr_id=10,
            sonarr_episode_id=None,
            arr_instance_id=1,
            sports_operation=None,
            source=None,
            media={},
            source_language="en",
            target_language="hu",
            lines=["Hi"],
            job_id=77,
        )

    def _err(*args, **kwargs):
        raise RuntimeError("plugin worker crashed")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _err)
    assert (
        _resolve_optional_context_prompt(
            media_type="movie",
            radarr_id=10,
            sonarr_episode_id=None,
            arr_instance_id=1,
            sports_operation=None,
            source=None,
            media={},
            source_language="en",
            target_language="hu",
            lines=["Hi"],
        )
        is None
    )


def test_dispatcher_applies_context_prompt_only_to_ai_transform_connections(
    monkeypatch,
):
    captured_requests = []

    class _FakeJobs:
        def finished_batches(self, job_id):
            return {}

    class _FakeStore:
        def settings_of(self, obj):
            return {}

    class _FakeSentinel(Exception):
        pass

    dispatcher = Dispatcher.__new__(Dispatcher)
    dispatcher.session = None
    dispatcher.store = _FakeStore()
    dispatcher.limits = lambda: SimpleNamespace(month_cap=None, job_cap=None)
    dispatcher.clock = lambda: None
    dispatcher.monotonic = lambda: 0.0
    dispatcher.plugins = lambda pid: None
    dispatcher.resolve_model_pricing = None
    dispatcher._remaining_budget = lambda ledger, state: None
    dispatcher._secrets = lambda *a, **kw: {}

    def _capture_submit(
        spec, state, instance, serving_id, conn_label, request, *a, **kw
    ):
        captured_requests.append(request)
        raise _FakeSentinel()

    dispatcher._submit_worker = _capture_submit

    state = SimpleNamespace(
        job_id=1,
        ledger_id="1",
        watch=SimpleNamespace(activity=lambda: None),
    )
    info = SimpleNamespace(plugin_id="ai_translator", name="AI Translator")
    source_lang = SimpleNamespace(to_wire=lambda: {"code": "en"})
    target_lang = SimpleNamespace(to_wire=lambda: {"code": "hu"})
    spec = JobSpec(
        source_key="/tmp/a.en.srt",
        target_key="hu",
        lines=["Hello"],
        target_language="hu",
        context_system_prompt="CTX PROMPT",
    )

    # 1. AI-transform-capable connection receives task_mode="transform" + system_prompt + overlap_context=2.
    ai_conn = SimpleNamespace(
        id=1,
        backend_type="openrouter",
        enabled=True,
        model="deepseek",
        price_input_per_million=None,
        price_output_per_million=None,
    )
    monkeypatch.setattr(
        "provider_hub.capabilities.connection_supports_ai_transform",
        lambda inst, conn: conn is ai_conn,
    )
    monkeypatch.setattr(
        "provider_hub.capabilities.plugin_supports_ai_transform",
        lambda pid: pid == "ai_translator",
    )
    with pytest.raises(_FakeSentinel):
        dispatcher._attempt(
            spec,
            state,
            _FakeJobs(),
            None,
            info,
            info,
            ai_conn,
            source_lang,
            target_lang,
        )
    assert captured_requests[-1]["task_mode"] == "transform"
    assert captured_requests[-1]["system_prompt"] == "CTX PROMPT"
    assert captured_requests[-1]["overlap_context"] == 2

    # 2. Non-AI connection (e.g. Google Translate / Lingarr) NEVER receives task_mode or system_prompt.
    non_ai_conn = SimpleNamespace(
        id=2,
        backend_type="google_translate",
        enabled=True,
        model="",
        price_input_per_million=None,
        price_output_per_million=None,
    )
    with pytest.raises(_FakeSentinel):
        dispatcher._attempt(
            spec,
            state,
            _FakeJobs(),
            None,
            SimpleNamespace(plugin_id="google_translate", name="Google Translate"),
            SimpleNamespace(plugin_id="google_translate", name="Google Translate"),
            non_ai_conn,
            source_lang,
            target_lang,
        )
    assert "task_mode" not in captured_requests[-1]
    assert "system_prompt" not in captured_requests[-1]


def test_context_prompt_changes_checkpoint_digest():
    base = line_digest(["Hello"])
    derived = hashlib.sha256(f"{base}\nctx:CTX PROMPT".encode("utf-8")).hexdigest()
    assert derived != base
