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
    monkeypatch, caplog
):
    import logging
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

    def _host_err(*args, **kwargs):
        raise HostCallError("timeout", "worker timed out")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _host_err)
    with caplog.at_level(logging.WARNING):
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
    assert any(
        r.levelno == logging.WARNING and "context_memory.v1" in r.getMessage()
        for r in caplog.records
    )

    caplog.clear()

    def _err(*args, **kwargs):
        raise RuntimeError("plugin worker crashed")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _err)
    with caplog.at_level(logging.WARNING):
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
    assert any(
        r.levelno == logging.WARNING and "context_memory.v1" in r.getMessage()
        for r in caplog.records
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

    # 3. Connectionless AI engine (connection=None) ALSO receives context system_prompt.
    monkeypatch.setattr(
        "provider_hub.capabilities.connection_supports_ai_transform",
        lambda inst, conn=None: (
            getattr(inst, "plugin_id", "") == "ai_subtitle_translator"
        ),
    )
    monkeypatch.setattr(
        "provider_hub.capabilities.plugin_supports_ai_transform",
        lambda pid: pid in ("ai_translator", "ai_subtitle_translator"),
    )
    with pytest.raises(_FakeSentinel):
        dispatcher._attempt(
            spec,
            state,
            _FakeJobs(),
            None,
            SimpleNamespace(
                plugin_id="ai_subtitle_translator", name="AI Subtitle Translator"
            ),
            SimpleNamespace(
                plugin_id="ai_subtitle_translator", name="AI Subtitle Translator"
            ),
            None,
            source_lang,
            target_lang,
        )
    assert captured_requests[-1]["task_mode"] == "transform"
    assert captured_requests[-1]["system_prompt"] == "CTX PROMPT"


def test_dispatcher_run_lazy_context_prompt_resolver_and_checkpoint_digest(monkeypatch):
    """Dispatcher.run resolves context lazily only for AI chains (pinned, unpinned, serving, connectionless)."""
    from contextlib import nullcontext
    from subtitles.tools.translate.runtime.dispatch import (
        DispatchOutcome,
        _Choice,
    )

    class _StubStore:
        def __init__(self, conns_by_inst):
            self._conns = conns_by_inst

        def list_connections(self, inst_id):
            return self._conns.get(inst_id, [])

        def connection_usable(self, conn):
            return bool(getattr(conn, "enabled", True))

    def _run_case(chain, conns_by_inst, *, ai_check, resolver_prompt="CTX PROMPT"):
        captured = {}
        resolver_calls = 0

        def _resolver():
            nonlocal resolver_calls
            resolver_calls += 1
            return resolver_prompt

        dispatcher = Dispatcher.__new__(Dispatcher)
        dispatcher.session = None
        dispatcher.store = _StubStore(conns_by_inst)
        dispatcher.plugins = lambda pid: None
        dispatcher.holds = SimpleNamespace(
            paused=lambda *a, **kw: False,
            drain_admission=lambda: nullcontext(),
            has_drain_pauses=lambda: False,
            drain_reason=lambda: None,
        )
        dispatcher.limits = lambda: SimpleNamespace(month_cap=None, job_cap=None)
        dispatcher.clock = lambda: None
        dispatcher.monotonic = lambda: 0.0
        dispatcher.deadlines = {}
        dispatcher.routing = SimpleNamespace(clear_handoff=lambda _jid: None)
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.dispatch.write_transaction",
            lambda _s: nullcontext(),
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.dispatch._maintain_when_due",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            dispatcher,
            "_ensure_job",
            lambda _jobs, _spec: SimpleNamespace(id=77, queue_job_id=None),
        )
        monkeypatch.setattr(dispatcher, "_plan", lambda _spec: (chain, []))

        def _fake_run_chain(spec, ch, st, jobs, history, ledger, digest):
            captured["spec"] = spec
            captured["digest"] = digest
            return DispatchOutcome("translated", lines=["Szia"])

        monkeypatch.setattr(dispatcher, "_run_chain", _fake_run_chain)
        monkeypatch.setattr(
            "provider_hub.capabilities.connection_supports_ai_transform",
            ai_check,
        )
        monkeypatch.setattr(
            "provider_hub.capabilities.plugin_supports_ai_transform",
            lambda pid: (
                pid in ("ai_subtitle_translator", "connectionless_ai", "ai_serving_ext")
            ),
        )
        spec = JobSpec(
            source_key="src",
            target_key="dst",
            lines=["Hello"],
            target_language="hu",
            context_prompt_resolver=_resolver,
        )
        out = dispatcher.run(spec)
        assert out.kind == "translated"
        return resolver_calls, captured["spec"], captured["digest"]

    base_digest = line_digest(["Hello"])
    expected_ctx_digest = hashlib.sha256(
        f"{base_digest}\nctx:CTX PROMPT".encode("utf-8")
    ).hexdigest()

    # 1. Non-AI engine (Google Translate): resolver NEVER invoked, digest unchanged.
    gt_inst = SimpleNamespace(id=1, plugin_id="google_translate")
    gt_conn = SimpleNamespace(id=10, backend_type="google_translate", enabled=True)
    calls, run_spec, digest = _run_case(
        [_Choice(gt_inst)],
        {1: [gt_conn]},
        ai_check=lambda inst, conn=None: (
            getattr(inst, "plugin_id", "") == "ai_subtitle_translator"
            or getattr(conn, "backend_type", "") == "openai"
        ),
    )
    assert calls == 0
    assert run_spec.context_system_prompt is None
    assert digest == base_digest

    # 2. Non-AI parent engine with an AI-serving connection: resolver IS invoked, digest salted.
    ext_inst = SimpleNamespace(id=2, plugin_id="custom_engine")
    ai_conn = SimpleNamespace(
        id=20, backend_type="openai", plugin_id="ai_serving_ext", enabled=True
    )
    calls, run_spec, digest = _run_case(
        [_Choice(ext_inst)],
        {2: [ai_conn]},
        ai_check=lambda inst, conn=None: getattr(conn, "backend_type", "") == "openai",
    )
    assert calls == 1
    assert run_spec.context_system_prompt == "CTX PROMPT"
    assert digest == expected_ctx_digest

    # 2b. Non-AI serving plugin (serving_id fails plugin_supports_ai_transform): resolver NEVER invoked.
    non_ai_serving_conn = SimpleNamespace(
        id=21, backend_type="openai", plugin_id="legacy_non_ai", enabled=True
    )
    calls, run_spec, digest = _run_case(
        [_Choice(ext_inst)],
        {2: [non_ai_serving_conn]},
        ai_check=lambda inst, conn=None: True,
    )
    assert calls == 0
    assert digest == base_digest

    # 3. Connectionless AI engine (no connections): resolver IS invoked, digest salted.
    cl_inst = SimpleNamespace(id=3, plugin_id="connectionless_ai")
    calls, run_spec, digest = _run_case(
        [_Choice(cl_inst)],
        {3: []},
        ai_check=lambda inst, conn=None: (
            getattr(inst, "plugin_id", "") == "connectionless_ai"
        ),
    )
    assert calls == 1
    assert run_spec.context_system_prompt == "CTX PROMPT"
    assert digest == expected_ctx_digest

    # 4. Pinned non-AI connection on AI-capable engine: resolver NEVER invoked.
    ai_inst = SimpleNamespace(id=4, plugin_id="ai_subtitle_translator")
    calls, run_spec, digest = _run_case(
        [_Choice(ai_inst, pinned=gt_conn)],
        {4: [gt_conn]},
        ai_check=lambda inst, conn=None: getattr(conn, "backend_type", "") == "openai",
    )
    assert calls == 0
    assert digest == base_digest


def test_resolve_optional_context_prompt_target_variants_and_edge_cases(monkeypatch):
    from provider_hub.host_ops import HostCallError

    monkeypatch.setattr(settings.translator, "use_context_memory", True)
    seen_targets = []

    def _fake_call(payload, timeout, caller_id="", job_id=None):
        if payload.get("op") == "list":
            return {"plugins": [{"id": "context_memory"}]}
        seen_targets.append(payload["request"]["target"])
        return {
            "context_pack": {"characters": [{"name": "Max Verstappen"}]},
            "system_prompt_preview": "PROMPT_OK",
        }

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _fake_call)

    # 1. Sports target with event_id and arr_instance_id
    sp_op = SimpleNamespace(context=SimpleNamespace(event_id=99))
    assert (
        _resolve_optional_context_prompt(
            media_type="sports",
            radarr_id=None,
            sonarr_episode_id=None,
            arr_instance_id=3,
            sports_operation=sp_op,
            source=None,
            media={"type": "sports"},
            source_language="en",
            target_language="hu",
            lines=["Box now"],
        )
        == "PROMPT_OK"
    )
    assert seen_targets[-1] == {
        "media_type": "sports",
        "id": 99,
        "arr_instance_id": 3,
    }

    # 2. Episode target with sonarr_episode_id and arr_instance_id
    assert (
        _resolve_optional_context_prompt(
            media_type="episode",
            radarr_id=None,
            sonarr_episode_id=42,
            arr_instance_id=2,
            sports_operation=None,
            source=None,
            media={"type": "episode"},
            source_language="en",
            target_language="hu",
            lines=["Hello"],
        )
        == "PROMPT_OK"
    )
    assert seen_targets[-1] == {
        "media_type": "episode",
        "id": 42,
        "arr_instance_id": 2,
    }

    # 3. No target resolvable -> returns None without calling plugin host
    assert (
        _resolve_optional_context_prompt(
            media_type="movie",
            radarr_id=None,
            sonarr_episode_id=None,
            arr_instance_id=None,
            sports_operation=None,
            source=None,
            media={},
            source_language="en",
            target_language="hu",
            lines=["Hello"],
        )
        is None
    )

    # 4. Non-dict response, non-dict context_pack, blank preview -> None
    for bad_res in (
        "not-a-dict",
        {"context_pack": "bad"},
        {
            "context_pack": {"characters": [{"name": "A"}]},
            "system_prompt_preview": "  ",
        },
    ):
        monkeypatch.setattr(
            "provider_hub.host_ops.host_plugins_call",
            lambda p, *a, **kw: (
                {"plugins": [{"id": "context_memory"}]}
                if p.get("op") == "list"
                else bad_res
            ),
        )
        assert (
            _resolve_optional_context_prompt(
                media_type="movie",
                radarr_id=10,
                sonarr_episode_id=None,
                arr_instance_id=None,
                sports_operation=None,
                source=None,
                media={},
                source_language="en",
                target_language="hu",
                lines=["Hello"],
            )
            is None
        )

    # 5. Non-cancelled HostCallError -> gracefully returns None
    def _raise_host_err(payload, *a, **kw):
        if payload.get("op") == "list":
            return {"plugins": [{"id": "context_memory"}]}
        raise HostCallError("internal", "plugin busy")

    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _raise_host_err)
    assert (
        _resolve_optional_context_prompt(
            media_type="movie",
            radarr_id=10,
            sonarr_episode_id=None,
            arr_instance_id=None,
            sports_operation=None,
            source=None,
            media={},
            source_language="en",
            target_language="hu",
            lines=["Hello"],
        )
        is None
    )

    # 6. check_cancel called after plugin call propagates JobCancelled
    monkeypatch.setattr("provider_hub.host_ops.host_plugins_call", _fake_call)
    tick = {"n": 0}

    def _cancel_on_third():
        tick["n"] += 1
        if tick["n"] >= 3:
            raise JobCancelled("stopped")

    with pytest.raises(JobCancelled):
        _resolve_optional_context_prompt(
            media_type="movie",
            radarr_id=10,
            sonarr_episode_id=None,
            arr_instance_id=None,
            sports_operation=None,
            source=None,
            media={},
            source_language="en",
            target_language="hu",
            lines=["Hello"],
            check_cancel=_cancel_on_third,
        )
