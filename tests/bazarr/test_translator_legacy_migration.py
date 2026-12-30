"""The 2.7 settings upgrade using a private database and generated credentials."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, inspect, select, update
from sqlalchemy.orm import scoped_session, sessionmaker

from app import database
from media_source_helpers import make_engine
from subtitles.tools.translate.runtime import gate, legacy_migration as migration
from subtitles.tools.translate.runtime.destinations import DestinationSchema
from subtitles.tools.translate.runtime.store import (
    CONNECTION,
    TranslatorStore,
    TranslatorStoreError,
)

ORIGINS = {
    "openrouter": "https://openrouter.ai:443",
    "gemini": "https://generativelanguage.googleapis.com:443",
}


def test_upgrade_receipt_revision_creates_and_drops_only_its_table(backend, tmp_path):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = import_module(
        "migrations.versions.4db3ab817215_translator_legacy_migration"
    )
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
        gemini_batch_size=450,
        gemini_keys=[uuid4().hex, uuid4().hex],
        lingarr_url="http://lingarr.invalid:9876",
    )


def _schema(kind, origins=ORIGINS):
    if kind == "gemini":
        fields = (
            {"key": "api_keys", "type": "key_list", "secret": True},
            {"key": "batch_size", "type": "integer", "min": 1},
        )
    else:
        fields = (
            {"key": "api_key", "type": "secret"},
            {"key": "temperature", "type": "number"},
            {"key": "reasoning", "type": "text"},
            {"key": "routing", "type": "text"},
            {"key": "provider_order", "type": "orderable_list"},
            {"key": "parallel_batches", "type": "integer"},
        )
    return DestinationSchema(fields=fields, endpoints=(origins[kind],))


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
    tables = [
        database.TableTranslatorEngineInstance.__table__,
        database.TableTranslatorConnection.__table__,
        database.TableTranslatorSecret.__table__,
        database.TableTranslatorLegacyMigration.__table__,
    ]
    database.Base.metadata.create_all(engine, tables=tables)
    session = scoped_session(
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    key = uuid4().hex
    monkeypatch.setattr(crypto, "get_master_key", lambda *_: key)
    monkeypatch.setattr("secret_store.get_master_key", lambda: key)
    monkeypatch.setattr("secret_store.persist_master_key", lambda: None)
    monkeypatch.setattr(
        TranslatorStore, "_refresh_scrubbing", staticmethod(lambda: None)
    )
    store = TranslatorStore(
        session, pointers=Pointers(), plugin_active=lambda _plugin: False
    )

    def run(settings, schema_lookup=_schema):
        return migration.migrate_legacy_settings(
            settings, store, digest_key=key.encode(), schema_lookup=schema_lookup
        )

    try:
        yield store, run
    finally:
        session.remove()
        cleanup()


@pytest.mark.parametrize(
    ("kind", "engine"),
    [
        ("openrouter", "ai_translator"),
        ("gemini", "ai_translator"),
        ("google_translate", "google_translate"),
        ("lingarr", "lingarr"),
        ("none", None),
        ("", None),
        ("None", None),
        (None, None),
        ("unsupported", None),
    ],
)
def test_populated_27_settings_and_second_boot(migration_store, kind, engine):
    store, run = migration_store
    settings = _settings(kind)
    receipt = run(settings)
    selected = store.get_instance(receipt["engine"]) if "engine" in receipt else None
    assert (selected.plugin_id if selected else None) == engine
    assert receipt.get("drain") == (selected.id if kind == "openrouter" else None)
    assert store.pointers() == (None, None)
    (ai,) = store.list_instances("ai_translator")
    first, second = store.list_connections(ai.id)
    expected = (
        ("gemini", "openrouter") if kind == "gemini" else ("openrouter", "gemini")
    )
    assert (first.backend_type, second.backend_type) == expected
    assert (bool(first.enabled), bool(second.enabled)) == (kind in ORIGINS, False)
    rows = {row.backend_type: row for row in (first, second)}
    assert rows["openrouter"].model == "google/gemini-2.5-flash-lite"
    assert store.settings_of(rows["openrouter"]) == {
        "temperature": 0.5,
        "reasoning": "medium",
        "routing": "custom",
        "provider_order": ["groq", "together"],
        "parallel_batches": 7,
    }
    assert rows["gemini"].model == "gemini-3.6-flash"
    assert store.settings_of(rows["gemini"]) == {"batch_size": 300}
    assert settings.gemini_batch_size == 450
    for backend, row in rows.items():
        assert not row.awaiting_secrets
        assert bool(
            store.secrets_for_request(
                (CONNECTION, row.id), frozenset({ORIGINS[backend]})
            )
        )
        assert not store.secrets_for_request(
            (CONNECTION, row.id), frozenset({"https://changed.invalid:443"})
        )
    secrets = database.TableTranslatorSecret
    before = store.session.execute(select(secrets.id, secrets.updated_at)).all()
    store.session.remove()
    assert run(settings) == receipt
    assert store.settings_of(store.get_connection(rows["gemini"].id, fresh=True)) == {
        "batch_size": 300
    }
    assert settings.gemini_batch_size == 450
    assert store.session.execute(select(secrets.id, secrets.updated_at)).all() == before
    assert [row.revision for row in store.list_connections(ai.id)] == [1, 1]


def test_later_fallback_edits_only_replace_migrated_values(migration_store):
    store, run = migration_store
    settings = _settings("gemini")
    receipt = run(settings)
    gemini, openrouter = store.list_connections(receipt["ai"])
    original_secret = store.secrets_for_request(
        (CONNECTION, gemini.id), frozenset({ORIGINS["gemini"]})
    )
    openrouter_settings = store.settings_of(openrouter)
    openrouter_settings["temperature"] = 0.8
    store.update_connection(
        openrouter.id,
        schema=_schema("openrouter"),
        model="example/user-picked",
        settings=openrouter_settings,
    )
    settings.openrouter_model = "example/changed-on-fallback"
    settings.openrouter_temperature = 0.2
    settings.openrouter_reasoning = "low"
    settings.gemini_keys = [uuid4().hex]
    run(settings)
    revised = store.get_connection(openrouter.id)
    assert revised.model == "example/user-picked"
    assert store.settings_of(revised)["temperature"] == 0.8
    assert store.settings_of(revised)["reasoning"] == "low"
    new_secret = store.secrets_for_request(
        (CONNECTION, gemini.id), frozenset({ORIGINS["gemini"]})
    )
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
    store.set_secret(
        owner, "api_key", user_key, destinations=frozenset({changed["openrouter"]})
    )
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
    (connection,) = store.list_connections(receipt["ai"])
    field = {**_schema("openrouter").fields[0], "required": True}
    manifest = service_manifest(
        "ai_translator",
        kind="translator",
        kind_api="bazarr.translator.v1",
        settings_version=1,
        settings={
            "fields": [],
            "backend_types": {
                "openrouter": {
                    "label": "OpenRouter",
                    "fields": [field, *_schema("openrouter").fields[1:]],
                    "endpoints": [ORIGINS["openrouter"]],
                }
            },
        },
    )
    assert bring_up_to_date(store, "ai_translator", manifest) is None
    row = store.get_connection(connection.id, fresh=True)
    assert row.enabled and row.awaiting_secrets
    origin = frozenset({ORIGINS["openrouter"]})
    assert not store.secrets_for_request((CONNECTION, row.id), origin)

    run(settings)
    assert not store.get_connection(row.id, fresh=True).awaiting_secrets
    assert bool(store.secrets_for_request((CONNECTION, row.id), origin))


def test_pending_google_pointer_respects_deferred_activation_and_prior_choice(
    migration_store, monkeypatch
):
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


def test_normal_boot_runs_after_hub_and_migrates_legacy_settings(
    migration_store, monkeypatch
):
    from app import config, startup
    from provider_hub import startup as hub
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import (
        startup as seed_startup,
        store as store_module,
        worker_binding,
    )

    store, _ = migration_store
    config_section = _settings("lingarr")
    monkeypatch.setattr(config, "settings", SimpleNamespace(translator=config_section))
    monkeypatch.setattr(database, "database", store.session)
    monkeypatch.setattr(store_module, "ConfigPointers", lambda: store._pointers)
    monkeypatch.setattr(runtime, "_runtime_tables_exist", lambda: True)
    monkeypatch.setattr(seed_startup, "start_google_from_seed", lambda: False)
    monkeypatch.setattr(seed_startup, "start_ai_translator_from_seed", lambda: False)
    monkeypatch.setattr(seed_startup, "pending_google_seed_release", lambda: None)
    monkeypatch.setattr(worker_binding, "sweep_removed_plugins", lambda: None)
    monkeypatch.setattr(database, "upgrade_languages_profile_values", lambda: None)
    monkeypatch.setattr(
        database, "fix_languages_profiles_with_duplicate_ids", lambda: None
    )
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
    assert events == ["database", "runtime", "hub"]
    (lingarr,) = store.list_instances("lingarr")
    assert store.pointers() == (lingarr.id, None)
    assert store.settings_of(lingarr)["server_url"] == "http://lingarr.invalid:9876"


@pytest.fixture
def boot(migration_store, monkeypatch):
    from app import config
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import store as store_module

    store, _ = migration_store
    section = _settings("gemini")
    section.runtime_v2 = True
    monkeypatch.setattr(config, "settings", SimpleNamespace(translator=section))
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(database, "database", store.session)
    monkeypatch.setattr(store_module, "ConfigPointers", lambda: store._pointers)
    monkeypatch.setattr(runtime, "_runtime_tables_exist", lambda: True)
    monkeypatch.setattr(migration, "_official_schema", _schema)
    return section


def _receipt(store):
    entry = store.session.get(
        database.TableTranslatorLegacyMigration, 1, populate_existing=True
    )
    return None if entry is None else json.loads(entry.receipt)


def _assert_equal_credentials(actual, expected):
    if actual != expected:
        pytest.fail(
            "The stored credential did not match the expected fixture", pytrace=False
        )


def _assert_secret_matches(store, row, name, value):
    origin = frozenset({ORIGINS[row.backend_type]})
    _assert_equal_credentials(
        store.secrets_for_request((CONNECTION, row.id), origin).get(name), value
    )


def test_fallback_edit_while_schema_unavailable_preserves_bound_and_optional_values(
    migration_store,
):
    store, run = migration_store
    settings = _settings("openrouter")
    receipt = run(settings)
    row = store.get_connection(receipt["connections"]["openrouter"]["id"])
    optional = {**store.settings_of(row), "optional_retained": "user-choice"}
    store.update_connection(row.id, schema=_schema("openrouter"), settings=optional)
    settings.openrouter_model = "example/changed-on-fallback"
    settings.openrouter_temperature = 0.7

    run(settings, lambda _kind: None)
    _assert_secret_matches(store, row, "api_key", settings.openrouter_api_key)
    assert not store.get_connection(row.id, fresh=True).awaiting_secrets

    run(settings)
    row = store.get_connection(row.id, fresh=True)
    assert row.model == settings.openrouter_model
    assert store.settings_of(row) == {**optional, "temperature": 0.7}
    _assert_secret_matches(store, row, "api_key", settings.openrouter_api_key)


@pytest.mark.parametrize("keep_data", [False, True])
def test_removing_pending_plugin_preserves_rollback_credential(
    migration_store, boot, monkeypatch, keep_data
):
    from provider_hub.kinds import translator
    from subtitles.tools.translate.runtime import worker_binding

    store, run = migration_store
    original = list(boot.gemini_keys)
    receipt = run(boot, lambda _kind: None)
    monkeypatch.setattr(translator, "_store", lambda: store)
    monkeypatch.setattr(worker_binding, "plugin_kept", lambda _plugin: None)
    monkeypatch.setattr(worker_binding, "plugin_removed", lambda _plugin: None)
    translator.TranslatorKind().after_removed("ai_translator", keep_data=keep_data)
    _assert_equal_credentials(boot.gemini_keys, original)

    receipt = run(boot)
    rows = store.list_connections(receipt["ai"])
    if keep_data:
        gemini, _ = rows
        _assert_secret_matches(store, gemini, "api_keys", json.dumps(original))
    else:
        assert not rows and not store.list_instances()


@pytest.mark.parametrize("replacement_plugin", ["ai_translator", "lingarr"])
def test_crash_after_engine_deletion_cannot_attach_to_reused_id(
    migration_store, boot, replacement_plugin
):
    store, run = migration_store
    boot.openrouter_api_key = ""
    receipt = run(boot)
    old_id = receipt["ai"]
    # The row delete committed, but pointer settlement and credential retirement never ran.
    store._delete_instance_rows(old_id)
    replacement = store.create_instance(replacement_plugin)
    if replacement.id != old_id:
        with store.transaction():
            store.session.execute(
                update(database.TableTranslatorEngineInstance)
                .where(database.TableTranslatorEngineInstance.id == replacement.id)
                .values(id=old_id)
            )
    store.session.remove()
    boot.openrouter_api_key = uuid4().hex
    migration.start_legacy_migration()
    assert store.get_instance(old_id, fresh=True).plugin_id == replacement_plugin
    assert not store.list_connections(old_id)
    assert store.pointers() == (None, None)


@pytest.mark.parametrize("old_state", ["pending", "bound", "retired"])
def test_a_local_id_only_receipt_does_not_reclaim_rows(
    migration_store, boot, old_state
):
    from secret_store import get_master_key

    store, run = migration_store
    boot.openrouter_api_key = ""
    bound = old_state != "pending"
    saved = run(boot, _schema if bound else lambda _kind: None)
    (connection,) = store.list_connections(saved["ai"])
    record = saved["connections"]["gemini"]
    original = list(boot.gemini_keys)
    source = migration._fingerprint(
        get_master_key().encode(), "api_keys", json.dumps(original)
    )
    # The first local writer stored the normalized source and, if applied, its bound hash.
    with store.transaction():
        entry = store.session.get(database.TableTranslatorLegacyMigration, 1)
        entry.receipt = json.dumps(
            {
                "ai": saved["ai"],
                "engine": saved["engine"],
                "select": True,
                "connections": {
                    "gemini": {
                        "id": record["id"],
                        "fields": record["fields"],
                        "source": source,
                        **({"bound": source} if bound else {}),
                        **({"retired": True} if old_state == "retired" else {}),
                    }
                },
            }
        )
    store.session.remove()
    assert (
        migration.pending_secret_field(store, store.get_connection(connection.id))
        is None
    )
    boot.gemini_model = "example/legacy-change"
    if old_state == "retired":
        # This still has the old normalized hash but is a different raw snapshot.
        boot.gemini_keys = [*original, original[0]]
    expected_fallback = list(boot.gemini_keys)
    for _ in range(2):
        migration.start_legacy_migration()
    row = store.get_connection(connection.id, fresh=True)
    assert store.pointers() == (None, None)
    assert row.model != boot.gemini_model
    if bound:
        _assert_secret_matches(store, row, "api_keys", json.dumps(original))
    else:
        assert not store.secret_summary((CONNECTION, row.id), frozenset())
    _assert_equal_credentials(boot.gemini_keys, expected_fallback)
    assert "select" not in _receipt(store)


def test_reused_connection_id_keeps_its_own_settings_and_secrets(migration_store, boot):
    store, run = migration_store
    boot.openrouter_api_key = ""
    receipt = run(boot)
    connection_id = receipt["connections"]["gemini"]["id"]
    original = store.get_connection(connection_id)
    model, saved_settings = original.model, store.settings_of(original)
    store.delete_connection(connection_id)
    replacement = store.add_connection(
        receipt["ai"], "gemini", model=model, settings=saved_settings
    )
    if replacement.id != connection_id:
        with store.transaction():
            store.session.execute(
                update(database.TableTranslatorConnection)
                .where(database.TableTranslatorConnection.id == replacement.id)
                .values(id=connection_id)
            )
    store.session.remove()
    boot.gemini_model = "example/fallback-new"
    boot.gemini_batch_size = 4500
    boot.gemini_keys = [uuid4().hex]
    run(boot)
    row = store.get_connection(connection_id, fresh=True)
    assert row.model == model
    assert store.settings_of(row) == saved_settings
    assert not store.secret_summary((CONNECTION, connection_id), frozenset())


def test_user_field_changes_stay_owned_after_fallback_values_match(migration_store):
    store, run = migration_store
    settings = _settings("openrouter")
    receipt = run(settings)
    row = store.get_connection(receipt["connections"]["openrouter"]["id"])
    picked = "example/user-picked"
    store.update_connection(
        row.id,
        schema=_schema("openrouter"),
        model=picked,
        settings={**store.settings_of(row), "temperature": 0.8},
    )
    settings.openrouter_model, settings.openrouter_temperature = picked, 0.8
    run(settings)
    store.session.remove()
    settings.openrouter_model, settings.openrouter_temperature = (
        "example/new-fallback",
        0.2,
    )
    settings.openrouter_reasoning = "low"
    run(settings)
    revised = store.get_connection(row.id, fresh=True)
    assert revised.model == picked
    assert store.settings_of(revised)["temperature"] == 0.8
    assert store.settings_of(revised)["reasoning"] == "low"


@pytest.mark.parametrize("active_first", [False, True])
@pytest.mark.parametrize(
    ("kind", "limit"), [("openrouter", {"max_length": 8}), ("gemini", {"max_items": 1})]
)
def test_active_manifest_limits_apply_before_credential_binding(
    migration_store, active_first, kind, limit
):
    store, run = migration_store
    settings = _settings(kind)

    def limited(backend):
        schema = _schema(backend)
        field, *others = schema.fields
        return DestinationSchema(
            fields=({**field, **limit}, *others), endpoints=schema.endpoints
        )

    if not active_first:
        run(settings, lambda _kind: None)
    receipt = run(settings, limited)
    row = store.get_connection(receipt["connections"][kind]["id"], fresh=True)
    assert row.awaiting_secrets
    assert not store.secret_summary((CONNECTION, row.id), frozenset())
    assert "bound" not in receipt["connections"][kind]
    run(settings)
    assert not store.get_connection(row.id, fresh=True).awaiting_secrets


def test_official_installation_must_supply_its_own_manifest(monkeypatch):
    from plugin_platform_helpers import service_manifest
    from provider_hub import state

    manifest = service_manifest(
        "ai_translator",
        kind="translator",
        kind_api="bazarr.translator.v1",
        settings_version=1,
        settings={
            "fields": [],
            "backend_types": {
                "openrouter": {
                    "label": "OpenRouter",
                    "fields": list(_schema("openrouter").fields),
                    "endpoints": [ORIGINS["openrouter"]],
                }
            },
        },
    )
    row = {
        "kind": "translator",
        "state": "active",
        "trusted": True,
        "source_id": "official_plugins",
        "active_version": manifest["version"],
        "manifest": manifest,
    }
    source = {"trusted": True}
    monkeypatch.setattr(
        state,
        "load_state_strict",
        lambda: {
            "catalog_sources": {"official_plugins": source},
            "installations": {"ai_translator": row},
        },
    )
    assert migration._official_schema("openrouter") is not None
    source["trusted"] = False
    assert migration._official_schema("openrouter") is None
    source["trusted"] = True
    manifest["id"] = "different_translator"
    manifest["provider_id"] = "different_translator"
    assert migration._official_schema("openrouter") is None


class InjectedCrash(RuntimeError):
    pass


def _settings_service(store, kind, schema=None):
    from plugin_platform_helpers import service_manifest
    from subtitles.tools.translate.runtime.settings_service import (
        InstalledPlugin,
        TranslatorSettingsService,
    )

    schema = schema or _schema(kind)
    manifest = service_manifest(
        "ai_translator",
        kind="translator",
        kind_api="bazarr.translator.v1",
        settings_version=1,
        settings={
            "fields": [],
            "backend_types": {
                kind: {
                    "label": kind,
                    "fields": list(schema.fields),
                    "endpoints": list(schema.endpoints),
                }
            },
        },
    )
    plugin = InstalledPlugin(
        "ai_translator", "AI Translator", manifest["version"], True, manifest
    )
    return TranslatorSettingsService(store, plugin_lookup={"ai_translator": plugin}.get)


def test_fallback_model_change_checks_the_complete_candidate(migration_store, boot):
    store, run = migration_store
    schema = _schema("openrouter")
    schema = DestinationSchema(
        fields=(
            *schema.fields,
            {
                "key": "extra",
                "type": "text",
                "required": True,
                "show_if": {"key": "model", "equals": "example/special"},
            },
        ),
        endpoints=schema.endpoints,
    )

    def lookup(kind):
        return schema if kind == "openrouter" else _schema(kind)

    receipt = run(boot, lookup)
    connection_id = receipt["connections"]["openrouter"]["id"]
    row = store.get_connection(connection_id)
    original_model, revision = row.model, row.revision
    boot.openrouter_model = "example/special"

    run(boot, lookup)
    store.session.remove()
    row = store.get_connection(connection_id)
    assert (row.model, row.revision) == (original_model, revision)
    assert not row.awaiting_secrets
    _assert_secret_matches(store, row, "api_key", boot.openrouter_api_key)

    service = _settings_service(store, "openrouter", schema)
    service.update_connection(
        row.id, {"expected_revision": row.revision, "values": {"extra": "supplied"}}
    )
    run(boot, lookup)
    row = store.get_connection(connection_id, fresh=True)
    assert row.model == "example/special"
    assert store.settings_of(row)["extra"] == "supplied"
    assert not row.awaiting_secrets


@pytest.mark.parametrize("user_cleared", [False, True])
def test_model_change_uses_cleared_credential_on_boot(
    migration_store, boot, monkeypatch, user_cleared
):
    store, _ = migration_store
    boot.translator_type = "openrouter"
    schema = _schema("openrouter")
    secret, *fields = schema.fields
    schema = DestinationSchema(
        fields=(
            {
                **secret,
                "required": True,
                "show_if": {"key": "model", "equals": "example/requires-key"},
            },
            *fields,
        ),
        endpoints=schema.endpoints,
    )
    monkeypatch.setattr(
        migration,
        "_official_schema",
        lambda kind: schema if kind == "openrouter" else _schema(kind),
    )
    migration.start_legacy_migration()
    before = _receipt(store)["connections"]["openrouter"]
    row = store.get_connection(before["id"])
    original_model = row.model
    service = _settings_service(store, "openrouter", schema)
    service.update_connection(
        row.id, {"expected_revision": row.revision, "values": {"temperature": 0.8}}
    )
    if user_cleared:
        service.update_connection(
            row.id, {"expected_revision": row.revision, "clear_secrets": ["api_key"]}
        )
        boot.openrouter_api_key = uuid4().hex
    else:
        boot.openrouter_api_key = ""
    boot.openrouter_model, boot.openrouter_temperature = "example/requires-key", 0.2

    for _ in range(2):
        store.session.remove()
        migration.start_legacy_migration()
        row = store.get_connection(before["id"], fresh=True)
        assert row.model == original_model
        assert store.settings_of(row)["temperature"] == 0.8
        if user_cleared:
            assert not store.secret_summary((CONNECTION, row.id), frozenset())
        else:
            # Once bound and cleaned up from config.yaml, subsequent boots preserve the bound secret and model.
            assert store.secret_summary((CONNECTION, row.id), frozenset())
        record = _receipt(store)["connections"]["openrouter"]
        assert record["retired"] is True
        assert "temperature" not in record["fields"]


def test_unrelated_settings_save_holds_dispatch_until_credential_binding(
    migration_store, boot, translator_hub, tmp_path, monkeypatch
):
    from provider_hub import service as hub_service, state
    from provider_hub.kinds.translator import register_when_enabled
    from subtitles.tools.translate.runtime.dispatch import GateClosed, JobSpec
    from subtitles.tools.translate.runtime.store import default_plugin_active
    from translator_dispatch_helpers import Env, manifest, tables

    store, run = migration_store
    register_when_enabled()
    saved = state.default_state()
    saved["installations"]["ai_translator"] = {
        "kind": "translator",
        "state": "active",
        "active_version": "1.0.0",
        "manifest": manifest(),
        "source_id": "official",
        "origin": "catalog",
        "enabled": True,
    }
    state.save_state(saved)
    boot.translator_type = "openrouter"
    schema = _schema("openrouter")
    api_key, *fields = schema.fields
    schema = DestinationSchema(
        fields=(
            {**api_key, "max_length": 16},
            *fields,
            {
                "key": "other_secret",
                "type": "secret",
            },
        ),
        endpoints=schema.endpoints,
    )
    receipt = run(boot, lambda kind: schema if kind == "openrouter" else _schema(kind))
    row = store.get_connection(receipt["connections"]["openrouter"]["id"])
    service = _settings_service(store, "openrouter", schema)
    assert row.awaiting_secrets and row.enabled

    service.update_connection(
        row.id,
        {
            "expected_revision": row.revision,
            "values": {
                "temperature": 0.8,
                "other_secret": uuid4().hex,
            },
        },
    )
    connection_id = row.id
    store.session.remove()
    row = store.get_connection(connection_id)
    assert row.awaiting_secrets and row.enabled
    assert store.settings_of(row)["temperature"] == 0.8
    assert "api_key" not in store.secret_summary((CONNECTION, row.id), frozenset())

    database.Base.metadata.create_all(store.session.get_bind(), tables=tables())
    monkeypatch.setattr(store, "_plugin_active", default_plugin_active)
    gemini = store.get_connection(receipt["connections"]["gemini"]["id"])
    store.update_connection(gemini.id, schema=_schema("gemini"), enabled=True)
    assert store.instance_configured(store.get_instance(row.instance_id))

    def pinned(source):
        return JobSpec(
            source, "target", ["line"], "en", pinned_connection_id=connection_id
        )

    env = Env(store.session, tmp_path)
    try:
        dispatcher = env.dispatcher(store=store)
        with pytest.raises(
            GateClosed, match="back end that was picked cannot be used"
        ) as closed:
            dispatcher.run(pinned("pending"))
        assert closed.value.cause == gate.NOT_CONFIGURED
        assert env.served() == []

        user_key = uuid4().hex[:16]
        service.update_connection(
            row.id, {"expected_revision": row.revision, "values": {"api_key": user_key}}
        )
        store.session.remove()
        run(boot)
        row = store.get_connection(connection_id)
        assert not row.awaiting_secrets
        _assert_secret_matches(store, row, "api_key", user_key)
        outcome = dispatcher.run(pinned("bound"))
        outcome.complete()
        assert outcome.lines == ["[en] line"]

        assert (
            hub_service.update_provider("ai_translator", enabled=False)["enabled"]
            is False
        )
        with pytest.raises(
            GateClosed, match="plugin is not installed or is turned off"
        ) as closed:
            dispatcher.run(pinned("disabled"))
        assert closed.value.cause == gate.NOT_CONFIGURED
        assert env.served() == [str(connection_id)]

        assert (
            hub_service.update_provider("ai_translator", enabled=True)["enabled"]
            is True
        )
        outcome = dispatcher.run(pinned("reenabled"))
        outcome.complete()
        assert outcome.lines == ["[en] line"]
        assert env.served() == [str(connection_id)] * 2
    finally:
        env.close()


def test_late_fallback_does_not_duplicate_a_user_connection(migration_store, boot):
    store, run = migration_store
    boot.translator_type = "openrouter"
    boot.gemini_keys = []
    receipt = run(boot)
    row = store.add_connection(
        receipt["ai"], "gemini", model="example/user-model", settings={"batch_size": 45}
    )
    row_id = row.id
    boot.gemini_keys = [uuid4().hex]

    for _ in range(2):
        run(boot)
        (gemini,) = [
            row
            for row in store.list_connections(receipt["ai"])
            if row.backend_type == "gemini"
        ]
        assert (gemini.id, gemini.model, store.settings_of(gemini)["batch_size"]) == (
            row_id,
            "example/user-model",
            45,
        )
        assert not store.secret_summary((CONNECTION, gemini.id), frozenset())


@pytest.fixture
def translator_hub(migration_store, boot, tmp_path, monkeypatch):
    from app import config, startup
    from provider_hub import kinds, registry, service, state, state_store
    from provider_hub.kinds import translator
    from subtitles.tools.translate import runtime

    store, _ = migration_store
    hub_path = tmp_path / "hub" / "state.json"
    hub_path.parent.mkdir()
    monkeypatch.delenv("BAZARR_PROVIDER_HUB_STATE", raising=False)
    monkeypatch.setattr(state_store, "_engine_override", store.session.get_bind())
    monkeypatch.setattr(state_store, "_ready", {})
    monkeypatch.setattr(state_store, "legacy_state_path", lambda: hub_path)
    monkeypatch.setattr(state, "state_file", lambda: hub_path)
    for name in (
        "migrate_db",
        "upgrade_languages_profile_values",
        "fix_languages_profiles_with_duplicate_ids",
    ):
        monkeypatch.setattr(database, name, lambda *_: None)
    for name in (
        "autoinstall_enabled_builtins",
        "reconcile_plugin_environments",
        "enforce_activation_needs",
        "discard_local_package_uploads",
    ):
        monkeypatch.setattr(service, name, lambda: None)
    monkeypatch.setattr(registry, "register_active_provider_classes", lambda: [])
    monkeypatch.setattr(runtime, "run_startup_tasks", lambda: None)
    monkeypatch.setattr(
        config.settings, "general", SimpleNamespace(enabled_providers=[]), raising=False
    )
    monkeypatch.setattr(
        kinds,
        "_KINDS",
        {key: value for key, value in kinds._KINDS.items() if key != "translator"},
    )

    def start():
        store.session.remove()
        translator.register_when_enabled()
        assert startup.prepare_database_and_plugins(None)

    return hub_path, start


def _development_translator_removal(
    hub_path, manifest, *, source_id, source_bound=True, delete_data=None, removed=True
):
    from provider_hub import state

    saved = state.default_state()
    if source_id == "development":
        catalog_url = "https://catalog.example.test/development.json"
        saved["catalog_sources"][source_id] = {
            "url": catalog_url,
            "enabled": True,
            "trusted": False,
        }
        manifest = {
            **manifest,
            "source": {**manifest["source"], "catalog_url": catalog_url},
        }
    plugin_id = manifest["id"]
    row = {
        "provider_id": plugin_id,
        "name": manifest["name"],
        "kind": "translator",
        "state": "removed" if removed else "active",
        "pending_restart": removed,
        "active_version": manifest["version"],
        "manifest": manifest,
        "active_path": str(hub_path.parent / "old-bundle"),
        "python_path": str(hub_path.parent / "old-python"),
        "staged_version": None,
        "staged_path": None,
        "staged_python_path": None,
        "staged_manifest": None,
        "last_error": None,
        "origin": "catalog",
        "source_id": source_id,
        "source_bound": source_bound,
        "trusted": source_id in ("official", "official_plugins"),
        "config": {},
    }
    if delete_data is not None:
        row.update(
            delete_release_data=delete_data,
            data_worker_cleanup_pending=True,
            pending_restart=False,
        )
        if not delete_data:
            saved["kept_data"][plugin_id] = {
                "kind": "translator",
                "source_id": source_id,
                "origin": "catalog",
            }
    else:
        saved.pop("kept_data", None)
        saved.pop("plugin_envs", None)
    saved["installations"][plugin_id] = row
    # The development writer stored this row inline in state.json. The first real boot imports it.
    hub_path.write_text(json.dumps(saved), encoding="utf-8")
    data = hub_path.parent / "run" / plugin_id / "data"
    data.mkdir(parents=True)
    (data / "fixture").write_text("synthetic worker data", encoding="utf-8")
    return data


@pytest.mark.parametrize("active", ["gemini", "openrouter"])
@pytest.mark.parametrize(
    "delete_data", [None, False, True], ids=["development", "keep", "delete"]
)
def test_startup_recovers_removed_translator_with_an_old_hub_row(
    migration_store, boot, translator_hub, monkeypatch, active, delete_data
):
    from provider_hub import service, state
    from subtitles.tools.translate.runtime.worker_binding import KEPT_MARKER
    from translator_dispatch_helpers import manifest

    store, _ = migration_store
    boot.translator_type = active
    gemini_keys, openrouter_key = list(boot.gemini_keys), boot.openrouter_api_key
    engine = store.create_instance("ai_translator")
    connection = store.add_connection(engine.id, "gemini", model="example/user-model")
    connection_id = connection.id
    store.set_secret(
        (CONNECTION, connection_id),
        "api_keys",
        json.dumps(gemini_keys),
        destinations=frozenset({ORIGINS["gemini"]}),
    )
    assert _receipt(store) is None

    hub_path, start = translator_hub
    worker_data = _development_translator_removal(
        hub_path, manifest(), source_id="official", delete_data=delete_data
    )
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: False)
    start()
    assert "ai_translator" in state.load_state_strict()["installations"]
    assert store.pointers() == (None, None)
    assert _receipt(store) is None
    assert (worker_data / "fixture").is_file()
    _assert_secret_matches(
        store, store.get_connection(connection_id), "api_keys", json.dumps(gemini_keys)
    )

    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: True)
    for _ in range(2):
        start()
        saved = state.load_state_strict()
        assert "ai_translator" not in saved["installations"]
        assert saved[state.TRANSLATOR_MIGRATION_SUPPRESSED]["ai_translator"] is True
        assert store.pointers() == (None, None)
        assert not (_receipt(store) or {}).get("select")
        if delete_data:
            assert not store.list_instances("ai_translator")
            assert not store.secret_summary((CONNECTION, connection_id), frozenset())
            assert not worker_data.exists()
        else:
            kept = store.get_connection(connection_id)
            assert kept.model == "example/user-model"
            _assert_secret_matches(store, kept, "api_keys", json.dumps(gemini_keys))
            assert (worker_data / "fixture").is_file()
            assert (worker_data.parent / KEPT_MARKER).exists()
        # With no import receipt there is no proof either legacy field was bound to a deleted row.
        _assert_equal_credentials(boot.gemini_keys, gemini_keys)
        _assert_equal_credentials(boot.openrouter_api_key, openrouter_key)


@pytest.mark.parametrize(
    "before_cleanup", [False, True], ids=["after-boot", "before-boot"]
)
@pytest.mark.parametrize(
    ("source_id", "source_bound"),
    [
        ("official_plugins", True),
        ("development", True),
        (None, True),
        ("official_plugins", False),
    ],
    ids=["same-owner", "different-owner", "unknown-owner", "unbound-source"],
)
def test_explicit_reinstall_respects_development_removal_ownership(
    migration_store,
    boot,
    translator_hub,
    monkeypatch,
    before_cleanup,
    source_id,
    source_bound,
):
    from provider_hub import service, state
    from provider_hub.kinds import translator
    from translator_dispatch_helpers import manifest

    store, _ = migration_store
    engine = store.create_instance("ai_translator")
    connection = store.add_connection(engine.id, "gemini", model="example/user-model")
    connection_id = connection.id
    keys = boot.gemini_keys
    store.set_secret(
        (CONNECTION, connection_id),
        "api_keys",
        json.dumps(keys),
        destinations=frozenset({ORIGINS["gemini"]}),
    )
    hub_path, start = translator_hub
    worker_data = _development_translator_removal(
        hub_path,
        manifest(),
        source_id=source_id,
        source_bound=source_bound,
        delete_data=None if source_bound else False,
    )
    same_owner = source_id == "official_plugins" and source_bound
    translator.register_when_enabled()
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: False)
    if not before_cleanup:
        start()
    replacement, checked_data = _replacement_translator(hub_path, monkeypatch)

    if before_cleanup:
        with pytest.raises(
            service.ProviderHubInstallError, match="removal is still being cleaned up"
        ):
            service.stage_install(replacement, source_id="official_plugins")
        assert (worker_data / "fixture").is_file()
        assert store.get_connection(connection_id, fresh=True) is not None
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: True)
    if not before_cleanup:
        start()
        kept = state.load_state_strict()["kept_data"]["ai_translator"]
        assert kept.get("source_id") == (source_id if source_bound else None)
    row = service.stage_install(replacement, source_id="official_plugins")
    assert (row["state"], row["active_version"], row["enabled"]) == (
        "staged",
        None,
        True,
    )
    store.session.remove()
    (current,) = store.list_instances("ai_translator")
    if same_owner:
        (kept,) = store.list_connections(current.id)
        assert kept.id == connection_id
        _assert_secret_matches(store, kept, "api_keys", json.dumps(keys))
        assert (worker_data / "fixture").is_file()
    else:
        assert not store.list_connections(current.id)
        assert not store.secret_summary((CONNECTION, connection_id), frozenset())
        assert not worker_data.exists()
    start()
    assert (
        state.load_state_strict()["installations"]["ai_translator"]["state"] == "active"
    )
    assert checked_data == [same_owner] * 2
    assert store.pointers() == (None, None)


def _replacement_translator(hub_path, monkeypatch):
    from provider_hub import service, state
    from provider_hub.kinds import translator
    from translator_dispatch_helpers import manifest

    replacement = {**manifest(), "permissions": ["data_dir"]}
    state.mutate_state(
        lambda saved: saved["catalog_entries"].update(
            {
                "official_plugins:ai_translator": {
                    "provider_id": "ai_translator",
                    "version": replacement["version"],
                    "manifest": replacement,
                    "source": "official_plugins",
                    "trusted": True,
                },
            }
        )
    )
    hub = hub_path.parent
    bundle = (
        hub
        / "bundles"
        / "ai_translator"
        / replacement["version"]
        / replacement["source"]["commit"]
    )
    python = hub / "envs" / "ai_translator" / "fixture" / "bin" / "python"
    bundle.mkdir(parents=True)
    (bundle / "service.py").write_bytes(b"class Service: pass\n")
    python.parent.mkdir(parents=True)
    python.touch()

    class SyntheticEnvironment:
        def __init__(self, _root):
            pass

        def install(self, _validated, **_kwargs):
            return python.parent.parent

    monkeypatch.setattr(service.seed, "select_release", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(service, "_fetch_bundle", lambda *_args: bundle)
    monkeypatch.setattr(service, "PluginEnvironment", SyntheticEnvironment)
    checked_data = []

    def smoke_test(*_args, data_dir, **_kwargs):
        checked_data.append((data_dir / "fixture").is_file())

    monkeypatch.setattr(translator.TranslatorKind, "smoke_test", smoke_test)
    from provider_hub import kinds

    monkeypatch.setattr(
        kinds.get_kind(kinds.TRANSLATOR), "attach_policy", kinds.ATTACH_ON_RESTART
    )
    return replacement, checked_data


def _run_queued_uninstall(monkeypatch, *, keep_data):
    from importlib import import_module

    from provider_hub import jobs

    queue_module = import_module("app.jobs_queue")
    monkeypatch.setattr(queue_module, "_job_event", lambda *_: None)
    monkeypatch.setattr(
        queue_module,
        "settings",
        SimpleNamespace(general=SimpleNamespace(concurrent_jobs=1)),
    )
    monkeypatch.setattr(
        queue_module.JobsQueue, "_flush_progress_loop", lambda self: None
    )
    queue = queue_module.JobsQueue()
    monkeypatch.setattr(jobs, "jobs_queue", queue)
    job_id = jobs.queue_uninstall("ai_translator", keep_data=keep_data)
    assert queue._run_job(queue._reserve_next_job())
    assert queue.get_job_status(job_id) == "completed"


@pytest.mark.parametrize(
    ("before_callback", "layout"),
    [(False, "release"), (True, "legacy"), (True, "tmp-only")],
    ids=["completed", "before-callback", "tmp-only"],
)
def test_queued_delete_clears_translator_runtime_before_reinstall(
    translator_hub, monkeypatch, before_callback, layout
):
    from provider_hub import datadir, detach, service, state
    from provider_hub.kinds import translator
    from provider_hub.runtime.pool import WorkerDefinition, WorkerPool, WorkerState
    from provider_hub.runtime.testing.fake_translator import (
        fake_translator_command,
        fake_translator_env,
    )
    from subtitles.tools.translate.runtime import worker_binding, workers
    from test_translator_worker_binding import _translate
    from translator_dispatch_helpers import manifest

    hub_path, _ = translator_hub
    old = manifest()
    if layout == "release":
        old["permissions"] = ["data_dir"]
    worker_data = _development_translator_removal(
        hub_path, old, source_id="development", removed=False
    )
    if layout == "release":
        key = "a" * 32
        active_data = datadir.release_path(hub_path.parent, "ai_translator", key)
        active_data.mkdir(parents=True)
        (active_data / "fixture").touch()
        state.mutate_state(
            lambda saved: saved["installations"]["ai_translator"].update(
                active_data_key=key
            )
        )
        assert (
            state.load_state_strict()["installations"]["ai_translator"][
                "active_data_key"
            ]
            == key
        )
    if layout == "tmp-only":
        datadir.remove(worker_data)
    temp = worker_data.parent / "tmp"
    temp.mkdir()
    (temp / "fixture").write_text("synthetic worker temp", encoding="utf-8")
    translator.register_when_enabled()
    replacement, checked_data = _replacement_translator(hub_path, monkeypatch)
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: True)
    callbacks = []
    if before_callback:

        def delay_callback(drains, finish, *, name):
            callbacks.append((drains, finish))

        monkeypatch.setattr(detach, "when_drained", delay_callback)

    with WorkerPool() as pool:
        definition = WorkerDefinition(
            "ai_translator",
            kind="translator",
            command=fake_translator_command(),
            env=fake_translator_env({"*": [{"wait_cancel": True}]}),
        )
        port = workers.PoolWorkers(pool, lambda _: definition)
        monkeypatch.setattr(worker_binding, "_port", port)
        monkeypatch.setattr(
            worker_binding, "_definitions", worker_binding.TranslatorWorkers()
        )
        pool.register(
            WorkerDefinition(
                "innocent", kind="translator", command=fake_translator_command()
            )
        )
        pool.warm("innocent")
        innocent_pid = pool.status()["workers"]["innocent"]["pid"]
        unrelated_file = worker_data.parent.parent / "innocent" / "tmp" / "fixture"
        unrelated_file.parent.mkdir(parents=True)
        unrelated_file.write_text("another worker", encoding="utf-8")
        held = (
            _translate(port, plugin="ai_translator") if layout == "tmp-only" else None
        )
        _run_queued_uninstall(monkeypatch, keep_data=False)
        assert detach.wait_idle(timeout=5)
        if held is not None:
            with pytest.raises(
                service.ProviderHubInstallError,
                match="removal is still being cleaned up",
            ):
                service.stage_install(replacement, source_id="official_plugins")
            assert not held.done()
            assert (temp / "fixture").is_file()
            held.cancel("test finished with old worker")
        if before_callback:
            assert (
                state.load_state_strict()["installations"]["ai_translator"]["state"]
                == "removed"
            )
            for drains, _ in callbacks:
                for drain in drains:
                    drain.join(5)
                    assert not drain.is_alive()
        else:
            assert "ai_translator" not in state.load_state_strict()["installations"]
        if layout == "tmp-only":
            with monkeypatch.context() as patch:
                patch.setattr(service, "_previous_workers_stopped", lambda: False)
                with pytest.raises(
                    service.ProviderHubInstallError,
                    match="removal is still being cleaned up",
                ):
                    service.stage_install(replacement, source_id="official_plugins")
                assert (temp / "fixture").is_file()
        assert (
            service.stage_install(replacement, source_id="official_plugins")["state"]
            == "staged"
        )
        assert not temp.exists()
        assert not worker_data.exists()
        if layout == "release":
            assert not active_data.exists()
        assert checked_data == [False]
        # A delayed callback must leave a new release's runtime files alone.
        temp.mkdir(parents=True)
        sample = temp / "new"
        sample.write_text("replacement", encoding="utf-8")
        for _, finish in callbacks:
            finish()
        assert sample.read_text(encoding="utf-8") == "replacement"
        assert unrelated_file.read_text(encoding="utf-8") == "another worker"
        assert pool.state("innocent") == WorkerState.READY
        assert pool.status()["workers"]["innocent"]["pid"] == innocent_pid


@pytest.mark.parametrize(
    ("source_id", "source_bound", "removed", "old_keep"),
    [
        ("official_plugins", True, False, None),
        ("development", True, False, None),
        ("official_plugins", False, True, None),
        (None, True, True, None),
        ("official_plugins", False, True, False),
    ],
    ids=[
        "same-owner",
        "different-owner",
        "unbound-retry",
        "unknown-retry",
        "old-unbound-record",
    ],
)
def test_queued_keep_records_only_the_proven_translator_owner(
    migration_store,
    boot,
    translator_hub,
    monkeypatch,
    source_id,
    source_bound,
    removed,
    old_keep,
):
    from provider_hub import detach, service, state
    from provider_hub.kinds import translator
    from translator_dispatch_helpers import manifest

    store, _ = migration_store
    engine = store.create_instance("ai_translator")
    connection = store.add_connection(engine.id, "gemini", model="example/user-model")
    connection_id = connection.id
    keys = json.dumps(boot.gemini_keys)
    store.set_secret(
        (CONNECTION, connection_id),
        "api_keys",
        keys,
        destinations=frozenset({ORIGINS["gemini"]}),
    )
    hub_path, _ = translator_hub
    worker_data = _development_translator_removal(
        hub_path,
        manifest(),
        source_id=source_id,
        source_bound=source_bound,
        removed=removed,
        delete_data=old_keep,
    )
    temp = worker_data.parent / "tmp"
    temp.mkdir()
    (temp / "fixture").touch()
    translator.register_when_enabled()
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: True)

    _run_queued_uninstall(monkeypatch, keep_data=True)
    assert detach.wait_idle(timeout=5)
    saved = state.load_state_strict()
    assert "ai_translator" not in saved["installations"]
    assert saved["kept_data"]["ai_translator"].get("source_id") == (
        source_id if source_bound else None
    )
    assert (worker_data / "fixture").exists()
    assert (temp / "fixture").exists()
    replacement, checked_data = _replacement_translator(hub_path, monkeypatch)
    assert (
        service.stage_install(replacement, source_id="official_plugins")["state"]
        == "staged"
    )

    store.session.remove()
    same_owner = source_id == "official_plugins" and source_bound
    if same_owner:
        _assert_secret_matches(
            store, store.get_connection(connection_id), "api_keys", keys
        )
    else:
        assert not store.secret_summary((CONNECTION, connection_id), frozenset())
    assert (worker_data / "fixture").exists() is same_owner
    assert (temp / "fixture").exists() is same_owner
    assert checked_data == [same_owner]


def test_install_rollback_does_not_suppress_legacy_migration(
    migration_store, translator_hub
):
    from provider_hub import service, state
    from provider_hub.kinds.translator import register_when_enabled
    from translator_dispatch_helpers import manifest

    store, _ = migration_store
    _, start = translator_hub
    register_when_enabled()
    saved = state.default_state()
    saved["installations"]["ai_translator"] = {
        "kind": "translator",
        "state": "staged",
        "staged_version": "1.0.0",
        "staged_manifest": manifest(),
        "source_id": "official",
        "origin": "catalog",
    }
    state.save_state(saved)

    assert service.remove_installation("ai_translator", keep_data=False, rollback=True)
    assert "ai_translator" not in state.load_state_strict().get(
        state.TRANSLATOR_MIGRATION_SUPPRESSED, {}
    )
    start()
    (engine,) = store.list_instances("ai_translator")
    assert store.pointers() == (engine.id, None)


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("keep_data", [False, True])
def test_boot_finishes_translator_removal_interrupted_after_hub_commit(
    migration_store, boot, tmp_path, monkeypatch, active, keep_data
):
    from provider_hub import runtime_status, service, state, state_store
    from provider_hub.kinds import translator
    from subtitles.tools.translate.runtime.worker_binding import KEPT_MARKER

    store, run = migration_store
    boot.openrouter_api_key = ""
    original = list(boot.gemini_keys)
    if active:
        migration.start_legacy_migration()
    else:
        assert run(boot)["select"]
    engine_id = _receipt(store)["ai"]
    (connection,) = store.list_connections(engine_id)
    connection_id = connection.id
    monkeypatch.delenv("BAZARR_PROVIDER_HUB_STATE", raising=False)
    hub_path = tmp_path / "hub" / "state.json"
    monkeypatch.setattr(state_store, "_engine_override", store.session.get_bind())
    monkeypatch.setattr(state_store, "_ready", {})
    monkeypatch.setattr(state_store, "legacy_state_path", lambda: hub_path)
    monkeypatch.setattr(state, "state_file", lambda: hub_path)
    worker_home = tmp_path / "hub" / "run" / "ai_translator"
    legacy_data = worker_home / "data"
    legacy_data.mkdir(parents=True)
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: True)
    monkeypatch.setattr(service, "get_kind", lambda _kind: translator.TranslatorKind())
    monkeypatch.setattr(translator, "_retire_worker", lambda _plugin: None)
    hub = state.default_state()
    hub["installations"]["ai_translator"] = {
        "kind": "translator",
        "state": "active" if active else "staged",
        "active_version": "1.0.0" if active else None,
        "staged_version": None if active else "1.0.0",
    }
    state.save_state(hub)

    def crash(*_args, **_kwargs):
        raise InjectedCrash

    with monkeypatch.context() as patch:
        patch.setattr(runtime_status, "clear", crash)
        with pytest.raises(InjectedCrash):
            service.remove_installation("ai_translator", keep_data=keep_data)
    assert (
        state.load_state_strict()[state.TRANSLATOR_MIGRATION_SUPPRESSED][
            "ai_translator"
        ]
        is True
    )
    store.session.remove()
    assert store.pointers() == (None, None)
    assert store.secret_summary((CONNECTION, connection_id), frozenset())

    if active and not keep_data:
        with monkeypatch.context() as patch:
            patch.setattr(migration, "retire_legacy_credentials", crash)
            service.activate_staged_installations()
        assert (
            state.load_state_strict()["installations"]["ai_translator"]["state"]
            == "removed"
        )
        assert not store.list_instances("ai_translator")
        assert not _receipt(store).get("ai_retired")

    service.activate_staged_installations()
    assert "ai_translator" not in state.load_state_strict()["installations"]
    migration.start_legacy_migration()
    assert store.pointers() == (None, None)
    if keep_data:
        if active:
            assert not hasattr(boot, "gemini_keys")
        else:
            _assert_equal_credentials(boot.gemini_keys, original)
        _assert_secret_matches(
            store, store.get_connection(connection_id), "api_keys", json.dumps(original)
        )
        assert (worker_home / KEPT_MARKER).exists()
    else:
        assert not store.list_instances("ai_translator")
        assert not store.secret_summary((CONNECTION, connection_id), frozenset())
        assert _receipt(store)["ai_retired"]
        if active:
            assert not hasattr(boot, "gemini_keys")
        else:
            _assert_equal_credentials(boot.gemini_keys, [])
        assert not legacy_data.exists()


def test_settings_save_retires_fields_even_if_user_restores_imported_values_before_boot(
    migration_store, boot
):
    store, run = migration_store
    receipt = run(boot)
    row = store.get_connection(receipt["connections"]["openrouter"]["id"])
    original_model = row.model
    service = _settings_service(store, "openrouter")
    service.update_connection(
        row.id,
        {
            "expected_revision": row.revision,
            "values": {"model": "example/user-value", "temperature": 0.8},
        },
    )
    service.update_connection(
        row.id,
        {
            "expected_revision": row.revision,
            "values": {"model": original_model, "temperature": 0.5},
        },
    )
    store.session.remove()
    boot.openrouter_model, boot.openrouter_temperature = "example/fallback-new", 0.2
    run(boot)
    revised = store.get_connection(row.id, fresh=True)
    assert revised.model == original_model
    assert store.settings_of(revised)["temperature"] == 0.5


@pytest.mark.parametrize("commit_clear", [False, True])
def test_pending_clear_and_retirement_commit_together(
    migration_store, boot, monkeypatch, commit_clear
):
    store, run = migration_store
    receipt = run(boot, lambda _kind: None)
    connection_id = receipt["connections"]["gemini"]["id"]
    row = store.get_connection(connection_id)
    original = list(boot.gemini_keys)
    service = _settings_service(store, "gemini")

    def crash(*_args, **_kwargs):
        raise InjectedCrash

    with monkeypatch.context() as patch:
        if commit_clear:
            patch.setattr(migration, "cleanup_legacy_credentials", crash)
        else:
            patch.setattr(store, "clear_secret", crash)
        with pytest.raises(InjectedCrash):
            service.update_connection(
                row.id,
                {"expected_revision": row.revision, "clear_secrets": ["api_keys"]},
            )
    store.session.remove()
    run(boot)
    _assert_equal_credentials(boot.gemini_keys, original)
    if commit_clear:
        assert not store.secret_summary((CONNECTION, connection_id), frozenset())
    else:
        _assert_secret_matches(
            store, store.get_connection(connection_id), "api_keys", json.dumps(original)
        )


def test_crash_before_receipt_commit_rolls_back_rows_and_ciphertext(
    migration_store, boot
):
    store, run = migration_store

    def crash_on_receipt(session, _flush_context):
        if any(
            isinstance(row, database.TableTranslatorLegacyMigration)
            for row in session.new
        ):
            assert (
                session.execute(select(database.TableTranslatorSecret.id)).first()
                is not None
            )
            raise InjectedCrash

    session = store.session()
    event.listen(session, "after_flush", crash_on_receipt)
    try:
        with pytest.raises(InjectedCrash):
            migration.start_legacy_migration()
    finally:
        event.remove(session, "after_flush", crash_on_receipt)
    store.session.remove()
    assert _receipt(store) is None and not store.list_instances()
    assert (
        store.session.execute(select(database.TableTranslatorSecret.id)).first() is None
    )
    assert store.pointers() == (None, None)
    migration.start_legacy_migration()
    receipt = run(boot)
    assert store.pointers() == (receipt["ai"], None)
    assert len(store.list_connections(receipt["ai"])) == 2


def test_failed_pointer_save_retries_without_recreating_rows_or_resurrecting_clear(
    migration_store, boot, monkeypatch
):
    store, _ = migration_store
    with monkeypatch.context() as patch:
        patch.setattr(store._pointers, "set", lambda *_: False)
        with pytest.raises(TranslatorStoreError, match="choice could not be saved"):
            migration.start_legacy_migration()
    store.session.remove()
    receipt = _receipt(store)
    assert receipt["select"] and store.pointers() == (None, None)
    migration.start_legacy_migration()
    assert store.pointers() == (receipt["engine"], None)
    after = _receipt(store)["connections"]
    assert set(after) == set(receipt["connections"])
    for backend, before_rec in receipt["connections"].items():
        assert (
            after[backend]["id"],
            after[backend]["created_at"],
            after[backend]["bound"],
        ) == (
            before_rec["id"],
            before_rec["created_at"],
            before_rec["bound"],
        )
    store.set_engine(None)
    migration.start_legacy_migration()
    assert store.pointers() == (None, None)


def test_explicit_empty_choice_wins_over_pending_migration_selection(
    migration_store, boot
):
    store, run = migration_store
    assert run(boot)["select"]
    assert store.pointers() == (None, None)
    _settings_service(store, "gemini").set_pointers({"engine": None})
    store.session.remove()
    migration.start_legacy_migration()
    assert store.pointers() == (None, None)
    assert "select" not in _receipt(store)


def test_crash_after_pointer_save_settles_already_persisted_choice(
    migration_store, boot, monkeypatch
):
    store, _ = migration_store

    def crash_on_settlement(session, _flush_context):
        if any(
            isinstance(row, database.TableTranslatorLegacyMigration)
            for row in session.dirty
        ):
            assert store.pointers()[0] is not None
            raise InjectedCrash

    session = store.session()
    event.listen(session, "after_flush", crash_on_settlement)
    try:
        with pytest.raises(InjectedCrash):
            migration.start_legacy_migration()
    finally:
        event.remove(session, "after_flush", crash_on_settlement)
    store.session.remove()
    receipt = _receipt(store)
    assert receipt["select"] and store.pointers() == (receipt["engine"], None)

    monkeypatch.setattr(
        store._pointers,
        "set",
        lambda *_: pytest.fail("The saved pointer was written again"),
    )
    migration.start_legacy_migration()
    assert "select" not in _receipt(store)


@pytest.mark.parametrize("changed", [None, "rotated", "same_normalized_value"])
def test_failed_retired_credential_cleanup_retries_exact_bound_value(
    migration_store, boot, monkeypatch, changed
):
    from app import config

    store, run = migration_store
    receipt = run(boot)
    row = store.get_connection(receipt["connections"]["gemini"]["id"])
    original = list(boot.gemini_keys)

    def fail_save():
        _assert_equal_credentials(boot.gemini_keys, [])
        raise InjectedCrash

    with monkeypatch.context() as patch:
        patch.setattr(config, "write_config", fail_save)
        store.delete_instance(receipt["ai"])
    _assert_equal_credentials(boot.gemini_keys, original)
    assert _receipt(store)["connections"][row.backend_type]["retired"]
    if changed == "rotated":
        boot.gemini_keys = [uuid4().hex]
    elif changed == "same_normalized_value":
        boot.gemini_keys = [*original, original[0]]
    expected = list(boot.gemini_keys) if changed else []
    store.session.remove()
    migration.start_legacy_migration()
    _assert_equal_credentials(boot.gemini_keys, expected)
    assert not store.list_instances()
    boot.gemini_keys = original
    migration.start_legacy_migration()
    _assert_equal_credentials(boot.gemini_keys, original)


def test_removal_keeps_a_new_fallback_key_that_never_bound(migration_store, boot):
    store, run = migration_store
    receipt = run(boot)
    pending = [uuid4().hex]
    boot.gemini_keys = pending
    run(boot, lambda _kind: None)
    store.delete_instance(receipt["ai"])
    migration.start_legacy_migration()
    _assert_equal_credentials(boot.gemini_keys, pending)


def test_g2_upgrade_cleans_legacy_keys_preserves_live_keys_and_keeps_bound_secrets(
    migration_store, boot
):
    """A 2.8 fallback install (runtime_v2: false) migrates on first 2.9 boot, deletes retired
    legacy keys from config.yaml, preserves live translator keys, and keeps bound secrets intact
    across a second boot."""
    store, _ = migration_store
    boot.runtime_v2 = False
    boot.translator_type = "openrouter"
    boot.openrouter_model = "anthropic/claude-3.5-sonnet"
    boot.min_source_wait_minutes = 45
    boot.min_source_score = 85
    boot.openrouter_max_concurrent = 3
    original_or_key = boot.openrouter_api_key
    original_gemini_keys = list(boot.gemini_keys)

    migration.start_legacy_migration()

    # Legacy keys were migrated and removed from settings.translator.
    for retired in (
        "runtime_v2",
        "translator_type",
        "openrouter_api_key",
        "openrouter_model",
        "openrouter_url",
        "openrouter_encryption_key",
        "gemini_keys",
        "gemini_model",
        "lingarr_url",
        "lingarr_token",
    ):
        assert not hasattr(boot, retired), f"{retired} was not removed"
    # Live keys survive untouched.
    assert boot.min_source_wait_minutes == 45
    assert boot.min_source_score == 85
    assert boot.openrouter_max_concurrent == 3

    (ai_engine,) = store.list_instances("ai_translator")
    assert store.pointers() == (ai_engine.id, None)
    conns = {row.backend_type: row for row in store.list_connections(ai_engine.id)}
    assert conns["openrouter"].model == "anthropic/claude-3.5-sonnet"
    assert bool(conns["openrouter"].enabled) is True
    assert bool(conns["gemini"].enabled) is False
    _assert_secret_matches(store, conns["openrouter"], "api_key", original_or_key)
    _assert_secret_matches(
        store, conns["gemini"], "api_keys", json.dumps(original_gemini_keys)
    )

    # Second boot with cleaned config must NOT overwrite the migrated model or wipe bound secrets.
    store.session.remove()
    migration.start_legacy_migration()
    conns = {row.backend_type: row for row in store.list_connections(ai_engine.id)}
    assert conns["openrouter"].model == "anthropic/claude-3.5-sonnet"
    _assert_secret_matches(store, conns["openrouter"], "api_key", original_or_key)
    _assert_secret_matches(
        store, conns["gemini"], "api_keys", json.dumps(original_gemini_keys)
    )


def test_g2_lingarr_2_8_legacy_engine_migrates_url_and_origin_bound_token(
    migration_store, boot
):
    from subtitles.tools.translate.runtime.store import INSTANCE

    store, _ = migration_store
    boot.translator_type = "lingarr"
    boot.lingarr_url = "http://lingarr.internal:9876/sub"
    boot.lingarr_token = "lingarr-secret-token"
    legacy_row = store.create_instance("lingarr", settings={"address_saved": True})
    store.set_pointer_pair(legacy_row.id, None)

    migration.start_legacy_migration()

    row = store.get_instance(legacy_row.id, fresh=True)
    assert row is not None
    saved = store.settings_of(row)
    assert saved["server_url"] == "http://lingarr.internal:9876/sub"
    assert "address_saved" not in saved
    assert store.secrets_for_request(
        (INSTANCE, row.id), frozenset({"http://lingarr.internal:9876/sub"})
    ) == {"api_token": "lingarr-secret-token"}
    assert (
        store.secrets_for_request(
            (INSTANCE, row.id), frozenset({"http://other.invalid:9876"})
        )
        == {}
    )
    assert not hasattr(boot, "lingarr_url")
    assert not hasattr(boot, "lingarr_token")


@pytest.mark.parametrize("lingarr_installed", [False, True])
def test_g2_unused_2_8_lingarr_stub_is_deleted_unless_plugin_installed(
    migration_store, boot, monkeypatch, lingarr_installed
):
    from provider_hub import state

    store, _ = migration_store
    boot.translator_type = "google_translate"
    boot.openrouter_api_key = ""
    boot.gemini_keys = []
    boot.lingarr_url = "http://lingarr:9876"
    boot.lingarr_token = ""
    stub = store.create_instance("lingarr", settings={})
    google = store.create_instance("google_translate")
    store.set_pointer_pair(google.id, None)
    if lingarr_installed:
        monkeypatch.setattr(
            state,
            "load_state_strict",
            lambda: {
                "installations": {"lingarr": {"state": "active", "kind": "translator"}}
            },
        )
    else:
        monkeypatch.setattr(state, "load_state_strict", lambda: {"installations": {}})

    migration.start_legacy_migration()

    remaining = store.get_instance(stub.id, fresh=True)
    if lingarr_installed:
        assert remaining is not None
    else:
        assert remaining is None
