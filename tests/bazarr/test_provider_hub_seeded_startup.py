# coding=utf-8
import socket
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

from test_provider_hub_floor import (
    _build_runtime_snapshot,
    keys as keys,
    provider_sandbox_probes as provider_sandbox_probes,
    register_seed_translator as register_seed_translator,
)


PROVIDERS = ("examplehub", "exampleother", "examplethird")
PROVIDER_CODE = b"""
class ExampleProvider:
    def search(self, video, languages, config):
        return [{"id": video["title"], "language": {"alpha3": "eng"}, "provider_payload": {}}]
"""


@pytest.fixture
def boot(tmp_path, monkeypatch):
    from app import config, database as db
    from app.startup import prepare_database_and_plugins
    from provider_hub import registry, service, state, state_store
    from subliminal_patch import extensions

    monkeypatch.delenv("BAZARR_PROVIDER_HUB_STATE", raising=False)
    monkeypatch.delenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", raising=False)
    monkeypatch.setattr(state, "state_file", lambda: tmp_path / "hub" / "state.json")
    monkeypatch.setattr(config.settings.general, "provider_hub_auto_install", False)
    monkeypatch.setattr(config.settings.general, "provider_hub_max_resident_workers", 2)
    monkeypatch.setattr(config.settings.general, "enabled_providers", list(PROVIDERS))
    monkeypatch.setattr(config.settings.general, "disabled_providers", [])
    monkeypatch.setattr(config.settings.general, "provider_priorities", {"examplehub": 60})
    monkeypatch.setattr(config.settings.translator, "runtime_v2", False)
    monkeypatch.setattr(config, "write_config", lambda: True)
    providers = extensions.ProviderRegistry()
    for module in (extensions, registry, service):
        monkeypatch.setattr(module, "provider_registry", providers)
    monkeypatch.setattr(registry, "_REGISTERED_PROVIDER_HUB_IDS", set())
    monkeypatch.setattr(registry, "_REGISTRATION_INCOMPLETE", set())
    monkeypatch.setattr(registry, "_WITHDRAWN_PROVIDER_IDS", set())
    monkeypatch.setattr(registry, "_SHADOWED_BUILT_INS", {})

    def blocked(*args, **kwargs):
        pytest.fail("Seeded startup attempted a network request or an installation")

    monkeypatch.setattr(service, "refresh_catalog", blocked)
    monkeypatch.setattr(service, "_fetch_bundle", blocked)
    monkeypatch.setattr(service.PluginEnvironment, "install", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)

    url = f"sqlite:///{tmp_path / 'startup.db'}"
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(db, "url", url)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "database", session)
    monkeypatch.setenv("BAZARR_DB_MIGRATION_VERSION", "fixture-unmigrated")
    try:
        db.init_db()
        yield lambda: prepare_database_and_plugins(Flask(__name__)), providers
    finally:
        state_store.reset()
        session.remove()
        engine.dispose()


@pytest.fixture
def signed_seed(tmp_path, monkeypatch, keys, register_seed_translator):
    return _build_runtime_snapshot(
        tmp_path, monkeypatch, keys, provider_files=dict.fromkeys(PROVIDERS, PROVIDER_CODE))


@pytest.fixture
def smoke_calls(monkeypatch):
    from provider_hub import service

    calls = []
    monkeypatch.setattr(service, "_smoke_validate_worker",
                        lambda manifest, bundle, interpreter, **_: calls.append((manifest.provider_id, bundle)))
    return calls


def test_post_migration_boot_registers_all_enabled_seeded_providers(signed_seed, boot, smoke_calls):
    from app.config import settings
    from provider_hub import registry, state

    start, providers = boot
    assert not state.state_file().exists()
    assert start()
    installed = state.load_state()["installations"]
    assert set(installed) == set(PROVIDERS)
    for provider_id in PROVIDERS:
        row = installed[provider_id]
        assert row["state"] == "active"
        assert Path(row["active_path"]).is_relative_to(signed_seed)
        assert issubclass(providers[provider_id], registry.HubProxyProvider)
    assert not (state.provider_hub_dir() / "bundles").exists()
    assert not (state.provider_hub_dir() / "shared_envs").exists()
    assert list(settings.general.enabled_providers) == list(PROVIDERS)
    assert settings.general.provider_priorities == {"examplehub": 60}
    assert sorted(item[0] for item in smoke_calls) == sorted(PROVIDERS * 2)

    assert start()
    assert state.load_state()["installations"] == installed
    assert len(smoke_calls) == 6


@pytest.mark.parametrize("refusal", ["disabled", "unsigned", "kill_switch", "empty_selection"])
def test_seed_startup_preserves_provider_choices(signed_seed, boot, smoke_calls, monkeypatch, refusal):
    from app.config import settings
    from provider_hub import state
    from test_provider_hub_floor import SIGNED_FILES, _tamper

    if refusal == "disabled":
        settings.general.enabled_providers = [PROVIDERS[0]]
        monkeypatch.setattr(settings.general, "disabled_providers", [PROVIDERS[0]])
    elif refusal == "unsigned":
        signature = signed_seed / SIGNED_FILES[1]
        signature.chmod(0o644)
        signature.write_bytes(_tamper(signature.read_bytes()))
        signature.chmod(0o444)
    elif refusal == "kill_switch":
        monkeypatch.setenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", "1")
    else:
        settings.general.enabled_providers = []

    start, providers = boot
    assert start()
    assert not state.load_state()["installations"]
    assert not providers.names()
    assert not smoke_calls
    if refusal == "disabled":
        assert list(settings.general.disabled_providers) == [PROVIDERS[0]]


def _search_all(providers):
    from subliminal.video import Movie
    from subzero.language import Language

    proxies = [providers[provider_id]() for provider_id in PROVIDERS]
    try:
        for provider_id, proxy in zip(PROVIDERS, proxies):
            found, = proxy.list_subtitles(Movie("Fixture.mkv", "Fixture"), {Language("eng")})
            assert found.id == f"{provider_id}:Fixture"
        pool, first = proxies[0]._worker_slot
        _, second = proxies[1]._worker_slot
        _, third = proxies[2]._worker_slot
        status = pool.status()
        assert status["max_resident"] == status["resident"] == 2
        assert status["workers"][first]["state"] == "stopped"
        assert status["workers"][second]["state"] == status["workers"][third]["state"] == "ready"
    finally:
        for proxy in proxies:
            proxy.terminate()
    status = pool.status()
    assert status["workers"] == {}
    assert status["resident"] == status["processes"] == status["stuck"] == 0


@pytest.fixture
def resident_pool(monkeypatch):
    from provider_hub import resident

    monkeypatch.setattr(resident, "_pool", None)
    yield
    if resident._pool is not None:
        resident._pool.close()


def test_seeded_searches_reuse_the_existing_lru_pool(signed_seed, boot, smoke_calls, resident_pool, monkeypatch):
    import threading

    from provider_hub import registry
    from provider_hub.worker import WorkerResult

    class Client:
        process = None
        _closed = False

        def __init__(self, command, **kwargs):
            self.command = command
            self._lock = threading.Lock()
            self.before_start = kwargs["before_start"]

        def request(self, op, payload, **kwargs):
            self.before_start()
            assert op == "search"
            return WorkerResult(ok=True, payload={
                "candidates": [{"id": payload["video"]["title"], "language": {"alpha3": "eng"},
                                "provider_payload": {}}],
            }, events=[])

        def stop(self, grace_seconds=5):
            self._closed = True

        def cancel(self):
            self.stop()

    monkeypatch.setattr(registry, "ProviderWorkerClient", Client)
    start, providers = boot
    assert start()
    _search_all(providers)


def test_seeded_searches_start_real_offline_workers(signed_seed, provider_sandbox_probes, boot, resident_pool):
    start, providers = boot
    assert start()
    _search_all(providers)
