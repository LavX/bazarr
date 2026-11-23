"""G1a admission and lifecycle, using a signed fixture and a fake release installer."""
from copy import deepcopy

import pytest

from plugin_platform_helpers import service_manifest, write_state
from signed_feed_helpers import SignedWorld
from test_translator_legacy_migration import _schema, _settings, migration_store as migration_store

from provider_hub import service, state
from subtitles.tools.translate.runtime import cached_install, legacy_migration
from subtitles.tools.translate.runtime.settings_service import ConsentRequiredError, ServiceError, TranslatorSettingsService
from subtitles.tools.translate.runtime.store import CONNECTION


FIXTURE_CODE = b"class Service: pass\n"


@pytest.fixture
def catalog(tmp_path, monkeypatch, request):
    from provider_hub.kinds.translator import register_translator_kind

    register_translator_kind()
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(write_state(tmp_path / "state.json")))
    world = SignedWorld(monkeypatch)
    settings = {"fields": [], "backend_types": {
        backend: {"label": backend, "endpoints": [origin], "fields": [dict(field) for field in _schema(backend).fields]}
        for backend, origin in cached_install.LEGACY_ORIGINS.items()
    }}
    for backend, secret in (("openrouter", "api_key"), ("gemini", "api_keys")):
        next(field for field in settings["backend_types"][backend]["fields"] if field["key"] == secret)["required"] = True
    if getattr(request, "param", False):
        settings["backend_types"]["openai_compatible"] = {
            "label": "OpenAI-compatible", "endpoints": [],
            "fields": [{"key": "base_url", "type": "text", "destination": True}],
        }
    manifest = service_manifest(
        "ai_translator", kind="translator", kind_api="bazarr.translator.v1",
        file_payloads={"service.py": FIXTURE_CODE},
        runtime={"artifact": "python", "process": "worker"},
        entry_module="service", entry_class="Service", permissions=["network"],
        endpoints=list(cached_install.LEGACY_ORIGINS.values()), settings_version=1,
        settings=settings)
    world.publish(plugins=[manifest])
    service.refresh_catalog(source_ids={"official"})
    monkeypatch.setattr(service, "refresh_catalog", lambda *a, **k: pytest.fail("install must use the cache"))
    monkeypatch.setattr(service, "_fetch_bundle", lambda *a, **k: pytest.fail("fixture must never download"))
    return manifest


def test_cached_candidate_requires_verified_source_and_exact_entry(catalog):
    good = state.load_state_strict()
    assert cached_install.candidate(good).entry["provider_id"] == "ai_translator"
    for field in ("catalog_signed_commit", "catalog_key_file_version", "catalog_expires_at", "signature_verified"):
        damaged = deepcopy(good)
        del damaged["catalog_sources"]["official"][field]
        assert cached_install.candidate(damaged) is None
    wrong_entry = deepcopy(good)
    next(iter(wrong_entry["catalog_entries"].values()))["resolved_commit"] = "0" * 40
    assert cached_install.candidate(wrong_entry) is None


@pytest.mark.parametrize("legacy", ["gemini", "google_translate"])
def test_boot_retries_only_on_demand_with_persisted_backoff(catalog, migration_store, monkeypatch, legacy):
    store, migrate = migration_store
    config = _settings(legacy)
    monkeypatch.setattr("app.config.settings.translator", config)
    receipt = migrate(config, schema_lookup=lambda _: None)
    store.set_engine(receipt["engine"])
    attempts = []
    now = [10_000]

    def failing(*args, **kwargs):
        attempts.append(kwargs)
        raise service.ProviderHubInstallError("fixture refused")

    monkeypatch.setattr(service, "install_catalog_entry", failing)
    monkeypatch.setattr(cached_install, "_now", lambda: now[0])
    monkeypatch.setattr("app.config.settings.general.provider_hub_auto_install", False)
    cached_install.retry_at_boot(store)
    store.session.remove()
    cached_install.retry_at_boot(store)
    assert len(attempts) == (1 if legacy == "gemini" else 0)
    if legacy == "gemini":
        assert attempts[0]["consent_digest"].startswith("sha256:")
        assert attempts[0]["review_pending"] is True
        now[0] += cached_install.MAX_BACKOFF
        cached_install.retry_at_boot(store)
        assert len(attempts) == 2
        store.set_engine(None)
        now[0] += cached_install.MAX_BACKOFF
        cached_install.retry_at_boot(store)
        assert len(attempts) == 2


@pytest.fixture
def synthetic_release(monkeypatch):
    """Use the real Hub job/state/activation, without fetching, pip or launching a worker."""
    from provider_hub.kinds.translator import TranslatorKind

    def bundle(validated, deadline):
        assert deadline is not None
        folder = service._bundle_path_for(validated)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "service.py").write_bytes(FIXTURE_CODE)
        return folder

    def environment(_self, validated, timeout, **_kwargs):
        assert 0 < timeout <= cached_install.INSTALL_TIMEOUT
        path = state.provider_hub_dir() / "envs" / "cached-ai-fixture"
        python = service.python_executable(path)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
        return path

    monkeypatch.setattr(service, "_fetch_bundle", bundle)
    monkeypatch.setattr(service.PluginEnvironment, "install", environment)
    monkeypatch.setattr(TranslatorKind, "smoke_test", lambda *args, **kwargs: None)
    monkeypatch.setattr("subtitles.tools.translate.runtime._runtime_tables_exist", lambda: True)


@pytest.mark.parametrize(("catalog", "legacy", "interrupted"), [
    (False, "gemini", False), (True, "google_translate", False), (True, "google_translate", True),
], indirect=["catalog"])
def test_activation_binds_the_saved_key_and_only_enables_the_selected_connection(
        catalog, synthetic_release, migration_store, monkeypatch, legacy, interrupted):
    from app import database
    from subtitles.tools.translate.runtime.gate import HOLDS

    store, migrate = migration_store
    config = _settings(legacy)
    config.runtime_v2 = True
    config.fallback_engine = ""
    monkeypatch.setattr("app.config.settings.translator", config)
    monkeypatch.setattr(database, "database", store.session)
    receipt = migrate(config, schema_lookup=lambda _: None)
    store.set_engine(receipt["engine"])
    config.engine = str(receipt["engine"])
    instance = store.get_instance(receipt["ai"])
    rows = {row.backend_type: row for row in store.list_connections(instance.id)}
    gemini = rows["gemini"]
    settings_service = TranslatorSettingsService(store)
    explicit = legacy == "google_translate"
    if explicit:
        offer = cached_install.candidate(state.load_state_strict())
        assert not offer.automatic
        assert not gemini.enabled
        cached_install.retry_at_boot(store)
        assert state.load_state_strict()["installations"] == {}
        body = {"consent": offer.digest, "expected_revision": gemini.revision}
        with pytest.raises(ConsentRequiredError):
            settings_service.request_legacy_install(gemini.id, {**body, "consent": "wrong"})
        with pytest.raises(ServiceError):
            settings_service.request_legacy_install(gemini.id, {**body, "model": "wrong"})
        settings_service.request_legacy_install(gemini.id, body)
        settings_service.request_legacy_install(gemini.id, {"expected_revision": gemini.revision}, decline=True)
        cached_install.retry_at_boot(store)
        assert state.load_state_strict()["installations"] == {}
        settings_service.request_legacy_install(gemini.id, body)
        assert not gemini.enabled

    def reconcile():
        migrate(config, schema_lookup=legacy_migration._official_schema)

    try:
        if interrupted:
            with monkeypatch.context() as stage_only:
                stage_only.setattr(service, "_boot_data_workers_ready", lambda *_: (False, None))
                cached_install.retry_at_boot(store, reconcile=reconcile)
            assert state.load_state_strict()["installations"]["ai_translator"]["state"] == "staged"
            settings_service.request_legacy_install(gemini.id, {"expected_revision": gemini.revision}, decline=True)
            assert service.activate_staged_installations() == []
            assert state.load_state_strict()["installations"]["ai_translator"]["state"] == "failed"
            assert not store.get_connection(gemini.id, fresh=True).enabled
            return
        cached_install.retry_at_boot(store, reconcile=reconcile)
        installed = state.load_state_strict()["installations"]["ai_translator"]
        assert installed["state"] == "active"
        assert bool(installed.get("review_pending")) is not explicit
        assert not HOLDS.awaiting_install(instance.id)
        assert store.pointers()[0] == receipt["engine"]
        assert store.get_connection(gemini.id, fresh=True).enabled
        assert not store.get_connection(rows["openrouter"].id, fresh=True).enabled
        assert store.secrets_for_request((CONNECTION, gemini.id), frozenset({cached_install.LEGACY_ORIGINS["gemini"]}))
        assert not store.secrets_for_request((CONNECTION, gemini.id), frozenset({"https://unexpected.invalid:443"}))
        assert {job["action"] for job in service.list_jobs()} >= {"install", "activate"}
    finally:
        HOLDS.clear()
