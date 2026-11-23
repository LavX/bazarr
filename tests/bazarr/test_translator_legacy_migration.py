"""The 2.7 settings upgrade using a private database and generated credentials."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.orm import scoped_session, sessionmaker

from app import database
from media_source_helpers import make_engine
from subtitles.tools.translate.runtime import gate, legacy_migration as migration
from subtitles.tools.translate.runtime.destinations import DestinationSchema
from subtitles.tools.translate.runtime.store import CONNECTION, TranslatorStore

ORIGINS = {
    "openrouter": "https://openrouter.ai:443",
    "gemini": "https://generativelanguage.googleapis.com:443",
}


def test_upgrade_receipt_revision_creates_and_drops_only_its_table(backend, tmp_path):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = import_module("migrations.versions.4db3ab817215_translator_legacy_migration")
    name = database.TableTranslatorLegacyMigration.__tablename__
    engine, cleanup = make_engine(backend, tmp_path)
    try:
        with engine.begin() as connection:
            before = set(inspect(connection).get_table_names())
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
                assert set(inspect(connection).get_table_names()) == before | {name}
                revision.downgrade()
                assert set(inspect(connection).get_table_names()) == before
    finally:
        cleanup()


def _settings(kind):
    return SimpleNamespace(
        translator_type=kind,
        openrouter_model="google/gemini-2.5-flash-lite-preview-06-17",
        openrouter_temperature=0.5,
        openrouter_reasoning="medium",
        openrouter_provider_routing="custom",
        openrouter_provider_order=["groq", "together"],
        openrouter_parallel_batches=7,
        openrouter_api_key=uuid4().hex,
        gemini_model="gemini-2.0-flash",
        gemini_keys=[uuid4().hex, uuid4().hex],
        lingarr_url="http://lingarr.invalid:9876",
    )


def _schema(kind, origins=ORIGINS):
    names = {"openrouter": "api_key", "gemini": "api_keys"}
    return DestinationSchema(fields=({"key": names[kind], "type": "secret"},),
                             endpoints=(origins[kind],))


class Pointers:
    def __init__(self):
        self.value = None, None

    def get(self):
        return self.value

    def set(self, engine, fallback):
        self.value = engine, fallback
        return True


@pytest.fixture
def migration_store(backend, tmp_path, monkeypatch):
    from secret_store import crypto

    engine, cleanup = make_engine(backend, tmp_path)
    tables = [database.TableTranslatorEngineInstance.__table__, database.TableTranslatorConnection.__table__,
              database.TableTranslatorSecret.__table__, database.TableTranslatorLegacyMigration.__table__]
    database.Base.metadata.create_all(engine, tables=tables)
    session = scoped_session(sessionmaker(bind=engine))
    key = uuid4().hex
    monkeypatch.setattr(crypto, "get_master_key", lambda *_: key)
    monkeypatch.setattr("secret_store.persist_master_key", lambda: None)
    monkeypatch.setattr(TranslatorStore, "_refresh_scrubbing", staticmethod(lambda: None))
    store = TranslatorStore(session, pointers=Pointers(), plugin_active=lambda _plugin: False)

    def run(settings, schema_lookup=_schema):
        return migration.migrate_legacy_settings(settings, store, digest_key=key.encode(),
                                                 schema_lookup=schema_lookup)

    try:
        yield store, run
    finally:
        session.remove()
        cleanup()


@pytest.mark.parametrize(("kind", "engine"), [
    ("openrouter", "ai_translator"), ("gemini", "ai_translator"), ("google_translate", "google_translate"),
    ("lingarr", "lingarr"), ("none", None), ("", None), ("None", None), (None, None), ("unsupported", None),
])
def test_populated_27_settings_and_second_boot(migration_store, kind, engine):
    store, run = migration_store
    settings = _settings(kind)
    receipt = run(settings)
    selected = store.get_instance(receipt["engine"]) if "engine" in receipt else None
    assert (selected.plugin_id if selected else None) == engine
    assert store.pointers() == (None, None)
    ai, = store.list_instances("ai_translator")
    first, second = store.list_connections(ai.id)
    expected = ("gemini", "openrouter") if kind == "gemini" else ("openrouter", "gemini")
    assert (first.backend_type, second.backend_type) == expected
    assert (bool(first.enabled), bool(second.enabled)) == (kind in ORIGINS, False)
    rows = {row.backend_type: row for row in (first, second)}
    assert rows["openrouter"].model == "google/gemini-2.5-flash-lite"
    assert store.settings_of(rows["openrouter"]) == {
        "temperature": 0.5, "reasoning": "medium", "routing": "custom",
        "provider_order": ["groq", "together"], "parallel_batches": 7,
    }
    assert rows["gemini"].model == "gemini-3.6-flash"
    assert store.settings_of(rows["gemini"]) == {"batch_size": 300}
    for backend, row in rows.items():
        assert not row.awaiting_secrets
        assert bool(store.secrets_for_request((CONNECTION, row.id), frozenset({ORIGINS[backend]})))
        assert not store.secrets_for_request((CONNECTION, row.id), frozenset({"https://changed.invalid:443"}))
    secrets = database.TableTranslatorSecret
    before = store.session.execute(select(secrets.id, secrets.updated_at)).all()
    store.session.remove()
    assert run(settings) == receipt
    assert store.session.execute(select(secrets.id, secrets.updated_at)).all() == before
    assert [row.revision for row in store.list_connections(ai.id)] == [1, 1]


def test_later_fallback_edits_only_replace_migrated_values(migration_store):
    store, run = migration_store
    settings = _settings("gemini")
    receipt = run(settings)
    gemini, openrouter = store.list_connections(receipt["ai"])
    original_secret = store.secrets_for_request((CONNECTION, gemini.id), frozenset({ORIGINS["gemini"]}))
    openrouter_settings = store.settings_of(openrouter)
    openrouter_settings["temperature"] = 0.8
    store.update_connection(openrouter.id, schema=_schema("openrouter"), model="example/user-picked",
                            settings=openrouter_settings)
    settings.openrouter_model = "example/changed-on-fallback"
    settings.openrouter_temperature = 0.2
    settings.openrouter_reasoning = "low"
    settings.gemini_keys = [uuid4().hex]
    run(settings)
    revised = store.get_connection(openrouter.id)
    assert revised.model == "example/user-picked"
    assert store.settings_of(revised)["temperature"] == 0.8
    assert store.settings_of(revised)["reasoning"] == "low"
    new_secret = store.secrets_for_request((CONNECTION, gemini.id), frozenset({ORIGINS["gemini"]}))
    assert bool(new_secret and new_secret != original_secret)


def test_changed_destination_and_edited_key_are_preserved(migration_store):
    store, run = migration_store
    settings = _settings("openrouter")
    changed = {**ORIGINS, "openrouter": "https://changed.invalid:443"}
    receipt = run(settings, lambda kind: _schema(kind, changed))
    row, _other = store.list_connections(receipt["ai"])
    owner = (CONNECTION, row.id)
    assert row.awaiting_secrets
    assert not store.secret_summary(owner, frozenset())
    user_key = uuid4().hex
    store.set_secret(owner, "api_key", user_key, destinations=frozenset({changed["openrouter"]}))
    settings.openrouter_api_key = uuid4().hex
    run(settings)
    granted = store.secrets_for_request(owner, frozenset({changed["openrouter"]}))
    assert bool(granted.get("api_key") == user_key)
    assert not store.secrets_for_request(owner, frozenset({ORIGINS["openrouter"]}))


def test_activation_keeps_a_migrated_connection_waiting_until_binding(migration_store):
    from plugin_platform_helpers import service_manifest
    from subtitles.tools.translate.runtime.plugin_update import bring_up_to_date

    store, run = migration_store
    settings = _settings("openrouter")
    settings.gemini_keys = []
    receipt = run(settings, lambda _backend: None)
    connection, = store.list_connections(receipt["ai"])
    field = {**_schema("openrouter").fields[0], "required": True}
    manifest = service_manifest(
        "ai_translator", kind="translator", kind_api="bazarr.translator.v1", settings_version=1,
        settings={"fields": [], "backend_types": {"openrouter": {
            "label": "OpenRouter", "fields": [field], "endpoints": [ORIGINS["openrouter"]],
        }}},
    )
    assert bring_up_to_date(store, "ai_translator", manifest) is None
    row = store.get_connection(connection.id, fresh=True)
    assert row.enabled and row.awaiting_secrets
    origin = frozenset({ORIGINS["openrouter"]})
    assert not store.secrets_for_request((CONNECTION, row.id), origin)

    run(settings)
    assert not store.get_connection(row.id, fresh=True).awaiting_secrets
    assert bool(store.secrets_for_request((CONNECTION, row.id), origin))


def test_pending_google_pointer_respects_deferred_activation_and_prior_choice(migration_store, monkeypatch):
    from app import config
    from provider_hub import state as hub_state
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import store as store_module

    store, run = migration_store
    section = _settings("google_translate")
    section.runtime_v2 = True
    section.openrouter_api_key = ""
    section.gemini_keys = []
    receipt = run(section)
    assert receipt["select"]
    monkeypatch.setattr(config, "settings", SimpleNamespace(translator=section))
    monkeypatch.setattr(database, "database", store.session)
    monkeypatch.setattr(store_module, "ConfigPointers", lambda: store._pointers)
    monkeypatch.setattr(runtime, "_runtime_tables_exist", lambda: True)
    monkeypatch.setattr("secret_store.persist_master_key", lambda: None)
    monkeypatch.setattr("secret_store.get_master_key", lambda: uuid4().hex)
    state = {}
    monkeypatch.setattr(hub_state, "load_state_strict", lambda: state)

    migration.start_legacy_migration(defer_google=True)
    assert store.pointers() == (None, None)
    assert run(section)["select"]

    state["google_seed_selected"] = True
    migration.start_legacy_migration()
    assert store.pointers() == (None, None)
    assert "select" not in run(section)


def test_normal_boot_runs_after_hub_and_keeps_switch_off_read_free(migration_store, monkeypatch):
    from app import config, startup
    from provider_hub import startup as hub
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import startup as seed_startup, store as store_module, worker_binding

    store, _ = migration_store
    config_section = _settings("lingarr")
    config_section.runtime_v2 = False
    monkeypatch.setattr(config, "settings", SimpleNamespace(translator=config_section))
    monkeypatch.setattr(database, "database", store.session)
    monkeypatch.setattr(store_module, "ConfigPointers", lambda: store._pointers)
    monkeypatch.setattr(runtime, "_runtime_tables_exist", lambda: True)
    monkeypatch.setattr(seed_startup, "start_google_from_seed", lambda: False)
    monkeypatch.setattr(seed_startup, "pending_google_seed_release", lambda: None)
    monkeypatch.setattr(worker_binding, "sweep_removed_plugins", lambda: None)
    monkeypatch.setattr(database, "upgrade_languages_profile_values", lambda: None)
    monkeypatch.setattr(database, "fix_languages_profiles_with_duplicate_ids", lambda: None)
    events = []
    monkeypatch.setattr(database, "migrate_db", lambda _app: events.append("database"))
    monkeypatch.setattr(runtime, "run_startup_tasks", lambda: events.append("runtime"))

    def start_hub():
        assert store.pointers() == (None, None)
        events.append("hub")
        return True

    monkeypatch.setattr(hub, "start_after_migrations", start_hub)
    monkeypatch.setattr(migration, "_official_schema", lambda _kind: None)
    monkeypatch.setattr("secret_store.get_master_key", lambda: uuid4().hex)
    assert startup.prepare_database_and_plugins(object())
    assert events == ["database", "hub"]
    assert not store.list_instances()

    config_section.runtime_v2 = True
    assert startup.prepare_database_and_plugins(object())
    assert events[-3:] == ["database", "runtime", "hub"]
    lingarr, = store.list_instances("lingarr")
    assert store.pointers() == (lingarr.id, None)
    assert gate.evaluate(store).available
