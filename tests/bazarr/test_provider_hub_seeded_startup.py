# coding=utf-8
import socket
from pathlib import Path

import pytest
import yaml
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
    from app import get_providers
    from app.startup import prepare_database_and_plugins
    from provider_hub import registry, service, state, state_store
    from subtitles import pool
    from subliminal_patch import core, extensions

    monkeypatch.delenv("BAZARR_PROVIDER_HUB_STATE", raising=False)
    monkeypatch.delenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", raising=False)
    monkeypatch.setattr(state, "state_file", lambda: tmp_path / "hub" / "state.json")
    monkeypatch.setattr(config.settings.general, "provider_hub_auto_install", False)
    monkeypatch.setattr(config.settings.general, "provider_hub_max_resident_workers", 2)
    monkeypatch.setattr(config.settings.general, "enabled_providers", list(PROVIDERS))
    monkeypatch.setattr(config.settings.general, "disabled_providers", [])
    monkeypatch.setattr(config.settings.general, "provider_priorities", {"examplehub": 60})
    monkeypatch.setattr(config.settings.translator, "runtime_v2", False)
    monkeypatch.setattr(config, "config_yaml_file", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(get_providers, "tp", {})
    monkeypatch.setattr(get_providers, "_throttled_providers_path", lambda: str(tmp_path / "throttles.json"))
    monkeypatch.setattr(get_providers, "_PROVIDER_HUB_REGISTRATION_DONE", False)
    monkeypatch.setattr(pool, "_pools", {})
    monkeypatch.setattr(pool, "_blacklist", lambda *args: [])
    monkeypatch.setattr(pool, "get_ban_list", lambda *_: None)
    providers = extensions.ProviderRegistry()
    for module in (extensions, core, registry, service, get_providers):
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
        for provider_pool in pool._pools.values():
            provider_pool.terminate()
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


@pytest.fixture
def offline_provider_transport(monkeypatch):
    """Keep the real client admission and proxy checks, substituting only the worker reply."""
    from provider_hub.worker import ProviderWorkerClient, WorkerResult

    def request_locked(client, op, payload, timeout, **kwargs):
        assert client.provider_id in PROVIDERS
        assert op == "search"
        client._before_start()
        return WorkerResult(ok=True, payload={
            "candidates": [{"id": payload["video"]["title"], "language": {"alpha3": "eng"},
                            "provider_payload": {}}],
        }, events=[])

    monkeypatch.setattr(ProviderWorkerClient, "_request_locked", request_locked)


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


@pytest.mark.parametrize("refusal", ["disabled", "unsigned", "missing_floor", "kill_switch", "empty_selection"])
def test_seed_startup_preserves_provider_choices(signed_seed, boot, smoke_calls, monkeypatch, tmp_path, refusal):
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
    elif refusal == "missing_floor":
        monkeypatch.setenv("BAZARR_CATALOG_FLOOR", str(tmp_path / "missing"))
    else:
        settings.general.enabled_providers = []

    enabled = list(settings.general.enabled_providers)
    disabled = list(settings.general.disabled_providers)
    start, providers = boot
    assert start()
    assert not state.load_state()["installations"]
    assert not providers.names()
    assert not smoke_calls
    persisted = yaml.safe_load((tmp_path / "config.yaml").read_text())["general"]
    assert persisted["enabled_providers"] == enabled
    assert persisted["disabled_providers"] == disabled


def _search(provider_pool, provider_id):
    from subliminal.video import Movie
    from subzero.language import Language

    return provider_pool.list_subtitles_provider(
        provider_id, Movie("Fixture.mkv", "Fixture"), {Language("eng")}, detailed=True)


@pytest.mark.parametrize("refusal", ["unsigned", "kill_switch"])
def test_normal_lookup_after_healthy_boot_and_recovery(
    signed_seed, boot, resident_pool, smoke_calls, offline_provider_transport, monkeypatch, refusal,
):
    from app import get_providers
    from app.config import settings
    from provider_hub import migration, registry, state
    from subtitles.pool import _get_pool, _update_pool
    from subliminal.video import Movie
    from subzero.language import Language
    from subliminal_patch.exceptions import TooManyRequests
    from subliminal_patch.providers import Provider
    from subliminal_patch.subtitle import Subtitle
    from test_provider_hub_floor import SIGNED_FILES, _tamper

    class BuiltIn(Provider):
        languages = {Language("eng")}
        video_types = (Movie,)

        def initialize(self):
            pass

        def terminate(self):
            pass

        def list_subtitles(self, video, languages):
            return [Subtitle(Language("eng"), "compiled-fixture")]

    active, staged, disabled = PROVIDERS
    start, providers = boot
    providers.register(active, BuiltIn)
    providers.register(disabled, BuiltIn)
    monkeypatch.setattr(registry, "MIGRATED_BUILT_IN_PROVIDER_IDS", frozenset({active, disabled}))
    monkeypatch.setattr(migration, "_TRUSTED_SHADOWABLE_PROVIDER_IDS",
                        migration._TRUSTED_SHADOWABLE_PROVIDER_IDS | {active, disabled})
    settings.general.enabled_providers = [active]
    assert start()
    pool = _get_pool("movie")
    assert [item.id for item in _search(pool, active).subtitles] == [f"{active}:Fixture"]
    assert isinstance(pool.initialized_providers[active], registry.HubProxyProvider)

    # Leave a second catalog-default release staged, as after a stopped boot.
    from provider_hub.service import stage_enabled_providers_from_seed

    settings.general.enabled_providers = list(PROVIDERS)
    settings.general.disabled_providers = [disabled]
    assert stage_enabled_providers_from_seed() == [staged]
    assert state.load_state()["installations"][staged]["state"] == "staged"
    signature = signed_seed / SIGNED_FILES[1]
    original = signature.read_bytes()
    if refusal == "unsigned":
        signature.chmod(0o644)
        signature.write_bytes(_tamper(original))
        signature.chmod(0o444)
    else:
        monkeypatch.setenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", "1")

    saved_smoke_count = len(smoke_calls)
    assert start()
    assert len(smoke_calls) == saved_smoke_count
    _update_pool("movie")
    assert get_providers.get_providers() == [active]
    assert [item.id for item in _search(pool, active).subtitles] == ["compiled-fixture"]
    assert _search(pool, disabled).reason == "provider_excluded"
    assert state.load_state()["installations"][staged]["state"] == "staged"
    assert list(settings.general.enabled_providers) == list(PROVIDERS)
    assert list(settings.general.disabled_providers) == [disabled]

    assert get_providers.provider_throttle(active, TooManyRequests(), wait=False)
    assert _search(pool, active).reason == "provider_excluded"
    saved = get_providers.get_throttled_providers()[active]
    assert saved[0] == "TooManyRequests"

    signature.chmod(0o644)
    signature.write_bytes(original)
    signature.chmod(0o444)
    monkeypatch.delenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", raising=False)
    assert start()
    _update_pool("movie")
    assert get_providers.get_throttled_providers()[active] == saved
    assert _search(pool, active).reason == "provider_excluded"
    assert [item.id for item in _search(pool, staged).subtitles] == [f"{staged}:Fixture"]
    assert _search(pool, disabled).reason == "provider_excluded"


def test_legacy_catalog_install_still_runs_from_unsigned_floor_with_digest_checks(
    signed_seed, boot, resident_pool, smoke_calls, offline_provider_transport, monkeypatch,
):
    from app.config import settings
    from provider_hub import floor, releases, service, state
    from subtitles.pool import _get_pool
    from test_provider_hub_floor import SIGNED_FILES, _tamper

    name = PROVIDERS[0]
    settings.general.enabled_providers = [name]
    signature = signed_seed / SIGNED_FILES[1]
    signature.chmod(0o644)
    signature.write_bytes(_tamper(signature.read_bytes()))
    signature.chmod(0o444)
    snapshot = floor.load_floor()
    assert snapshot.signed_catalog() is None
    raw = snapshot.catalog()["providers"][0]["manifest"]
    start, _ = boot
    assert start()
    state.mutate_state(lambda document: document["catalog_entries"].update({
        name: {"provider_id": name, "version": raw["version"], "source": "official",
               "origin": "bundled", "manifest": raw},
    }))
    service.install_catalog_entry("official", name, raw["version"])
    assert start()
    row = state.load_state()["installations"][name]
    assert row["state"] == "active"
    assert not row.get(releases.ACTIVE_SIGNED_SEED)
    bundle = Path(row["active_path"])
    assert bundle.is_relative_to(signed_seed)
    pool = _get_pool("movie")
    assert [item.id for item in _search(pool, name).subtitles] == [f"{name}:Fixture"]

    target = bundle / "provider.py"
    target.chmod(0o644)
    target.write_bytes(b"# changed fixture bundle\n")
    target.chmod(0o444)
    assert not _search(pool, name).subtitles
    assert state.load_state()["installations"][name]["needs_repair"]


def _search_all():
    from subtitles.pool import _get_pool

    pool = _get_pool("movie")
    try:
        for provider_id in PROVIDERS:
            found, = _search(pool, provider_id).subtitles
            assert found.id == f"{provider_id}:Fixture"
        first, second, third = [pool.initialized_providers[name]._worker_slot[1] for name in PROVIDERS]
        resident = pool.initialized_providers[PROVIDERS[0]]._worker_slot[0]
        status = resident.status()
        assert status["max_resident"] == status["resident"] == 2
        assert status["workers"][first]["state"] == "stopped"
        assert status["workers"][second]["state"] == status["workers"][third]["state"] == "ready"
    finally:
        pool.terminate()
    status = resident.status()
    assert status["workers"] == {}
    assert status["resident"] == status["processes"] == status["stuck"] == 0


@pytest.fixture
def resident_pool(monkeypatch):
    from provider_hub import resident

    monkeypatch.setattr(resident, "_pool", None)
    yield
    if resident._pool is not None:
        resident._pool.close()


def test_seeded_searches_reuse_the_existing_lru_pool(
    signed_seed, boot, smoke_calls, resident_pool, offline_provider_transport,
):
    start, _ = boot
    assert start()
    _search_all()


def test_lru_waits_for_the_normal_lookup_to_publish_backoff(
    signed_seed, boot, smoke_calls, resident_pool, offline_provider_transport, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app import get_providers
    from app.config import settings
    from provider_hub.resident import provider_worker_pool
    from provider_hub.worker import ProviderWorkerClient
    from subtitles.pool import _get_pool
    from subliminal_patch.exceptions import TooManyRequests

    failed, other = PROVIDERS[:2]
    settings.general.provider_hub_max_resident_workers = 1
    start, _ = boot
    assert start()
    lookup = _get_pool("movie")
    resident = provider_worker_pool()
    recording = Event()
    checked_capacity = Event()
    finish_recording = Event()
    request = ProviderWorkerClient._request_locked
    claim = resident._claim_capacity

    def failing_request(client, *args, **kwargs):
        if client.provider_id == failed:
            raise TooManyRequests()
        return request(client, *args, **kwargs)

    def record(name, error, **kwargs):
        recording.set()
        assert finish_recording.wait(5)
        kwargs["wait"] = False
        return get_providers.provider_throttle(name, error, **kwargs)

    def claim_capacity(entry):
        admitted = claim(entry)
        if recording.is_set():
            checked_capacity.set()
        return admitted

    monkeypatch.setattr(ProviderWorkerClient, "_request_locked", failing_request)
    monkeypatch.setattr(lookup, "throttle_callback", record)
    monkeypatch.setattr(resident, "_claim_capacity", claim_capacity)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_call = executor.submit(_search, lookup, failed)
        try:
            assert recording.wait(3)
            other_call = executor.submit(_search, lookup, other)
            assert checked_capacity.wait(3)
            _, key = lookup.initialized_providers[failed]._worker_slot
            assert resident.status()["workers"][key]["state"] == "busy"
        finally:
            finish_recording.set()
        assert not first_call.result(timeout=5).subtitles
        assert other_call.result(timeout=5).subtitles
    assert get_providers.provider_is_throttled(failed)
    assert _search(lookup, failed).reason == "provider_excluded"


def test_seeded_searches_start_real_offline_workers(signed_seed, provider_sandbox_probes, boot, resident_pool):
    start, _ = boot
    assert start()
    _search_all()
