# coding=utf-8
"""Tests for SDK v0.3 lifecycle hooks, manifest fields, host env, and HTTP error mapping."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

from plugin_platform_helpers import service_manifest, write_state


def _extension_manifest(plugin_id: str = "demo_ext", version: str = "1.0.0", **extra):
    return service_manifest(
        plugin_id,
        version,
        kind="extension",
        kind_api="bazarr.extension.v1",
        entry_module="ext",
        entry_class="DemoExt",
        file_payloads={"ext.py": b"class DemoExt: pass\n"},
        **extra,
    )


def test_manifest_accepts_optional_schema_and_min_sdk_version():
    from provider_hub.manifest import ManifestValidationError
    from provider_hub.plugin_manifest import parse_plugin_manifest

    manifest = _extension_manifest(
        **{
            "$schema": "https://example.org/schemas/plugin.schema.json",
            "min_sdk_version": "0.3.0-rc.1",
        }
    )
    parsed = parse_plugin_manifest(manifest)
    assert parsed.schema_uri == "https://example.org/schemas/plugin.schema.json"
    assert parsed.min_sdk_version == "0.3.0-rc.1"

    plain = parse_plugin_manifest(_extension_manifest())
    assert plain.schema_uri is None
    assert plain.min_sdk_version is None

    for bad_schema in ("", "   ", 123, ["x"], "https://example.org/\x00bad"):
        with pytest.raises(ManifestValidationError, match=r"\$schema"):
            parse_plugin_manifest(_extension_manifest(**{"$schema": bad_schema}))

    for bad_ver in ("", "0.3", "v2", "latest", 3):
        with pytest.raises(ManifestValidationError, match="min_sdk_version"):
            parse_plugin_manifest(_extension_manifest(min_sdk_version=bad_ver))


def test_host_refusal_enforces_min_sdk_version():
    from provider_hub import service
    from provider_hub.compatibility import current_host
    from provider_hub.kinds import register_kind
    from provider_hub.kinds.extension import ExtensionKind
    from provider_hub.sdk_dist import bazarr_plugin_sdk

    register_kind(ExtensionKind())
    shipped = bazarr_plugin_sdk.__version__
    host = current_host()

    assert service._host_refusal({"manifest": _extension_manifest()}, host) is None
    assert (
        service._host_refusal(
            {"manifest": _extension_manifest(min_sdk_version="0.1.0")}, host
        )
        is None
    )
    assert (
        service._host_refusal(
            {"manifest": _extension_manifest(min_sdk_version=shipped)}, host
        )
        is None
    )

    refusal = service._host_refusal(
        {"manifest": _extension_manifest(min_sdk_version="99.0.0")}, host
    )
    assert refusal is not None
    assert "99.0.0" in refusal
    assert shipped in refusal


def test_worker_spec_and_call_plugin_pass_bazarr_host_calls(tmp_path, monkeypatch):
    from provider_hub import plugin_host
    from provider_hub.runtime import pool as runtime_pool
    from provider_hub.runtime import session as runtime_session

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    data_dir = tmp_path / "data"
    temp_dir = tmp_path / "tmp"
    resolved = plugin_host.ResolvedWorker(
        plugin_id="env_ext",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="ext:DemoExt",
        manifest={"kind_api": "bazarr.extension.v1"},
        kind="extension",
    )

    default_spec = plugin_host.worker_spec(resolved, data_dir, temp_dir, frozenset())
    assert default_spec.env["BAZARR_HOST_CALLS"] == "[]"

    granted_spec = plugin_host.worker_spec(
        resolved,
        data_dir,
        temp_dir,
        frozenset(),
        granted_host_calls=["host.media.v1", "host.events.v1", "host.media.v1"],
    )
    assert granted_spec.env["BAZARR_HOST_CALLS"] == json.dumps(
        ["host.events.v1", "host.media.v1"]
    )

    captured_env: dict[str, str] = {}
    orig_worker_spec = plugin_host.worker_spec

    def capture_spec(*args, **kwargs):
        spec = orig_worker_spec(*args, **kwargs)
        captured_env.update(spec.env)
        return spec

    class _FakeHandle:
        def wait(self, timeout=None):
            return SimpleNamespace(result={"ok": True}, data=None)

    class _FakeSession:
        def __init__(self, spawn, **kwargs):
            self._spawn = spawn

        def start(self):
            self._spawn()

        def submit(self, op, params, **kwargs):
            return _FakeHandle()

        def close(self):
            pass

    monkeypatch.setattr(plugin_host, "require_worker", lambda pid: resolved)
    monkeypatch.setattr(
        plugin_host, "plugin_dirs", lambda pid: (tmp_path / "run", data_dir)
    )
    monkeypatch.setattr(plugin_host, "worker_spec", capture_spec)
    monkeypatch.setattr(runtime_pool, "launcher_spawn", lambda factory, **kw: factory)
    monkeypatch.setattr(runtime_session, "WorkerSession", _FakeSession)

    result = plugin_host.call_plugin(
        "env_ext",
        "describe",
        {},
        host_calls={
            "host.subtitles.v1": lambda *a: {},
            "host.events.v1": lambda *a: {},
        },
        apply_grants=False,
    )
    assert result == {"ok": True}
    assert captured_env["BAZARR_HOST_CALLS"] == json.dumps(
        ["host.events.v1", "host.subtitles.v1"]
    )


@pytest.mark.parametrize(
    "code,expected_status",
    [
        ("invalid", 400),
        ("invalid_request", 400),
        ("invalid_config", 400),
        ("auth_required", 401),
        ("budget_exceeded", 402),
        ("denied", 403),
        ("unauthorized", 403),
        ("forbidden", 403),
        ("not_found", 404),
        ("conflict", 409),
        ("rate_limited", 429),
        ("cancelled", 499),
        ("unavailable", 503),
        ("not_configured", 503),
        ("dependency_unavailable", 503),
        ("timeout", 504),
        ("internal", 502),
        ("unknown_custom_code", 502),
    ],
)
def test_plugin_host_error_status_code_mapping(code, expected_status):
    from provider_hub.plugin_host import PluginHostError, translate_worker_error
    from provider_hub.runtime.errors import RequestFailed

    direct = PluginHostError("boom", code=code)
    assert direct.status_code == expected_status

    translated = translate_worker_error(RequestFailed("boom", code=code))
    assert translated.code == code
    assert translated.status_code == expected_status

    override = PluginHostError("boom", code=code, status_code=418)
    assert override.status_code == 418


def test_api_routes_propagate_plugin_host_error_status_codes(monkeypatch):
    from api import api_bp
    from app.config import settings
    from provider_hub import contributions, host_ops, plugin_host
    from provider_hub.runtime.errors import HostCallError

    monkeypatch.setattr(settings.auth, "apikey", "err-status-key")
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "err-status-secret"
    app.register_blueprint(api_bp)
    client = app.test_client()
    headers = {"X-API-KEY": "err-status-key"}

    monkeypatch.setattr(
        plugin_host,
        "installation",
        lambda pid: {
            "provider_id": pid,
            "kind": "post_processor",
            "state": "active",
            "active_version": "1.0.0",
            "enabled": True,
        },
    )
    monkeypatch.setattr(
        contributions,
        "get_plugin_contributions",
        lambda pid: {
            "subtitle_actions": [
                {"id": "repair", "op": "process", "supports_preview": True}
            ]
        },
    )
    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda pid: (None, {}, {})
    )

    for code, expected in [
        ("unavailable", 503),
        ("not_configured", 503),
        ("rate_limited", 429),
        ("not_found", 404),
        ("invalid_request", 400),
    ]:
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *a, _c=code, **kw: (_ for _ in ()).throw(
                plugin_host.PluginHostError(f"err {_c}", code=_c)
            ),
        )
        resp = client.post(
            "/api/subtitles/plugin-action/preview",
            json={
                "plugin_id": "pp1",
                "action_id": "repair",
                "content": "1\n00:00:00,000 --> 00:00:01,000\nhi\n",
            },
            headers=headers,
        )
        assert resp.status_code == expected
        assert resp.get_json() == {"error": f"err {code}"}

        monkeypatch.setattr(
            plugin_host,
            "save_plugin_settings",
            lambda *a, _c=code, **kw: (_ for _ in ()).throw(
                plugin_host.PluginHostError(f"err {_c}", code=_c)
            ),
        )
        settings_resp = client.post(
            "/api/plugins/pp1/settings",
            json={"config": {}},
            headers=headers,
        )
        assert settings_resp.status_code == expected
        assert settings_resp.get_json()["code"] == code

    monkeypatch.setattr(
        host_ops,
        "resolve_media_target",
        lambda target: (_ for _ in ()).throw(HostCallError("denied", "forbidden")),
    )
    run_resp = client.post(
        "/api/subtitles/plugin-action",
        json={
            "plugin_id": "pp1",
            "action_id": "repair",
            "media_type": "movie",
            "id": 1,
            "language": "en",
        },
        headers=headers,
    )
    assert run_resp.status_code == 403


def test_lifecycle_hooks_wire_to_live_kind_and_service(tmp_path, monkeypatch, caplog):
    from provider_hub import plugin_host, service
    from provider_hub.kinds import get_kind, live as live_mod
    from provider_hub.kinds import register_kind
    from provider_hub.kinds.extension import ExtensionKind

    register_kind(ExtensionKind())
    manifest_v1 = _extension_manifest("hook_ext", "1.0.0")
    manifest_v2 = _extension_manifest("hook_ext", "2.0.0")
    bundle = tmp_path / "bundles" / "hook_ext" / "1.0.0" / ("a" * 40)
    bundle.mkdir(parents=True)
    row = {
        "provider_id": "hook_ext",
        "kind": "extension",
        "name": "Hook Ext",
        "state": "active",
        "active_version": "1.0.0",
        "active_path": str(bundle),
        "python_path": sys.executable,
        "enabled": True,
        "trusted": False,
        "origin": "local",
        "manifest": manifest_v1,
    }
    state_file = write_state(tmp_path / "state.json", installations={"hook_ext": row})
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(state_file))

    resolved = plugin_host.ResolvedWorker(
        plugin_id="hook_ext",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="ext:DemoExt",
        manifest=manifest_v1,
        kind="extension",
    )
    monkeypatch.setattr(
        plugin_host,
        "resolve_worker",
        lambda pid, r=None: (
            resolved
            if pid == "hook_ext" and (r is None or plugin_host.is_live(r))
            else None
        ),
    )
    monkeypatch.setattr(live_mod, "_refresh_contributions", lambda *a, **kw: None)
    monkeypatch.setattr(live_mod, "_emit_settings_update", lambda *a, **kw: None)

    invocations: list[tuple[str, str, dict, object, bool, bool, bool]] = []

    def fake_call(pid, op, params, **kw):
        invocations.append(
            (
                pid,
                op,
                params,
                kw.get("secrets"),
                bool(kw.get("network")),
                bool(kw.get("heavy")),
                bool(kw.get("allow_disabled")),
            )
        )
        return None

    monkeypatch.setattr(plugin_host, "call_plugin", fake_call)

    ext_kind = get_kind("extension")
    ext_kind.on_activated("hook_ext", None, manifest_v1)
    assert invocations[-1] == ("hook_ext", "on_install", {}, None, False, False, False)

    ext_kind.on_activated("hook_ext", manifest_v1, manifest_v2)
    assert invocations[-1] == (
        "hook_ext",
        "on_upgrade",
        {"from_version": "1.0.0"},
        None,
        False,
        False,
        False,
    )

    # Toggle enabled True -> False -> False (no-op) -> True -> True (no-op).
    service.update_provider("hook_ext", enabled=False)
    assert invocations[-1] == ("hook_ext", "on_disable", {}, None, False, False, True)
    count_after_disable = len(invocations)

    service.update_provider("hook_ext", enabled=False)
    assert len(invocations) == count_after_disable

    service.update_provider("hook_ext", enabled=True)
    assert invocations[-1] == ("hook_ext", "on_enable", {}, None, False, False, False)
    count_after_enable = len(invocations)

    service.update_provider("hook_ext", enabled=True)
    assert len(invocations) == count_after_enable

    assert ext_kind.on_removed("hook_ext") is True
    assert invocations[-1] == (
        "hook_ext",
        "on_uninstall",
        {},
        None,
        False,
        False,
        False,
    )

    # Unsupported hook codes are ignored quietly at debug level.
    for code in (
        "unknown_op",
        "not_found",
        "method_not_found",
        "unsupported",
        "not_implemented",
    ):
        monkeypatch.setattr(
            plugin_host,
            "call_plugin",
            lambda *a, _c=code, **kw: (_ for _ in ()).throw(
                plugin_host.PluginHostError("missing", code=_c)
            ),
        )
        with caplog.at_level(logging.WARNING, logger="provider_hub.plugin_host"):
            caplog.clear()
            assert plugin_host.invoke_lifecycle_hook("hook_ext", "on_install") is False
            assert caplog.records == []

    # Unexpected hook failure logs a warning and does not raise.
    monkeypatch.setattr(
        plugin_host,
        "call_plugin",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("hook crashed")),
    )
    with caplog.at_level(logging.WARNING, logger="provider_hub.plugin_host"):
        caplog.clear()
        assert ext_kind.on_removed("hook_ext") is True
        assert any("on_uninstall" in rec.getMessage() for rec in caplog.records)

    # Revoked or blocked rows never run lifecycle hooks (including on_disable).
    called_blocked = []
    monkeypatch.setattr(
        plugin_host, "call_plugin", lambda *a, **kw: called_blocked.append(a)
    )
    assert (
        plugin_host.invoke_lifecycle_hook(
            "hook_ext", "on_disable", row={**row, "revoked": True}
        )
        is False
    )
    assert (
        plugin_host.invoke_lifecycle_hook(
            "hook_ext", "on_disable", row={**row, "blocked": True}
        )
        is False
    )
    assert called_blocked == []


def test_invoke_lifecycle_hook_real_worker_unknown_op_is_non_fatal(
    tmp_path, monkeypatch
):
    from provider_hub import plugin_host
    from provider_hub.kinds import register_kind
    from provider_hub.kinds.extension import ExtensionKind

    register_kind(ExtensionKind())
    code = (
        "import os, json\n"
        "from bazarr_plugin_sdk.extension.v1 import ExtensionPlugin\n"
        "class RealExt(ExtensionPlugin):\n"
        "    def describe(self):\n"
        "        return {'host_calls': json.loads(os.environ.get('BAZARR_HOST_CALLS', '[]'))}\n"
    ).encode("utf-8")
    manifest = service_manifest(
        "real_ext",
        "1.0.0",
        kind="extension",
        kind_api="bazarr.extension.v1",
        entry_module="ext",
        entry_class="RealExt",
        file_payloads={"ext.py": code},
    )
    bundle = tmp_path / "bundles" / "real_ext" / "1.0.0" / ("b" * 40)
    bundle.mkdir(parents=True)
    (bundle / "ext.py").write_bytes(code)
    (bundle / "provider.json").write_text(json.dumps(manifest), encoding="utf-8")
    row = {
        "provider_id": "real_ext",
        "kind": "extension",
        "name": "Real Ext",
        "state": "active",
        "active_version": "1.0.0",
        "active_path": str(bundle),
        "python_path": sys.executable,
        "enabled": True,
        "manifest": manifest,
    }
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE",
        str(write_state(tmp_path / "state.json", installations={"real_ext": row})),
    )
    resolved = plugin_host.ResolvedWorker(
        plugin_id="real_ext",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="ext:RealExt",
        manifest=manifest,
        kind="extension",
    )
    monkeypatch.setattr(plugin_host, "resolve_worker", lambda pid, r=None: resolved)

    desc = plugin_host.call_plugin(
        "real_ext",
        "describe",
        {},
        host_calls={"host.media.v1": lambda *a: {}},
        apply_grants=False,
    )
    assert desc["host_calls"] == ["host.media.v1"]

    # Succeeds on SDK 0.3.0 (default no-op) or cleanly returns False on SDK 0.2.0 (unknown_op).
    outcome = plugin_host.invoke_lifecycle_hook("real_ext", "on_install")
    assert isinstance(outcome, bool)


def test_settings_service_harness_migration_uses_declared_backend_types(monkeypatch):
    from subtitles.tools.translate.runtime import ai_harness
    from subtitles.tools.translate.runtime.settings_service import (
        InstalledPlugin,
        TranslatorSettingsService,
    )

    migrated_calls: list[tuple[int, set[str]]] = []
    monkeypatch.setattr(
        ai_harness,
        "migrate_legacy_harness_connections",
        lambda store, instance_id, declared: (
            migrated_calls.append((instance_id, set(declared))) or 0
        ),
    )

    def make_plugin(plugin_id: str, backend_types: dict):
        manifest = {
            "schema_version": 2,
            "id": plugin_id,
            "name": plugin_id,
            "version": "1.0.0",
            "kind": "translator",
            "kind_api": "bazarr.translator.v1",
            "settings_version": 1,
            "settings": {"fields": [], "backend_types": backend_types},
        }
        return InstalledPlugin(
            plugin_id=plugin_id,
            name=plugin_id,
            version="1.0.0",
            active=True,
            manifest=manifest,
        )

    plugins = {
        "third_party_harness": make_plugin(
            "third_party_harness", {"claude_code": {"fields": []}}
        ),
        "third_party_plain": make_plugin(
            "third_party_plain", {"custom": {"fields": []}}
        ),
    }
    fake_store = SimpleNamespace(
        settings_of=lambda inst: {},
        instance_configured=lambda inst: False,
        list_connections=lambda inst_id: [],
        secret_summary=lambda *a, **kw: {},
        stale_secrets=lambda *a, **kw: set(),
        stale_secret_fields=lambda *a, **kw: set(),
    )
    svc = TranslatorSettingsService(
        fake_store,
        plugin_lookup=plugins.get,
        catalog_engines=lambda: [],
        update_lookup=lambda pid: None,
        legacy=False,
    )
    monkeypatch.setattr(svc, "_secret_view", lambda *a, **kw: {})
    monkeypatch.setattr(svc, "_display_schema", lambda plugin: {})

    inst_harness = SimpleNamespace(
        id=1,
        plugin_id="third_party_harness",
        name="TP Harness",
        enabled=True,
        revision=1,
        awaiting_secrets=False,
        settings_version=1,
        plugin_version="1.0.0",
    )
    inst_plain = SimpleNamespace(
        id=2,
        plugin_id="third_party_plain",
        name="TP Plain",
        enabled=True,
        revision=1,
        awaiting_secrets=False,
        settings_version=1,
        plugin_version="1.0.0",
    )
    svc.instance_view(inst_harness)
    svc.instance_view(inst_plain)
    assert migrated_calls == [(1, {"claude_code"})]


def test_jobs_local_plugin_forwards_replace_flag(tmp_path, monkeypatch):
    from provider_hub import jobs as hub_jobs, service

    pkg = tmp_path / "pkg.zip"
    pkg.write_bytes(b"zip")
    enqueued: list[dict] = []
    monkeypatch.setattr(hub_jobs, "_discard_abandoned_packages", lambda: None)
    monkeypatch.setattr(
        hub_jobs,
        "_enqueue",
        lambda label, func, kwargs: enqueued.append(dict(kwargs)) or "job-1",
    )
    hub_jobs.queue_install_local_plugin(
        pkg, "pkg.zip", consent="sha256:abc", replace=True
    )
    assert enqueued == [
        {
            "package_path": str(pkg),
            "filename": "pkg.zip",
            "allow_non_provider": True,
            "noun": "plugin",
            "consent": "sha256:abc",
            "replace": True,
        }
    ]

    staged_calls: list[dict] = []

    def fake_stage_install_local(
        path,
        *,
        checkpoint=None,
        allow_non_provider=True,
        consent_digest=None,
        replace=False,
    ):
        staged_calls.append(
            {
                "path": path,
                "allow_non_provider": allow_non_provider,
                "consent_digest": consent_digest,
                "replace": replace,
            }
        )
        return {"provider_id": "x"}

    monkeypatch.setattr(service, "stage_install_local", fake_stage_install_local)
    monkeypatch.setattr(hub_jobs, "_finish_progress", lambda *a, **kw: None)
    hub_jobs.install_local_provider(
        str(pkg), "pkg.zip", consent="sha256:abc", allow_non_provider=True, replace=True
    )
    assert staged_calls and staged_calls[0]["replace"] is True
    assert staged_calls[0]["consent_digest"] == "sha256:abc"
