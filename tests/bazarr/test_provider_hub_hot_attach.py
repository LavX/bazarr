# coding=utf-8
"""Tests for live hot-attach (ATTACH_LIVE) across all Plugin Hub kinds."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

import provider_hub_state_engines as engines
from plugin_platform_helpers import (
    provider_manifest_v2,
    service_manifest,
    verified_official_source,
)
from test_provider_hub_detach import FakeWorker, _provider_class

hub_engine = engines.hub_engine
hub_store = engines.hub_store


def _prepare_provider_bundle(
    hub_root, plugin_id: str, manifest: dict, code: bytes, filename: str = "provider.py"
):
    bundle_dir = (
        hub_root
        / "bundles"
        / plugin_id
        / manifest["version"]
        / manifest["source"]["commit"]
    )
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / filename).write_bytes(code)
    env_dir = hub_root / "envs" / plugin_id / manifest["version"] / "test"
    py = env_dir / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("", encoding="utf-8")
    return bundle_dir, env_dir, py


class _MinimalPool:
    """Minimal stand-in matching the SubliminalProviderPool detach surface."""

    def __init__(self, cached_instances):
        self.providers = dict(cached_instances)
        self.provider_configs = {}

    def detach_provider(self, provider_id: str, predicate=None):
        cached = self.providers.get(provider_id)
        if cached is None:
            return None
        if predicate is not None and not predicate(cached):
            return None
        return self.providers.pop(provider_id)

    def forget_provider_config(self, provider_id: str, config, **_kwargs):
        self.provider_configs[provider_id] = config

    def retire_built_in(self, provider_id: str):
        return None


def test_subtitle_provider_live_install_update_and_release_key_filtering(
    tmp_path, monkeypatch
):
    from compat import service as compat_service
    from provider_hub import detach, registry, service
    from provider_hub.state import load_state, save_state
    from subliminal_patch.extensions import provider_registry

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "provider_hub" / "state.json")
    )
    hub_root = service.provider_hub_dir()
    save_state({"installations": {}, "jobs": []})

    v1 = provider_manifest_v2(
        "livehub",
        "1.0.0",
        file_payloads={"provider.py": b"class LiveHubV1: pass\n"},
        source={"type": "github", "repo": "o/r", "ref": "main", "commit": "a" * 40},
    )
    v2 = provider_manifest_v2(
        "livehub",
        "1.1.0",
        file_payloads={"provider.py": b"class LiveHubV2: pass\n"},
        source={"type": "github", "repo": "o/r", "ref": "main", "commit": "b" * 40},
    )
    b1, e1, _ = _prepare_provider_bundle(
        hub_root, "livehub", v1, b"class LiveHubV1: pass\n"
    )
    b2, e2, _ = _prepare_provider_bundle(
        hub_root, "livehub", v2, b"class LiveHubV2: pass\n"
    )

    class FakeEnv:
        def __init__(self, root):
            self.root = root

        def install(self, validated, timeout=None):
            return e1 if validated.version == "1.0.0" else e2

    monkeypatch.setattr(
        service,
        "_fetch_bundle",
        lambda manifest, deadline=None: b1 if manifest.version == "1.0.0" else b2,
    )
    monkeypatch.setattr(service, "PluginEnvironment", FakeEnv)
    monkeypatch.setattr(service, "_smoke_validate_worker", lambda *a, **kw: None)
    monkeypatch.setattr(
        "provider_hub.kinds.subtitle_provider.set_bazarr_provider_enabled",
        lambda *a: True,
    )
    monkeypatch.setattr(
        "provider_hub.kinds.subtitle_provider.bazarr_enabled_providers",
        lambda: ["livehub"],
    )

    compat_resets = []
    monkeypatch.setattr(
        compat_service, "reset_compat_pool", lambda: compat_resets.append(True)
    )

    pools: list[_MinimalPool] = []
    monkeypatch.setattr(
        "subliminal_patch.core.live_provider_pools", lambda: list(pools)
    )

    try:
        installed = service.stage_install(v1)
        assert installed["state"] == "active"
        assert installed["active_version"] == "1.0.0"
        assert installed["pending_restart"] is False
        assert installed["needs_restart"] is False
        assert len(compat_resets) == 1

        cls_v1 = provider_registry["livehub"]
        assert cls_v1 is not None and issubclass(cls_v1, registry.HubProxyProvider)
        assert cls_v1.release_key == v1["bundle_sha256"]

        # Simulate an active in-flight search holding a v1 proxy instance in a live search pool.
        gate, started = threading.Event(), threading.Event()
        worker_v1 = FakeWorker()
        proxy_cls_v1 = _provider_class("livehub", worker_v1, gate=gate, started=started)
        proxy_cls_v1.release_key = v1["bundle_sha256"]
        old_instance = proxy_cls_v1()
        pool = _MinimalPool({"livehub": old_instance})
        pools.append(pool)

        call_done = threading.Event()

        def run_search():
            old_instance.list_subtitles(None, set())
            call_done.set()

        search_thread = threading.Thread(target=run_search, daemon=True)
        search_thread.start()
        assert started.wait(timeout=5)

        updated = service.stage_install(v2)
        assert updated["state"] == "active"
        assert updated["active_version"] == "1.1.0"
        assert updated["pending_restart"] is False
        assert updated["needs_restart"] is False
        assert len(compat_resets) == 3  # once in on_attached_live, once in detach

        cls_v2 = provider_registry["livehub"]
        assert cls_v2 is not None and cls_v2 is not cls_v1
        assert cls_v2.release_key == v2["bundle_sha256"]

        # Old proxy was popped from the pool, and a brand-new v2 proxy placed in the pool is NOT retired by v1 release_key.
        assert "livehub" not in pool.providers
        fresh_v2 = _provider_class("livehub", FakeWorker())
        fresh_v2.release_key = v2["bundle_sha256"]
        pool.providers["livehub"] = fresh_v2()
        extra_drains = registry.retire_provider_instances(
            "livehub", release_key=v1["bundle_sha256"]
        )
        assert extra_drains == []
        assert "livehub" in pool.providers

        gate.set()
        search_thread.join(timeout=5)
        assert call_done.is_set()
        assert detach.wait_idle(timeout=5)
        assert worker_v1.stops == 1
        assert load_state()["installations"]["livehub"]["active_version"] == "1.1.0"
    finally:
        registry.unregister_provider_class("livehub")


def test_subtitle_provider_live_rollback_restores_previous_version_without_restart(
    hub_store, monkeypatch
):
    from compat import service as compat_service
    from provider_hub import detach, registry, service, state
    from subliminal_patch.extensions import provider_registry

    hub_root = service.provider_hub_dir()
    v1 = provider_manifest_v2(
        "livehub",
        "1.0.0",
        file_payloads={"provider.py": b"class LiveHubV1: pass\n"},
        source={"type": "github", "repo": "o/r", "ref": "main", "commit": "a" * 40},
    )
    v2 = provider_manifest_v2(
        "livehub",
        "1.1.0",
        file_payloads={"provider.py": b"class LiveHubV2: pass\n"},
        source={"type": "github", "repo": "o/r", "ref": "main", "commit": "b" * 40},
    )
    b1, e1, _ = _prepare_provider_bundle(
        hub_root, "livehub", v1, b"class LiveHubV1: pass\n"
    )
    b2, e2, _ = _prepare_provider_bundle(
        hub_root, "livehub", v2, b"class LiveHubV2: pass\n"
    )

    class FakeEnv:
        def __init__(self, root):
            self.root = root

        def install(self, validated, timeout=None):
            return e1 if validated.version == "1.0.0" else e2

    monkeypatch.setattr(
        service,
        "_fetch_bundle",
        lambda manifest, deadline=None: b1 if manifest.version == "1.0.0" else b2,
    )
    monkeypatch.setattr(service, "PluginEnvironment", FakeEnv)
    monkeypatch.setattr(service, "_smoke_validate_worker", lambda *a, **kw: None)
    monkeypatch.setattr(
        "provider_hub.kinds.subtitle_provider.set_bazarr_provider_enabled",
        lambda *a: True,
    )
    monkeypatch.setattr(
        "provider_hub.kinds.subtitle_provider.bazarr_enabled_providers",
        lambda: ["livehub"],
    )
    monkeypatch.setattr(compat_service, "reset_compat_pool", lambda: None)
    monkeypatch.setattr("subliminal_patch.core.live_provider_pools", lambda: [])

    state.mutate_state(
        lambda doc: doc["catalog_sources"].update(
            {"official": verified_official_source()}
        )
    )
    state.mutate_state(
        lambda doc: doc["catalog_entries"].update(
            {
                "official:plugins:livehub:1.0.0": {
                    "source": "official",
                    "provider_id": "livehub",
                    "version": "1.0.0",
                    "trusted": True,
                    "manifest": v1,
                    "catalog_list": "plugins",
                },
                "official:plugins:livehub:1.1.0": {
                    "source": "official",
                    "provider_id": "livehub",
                    "version": "1.1.0",
                    "trusted": True,
                    "manifest": v2,
                    "catalog_list": "plugins",
                },
            }
        )
    )

    try:
        assert (
            service.stage_install(v1, source_id="official", catalog_list="plugins")[
                "state"
            ]
            == "active"
        )
        assert (
            service.stage_install(v2, source_id="official", catalog_list="plugins")[
                "active_version"
            ]
            == "1.1.0"
        )
        assert provider_registry["livehub"].release_key == v2["bundle_sha256"]

        activation = service.rollback_release("livehub")
        assert activation.outcome == service.ACTIVATED
        assert detach.wait_idle(timeout=5)

        row = service.get_provider("livehub")
        assert row["state"] == "active"
        assert row["active_version"] == "1.0.0"
        assert row["pending_restart"] is False
        assert row["needs_restart"] is False
        assert provider_registry["livehub"].release_key == v1["bundle_sha256"]
    finally:
        registry.unregister_provider_class("livehub")


def test_service_kind_live_install_and_update_registers_after_promote_without_detaching_new_service(
    tmp_path, monkeypatch
):
    from provider_hub import kinds, leases, managed_services, service
    from provider_hub.state import load_state, save_state

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "provider_hub" / "state.json")
    )
    hub_root = service.provider_hub_dir()

    s1 = service_manifest(
        "livesvc",
        "1.0.0",
        kind="service",
        kind_api="bazarr.service.v1",
        provides=["svc.v1"],
        file_payloads={"service.py": b"class SvcV1: pass\n"},
        source={"type": "github", "repo": "o/r", "ref": "main", "commit": "a" * 40},
    )
    s2 = service_manifest(
        "livesvc",
        "1.1.0",
        kind="service",
        kind_api="bazarr.service.v1",
        provides=["svc.v1"],
        file_payloads={"service.py": b"class SvcV2: pass\n"},
        source={"type": "github", "repo": "o/r", "ref": "main", "commit": "b" * 40},
    )
    save_state(
        {
            "catalog_sources": {"official": verified_official_source()},
            "catalog_entries": {
                "official:plugins:livesvc:1.0.0": {
                    "source": "official",
                    "provider_id": "livesvc",
                    "version": "1.0.0",
                    "trusted": True,
                    "manifest": s1,
                    "catalog_list": "plugins",
                },
                "official:plugins:livesvc:1.1.0": {
                    "source": "official",
                    "provider_id": "livesvc",
                    "version": "1.1.0",
                    "trusted": True,
                    "manifest": s2,
                    "catalog_list": "plugins",
                },
            },
            "installations": {},
            "jobs": [],
        }
    )
    b1, e1, _ = _prepare_provider_bundle(
        hub_root, "livesvc", s1, b"class SvcV1: pass\n", filename="service.py"
    )
    b2, e2, _ = _prepare_provider_bundle(
        hub_root, "livesvc", s2, b"class SvcV2: pass\n", filename="service.py"
    )

    class FakeEnv:
        def __init__(self, root):
            self.root = root

        def install(self, validated, timeout=None):
            return e1 if validated.version == "1.0.0" else e2

    monkeypatch.setattr(
        service,
        "_fetch_bundle",
        lambda manifest, deadline=None: b1 if manifest.version == "1.0.0" else b2,
    )
    monkeypatch.setattr(service, "PluginEnvironment", FakeEnv)
    service_kind = kinds.get_kind(kinds.SERVICE)
    monkeypatch.setattr(service_kind, "smoke_test", lambda *a, **kw: None)

    events = []

    def fake_register(plugin_id, manifest):
        row = load_state()["installations"][plugin_id]
        events.append(
            (
                "register",
                plugin_id,
                manifest["version"],
                row["state"],
                row["active_version"],
            )
        )
        return True

    def fake_detach(plugin_id):
        events.append(("detach_service", plugin_id))
        return []

    monkeypatch.setattr(managed_services, "register_active_service", fake_register)
    monkeypatch.setattr(leases, "detach_service", fake_detach)

    first = service.stage_install(s1, source_id="official", catalog_list="plugins")
    assert first["state"] == "active" and first["needs_restart"] is False
    second = service.stage_install(s2, source_id="official", catalog_list="plugins")
    assert (
        second["state"] == "active"
        and second["active_version"] == "1.1.0"
        and second["needs_restart"] is False
    )

    assert events == [
        ("register", "livesvc", "1.0.0", "active", "1.0.0"),
        ("register", "livesvc", "1.1.0", "active", "1.1.0"),
    ]


def test_translator_reinstall_after_live_uninstall_clears_withdrawn_and_activates(
    tmp_path, monkeypatch
):
    from provider_hub.kinds.translator import TranslatorKind
    from provider_hub.runtime.pool import PoolUnavailable, WorkerDefinition, WorkerPool
    from provider_hub.runtime.testing.fake_translator import fake_translator_command
    from subtitles.tools.translate.runtime import worker_binding, workers

    with WorkerPool() as pool:
        definition = WorkerDefinition(
            "tranhub", kind="translator", command=fake_translator_command()
        )
        port = workers.PoolWorkers(pool, lambda _plugin_id: definition)
        monkeypatch.setattr(worker_binding, "_port", port)
        worker_binding._pending_removal.add("tranhub")

        threads = port.detach("tranhub")
        for t in threads:
            t.join(timeout=5)
        with pytest.raises(PoolUnavailable):
            port._ensure("tranhub")

        monkeypatch.setattr(
            "provider_hub.kinds.translator._store", lambda: SimpleNamespace()
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.runtime.plugin_update.bring_up_to_date",
            lambda *a: None,
        )
        kind = TranslatorKind()
        assert kind.on_activated("tranhub", None, {}) is None

        assert "tranhub" not in port._withdrawn
        assert "tranhub" not in worker_binding._pending_removal
        assert port._ensure("tranhub") == "tranhub"


def test_needs_restart_only_triggers_for_restart_fallback_rows():
    from provider_hub import service

    assert (
        service.needs_restart(
            {
                "provider_id": "p",
                "kind": "subtitle_provider",
                "state": "staged",
                "pending_restart": True,
            }
        )
        is False
    )
    assert (
        service.needs_restart(
            {
                "provider_id": "t",
                "kind": "service",
                "state": "staged",
                "pending_restart": True,
            }
        )
        is False
    )
    for extra in (
        {"state": "removed"},
        {"revoked_restart": True},
        {"detach_failed": True},
        {"data_worker_cleanup_pending": True},
        {"data_activation_waiting": True},
        {"migration_install": {"explicit": True}},
    ):
        row = {
            "provider_id": "p",
            "kind": "subtitle_provider",
            "state": "staged",
            "pending_restart": True,
            **extra,
        }
        assert service.needs_restart(row) is True
