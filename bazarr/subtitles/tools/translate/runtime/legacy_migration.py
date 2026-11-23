# coding=utf-8
"""Import the 2.7 translator settings after the runtime schema and Hub activation."""
from __future__ import annotations

import hmac
import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import text

from app import database as database_module
from provider_hub.seed import GOOGLE_PLUGIN_ID
from secret_store.scrub import mask_credential_refusal

from .destinations import DestinationSchema, effective_destinations, schema_for_backend
from .field_schema import is_secret_field
from .gate import HOLDS
from .legacy_engines import LINGARR_PLUGIN_ID
from .store import CONNECTION, OFFICIAL_ENGINE_PLUGIN_ID, TranslatorStore

logger = logging.getLogger(__name__)

_AI = OFFICIAL_ENGINE_PLUGIN_ID
_LEGACY_ENGINES = {"openrouter": _AI, "gemini": _AI, "google_translate": GOOGLE_PLUGIN_ID,
                   "lingarr": LINGARR_PLUGIN_ID}
_OPENROUTER_SETTINGS = {
    "temperature": ("openrouter_temperature", 0.3),
    "reasoning": ("openrouter_reasoning", "disabled"),
    "routing": ("openrouter_provider_routing", "smartfast"),
    "provider_order": ("openrouter_provider_order", []),
    "parallel_batches": ("openrouter_parallel_batches", 4),
}
_RECEIPT_ID = 1
# Transaction-scoped on PostgreSQL. SQLite's write transaction already takes a writer lock.
_MIGRATION_LOCK = 0x7472616E736D6967
_LEGACY_CREDENTIALS = {"openrouter": ("openrouter_api_key", ""), "gemini": ("gemini_keys", [])}
TableTranslatorLegacyMigration = database_module.TableTranslatorLegacyMigration


@dataclass(frozen=True)
class LegacyConnection:
    model: str
    settings: dict
    secret_field: str
    secret: str = field(repr=False)
    origin: str


def _fingerprint(key: bytes, field: str, value) -> str:
    data = json.dumps([field, value], sort_keys=True, ensure_ascii=True).encode()
    return hmac.digest(key, b"translator-2.7\0" + data, "sha256").hex()


def _legacy_connections(section) -> dict[str, LegacyConnection]:
    from app.config import CURRENT_GEMINI_DEFAULT_MODEL, RETIRED_GEMINI_DEFAULT_MODEL, RETIRED_OPENROUTER_MODELS

    openrouter_key = getattr(section, "openrouter_api_key", "").strip()
    keys = list(dict.fromkeys(key.strip() for key in getattr(section, "gemini_keys", []) if key and key.strip()))
    openrouter_model = getattr(section, "openrouter_model", "google/gemini-2.5-flash-lite").strip()
    gemini_model = getattr(section, "gemini_model", RETIRED_GEMINI_DEFAULT_MODEL).strip()
    return {
        "openrouter": LegacyConnection(
            RETIRED_OPENROUTER_MODELS.get(openrouter_model, openrouter_model),
            {field: getattr(section, setting, default) for field, (setting, default) in _OPENROUTER_SETTINGS.items()},
            "api_key", openrouter_key, "https://openrouter.ai:443",
        ),
        "gemini": LegacyConnection(
            CURRENT_GEMINI_DEFAULT_MODEL if gemini_model == RETIRED_GEMINI_DEFAULT_MODEL else gemini_model,
            # The Gemini backend itself runs one batch at a time.
            {"batch_size": 300},
            "api_keys", json.dumps(keys) if keys else "", "https://generativelanguage.googleapis.com:443",
        ),
    }


def _official_schema(backend: str) -> DestinationSchema | None:
    """Only the active, trusted official installation can acquire a migrated key."""
    from provider_hub.kinds import TRANSLATOR, kind_of
    from provider_hub.manifest import ManifestValidationError
    from provider_hub.state import OFFICIAL_CATALOG_SOURCE_ID, load_state_strict

    state = load_state_strict()
    official = (state.get("catalog_sources") or {}).get(OFFICIAL_CATALOG_SOURCE_ID) or {}
    row = (state.get("installations") or {}).get(_AI) or {}
    manifest = row.get("manifest")
    if (official.get("dev_ref") or official.get("enabled") is False or row.get("blocked") or row.get("revoked")
            or row.get("state") != "active" or row.get("enabled") is False or not row.get("trusted")
            or kind_of(row) != TRANSLATOR or row.get("source_id") != OFFICIAL_CATALOG_SOURCE_ID
            or (row.get("origin") or "catalog") != "catalog" or not row.get("active_version")
            or not isinstance(manifest, dict) or manifest.get("version") != row["active_version"]):
        return None
    try:
        return schema_for_backend(manifest, backend)
    except ManifestValidationError:
        return None


def _write_secret(store, row, legacy, record, key, schema):
    owner = (CONNECTION, row.id)
    origin = frozenset({legacy.origin})
    source = _fingerprint(key, legacy.secret_field, legacy.secret)
    old_source = record.get("source")
    # A settings save that replaced, cleared, or entered a key wins over fallback changes.
    stored = store.secret_summary(owner, origin)
    actual = store.secrets_for_request(owner, origin).get(legacy.secret_field, "")
    applied = record.get("bound")
    if (legacy.secret_field in stored and not actual
            or applied is not None and applied != _fingerprint(key, legacy.secret_field, actual)
            or applied is None and actual):
        record["retired"] = True
    if record.get("retired"):
        return
    record["source"] = source
    if not legacy.secret:
        if source != old_source and applied is not None:
            store.clear_secret(owner, legacy.secret_field, destinations=origin)
            record.pop("bound", None)
        if row.enabled and not row.awaiting_secrets:
            row.awaiting_secrets = 1
        return
    if source == applied:
        return
    if (schema is None or effective_destinations(DestinationSchema(endpoints=schema.endpoints), {}) != origin
            or effective_destinations(schema, store.settings_of(row)) != origin
            or not any(item.get("key") == legacy.secret_field and is_secret_field(item) for item in schema.fields)
            or mask_credential_refusal(legacy.secret_field, legacy.secret, None)):
        if not row.awaiting_secrets:
            row.awaiting_secrets = 1
        return
    store.set_secret(owner, legacy.secret_field, legacy.secret, destinations=origin)
    record["bound"] = source


def _sync_connection(store, row, legacy, record, key, schema):
    settings = store.settings_of(row)
    baseline = record["fields"]
    model = legacy.model if _fingerprint(key, "model", row.model) == baseline["model"] else row.model
    baseline["model"] = _fingerprint(key, "model", legacy.model)
    next_settings = dict(settings)
    for name, value in legacy.settings.items():
        if _fingerprint(key, name, settings.get(name)) == baseline.get(name):
            # A release may have declared an old option a destination or a secret.
            definition = next((item for item in schema.fields if item.get("key") == name), {}) if schema else {}
            if not definition.get("destination") and not is_secret_field(definition):
                next_settings[name] = value
        baseline[name] = _fingerprint(key, name, value)
    if model != row.model or next_settings != settings:
        store.update_connection(row.id, schema=schema or DestinationSchema(), model=model, settings=next_settings)
    _write_secret(store, row, legacy, record, key, schema)


def _create_connection(store, instance_id, backend, legacy, enabled, schema, key):
    protected = {field["key"] for field in schema.fields
                 if field.get("destination") or is_secret_field(field)} if schema else set()
    settings = {name: value for name, value in legacy.settings.items() if name not in protected}
    row = store.add_connection(instance_id, backend, model=legacy.model, settings=settings, enabled=enabled)
    return row, {"id": row.id, "fields": {
        name: _fingerprint(key, name, value) for name, value in {"model": legacy.model, **legacy.settings}.items()
    }}


def _lock_receipt(store):
    if store.session.get_bind().dialect.name == "postgresql":
        store.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _MIGRATION_LOCK})
    return store.session.get(TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True)


def google_default_settled(store) -> bool:
    """After migration, the empty pointer is a valid choice, even if the seed arrives later."""
    entry = store.session.get(TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True)
    if entry is None:
        return False
    receipt = json.loads(entry.receipt)
    return not (receipt.get("google_default") and receipt.get("select"))


def pending_secret_field(store, row) -> str | None:
    """Let activation validate the draft while its key waits for the active release."""
    if not row.awaiting_secrets or row.backend_type not in _LEGACY_CREDENTIALS:
        return None
    entry = store.session.get(TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True)
    if entry is None:
        return None
    receipt = json.loads(entry.receipt)
    record = receipt["connections"].get(row.backend_type)
    if (record is None or record["id"] != row.id or record.get("retired")
            or receipt.get("ai") != row.instance_id):
        return None
    return "api_key" if row.backend_type == "openrouter" else "api_keys"


def migrate_legacy_settings(section, store: TranslatorStore, *, digest_key: bytes, schema_lookup=_official_schema,
                            defer_google: bool = False, google_default_allowed: bool = True) -> dict:
    """Write records once, then reconcile only changed fields still owned by the migration."""
    with store.transaction():
        entry = _lock_receipt(store)
        active = getattr(section, "translator_type", None)
        selected, fallback = store.pointers()
        if (entry is None and defer_google and active == GOOGLE_PLUGIN_ID
                and google_default_allowed and (selected, fallback) == (None, None)):
            # The seed path can select its exact staged release on a subsequent boot.
            return {}
        receipt = json.loads(entry.receipt) if entry is not None else {"connections": {}}
        sources = _legacy_connections(section)
        kinds = sorted(sources, key=lambda backend: backend != active)
        if entry is None:
            target = _LEGACY_ENGINES.get(active)
            if (target and selected is None and fallback is None
                    and (target != GOOGLE_PLUGIN_ID or google_default_allowed)):
                existing = store.list_instances(target) if target == GOOGLE_PLUGIN_ID else ()
                instance = next((row for row in existing if row.enabled), None) or store.ensure_instance(target)
                receipt["engine"] = instance.id
                receipt["select"] = True
                if target == GOOGLE_PLUGIN_ID:
                    receipt["google_default"] = True
        if "ai" not in receipt and ((entry is None and active in sources)
                                    or any(legacy.secret for legacy in sources.values())):
            engine = store.ensure_instance(_AI)
            # A preexisting connection belongs to its user, even when its type matches.
            if engine.id not in (selected, fallback) and not store.list_connections(engine.id):
                receipt["ai"] = engine.id
        if active == "openrouter" and "ai" in receipt and receipt.get("engine") == receipt["ai"]:
            receipt["drain"] = receipt["ai"]
        if "ai" in receipt and not store.get_instance(receipt["ai"]):
            for record in receipt["connections"].values():
                record["retired"] = True
        for backend in kinds:
            legacy = sources[backend]
            if "ai" not in receipt or store.get_instance(receipt["ai"]) is None:
                break
            record = receipt["connections"].get(backend)
            if record is None and (legacy.secret or (entry is None and backend == active)):
                schema = schema_lookup(backend)
                enabled = entry is None and receipt.get("engine") == receipt["ai"] and backend == active
                row, record = _create_connection(store, receipt["ai"], backend, legacy, enabled, schema, digest_key)
                receipt["connections"][backend] = record
            elif record is not None:
                row = store.get_connection(record["id"])
                if row is None or row.instance_id != receipt["ai"] or row.backend_type != backend or row.plugin_id:
                    record["retired"] = True
                    continue
                schema = schema_lookup(backend)
            else:
                continue
            _sync_connection(store, row, legacy, record, digest_key, schema)
        encoded = json.dumps(receipt, sort_keys=True)
        if entry is None:
            store.session.add(TableTranslatorLegacyMigration(id=_RECEIPT_ID, receipt=encoded))
        elif entry.receipt != encoded:
            entry.receipt = encoded
    return receipt


def _clear_retired_credentials(section, receipt, key) -> None:
    """Clear only the snapshot value this receipt imported, even after a failed save."""
    from app.config import write_config

    sources = _legacy_connections(section)
    previous = {}
    for backend, record in receipt.get("connections", {}).items():
        legacy = sources[backend]
        if (not record.get("retired") or not legacy.secret
                or record.get("source") != _fingerprint(key, legacy.secret_field, legacy.secret)):
            continue
        setting, empty = _LEGACY_CREDENTIALS[backend]
        previous[setting] = getattr(section, setting)
        setattr(section, setting, empty)
    if previous:
        saved = False
        try:
            saved = write_config() is True
        except Exception:
            pass
        finally:
            if not saved:
                for setting, value in previous.items():
                    setattr(section, setting, value)
                logger.error("Unable to clear the retired legacy translator credential; will retry at startup")


def retire_legacy_credentials(store, *, connection_id=None, fields=None, engine_id=None, plugin_id=None) -> None:
    """Retire imported fallback credentials once the corresponding v2 edit commits."""
    from app.config import settings
    from discover.metadata import CONFIG_LOCK
    from secret_store import get_master_key

    from . import runtime_v2_flag

    if not runtime_v2_flag() or (plugin_id is not None and plugin_id != _AI):
        return
    with CONFIG_LOCK:
        key = get_master_key().encode()
        with store.transaction():
            entry = _lock_receipt(store)
            if entry is None:
                return
            receipt = json.loads(entry.receipt)
            sources = _legacy_connections(settings.translator)
            for backend, record in receipt["connections"].items():
                legacy = sources[backend]
                field_name = legacy.secret_field
                if connection_id == record["id"] and fields and field_name in fields and record.get("bound"):
                    value = store.secrets_for_request(
                        (CONNECTION, connection_id), frozenset({legacy.origin})).get(field_name, "")
                    if _fingerprint(key, field_name, value) == record["bound"]:
                        continue
                if (plugin_id == _AI or (engine_id is not None and receipt.get("ai") == engine_id)
                        or (connection_id == record["id"] and (fields is None or field_name in fields))):
                    record["retired"] = True
            updated = json.dumps(receipt, sort_keys=True)
            if entry.receipt != updated:
                entry.receipt = updated
        _clear_retired_credentials(settings.translator, receipt, key)


def start_legacy_migration(*, defer_google: bool = False) -> None:
    """Run from application boot, before jobs can use a migrated engine."""
    from app.config import settings
    from app.database import database
    from secret_store import get_master_key, persist_master_key

    from . import runtime_v2_enabled
    from .startup import may_select_google_default

    if not runtime_v2_enabled():
        return
    store = TranslatorStore(database)
    with store._pointer_cycle():
        # The receipt and any imported ciphertext must survive a restart with the same key.
        persist_master_key()
        key = get_master_key().encode()
        google_default_allowed = (getattr(settings.translator, "translator_type", None) == GOOGLE_PLUGIN_ID
                                  and may_select_google_default(store))
        receipt = migrate_legacy_settings(settings.translator, store, digest_key=key, schema_lookup=_official_schema,
                                          defer_google=defer_google, google_default_allowed=google_default_allowed)
        _clear_retired_credentials(settings.translator, receipt, key)
        google_default = receipt.get("google_default")
        if google_default and defer_google and google_default_allowed:
            # A pointer write from an earlier boot may still be pending. The staged release gets priority.
            return
        drain = receipt.get("drain")
        if drain is not None:
            HOLDS.pause_for_drain(drain)
        engine = receipt.get("engine")
        if engine is None:
            return
        instance = store.get_instance(engine)
        if instance is not None:
            if instance.plugin_id != LINGARR_PLUGIN_ID and not store.plugin_active(instance.plugin_id):
                HOLDS.hold_for_install(engine)
            else:
                HOLDS.release_install(engine)
            if (receipt.get("select") and (not google_default or google_default_allowed)
                    and store.pointers() == (None, None) and instance.enabled):
                store.set_pointer_pair(engine, None)
        if not receipt.get("select"):
            return
        # Keep the intent until the pointer write succeeded. A later user clear stays cleared.
        with store.transaction():
            entry = _lock_receipt(store)
            settled = json.loads(entry.receipt)
            settled.pop("select", None)
            entry.receipt = json.dumps(settled, sort_keys=True)
