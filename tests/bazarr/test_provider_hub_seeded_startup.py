# coding=utf-8
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event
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


PROVIDERS = ("bollynook", "fansubs", "subtitlecat")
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
    monkeypatch.setattr(
        config.settings.general, "provider_priorities", {PROVIDERS[0]: 60}
    )
    # Another test in the same process may have left a Plex sign-in behind; startup would then call plex.tv.
    for key in ("token", "apikey"):
        monkeypatch.setattr(config.settings.plex, key, "")
    monkeypatch.setattr(config, "config_yaml_file", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(get_providers, "tp", {})
    monkeypatch.setattr(get_providers, "throttle_count", {})
    monkeypatch.setattr(get_providers, "event_stream", lambda **_: None)
    monkeypatch.setattr(
        get_providers,
        "_throttled_providers_path",
        lambda: str(tmp_path / "throttles.json"),
    )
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

    monkeypatch.setattr(service, "_fetch_official_catalog", blocked)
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
        tmp_path,
        monkeypatch,
        keys,
        provider_files=dict.fromkeys(PROVIDERS, PROVIDER_CODE),
    )


@pytest.fixture
def smoke_calls(monkeypatch):
    from provider_hub import service

    calls = []
    monkeypatch.setattr(
        service,
        "_smoke_validate_worker",
        lambda manifest, bundle, interpreter, **_: calls.append(
            (manifest.provider_id, bundle)
        ),
    )
    return calls


@pytest.fixture
def offline_provider_transport(monkeypatch):
    """Keep the real client admission and proxy checks, substituting only the worker reply."""
    from provider_hub.worker import ProviderWorkerClient, WorkerResult

    def request_locked(client, op, payload, timeout, **kwargs):
        assert client.provider_id in (*PROVIDERS, "embeddedsubtitles")
        assert op == "search"
        client._before_start()
        return WorkerResult(
            ok=True,
            payload={
                "candidates": [
                    {
                        "id": payload["video"]["title"],
                        "language": {"alpha3": "eng"},
                        "provider_payload": {},
                    }
                ],
            },
            events=[],
        )

    monkeypatch.setattr(ProviderWorkerClient, "_request_locked", request_locked)


def test_post_migration_boot_registers_all_enabled_seeded_providers(
    signed_seed, boot, smoke_calls
):
    from app.config import settings
    from provider_hub import registry, state

    start, providers = boot
    assert not state.state_file().exists()
    assert start()
    installed = state.load_state()["installations"]
    assert set(installed) == set(PROVIDERS) | {"google_translate"}
    assert installed["google_translate"]["state"] == "active"
    for provider_id in PROVIDERS:
        row = installed[provider_id]
        assert row["state"] == "active"
        assert Path(row["active_path"]).is_relative_to(signed_seed)
        assert issubclass(providers[provider_id], registry.HubProxyProvider)
    assert not (state.provider_hub_dir() / "bundles").exists()
    assert not (state.provider_hub_dir() / "shared_envs").exists()
    assert list(settings.general.enabled_providers) == list(PROVIDERS)
    assert settings.general.provider_priorities == {PROVIDERS[0]: 60}
    assert sorted(item[0] for item in smoke_calls) == sorted(PROVIDERS * 2)

    assert start()
    assert state.load_state()["installations"] == installed
    assert len(smoke_calls) == 6


@pytest.mark.parametrize(
    "refusal",
    ["disabled", "unsigned", "missing_floor", "kill_switch", "empty_selection"],
)
def test_seed_startup_preserves_provider_choices(
    signed_seed, boot, smoke_calls, monkeypatch, tmp_path, refusal
):
    from app.config import remove_settings_section, settings
    from provider_hub import floor, service, state
    from test_provider_hub_floor import FLOOR_COMMIT, SIGNED_FILES, _manifest, _tamper

    cached = "examplehub"
    translator = "google_translate"
    retired = "podnapisi"
    unavailable = refusal in ("unsigned", "missing_floor")
    if unavailable:
        catalog = floor.load_floor(signed_seed).signed_catalog()
        catalog["providers"] = [
            entry
            for entry in catalog["providers"]
            if entry["manifest"]["provider_id"] != PROVIDERS[1]
        ]
        catalog["providers"].append({"manifest": _manifest(provider_id=cached)})
        with monkeypatch.context() as refresh:
            refresh.setattr(
                service,
                "_fetch_official_catalog",
                lambda *args, **kwargs: (catalog, FLOOR_COMMIT, None),
            )
            service.refresh_catalog(source_ids={"official"})
        published = state.load_state()["catalog_sources"]["official"]["provider_ids"]
        assert cached in published and translator in published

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
    elif refusal == "empty_selection":
        settings.general.enabled_providers = []

    enabled = list(settings.general.enabled_providers)
    disabled = list(settings.general.disabled_providers)
    if unavailable:
        enabled = [PROVIDERS[0], cached]
        disabled = [PROVIDERS[1]]
        settings.general.enabled_providers = enabled + [
            "unknown_enabled",
            translator,
            retired,
        ]
        settings.general.disabled_providers = disabled + [
            "unknown_disabled",
            translator,
        ]
        settings.set(retired, {"fixture": "retired"})
    try:
        start, providers = boot
        assert start()
        assert not state.load_state()["installations"]
        assert not providers.names()
        assert not smoke_calls
        persisted = yaml.safe_load((tmp_path / "config.yaml").read_text())
        assert persisted["general"]["enabled_providers"] == enabled
        assert persisted["general"]["disabled_providers"] == disabled
        if unavailable:
            assert not hasattr(settings, retired) and retired not in persisted
    finally:
        if unavailable:
            remove_settings_section(retired)


def test_unavailable_floor_prunes_allowlisted_non_provider_but_keeps_provider_and_absent_choices(
    signed_seed,
    boot,
    smoke_calls,
    monkeypatch,
    tmp_path,
):
    from app.config import settings
    from provider_hub import floor, service, state
    from test_provider_hub_floor import FLOOR_COMMIT

    catalog = floor.load_floor(signed_seed).signed_catalog()
    catalog["providers"] = [
        entry
        for entry in catalog["providers"]
        if entry["manifest"]["provider_id"] == "fansubs"
    ]
    translator = next(
        entry
        for entry in catalog["plugins"]
        if entry["manifest"]["id"] == "google_translate"
    )
    translator["manifest"]["id"] = "bollynook"
    with monkeypatch.context() as refresh:
        refresh.setattr(
            service,
            "_fetch_official_catalog",
            lambda *args, **kwargs: (catalog, FLOOR_COMMIT, None),
        )
        service.refresh_catalog(source_ids={"official"})
    entries = list(state.load_state()["catalog_entries"].values())
    assert any(
        entry["provider_id"] == "bollynook"
        and entry["manifest"].get("kind") == "translator"
        for entry in entries
    )
    assert any(entry["provider_id"] == "fansubs" for entry in entries)
    assert all(entry["provider_id"] != "subtitlecat" for entry in entries)
    monkeypatch.setenv("BAZARR_CATALOG_FLOOR", str(tmp_path / "missing"))
    settings.general.enabled_providers = ["bollynook", "fansubs", "subtitlecat"]
    settings.general.disabled_providers = ["bollynook", "fansubs", "subtitlecat"]

    start, providers = boot
    assert start()
    assert not providers.names() and not smoke_calls
    persisted = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert persisted["general"]["enabled_providers"] == ["fansubs", "subtitlecat"]
    assert persisted["general"]["disabled_providers"] == ["fansubs", "subtitlecat"]


def _search(provider_pool, provider_id, video=None):
    from subliminal.video import Movie
    from subzero.language import Language

    if video is None:
        video = Movie("Fixture.mkv", "Fixture")
        video.original_path = video.name
    return provider_pool.list_subtitles_provider(
        provider_id, video, {Language("eng")}, detailed=True
    )


class _StubGestdownSession:
    def get(self, url, **kwargs):
        raise AssertionError(f"Unexpected unmocked GET: {url}")

    def close(self):
        pass


@pytest.fixture
def discovered_gestdown_provider():
    from subliminal.video import Episode
    from subliminal_patch.providers import Provider
    from subliminal_patch.subtitle import Subtitle
    from subzero.language import Language

    class _StubGestdownProvider(Provider):
        provider_name = "gestdown"
        languages = {Language("eng")}
        video_types = (Episode,)
        subtitle_class = Subtitle

        def initialize(self):
            self._session = _StubGestdownSession()

        def terminate(self):
            self._session.close()

        def list_subtitles(self, video, languages):
            response = self._session.get(
                f"https://api.gestdown.info/shows/external/tvdb/{video.series_tvdb_id}"
            )
            response.raise_for_status()
            return []

    return _StubGestdownProvider


def _write_fixture_file(path, data):
    path.chmod(0o644)
    path.write_bytes(data)
    path.chmod(0o444)


@pytest.mark.parametrize("refusal", ["unsigned", "kill_switch"])
def test_normal_lookup_after_healthy_boot_and_recovery(
    discovered_gestdown_provider,
    tmp_path,
    monkeypatch,
    keys,
    register_seed_translator,
    boot,
    resident_pool,
    refusal,
):
    from requests import Response
    from subliminal.video import Episode

    from app import get_providers
    from app.config import settings
    from provider_hub import registry, releases, state
    from provider_hub.service import stage_enabled_providers_from_seed
    from subtitles.pool import _get_pool, _update_pool
    from test_provider_hub_floor import SIGNED_FILES, _tamper

    active = "gestdown"
    staged, disabled = PROVIDERS[:2]
    # The local fixture code has no I/O. Run real workers on hosts without Landlock too.
    monkeypatch.setattr(settings.general, "provider_hub_sandbox", False)
    seed = _build_runtime_snapshot(
        tmp_path,
        monkeypatch,
        keys,
        provider_files={name: PROVIDER_CODE for name in (active, staged, disabled)},
    )
    start, providers = boot
    providers.register(active, discovered_gestdown_provider)
    settings.general.enabled_providers = [active]

    assert start()
    row = state.read_state_document()["installations"][active]
    assert row[releases.ACTIVE_SIGNED_SEED] is True
    assert Path(row["active_path"]).is_relative_to(seed)
    video = Episode(
        str(tmp_path / "Fixture.S01E01.mkv"),
        "Fixture",
        1,
        1,
        title="Fixture",
        series_tvdb_id=123,
    )
    video.original_path = video.name
    pool = _get_pool("series")
    assert [item.id for item in _search(pool, active, video).subtitles] == [
        f"{active}:Fixture"
    ]

    settings.general.enabled_providers = [active, staged, disabled]
    assert stage_enabled_providers_from_seed() == [staged, disabled]
    settings.general.disabled_providers = [disabled]
    signature = seed / SIGNED_FILES[1]
    original = signature.read_bytes()
    if refusal == "unsigned":
        _write_fixture_file(signature, _tamper(original))
    else:
        monkeypatch.setenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", "1")

    assert start()
    _update_pool("series")
    assert get_providers.get_providers() == [active]
    assert providers[active] is discovered_gestdown_provider
    assert _search(pool, disabled, video).reason == "provider_excluded"
    assert state.load_state()["installations"][staged]["state"] == "staged"

    # The built-in processes the response after the signed seed takes over.
    queried = Event()
    finish = Event()

    def rate_limited(self, url, **kwargs):
        assert url.endswith("/shows/external/tvdb/123")
        response = Response()
        response.status_code = 429
        response.reason = "Too Many Requests"
        response.url = "https://provider.invalid/fixture"
        queried.set()
        assert finish.wait(20)
        return response

    monkeypatch.setattr(_StubGestdownSession, "get", rate_limited)
    with ThreadPoolExecutor(max_workers=1) as executor:
        inflight = executor.submit(_search, pool, active, video)
        try:
            assert queried.wait(5)
            _write_fixture_file(signature, original)
            monkeypatch.delenv("BAZARR_DISABLE_PROVIDER_AUTOINSTALL", raising=False)
            assert active in registry.register_active_provider_classes()
            assert issubclass(providers[active], registry.HubProxyProvider)
        finally:
            finish.set()
        assert not inflight.result(timeout=10).subtitles

    assert start()
    _update_pool("series")
    saved = get_providers.get_throttled_providers()[active]
    assert saved[0] == "HTTPError"
    assert saved[2] == "10 minutes"
    assert _search(pool, active, video).reason == "provider_excluded"
    assert state.load_state()["installations"][staged]["state"] == "active"
    assert state.load_state()["installations"][disabled]["state"] == "staged"
    assert [item.id for item in _search(pool, staged, video).subtitles] == [
        f"{staged}:Fixture"
    ]
    assert _search(pool, disabled, video).reason == "provider_excluded"


@pytest.mark.parametrize("disabled", [True, False], ids=["disabled", "deselected"])
def test_pending_seed_waits_for_provider_selection(
    signed_seed, boot, smoke_calls, disabled
):
    from app.config import settings
    from provider_hub import service, state

    name = PROVIDERS[0]
    settings.general.enabled_providers = [name]
    start, providers = boot
    assert start()
    # Stage a different selected provider, then change the selection before boot.
    name = PROVIDERS[1]
    settings.general.enabled_providers = [name]
    assert service.stage_enabled_providers_from_seed() == [name]
    before = len(smoke_calls)
    if disabled:
        settings.general.disabled_providers = [name]
    else:
        settings.general.enabled_providers = []

    assert start()
    assert state.load_state()["installations"][name]["state"] == "staged"
    assert providers[name] is None
    assert len(smoke_calls) == before
    settings.general.enabled_providers = [name]
    settings.general.disabled_providers = []
    assert start()
    assert state.load_state()["installations"][name]["state"] == "active"


def test_marketplace_floor_install_keeps_legacy_fallback_and_digest_checks(
    signed_seed,
    boot,
    resident_pool,
    smoke_calls,
    offline_provider_transport,
    monkeypatch,
):
    from requests import ConnectionError

    from app.config import settings
    from provider_hub import floor, releases, service, state
    from subtitles.pool import _get_pool
    from test_provider_hub_floor import SIGNED_FILES, _tamper

    name = PROVIDERS[0]
    settings.general.enabled_providers = []
    start, _ = boot
    assert start()

    def offline(*args, **kwargs):
        raise ConnectionError("offline floor fixture")

    with monkeypatch.context() as refresh:
        refresh.setattr(service, "_fetch_official_catalog", offline)
        service.refresh_catalog(source_ids={"official"})
    entry = next(
        row for row in service.list_catalog()["entries"] if row["provider_id"] == name
    )
    service.install_catalog_entry("official", name, entry["version"])
    assert start()
    row = state.read_state_document()["installations"][name]
    assert row["state"] == "active"
    assert not row.get(releases.ACTIVE_SIGNED_SEED)
    bundle = Path(row["active_path"])
    assert bundle.is_relative_to(signed_seed)
    pool = _get_pool("movie")
    assert [item.id for item in _search(pool, name).subtitles] == [f"{name}:Fixture"]

    signature = signed_seed / SIGNED_FILES[1]
    original = signature.read_bytes()
    _write_fixture_file(signature, _tamper(original))
    assert floor.load_floor().signed_catalog() is None
    assert start()
    assert not state.load_state()["installations"][name].get(
        releases.ACTIVE_SIGNED_SEED
    )
    assert [item.id for item in _search(pool, name).subtitles] == [f"{name}:Fixture"]
    _write_fixture_file(signature, original)
    assert start()
    assert not state.load_state()["installations"][name].get(
        releases.ACTIVE_SIGNED_SEED
    )
    assert [item.id for item in _search(pool, name).subtitles] == [f"{name}:Fixture"]

    _write_fixture_file(bundle / "provider.py", b"# changed fixture bundle\n")
    assert not _search(pool, name).subtitles
    assert state.load_state()["installations"][name]["needs_repair"]


def _search_all():
    from subtitles.pool import _get_pool

    pool = _get_pool("movie")
    try:
        for provider_id in PROVIDERS:
            (found,) = _search(pool, provider_id).subtitles
            assert found.id == f"{provider_id}:Fixture"
        first, second, third = [
            pool.initialized_providers[name]._worker_slot[1] for name in PROVIDERS
        ]
        resident = pool.initialized_providers[PROVIDERS[0]]._worker_slot[0]
        status = resident.status()
        assert status["max_resident"] == status["resident"] == 2
        assert status["workers"][first]["state"] == "stopped"
        assert (
            status["workers"][second]["state"]
            == status["workers"][third]["state"]
            == "ready"
        )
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
    signed_seed,
    boot,
    smoke_calls,
    resident_pool,
    offline_provider_transport,
):
    start, _ = boot
    assert start()
    _search_all()


def test_lru_waits_for_the_normal_lookup_to_publish_backoff(
    signed_seed,
    boot,
    smoke_calls,
    resident_pool,
    offline_provider_transport,
    monkeypatch,
):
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


def test_seeded_searches_start_real_offline_workers(
    signed_seed, provider_sandbox_probes, boot, resident_pool
):
    start, _ = boot
    assert start()
    _search_all()
