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
    from provider_hub import contributions, host_ops, plugin_host
    from provider_hub.runtime.errors import HostCallError

    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="err-status-key")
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
        True,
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


def _sdk_subtitle_manifest(version: str = "1.0.0") -> dict:
    return {
        "schema_version": 2,
        "id": "demo_sdk_sub",
        "kind": "subtitle_provider",
        "kind_api": "bazarr.subtitle_provider.v1",
        "name": "Demo SDK Sub",
        "version": version,
        "runtime": {"artifact": "python", "process": "worker", "entry": "mod:Sub"},
    }


def _legacy_subtitle_manifest(version: str = "1.0.0") -> dict:
    return {
        "schema_version": 1,
        "api_version": "bazarr.provider-hub.v1",
        "provider_id": "demo_legacy_sub",
        "name": "Demo Legacy Sub",
        "version": version,
    }


def test_subtitle_provider_kind_dispatches_sdk_lifecycle_hooks_only(monkeypatch):
    from provider_hub import plugin_host
    from provider_hub.kinds import subtitle_provider as sp_kind_mod

    kind = sp_kind_mod.SubtitleProviderKind()
    assert kind.defer_on_activated is True

    calls: list[tuple] = []
    activated: list[str] = []
    changed: list[str] = []
    monkeypatch.setattr(
        plugin_host,
        "invoke_lifecycle_hook",
        lambda pid, hook, **kw: calls.append((pid, hook, kw)) or True,
    )
    monkeypatch.setattr(plugin_host, "plugin_activated", activated.append)
    monkeypatch.setattr(plugin_host, "plugin_changed", changed.append)

    sdk_v1 = _sdk_subtitle_manifest("1.0.0")
    sdk_v2 = _sdk_subtitle_manifest("2.0.0")
    sdk_row = {"provider_id": "demo_sdk_sub", "manifest": sdk_v2}
    monkeypatch.setattr(
        plugin_host,
        "installation",
        lambda pid: sdk_row if pid == "demo_sdk_sub" else None,
    )

    kind.on_activated("demo_sdk_sub", None, sdk_v1)
    kind.on_activated("demo_sdk_sub", sdk_v1, sdk_v2)
    kind.on_enabled_changed("demo_sdk_sub", True, row=sdk_row)
    kind.on_enabled_changed("demo_sdk_sub", False, row=sdk_row)
    monkeypatch.setattr(sp_kind_mod, "set_bazarr_provider_enabled", lambda pid, v: True)
    assert kind.on_removed("demo_sdk_sub") is True

    assert calls == [
        ("demo_sdk_sub", "on_install", {}),
        ("demo_sdk_sub", "on_upgrade", {"from_version": "1.0.0"}),
        ("demo_sdk_sub", "on_enable", {"row": sdk_row}),
        ("demo_sdk_sub", "on_disable", {"row": sdk_row}),
        ("demo_sdk_sub", "on_uninstall", {}),
    ]
    assert activated == ["demo_sdk_sub", "demo_sdk_sub"]
    assert changed == ["demo_sdk_sub"]

    # Failed disable during removal does not fire on_uninstall.
    calls.clear()
    monkeypatch.setattr(
        sp_kind_mod, "set_bazarr_provider_enabled", lambda pid, v: False
    )
    assert kind.on_removed("demo_sdk_sub") is False
    assert calls == []

    # Legacy schema-1 providers never trigger SDK lifecycle hooks.
    legacy_row = {
        "provider_id": "demo_legacy_sub",
        "manifest": _legacy_subtitle_manifest(),
    }
    monkeypatch.setattr(
        plugin_host,
        "installation",
        lambda pid: legacy_row if pid == "demo_legacy_sub" else None,
    )
    monkeypatch.setattr(sp_kind_mod, "set_bazarr_provider_enabled", lambda pid, v: True)
    kind.on_activated("demo_legacy_sub", None, legacy_row["manifest"])
    kind.on_enabled_changed("demo_legacy_sub", False, row=legacy_row)
    assert kind.on_removed("demo_legacy_sub") is True
    assert calls == []


def test_invoke_lifecycle_hook_allows_on_uninstall_when_disabled(tmp_path, monkeypatch):
    from provider_hub import plugin_host

    base_row = {
        "provider_id": "demo_ext",
        "kind": "extension",
        "state": "active",
        "active_version": "1.0.0",
        "enabled": False,
        "manifest": {"name": "Demo Ext"},
    }
    resolved = plugin_host.ResolvedWorker(
        plugin_id="demo_ext",
        interpreter=tmp_path / "py",
        bundle=tmp_path,
        entry="mod:Ext",
        manifest={"name": "Demo Ext"},
        kind="extension",
    )
    monkeypatch.setattr(plugin_host, "installation", lambda pid: base_row)
    monkeypatch.setattr(
        plugin_host,
        "resolve_worker",
        lambda pid, row=None: resolved if row and row.get("enabled") else None,
    )
    recorded: list[dict] = []

    def fake_call(pid, op, params, **kw):
        recorded.append({"pid": pid, "op": op, "params": params, **kw})
        return None

    monkeypatch.setattr(plugin_host, "call_plugin", fake_call)

    assert plugin_host.invoke_lifecycle_hook("demo_ext", "on_install") is False
    assert plugin_host.invoke_lifecycle_hook("demo_ext", "on_uninstall") is True
    assert recorded == [
        {
            "pid": "demo_ext",
            "op": "on_uninstall",
            "params": {},
            "secrets": None,
            "timeout": plugin_host.LIFECYCLE_HOOK_TIMEOUT,
            "heavy": False,
            "network": False,
            "apply_grants": False,
            "allow_disabled": True,
        }
    ]

    for bad_flag in ({"revoked": True}, {"blocked": True}, {"state": "staged"}):
        assert (
            plugin_host.invoke_lifecycle_hook(
                "demo_ext", "on_uninstall", row={**base_row, **bad_flag}
            )
            is False
        )


def test_settings_endpoint_supports_panel_only_and_distinct_no_settings_code(
    monkeypatch,
):
    from flask import Flask
    from flask_restx import Api

    from api.plugins import plugins as plugins_api
    from provider_hub import plugin_host

    panel_row = {
        "provider_id": "panel_only",
        "kind": "extension",
        "state": "active",
        "active_version": "1.0.0",
        "enabled": True,
        "trusted": False,
        "manifest": {
            "name": "Panel Only",
            "ui": {
                "entry": "ui/index.html",
                "settings_panel": {"label": "Custom Panel", "full_bleed": True},
            },
            "files": {"ui/index.html": "a" * 64},
        },
    }
    plain_row = {
        "provider_id": "no_ui",
        "kind": "extension",
        "state": "active",
        "active_version": "1.0.0",
        "enabled": True,
        "manifest": {"name": "No UI"},
    }
    rows = {"panel_only": panel_row, "no_ui": plain_row}
    monkeypatch.setattr(plugin_host, "load_installations", lambda: dict(rows))
    monkeypatch.setattr(plugin_host, "is_live", lambda r: r in rows.values())
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")

    app = Flask(__name__)
    api = Api(app, prefix="/api")
    api.add_namespace(plugins_api.api_ns_plugins, path="/")
    client = app.test_client()
    headers = {"X-API-KEY": "test-key"}

    resp_panel = client.get("/api/plugins/panel_only/settings", headers=headers)
    assert resp_panel.status_code == 200
    payload = resp_panel.get_json()["data"]
    assert payload["settings_page"] is None
    assert payload["ui_settings_panel"] == {
        "url": "/api/plugins/panel_only/ui/index.html",
        "label": "Custom Panel",
        "full_bleed": True,
    }
    assert payload["available"] is True

    pages = plugin_host.list_settings_pages()
    assert [p["plugin_id"] for p in pages] == ["panel_only"]
    assert pages[0]["title"] == "Custom Panel"

    resp_plain = client.get("/api/plugins/no_ui/settings", headers=headers)
    assert resp_plain.status_code == 404
    assert resp_plain.get_json()["code"] == "no_settings_page"

    resp_missing = client.get("/api/plugins/missing_plugin/settings", headers=headers)
    assert resp_missing.status_code == 404
    assert resp_missing.get_json()["code"] == "not_found"


def test_normalize_sdk_candidate_preserves_forced_and_hi_flags():
    from provider_hub.protocol import candidate_from_worker
    from provider_hub.registry import _normalize_sdk_candidate

    norm_str = _normalize_sdk_candidate({"id": "c1", "language": "en", "forced": True})
    assert norm_str["language"]["forced"] is True
    sub = candidate_from_worker("demo", norm_str)
    assert sub.language.forced is True
    assert sub._reported_forced is True

    norm_hi = _normalize_sdk_candidate({"id": "c2", "language": "en", "hi": True})
    assert norm_hi["language"]["hi"] is True
    assert norm_hi["hearing_impaired"] is True
    sub_hi = candidate_from_worker("demo", norm_hi)
    assert sub_hi.language.hi is True
    assert sub_hi.hearing_impaired is True
    assert sub_hi._reported_hearing_impaired is True

    raw_lang = {"alpha3": "eng", "forced": False}
    norm_dict = _normalize_sdk_candidate(
        {"id": "c3", "language": raw_lang, "forced": True, "hearing_impaired": True}
    )
    assert raw_lang == {"alpha3": "eng", "forced": False}
    assert norm_dict["language"]["forced"] is True
    assert norm_dict["language"]["hi"] is True

    keep_dict = _normalize_sdk_candidate(
        {"id": "c4", "language": {"alpha3": "eng", "forced": True}, "forced": False}
    )
    assert keep_dict["language"]["forced"] is True


def test_sdk_hub_proxy_forwards_cancel_check_and_job_id(monkeypatch):
    import threading

    from subliminal_patch.core import ProviderCallInterruptedError

    from provider_hub import plugin_host
    from provider_hub.capabilities import host_search_context
    from provider_hub.registry import SdkHubProxyProvider

    class DemoProxy(SdkHubProxyProvider):
        provider_name = "demo_sdk"
        manifest = SimpleNamespace(raw={"permissions": []}, secret_fields=())

    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda pid: (None, {}, {})
    )
    captured: dict = {}

    def fake_call(pid, op, params, **kw):
        captured.update(kw)
        if kw["cancel_check"]():
            raise plugin_host.PluginHostError(
                "cancelled", code="cancelled", status_code=499
            )
        return {"candidates": []}

    monkeypatch.setattr(plugin_host, "call_plugin", fake_call)

    cancel_ev = threading.Event()
    proxy = DemoProxy()
    with host_search_context(job_id=77, cancel_event=cancel_ev):
        assert proxy._call_sdk("search", {}) == {"candidates": []}
        assert captured["job_id"] == 77
        assert callable(captured["cancel_check"])
        assert captured["cancel_check"]() is False
        cancel_ev.set()
        with pytest.raises(ProviderCallInterruptedError):
            proxy._call_sdk("search", {})

    proxy._stopping = True
    assert captured["cancel_check"]() is True


def test_profile_plugin_options_validation_and_generic_actions(monkeypatch, tmp_path):
    from flask import Flask
    from flask_restx import Api

    from api.subtitles import plugin_actions as pa_mod
    from app.database import _parse_profile_plugin_options
    from provider_hub import contributions, host_ops, plugin_host
    from provider_hub.runtime import pool as rt_pool, session as rt_session
    from subtitles.language_profiles import (
        ProfilePluginOptionError,
        get_profile_plugin_options,
        validate_profile_plugin_options,
    )

    assert validate_profile_plugin_options(None) == {}
    assert validate_profile_plugin_options({}) == {}
    assert validate_profile_plugin_options(
        {
            "primary_slot": "  opt_a  ",
            "ns.sub-slot": "plugin_x:opt-1.2",
            "cleared_none": None,
            "cleared_blank": "   ",
        }
    ) == {"primary_slot": "opt_a", "ns.sub-slot": "plugin_x:opt-1.2"}

    for bad in (
        "not-a-dict",
        ["a"],
        {"BadSlot": "ok"},
        {"1slot": "ok"},
        {"ok_slot": 123},
        {"ok_slot": "bad/value"},
        {"ok_slot": "a:b:c"},
    ):
        with pytest.raises(ProfilePluginOptionError):
            validate_profile_plugin_options(bad)

    assert get_profile_plugin_options({"plugin_options": {"slot_a": "opt_1"}}) == {
        "slot_a": "opt_1"
    }
    assert get_profile_plugin_options(
        SimpleNamespace(plugin_options='{"slot_a": "opt_2"}')
    ) == {"slot_a": "opt_2"}
    assert get_profile_plugin_options(SimpleNamespace(plugin_options="{bad")) == {}
    assert _parse_profile_plugin_options(None) == {}
    assert _parse_profile_plugin_options('{"slot_a": "opt_1", "bad": 5}') == {
        "slot_a": "opt_1"
    }

    # Generic plugin-actions endpoint uses option_slots and action_id/option_id.
    contribs = {
        "runner": {
            "subtitle_actions": [],
            "media_actions": [{"id": "act_one", "label": "Act One", "op": "run"}],
            "selectable_options": {
                "slot_a": [{"plugin_id": "runner", "id": "opt_only", "label": "Opt"}]
            },
        }
    }
    monkeypatch.setattr(contributions, "all_contributions", lambda: contribs)
    monkeypatch.setattr(
        contributions,
        "get_plugin_contributions",
        lambda pid: contribs.get(pid, contributions.empty_contributions()),
    )
    monkeypatch.setattr(
        contributions,
        "option_slot_metadata",
        lambda: {
            "slot_a": {"label": "Slot A", "description": "", "has_consumer": True}
        },
    )
    monkeypatch.setattr(plugin_host, "installation", lambda pid: {"state": "active"})
    monkeypatch.setattr(
        pa_mod, "is_installation_active_and_enabled", lambda pid, row: True
    )
    monkeypatch.setattr(
        host_ops,
        "resolve_media_target",
        lambda target: SimpleNamespace(
            media_type="movie", item_id=10, arr_instance_id=1, title="Test"
        ),
    )
    queued: list[dict] = []
    monkeypatch.setattr(
        pa_mod.jobs_queue,
        "feed_jobs_pending_queue",
        lambda **kw: queued.append(kw) or 99,
    )
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")

    app = Flask(__name__)
    api = Api(app, prefix="/api")
    api.add_namespace(pa_mod.api_ns_plugin_actions, path="/")
    client = app.test_client()
    headers = {"X-API-KEY": "test-key"}

    listed = client.get("/api/subtitles/plugin-actions", headers=headers).get_json()
    assert "has_workflow_provider" not in listed
    assert listed["option_slots"] == {
        "slot_a": {"label": "Slot A", "description": "", "has_consumer": True}
    }

    r_action = client.post(
        "/api/subtitles/plugin-action",
        headers=headers,
        json={
            "plugin_id": "runner",
            "action_id": "act_one",
            "media_type": "movie",
            "id": 10,
        },
    )
    assert r_action.status_code == 202
    req_payload = queued[-1]["kwargs"]["request_payload"]
    assert req_payload["action_id"] == "act_one"
    assert "workflow_id" not in req_payload
    assert "option_id" not in req_payload

    r_opt = client.post(
        "/api/subtitles/plugin-action",
        headers=headers,
        json={
            "plugin_id": "runner",
            "option_id": "opt_only",
            "media_type": "movie",
            "id": 10,
        },
    )
    assert r_opt.status_code == 202
    assert queued[-1]["kwargs"]["request_payload"]["action_id"] == "opt_only"
    assert queued[-1]["kwargs"]["request_payload"]["option_id"] == "opt_only"

    r_bad = client.post(
        "/api/subtitles/plugin-action",
        headers=headers,
        json={
            "plugin_id": "runner",
            "action_id": "missing",
            "option_id": "opt_only",
            "media_type": "movie",
            "id": 10,
        },
    )
    assert r_bad.status_code == 404

    # call_plugin strips secrets using SDK kind specs even when manifest omits kind_api.
    submitted: dict = {}

    class FakeHandle:
        def wait(self, timeout=None):
            return SimpleNamespace(result={"ok": True}, data=b"")

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

        def submit(self, op, params, timeout=None, secrets=None, on_progress=None):
            submitted["secrets"] = secrets
            return FakeHandle()

        def close(self):
            pass

    resolved = plugin_host.ResolvedWorker(
        plugin_id="p_no_api",
        interpreter=tmp_path / "py",
        bundle=tmp_path,
        entry="m:C",
        manifest={},
        kind="workflow",
    )
    monkeypatch.setattr(plugin_host, "require_worker", lambda pid: resolved)
    monkeypatch.setattr(
        plugin_host, "plugin_dirs", lambda pid: (tmp_path / "run", tmp_path / "data")
    )
    monkeypatch.setattr(plugin_host, "call_ports", lambda **kw: ())
    monkeypatch.setattr(
        plugin_host, "get_kind", lambda k: (_ for _ in ()).throw(KeyError(k))
    )
    monkeypatch.setattr(rt_pool, "launcher_spawn", lambda fn, **kw: fn)
    monkeypatch.setattr(rt_session, "WorkerSession", FakeSession)
    plugin_host.call_plugin(
        "p_no_api",
        "run",
        {"request": {}},
        secrets={"token": "secret"},
        apply_grants=False,
    )
    assert submitted["secrets"] is None


def test_patch_and_batch_plugin_actions_use_generic_action_and_option_id(monkeypatch):
    from api.subtitles import subtitles as sub_api
    from app.jobs_queue import JobFailed, jobs_queue
    from provider_hub import contributions, host_ops, plugin_host
    from provider_hub import traits as hub_traits
    from subtitles import mass_operations

    contribs = {
        "runner": {
            "subtitle_actions": [
                {"id": "clean_sub", "label": "Clean", "op": "process"}
            ],
            "media_actions": [{"id": "run_task", "label": "Run", "op": "run"}],
            "selectable_options": {
                "slot_a": [{"plugin_id": "runner", "id": "opt_x", "label": "Opt X"}]
            },
        }
    }
    monkeypatch.setattr(
        contributions,
        "get_plugin_contributions",
        lambda pid: contribs.get(pid, contributions.empty_contributions()),
    )
    monkeypatch.setattr(plugin_host, "installation", lambda pid: {"state": "active"})
    monkeypatch.setattr(
        hub_traits, "is_installation_active_and_enabled", lambda pid, row: True
    )
    queued: list[dict] = []
    monkeypatch.setattr(
        jobs_queue,
        "feed_jobs_pending_queue",
        lambda **kw: queued.append(kw) or 12,
    )
    monkeypatch.setattr(jobs_queue, "update_job_progress", lambda **kw: True)
    monkeypatch.setattr(jobs_queue, "raise_if_cancelled", lambda job_id: None)

    _body, status = sub_api._queue_patch_plugin_action(
        args={"plugin_id": "runner", "option_id": "opt_x"},
        action="plugin_action",
        media_type="movie",
        media_id=5,
        arr_instance_id=1,
        subtitles_path=None,
        language="en",
        hi=False,
        forced=False,
    )
    assert status == 202
    req = queued[-1]["kwargs"]["request_payload"]
    assert req["action_id"] == "opt_x"
    assert req["option_id"] == "opt_x"
    assert "workflow_id" not in req

    _err, bad_status = sub_api._queue_patch_plugin_action(
        args={"plugin_id": "runner", "action_id": "unknown", "option_id": "opt_x"},
        action="plugin_action",
        media_type="movie",
        media_id=5,
        arr_instance_id=1,
        subtitles_path=None,
        language="en",
        hi=False,
        forced=False,
    )
    assert bad_status == 404

    ran: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        host_ops,
        "run_queued_plugin_job",
        lambda pid, op, body, **kw: ran.append((pid, op, dict(body))),
    )
    summary = mass_operations.mass_batch_operation(
        items=[{"type": "movie", "radarrId": 5, "arr_instance_id": 1}],
        action="plugin_action",
        options={"plugin_id": "runner", "action_id": "run_task", "option_id": "opt_x"},
        job_id=7,
    )
    assert summary == {"queued": 1, "skipped": 0, "errors": []}
    assert ran[0][0] == "runner" and ran[0][1] == "run"
    assert ran[0][2]["action_id"] == "run_task"
    assert ran[0][2]["option_id"] == "opt_x"
    assert "workflow_id" not in ran[0][2]

    with pytest.raises(JobFailed):
        mass_operations.mass_batch_operation(
            items=[{"type": "movie", "radarrId": 5, "arr_instance_id": 1}],
            action="plugin_action",
            options={
                "plugin_id": "runner",
                "action_id": "bogus",
                "option_id": "opt_x",
            },
            job_id=8,
        )


def test_settings_api_validates_profile_plugin_options_per_slot(monkeypatch, tmp_path):
    import sqlalchemy as sa
    from flask import Flask
    from flask_restx import Api
    from sqlalchemy import insert, select

    from api.system import settings as settings_api
    from app import database as db_module
    from app.database import TableLanguagesProfiles
    from provider_hub import contributions

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'settings_opts.db'}")
    TableLanguagesProfiles.__table__.create(engine)
    conn = engine.connect()
    try:
        conn.execute(
            insert(TableLanguagesProfiles).values(
                profileId=1,
                name="Default",
                items="[]",
                cutoff=None,
                plugin_options=json.dumps({"slot_keep": "orphan_val", "slot_a": "a1"}),
            )
        )
        conn.commit()
        monkeypatch.setattr(settings_api, "database", conn)
        monkeypatch.setattr(db_module, "database", conn)
        monkeypatch.setattr(settings_api, "save_settings", lambda *a, **kw: None)
        monkeypatch.setattr(settings_api, "_after_settings_rows", lambda *a, **kw: True)
        monkeypatch.setattr(settings_api, "clear_failed_translations", lambda: None)
        monkeypatch.setattr(
            settings_api,
            "update_profile_id_list",
            SimpleNamespace(invalidate=lambda: None),
        )
        from auth_test_helpers import seed_bootstrap_admin

        seed_bootstrap_admin(None, monkeypatch, api_key="test-key")

        checked: list[tuple[str, str]] = []

        def fake_resolve(slot, value):
            checked.append((slot, value))
            if value == "bad_opt":
                return ("invalid", "Unknown option")
            return ("ok", "")

        monkeypatch.setattr(contributions, "resolve_selectable_option", fake_resolve)

        app = Flask(__name__)
        api = Api(app, prefix="/api")
        api.add_namespace(settings_api.api_ns_system_settings, path="/")
        client = app.test_client()
        headers = {"X-API-KEY": "test-key"}

        def base_profile(plugin_options):
            return {
                "profileId": 1,
                "name": "Default",
                "items": [],
                "cutoff": None,
                "mustContain": [],
                "mustNotContain": [],
                "originalFormat": False,
                "tag": None,
                "plugin_options": plugin_options,
            }

        # Non-dict plugin_options fails with 400.
        r_bad_type = client.post(
            "/api/system/settings",
            headers=headers,
            data={"languages-profiles": json.dumps([base_profile("nope")])},
        )
        assert r_bad_type.status_code == 400

        # Changed slot failing resolution returns 400; unchanged orphan slot is not checked.
        checked.clear()
        r_bad_opt = client.post(
            "/api/system/settings",
            headers=headers,
            data={
                "languages-profiles": json.dumps(
                    [base_profile({"slot_keep": "orphan_val", "slot_a": "bad_opt"})]
                )
            },
        )
        assert r_bad_opt.status_code == 400
        assert checked == [("slot_a", "bad_opt")]

        # Valid change + cleared slot succeeds and skips resolution for unchanged/null entries.
        checked.clear()
        r_ok = client.post(
            "/api/system/settings",
            headers=headers,
            data={
                "languages-profiles": json.dumps(
                    [
                        base_profile(
                            {
                                "slot_keep": "orphan_val",
                                "slot_a": None,
                                "slot_b": "b2",
                            }
                        )
                    ]
                )
            },
        )
        assert r_ok.status_code in (200, 204)
        assert checked == [("slot_b", "b2")]
        stored = conn.execute(
            select(TableLanguagesProfiles.plugin_options).where(
                TableLanguagesProfiles.profileId == 1
            )
        ).scalar()
        assert json.loads(stored) == {"slot_b": "b2", "slot_keep": "orphan_val"}

        # Omitting plugin_options on update preserves the saved options without resolving.
        checked.clear()
        omitted = base_profile({})
        omitted.pop("plugin_options")
        r_omit = client.post(
            "/api/system/settings",
            headers=headers,
            data={"languages-profiles": json.dumps([omitted])},
        )
        assert r_omit.status_code in (200, 204)
        assert checked == []
        stored_kept = conn.execute(
            select(TableLanguagesProfiles.plugin_options).where(
                TableLanguagesProfiles.profileId == 1
            )
        ).scalar()
        assert json.loads(stored_kept) == {"slot_b": "b2", "slot_keep": "orphan_val"}

        # Explicitly passing {} clears stored options to NULL.
        checked.clear()
        r_empty = client.post(
            "/api/system/settings",
            headers=headers,
            data={"languages-profiles": json.dumps([base_profile({})])},
        )
        assert r_empty.status_code in (200, 204)
        assert checked == []
        assert (
            conn.execute(
                select(TableLanguagesProfiles.plugin_options).where(
                    TableLanguagesProfiles.profileId == 1
                )
            ).scalar()
            is None
        )

        # Re-populate, then clear via None values in dict.
        conn.execute(
            sa.update(TableLanguagesProfiles)
            .values(plugin_options=json.dumps({"slot_b": "b2"}))
            .where(TableLanguagesProfiles.profileId == 1)
        )
        conn.commit()
        checked.clear()
        r_clear = client.post(
            "/api/system/settings",
            headers=headers,
            data={
                "languages-profiles": json.dumps(
                    [base_profile({"slot_keep": None, "slot_b": "  "})]
                )
            },
        )
        assert r_clear.status_code in (200, 204)
        assert checked == []
        stored_cleared = conn.execute(
            select(TableLanguagesProfiles.plugin_options).where(
                TableLanguagesProfiles.profileId == 1
            )
        ).scalar()
        assert stored_cleared is None

        # Re-populate, then clear via explicit plugin_options: None.
        conn.execute(
            sa.update(TableLanguagesProfiles)
            .values(plugin_options=json.dumps({"slot_b": "b2"}))
            .where(TableLanguagesProfiles.profileId == 1)
        )
        conn.commit()
        r_null = client.post(
            "/api/system/settings",
            headers=headers,
            data={"languages-profiles": json.dumps([base_profile(None)])},
        )
        assert r_null.status_code in (200, 204)
        assert (
            conn.execute(
                select(TableLanguagesProfiles.plugin_options).where(
                    TableLanguagesProfiles.profileId == 1
                )
            ).scalar()
            is None
        )
    finally:
        conn.close()
        engine.dispose()


def test_reserved_prototype_option_slots_are_rejected_and_stripped():
    from subtitles.language_profiles import (
        ProfilePluginOptionError,
        get_profile_plugin_options,
        validate_profile_plugin_options,
    )

    for reserved in ("constructor", "__proto__", "prototype"):
        with pytest.raises(ProfilePluginOptionError):
            validate_profile_plugin_options({reserved: "opt_a"})
        assert get_profile_plugin_options(
            {"plugin_options": {reserved: "opt_a", "valid_slot": "opt_b"}}
        ) == {"valid_slot": "opt_b"}
        assert get_profile_plugin_options(
            SimpleNamespace(
                plugin_options=json.dumps({reserved: "opt_a", "valid_slot": "opt_b"})
            )
        ) == {"valid_slot": "opt_b"}


def test_provider_proxies_block_subtitle_writes_without_search_context(monkeypatch):
    from subzero.language import Language

    from provider_hub import capabilities, host_ops, plugin_host
    from provider_hub.registry import HubProxyProvider, SdkHubProxyProvider

    assert capabilities.current_search_context() is None
    assert host_ops.subtitle_writes_blocked() is False

    observed: list[tuple[str, bool]] = []

    class FakeWorker:
        def request(self, op, request, timeout=None, **options):
            observed.append((f"legacy:{op}", host_ops.subtitle_writes_blocked()))
            if op == "search":
                return SimpleNamespace(payload={"candidates": []}, events=[])
            return SimpleNamespace(
                payload={"empty": True},
                events=[],
            )

    class LegacyProxy(HubProxyProvider):
        provider_name = "legacy_ro"
        manifest = SimpleNamespace(
            schema_version=1,
            source_repo="LavX/bazarr_catalog",
            raw={},
            bundle_sha256="a" * 64,
        )

    class SdkProxy(SdkHubProxyProvider):
        provider_name = "sdk_ro"
        manifest = SimpleNamespace(raw={"permissions": []}, secret_fields=())

    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda pid: (None, {}, {})
    )
    monkeypatch.setattr(
        plugin_host,
        "call_plugin",
        lambda pid, op, params, **kw: (
            observed.append((f"sdk:{op}", host_ops.subtitle_writes_blocked()))
            or ({"candidates": []} if op == "search" else {"empty": True})
        ),
    )

    video = SimpleNamespace(name="/tmp/movie.mkv", original_path="/tmp/movie.mkv")
    subtitle = SimpleNamespace(
        worker_id="1",
        source_provider="demo",
        provider_payload={},
        language=Language("eng"),
        content=None,
    )

    legacy = LegacyProxy(worker_client=FakeWorker())
    legacy.list_subtitles(video, {Language("eng")})
    legacy.download_subtitle(subtitle)

    sdk = SdkProxy()
    sdk.list_subtitles(video, {Language("eng")})
    sdk.download_subtitle(subtitle)
    sdk._call_sdk("search", {})

    assert observed == [
        ("legacy:search", True),
        ("legacy:download", True),
        ("sdk:search", True),
        ("sdk:download", True),
        ("sdk:search", True),
    ]
    assert host_ops.subtitle_writes_blocked() is False


def test_rollback_consent_requires_consent_when_provider_regains_ui_panel():
    from plugin_platform_helpers import provider_manifest_v2

    from provider_hub import service

    ui_files = {"ui/index.html": "c" * 64}
    v1_with_panel = provider_manifest_v2(
        "panelsub",
        "1.0.0",
        files=ui_files,
        ui={"entry": "ui/index.html", "settings_panel": {"label": "Panel"}},
    )
    v2_no_panel = provider_manifest_v2("panelsub", "2.0.0", files=ui_files)
    row = {
        "provider_id": "panelsub",
        "kind": "subtitle_provider",
        "name": "Panel Sub",
        "active_version": "2.0.0",
        "state": "active",
        "manifest": v2_no_panel,
    }
    target_with_panel = SimpleNamespace(version="1.0.0", manifest=v1_with_panel)
    delta = service.rollback_consent(
        "panelsub",
        _state={"installations": {"panelsub": row}},
        _row=row,
        _target=target_with_panel,
        _provider_plan={"changed": {}},
    )
    assert delta is not None
    assert delta["needs_consent"] is True
    assert delta["added"]["ui_panels"] == ["settings_panel"]

    target_plain = SimpleNamespace(
        version="1.5.0",
        manifest=provider_manifest_v2("panelsub", "1.5.0", files=ui_files),
    )
    assert (
        service.rollback_consent(
            "panelsub",
            _state={"installations": {"panelsub": row}},
            _row=row,
            _target=target_plain,
            _provider_plan={"changed": {}},
        )
        is None
    )


def test_update_provider_fires_hooks_on_effective_enabled_transitions(
    tmp_path, monkeypatch
):
    from provider_hub import plugin_host, service
    from provider_hub.kinds import subtitle_provider as sp_kind_mod

    sdk_manifest = _sdk_subtitle_manifest("1.0.0")
    row = {
        "provider_id": "demo_sdk_sub",
        "kind": "subtitle_provider",
        "name": "Demo SDK Sub",
        "state": "active",
        "active_version": "1.0.0",
        "enabled": True,  # stale stored shadow while absent from enabled_providers
        "manifest": sdk_manifest,
    }
    state_file = write_state(
        tmp_path / "state.json", installations={"demo_sdk_sub": row}
    )
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(state_file))

    enabled_set: set[str] = set()
    monkeypatch.setattr(
        sp_kind_mod, "bazarr_enabled_providers", lambda: sorted(enabled_set)
    )
    monkeypatch.setattr(
        sp_kind_mod,
        "set_bazarr_provider_enabled",
        lambda pid, on: (
            (enabled_set.add(pid) if on else enabled_set.discard(pid)) or True
        ),
    )
    monkeypatch.setattr(service, "_stop_serving", lambda *a, **kw: None)
    hooks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        plugin_host,
        "invoke_lifecycle_hook",
        lambda pid, hook, **kw: hooks.append((pid, hook)) or True,
    )

    # Stale enabled=True, actually absent: disabling is a no-op; enabling fires on_enable.
    service.update_provider("demo_sdk_sub", enabled=False)
    assert hooks == []
    service.update_provider("demo_sdk_sub", enabled=True)
    assert hooks == [("demo_sdk_sub", "on_enable")]
    service.update_provider("demo_sdk_sub", enabled=True)
    assert hooks == [("demo_sdk_sub", "on_enable")]
    service.update_provider("demo_sdk_sub", enabled=False)
    assert hooks == [("demo_sdk_sub", "on_enable"), ("demo_sdk_sub", "on_disable")]

    # Reset to stale enabled=True while absent and call enabled=True directly.
    hooks.clear()
    write_state(state_file, installations={"demo_sdk_sub": {**row, "enabled": True}})
    enabled_set.clear()
    service.update_provider("demo_sdk_sub", enabled=True)
    assert hooks == [("demo_sdk_sub", "on_enable")]

    # Stale enabled=False while actually present: enabling is a no-op; disabling fires on_disable.
    hooks.clear()
    write_state(state_file, installations={"demo_sdk_sub": {**row, "enabled": False}})
    enabled_set.add("demo_sdk_sub")
    service.update_provider("demo_sdk_sub", enabled=True)
    assert hooks == []
    service.update_provider("demo_sdk_sub", enabled=False)
    assert hooks == [("demo_sdk_sub", "on_disable")]
