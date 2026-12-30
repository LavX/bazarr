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

from .destinations import (
    DestinationError,
    DestinationSchema,
    effective_destinations,
    normalize_destination,
    schema_for_backend,
)
from .field_schema import connection_constraint_errors, is_secret_field, validate_draft
from .gate import HOLDS
from .host_fields import HOST_KEYS, host_definitions, host_of, validate_owner
from .store import CONNECTION, INSTANCE, OFFICIAL_ENGINE_PLUGIN_ID, TranslatorStore

logger = logging.getLogger(__name__)

_AI = OFFICIAL_ENGINE_PLUGIN_ID
_LINGARR_PLUGIN_ID = "lingarr"
_LINGARR_DEFAULT_URL = "http://lingarr:9876"
_LINGARR_SAVED_FLAG = "address_saved"
_LINGARR_SCHEMA = DestinationSchema(
    fields=({"key": "server_url", "type": "text", "destination": True},)
)
RETIRED_OPENROUTER_MODELS = {
    "google/gemini-2.5-flash-preview-05-20": "google/gemini-2.5-flash",
    "google/gemini-2.5-flash-lite-preview-06-17": "google/gemini-2.5-flash-lite",
    "google/gemini-2.5-flash-lite-preview-09-2025": "google/gemini-2.5-flash-lite",
    "google/gemini-3-pro-preview": "google/gemini-3.1-pro-preview",
}
RETIRED_GEMINI_DEFAULT_MODEL = "gemini-2.0-flash"
CURRENT_GEMINI_DEFAULT_MODEL = "gemini-3.6-flash"
_LEGACY_CONFIG_KEYS_ALWAYS_RETIRE = (
    "runtime_v2",
    "translator_type",
    "gemini_key",
    "gemini_batch_size",
    "lingarr_url",
    "lingarr_token",
    "openrouter_url",
    "openrouter_encryption_key",
)
_LEGACY_CONFIG_KEYS_BY_BACKEND = {
    "openrouter": (
        "openrouter_api_key",
        "openrouter_model",
        "openrouter_temperature",
        "openrouter_reasoning",
        "openrouter_parallel_batches",
        "openrouter_provider_routing",
        "openrouter_provider_order",
    ),
    "gemini": (
        "gemini_keys",
        "gemini_model",
    ),
}
_LEGACY_ENGINES = {
    "openrouter": _AI,
    "gemini": _AI,
    "google_translate": GOOGLE_PLUGIN_ID,
    "lingarr": _LINGARR_PLUGIN_ID,
}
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
_LEGACY_CREDENTIALS = {
    "openrouter": ("openrouter_api_key", "", "api_key"),
    "gemini": ("gemini_keys", [], "api_keys"),
}
LEGACY_ORIGINS = {
    "openrouter": "https://openrouter.ai:443",
    "gemini": "https://generativelanguage.googleapis.com:443",
}
TableTranslatorLegacyMigration = database_module.TableTranslatorLegacyMigration


@dataclass(frozen=True)
class LegacyConnection:
    model: str
    settings: dict
    secret_field: str
    secret: str = field(repr=False)
    raw_secret: str | list[str] = field(repr=False)
    origin: str


def _fingerprint(key: bytes, field: str, value) -> str:
    data = json.dumps([field, value], sort_keys=True, ensure_ascii=True).encode()
    return hmac.digest(key, b"translator-2.7\0" + data, "sha256").hex()


def _normalize_translator_type(stored_translator_type) -> str | None:
    if stored_translator_type is None:
        return None
    if stored_translator_type in ("", "None"):
        return "none"
    return (
        stored_translator_type
        if isinstance(stored_translator_type, str)
        else str(stored_translator_type)
    )


def _legacy_connections(section) -> dict[str, LegacyConnection]:
    openrouter_key = getattr(section, "openrouter_api_key", "") or ""
    gemini_keys = getattr(section, "gemini_keys", []) or []
    keys = list(
        dict.fromkeys(key.strip() for key in gemini_keys if key and key.strip())
    )
    openrouter_model = (
        getattr(section, "openrouter_model", "google/gemini-2.5-flash-lite")
        or "google/gemini-2.5-flash-lite"
    ).strip()
    gemini_model = (
        getattr(section, "gemini_model", RETIRED_GEMINI_DEFAULT_MODEL)
        or RETIRED_GEMINI_DEFAULT_MODEL
    ).strip()
    return {
        "openrouter": LegacyConnection(
            RETIRED_OPENROUTER_MODELS.get(openrouter_model, openrouter_model),
            {
                field: getattr(section, setting, default)
                for field, (setting, default) in _OPENROUTER_SETTINGS.items()
            },
            "api_key",
            openrouter_key.strip(),
            openrouter_key,
            LEGACY_ORIGINS["openrouter"],
        ),
        "gemini": LegacyConnection(
            CURRENT_GEMINI_DEFAULT_MODEL
            if gemini_model == RETIRED_GEMINI_DEFAULT_MODEL
            else gemini_model,
            # The Gemini backend itself runs one batch at a time.
            {"batch_size": 300},
            "api_keys",
            json.dumps(keys) if keys else "",
            gemini_keys,
            LEGACY_ORIGINS["gemini"],
        ),
    }


def _official_schema(backend: str) -> DestinationSchema | None:
    """Only the active, trusted official installation can acquire a migrated key."""
    from provider_hub.kinds import TRANSLATOR, kind_of
    from provider_hub.manifest import ManifestValidationError, manifest_provider_id
    from provider_hub.state import OFFICIAL_PLUGIN_CATALOG_SOURCE_ID, load_state_strict

    state = load_state_strict()
    official = (state.get("catalog_sources") or {}).get(
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
    ) or {}
    row = (state.get("installations") or {}).get(_AI) or {}
    if (
        not isinstance(official, dict)
        or official.get("trusted") is not True
        or not isinstance(row, dict)
    ):
        return None
    manifest = row.get("manifest")
    if (
        official.get("dev_ref")
        or official.get("enabled") is False
        or row.get("blocked")
        or row.get("revoked")
        or row.get("state") != "active"
        or row.get("enabled") is False
        or not row.get("trusted")
        or kind_of(row) != TRANSLATOR
        or row.get("source_id") != OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
        or (row.get("origin") or "catalog") != "catalog"
        or not row.get("active_version")
        or manifest_provider_id(manifest) != _AI
        or manifest.get("kind") != TRANSLATOR
        or manifest.get("version") != row["active_version"]
    ):
        return None
    try:
        return schema_for_backend(manifest, backend)
    except ManifestValidationError:
        return None


def _verified_scope(schema, settings, legacy):
    origin = frozenset({legacy.origin})
    return (
        effective_destinations(DestinationSchema(endpoints=schema.endpoints), {})
        == origin
        and effective_destinations(schema, settings) == origin
        and any(
            item["key"] == legacy.secret_field
            and is_secret_field(item)
            and not item.get("destination")
            for item in schema.fields
        )
    )


def _fits_connection(
    store,
    row,
    schema,
    settings,
    host,
    *,
    credential=None,
    pending=None,
    cleared_secret=None,
):
    owner = (CONNECTION, row.id)
    known = {
        item["key"] for item in schema.fields if not is_secret_field(item)
    } - HOST_KEYS
    values = {name: value for name, value in settings.items() if name in known}
    destinations = effective_destinations(schema, settings)
    held = {
        name
        for name, status in store.secret_summary(owner, destinations).items()
        if not status["stale"] and not status.get("decrypt_failed")
    }
    if pending is not None:
        held.add(pending)
    exclude = (cleared_secret,) if cleared_secret is not None else ()
    held.difference_update(exclude)
    if credential is not None:
        name, value = credential
        candidate = json.loads(value) if name == "api_keys" else value
        if any(
            mask_credential_refusal(name, item, None)
            for item in (candidate if isinstance(candidate, list) else (candidate,))
        ):
            return False
        values[name] = candidate
        held.discard(name)
        exclude += (name,)
    contents = store.secret_contents(owner, schema.fields, exclude)
    validated = validate_owner(
        schema.fields,
        values,
        frozenset(held),
        host,
        {name: contents[name] for name in held & contents.keys()},
    )
    return (
        not validated.errors
        and (credential is None or credential[0] in validated.secrets)
        and not connection_constraint_errors(
            schema.fields, {**validated.settings, **host}
        )
    )


def _legacy_secret_edited(store, row, legacy, applied, key):
    owner = (CONNECTION, row.id)
    origin = frozenset({legacy.origin})
    stored = store.secret_summary(owner, origin)
    actual = store.secrets_for_request(owner, origin).get(legacy.secret_field, "")
    return (
        legacy.secret_field in stored
        and not actual
        or applied is not None
        and applied != _fingerprint(key, legacy.secret_field, actual)
        or applied is None
        and bool(actual)
    )


def _write_secret(store, row, legacy, record, key, schema):
    if record.get("retired"):
        return
    if legacy.secret:
        # Remember that Bazarr saw a key even if the engine could not bind it yet.
        record["saw_legacy_key"] = True
    owner = (CONNECTION, row.id)
    origin = frozenset({legacy.origin})
    source = _fingerprint(key, legacy.secret_field, legacy.secret)
    # A settings save that replaced, cleared, or entered a key wins over fallback changes.
    applied = record.get("bound")
    if _legacy_secret_edited(store, row, legacy, applied, key):
        record["retired"] = True
        return
    if schema is None:
        if applied is None and (legacy.secret or row.enabled):
            row.awaiting_secrets = 1
        return
    settings, host = store.settings_of(row), host_of(row)
    if not _verified_scope(schema, settings, legacy):
        row.awaiting_secrets = 1
        return
    if not legacy.secret:
        setting_name = _LEGACY_CREDENTIALS[row.backend_type][0]
        if applied is not None:
            from app.config import settings as live_settings

            # Once legacy config keys have been removed from config.yaml, an absent key
            # must never wipe the already-bound secret in translator_secrets.
            if not hasattr(live_settings.translator, setting_name):
                record["retired"] = True
                return
            store.clear_secret(owner, legacy.secret_field, destinations=origin)
            record.pop("bound", None)
            record.pop("bound_source", None)
        if row.enabled:
            row.awaiting_secrets = 1
        return
    if not _fits_connection(
        store,
        row,
        schema,
        settings,
        host,
        credential=(legacy.secret_field, legacy.secret),
    ):
        actual = store.secrets_for_request(owner, origin).get(legacy.secret_field)
        if not actual or not _fits_connection(
            store, row, schema, settings, host, credential=(legacy.secret_field, actual)
        ):
            row.awaiting_secrets = 1
        return
    if source == applied:
        if row.awaiting_secrets:
            store.refresh_awaiting(owner, origin)
        return
    store.set_secret(owner, legacy.secret_field, legacy.secret, destinations=origin)
    record["bound"] = source
    record["bound_source"] = _fingerprint(
        key, _LEGACY_CREDENTIALS[row.backend_type][0], legacy.raw_secret
    )


def _owned_setting_changes(store, row, legacy, baseline, key, schema):
    current = {**store.settings_of(row), "model": row.model}
    definitions = {item["key"]: item for item in schema.fields}
    definitions["model"] = host_definitions(schema.fields)["model"]
    changes = {}
    for name, value in {**legacy.settings, "model": legacy.model}.items():
        definition = definitions.get(name)
        if (
            name in baseline
            and value != current.get(name)
            and definition is not None
            and baseline[name] == _fingerprint(key, name, current.get(name))
            and not definition.get("destination")
            and not is_secret_field(definition)
            and not validate_draft([definition], {name: value})
        ):
            changes[name] = value
    return changes


def _with_setting_changes(store, row, changes):
    settings = {
        **store.settings_of(row),
        **{name: value for name, value in changes.items() if name != "model"},
    }
    host = {**host_of(row), "model": changes.get("model", row.model)}
    return settings, host


def _first_key_pending(row, legacy, record):
    # Older receipts without this marker may have seen a key they could not bind.
    if (
        row.enabled
        and row.awaiting_secrets
        and not legacy.secret
        and record.get("saw_legacy_key") is False
        and not record.get("bound")
    ):
        return legacy.secret_field
    return None


def cached_draft_settings(store, row, legacy, schema):
    """Preview legacy-owned changes and a first-key prompt without editing the reviewed row."""
    from secret_store import get_master_key

    entry = store.session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )
    record = json.loads(entry.receipt)["connections"][row.backend_type]
    changes = _owned_setting_changes(
        store, row, legacy, record["fields"], get_master_key().encode(), schema
    )
    settings, host = _with_setting_changes(store, row, changes)
    return settings, host, _first_key_pending(row, legacy, record)


def _sync_connection(store, row, legacy, record, key, schema, *, pending=None):
    settings = store.settings_of(row)
    baseline = record["fields"]
    current = {**settings, "model": row.model}
    for name, fingerprint in list(baseline.items()):
        if _fingerprint(key, name, current.get(name)) != fingerprint:
            del baseline[name]
    if schema is not None:
        changes = _owned_setting_changes(store, row, legacy, baseline, key, schema)
        if changes:
            next_settings, host = _with_setting_changes(store, row, changes)
            bound = record.get("bound")
            may_write_secret = (
                not record.get("retired")
                and _verified_scope(schema, next_settings, legacy)
                and not _legacy_secret_edited(store, row, legacy, bound, key)
            )
            cleared_secret = (
                legacy.secret_field
                if may_write_secret and bound and not legacy.secret
                else None
            )
            fits = _fits_connection(
                store,
                row,
                schema,
                next_settings,
                host,
                cleared_secret=cleared_secret,
                pending=pending if may_write_secret else None,
            )
            if not fits and legacy.secret and may_write_secret:
                # A pending key can satisfy the proposed settings when this transaction can bind it.
                fits = _fits_connection(
                    store,
                    row,
                    schema,
                    next_settings,
                    host,
                    credential=(legacy.secret_field, legacy.secret),
                )
            if fits:
                store.update_connection(
                    row.id,
                    schema=schema,
                    model=host["model"],
                    settings=next_settings,
                    preserve_secrets=True,
                )
                baseline.update(
                    {
                        name: _fingerprint(key, name, value)
                        for name, value in changes.items()
                    }
                )
    _write_secret(store, row, legacy, record, key, schema)


def _create_connection(store, instance_id, backend, legacy, enabled, schema, key):
    protected = (
        {
            field["key"]
            for field in schema.fields
            if field.get("destination") or is_secret_field(field)
        }
        if schema
        else set()
    )
    settings = {
        name: value for name, value in legacy.settings.items() if name not in protected
    }
    row = store.add_connection(
        instance_id, backend, model=legacy.model, settings=settings, enabled=enabled
    )
    return row, {
        "id": row.id,
        "created_at": _created_at(row),
        "saw_legacy_key": bool(legacy.secret),
        "fields": {
            name: _fingerprint(key, name, value)
            for name, value in {"model": legacy.model, **settings}.items()
        },
    }


def _created_at(row):
    return row.created_at.isoformat()


def _same_row(row, row_id, created_at):
    # The pre-release worktree briefly wrote IDs alone. SQLite can recycle those IDs, so only the
    # stamped receipt identifies a row safely enough to resume a credential import or pointer write.
    return row is not None and row.id == row_id and _created_at(row) == created_at


def _owns_ai(receipt, instance):
    return (
        _same_row(instance, receipt.get("ai"), receipt.get("ai_created_at"))
        and instance.plugin_id == _AI
        and not receipt.get("ai_retired")
    )


def _owns_connection(record, row, instance_id, backend):
    return (
        _same_row(row, record["id"], record.get("created_at"))
        and row.instance_id == instance_id
        and row.backend_type == backend
        and not row.plugin_id
    )


def _retire_ai(receipt):
    receipt["ai_retired"] = True
    if (
        receipt.get("engine") == receipt["ai"]
        and receipt.get("engine_created_at") == receipt["ai_created_at"]
    ):
        receipt.pop("select", None)
        receipt.pop("drain", None)
    for record in receipt["connections"].values():
        record["retired"] = True


def _lock_receipt(store):
    if store.session.get_bind().dialect.name == "postgresql":
        store.session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _MIGRATION_LOCK}
        )
    return store.session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )


def google_default_settled(store) -> bool:
    """After migration, the empty pointer is a valid choice, even if the seed arrives later."""
    entry = store.session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )
    if entry is None:
        return False
    receipt = json.loads(entry.receipt)
    return not (receipt.get("google_default") and receipt.get("select"))


def settle_legacy_selection(store, *, removed_plugin=None) -> None:
    """End a pending startup selection once it is resolved or a user choice supersedes it."""
    with store.transaction():
        entry = _lock_receipt(store)
        if entry is None:
            return
        receipt = json.loads(entry.receipt)
        if not receipt.get("select"):
            return
        if removed_plugin is not None:
            engine = store.get_instance(receipt["engine"], fresh=True)
            if (
                not _same_row(
                    engine, receipt["engine"], receipt.get("engine_created_at")
                )
                or engine.plugin_id != removed_plugin
            ):
                return
        receipt.pop("select")
        entry.receipt = json.dumps(receipt, sort_keys=True)


def pending_secret_field(store, row) -> str | None:
    """Let activation validate the draft while its key waits for the active release."""
    if not row.awaiting_secrets or row.backend_type not in _LEGACY_CREDENTIALS:
        return None
    entry = store.session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )
    if entry is None:
        return None
    receipt = json.loads(entry.receipt)
    record = receipt["connections"].get(row.backend_type)
    if (
        record is None
        or record.get("retired")
        or not _owns_connection(record, row, receipt.get("ai"), row.backend_type)
        or not _owns_ai(receipt, store.get_instance(row.instance_id, fresh=True))
    ):
        return None
    return _LEGACY_CREDENTIALS[row.backend_type][2]


def owned_ai_connections(store, instance):
    """Read install demand only for connections that still belong to the migration."""
    entry = store.session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )
    if entry is None:
        return []
    receipt = json.loads(entry.receipt)
    if not _owns_ai(receipt, instance):
        return []
    return [
        row
        for row in store.list_connections(instance.id)
        if (record := receipt["connections"].get(row.backend_type))
        and not record.get("retired")
        and _owns_connection(record, row, instance.id, row.backend_type)
    ]


def selected_migration_connection(store, instance, row):
    entry = store.session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )
    if entry is None:
        return False
    receipt = json.loads(entry.receipt)
    return (
        _same_row(instance, receipt.get("engine"), receipt.get("engine_created_at"))
        and receipt.get("ai_backend", row.backend_type) == row.backend_type
        and row.enabled
        and store.pointers()[0] == instance.id
    )


def reconcile_cached_connections(store, instance, manifest):
    """Reconcile retained settings and keys inside the authorized promotion."""
    from app.config import settings
    from secret_store import get_master_key

    entry = _lock_receipt(store)
    receipt = json.loads(entry.receipt)
    legacy = _legacy_connections(settings.translator)
    key = get_master_key().encode()
    for row in owned_ai_connections(store, instance):
        schema = schema_for_backend(manifest, row.backend_type)
        source = legacy[row.backend_type]
        record = receipt["connections"][row.backend_type]
        _sync_connection(
            store,
            row,
            source,
            record,
            key,
            schema,
            pending=_first_key_pending(row, source, record),
        )
    entry.receipt = json.dumps(receipt, sort_keys=True)


def _migrate_lingarr_instance(
    section,
    store: TranslatorStore,
    *,
    active: str | None,
    selected: int | None,
    fallback: int | None,
    lingarr_installed: bool = False,
) -> None:
    """Migrate 2.7/2.8 Lingarr config (lingarr_url, lingarr_token, address_saved) onto the Lingarr plugin."""
    raw_url = getattr(section, "lingarr_url", "")
    raw_token = getattr(section, "lingarr_token", "")
    url_text = raw_url.strip() if isinstance(raw_url, str) else ""
    token_text = raw_token.strip() if isinstance(raw_token, str) else ""
    instances = store.list_instances(_LINGARR_PLUGIN_ID)

    for inst in instances:
        inst_settings = store.settings_of(inst)
        has_server_url = isinstance(inst_settings.get("server_url"), str) and bool(
            inst_settings["server_url"].strip()
        )
        if has_server_url and _LINGARR_SAVED_FLAG not in inst_settings:
            continue
        was_configured = (
            bool(inst_settings.get(_LINGARR_SAVED_FLAG))
            or (bool(url_text) and url_text != _LINGARR_DEFAULT_URL)
            or bool(token_text)
            or active == _LINGARR_PLUGIN_ID
            or inst.id in (selected, fallback)
        )
        inst_id = inst.id
        if inst_id is None:
            continue
        if not was_configured:
            # Drop unused auto-created 2.8 Lingarr stub rows when the plugin is not installed.
            if (
                not inst_settings
                and not lingarr_installed
                and not store.plugin_active(_LINGARR_PLUGIN_ID)
            ):
                store.delete_instance(inst_id)
            continue
        try:
            target_url = normalize_destination(url_text or _LINGARR_DEFAULT_URL)
        except DestinationError:
            target_url = _LINGARR_DEFAULT_URL
        migrated_settings = {
            k: v for k, v in inst_settings.items() if k != _LINGARR_SAVED_FLAG
        }
        migrated_settings["server_url"] = target_url
        store.save_instance_settings(
            inst_id,
            migrated_settings,
            schema=DestinationSchema(),
            settings_version=1,
        )
        if token_text and not mask_credential_refusal("api_token", token_text, None):
            origin = effective_destinations(_LINGARR_SCHEMA, {"server_url": target_url})
            owner = (INSTANCE, inst_id)
            if not store.secrets_for_request(owner, origin).get("api_token"):
                store.set_secret(owner, "api_token", token_text, destinations=origin)


def migrate_legacy_settings(
    section,
    store: TranslatorStore,
    *,
    digest_key: bytes,
    schema_lookup=_official_schema,
    defer_google: bool = False,
    google_default_allowed: bool = True,
    removing_plugins: frozenset[str] = frozenset(),
    lingarr_installed: bool = False,
) -> dict:
    """Write records once, then reconcile only changed fields still owned by the migration."""
    with store.transaction():
        entry = _lock_receipt(store)
        active = _normalize_translator_type(getattr(section, "translator_type", None))
        selected, fallback = store.pointers()
        if (
            entry is None
            and defer_google
            and active in (None, GOOGLE_PLUGIN_ID)
            and google_default_allowed
            and (selected, fallback) == (None, None)
        ):
            # The seed path can select its exact staged release on a subsequent boot.
            return {}
        receipt = (
            json.loads(entry.receipt) if entry is not None else {"connections": {}}
        )
        sources = _legacy_connections(section)
        kinds = sorted(sources, key=lambda backend: backend != active)
        if entry is None:
            target = _LEGACY_ENGINES.get(active)
            if target in removing_plugins:
                return {}
            if (
                target
                and selected is None
                and fallback is None
                and (target != GOOGLE_PLUGIN_ID or google_default_allowed)
            ):
                existing = (
                    store.list_instances(target) if target == GOOGLE_PLUGIN_ID else ()
                )
                instance = next(
                    (row for row in existing if row.enabled), None
                ) or store.ensure_instance(target)
                receipt["engine"] = instance.id
                receipt["engine_created_at"] = _created_at(instance)
                receipt["select"] = True
                if target == GOOGLE_PLUGIN_ID:
                    receipt["google_default"] = True
                elif target == _AI:
                    receipt["ai_backend"] = active
        _migrate_lingarr_instance(
            section,
            store,
            active=active,
            selected=selected,
            fallback=fallback,
            lingarr_installed=lingarr_installed,
        )
        if (
            _AI not in removing_plugins
            and "ai" not in receipt
            and (
                (entry is None and active in sources)
                or any(legacy.secret for legacy in sources.values())
            )
        ):
            engine = store.ensure_instance(_AI)
            # A preexisting connection belongs to its user, even when its type matches.
            if engine.id not in (selected, fallback) and not store.list_connections(
                engine.id
            ):
                receipt["ai"] = engine.id
                receipt["ai_created_at"] = _created_at(engine)
        if "ai_created_at" in receipt:
            instance = store.get_instance(receipt["ai"], fresh=True)
            if not _owns_ai(receipt, instance):
                _retire_ai(receipt)
            elif active == "openrouter" and receipt.get("engine") == instance.id:
                receipt["drain"] = instance.id
        if (
            _AI not in removing_plugins
            and "ai_created_at" in receipt
            and not receipt.get("ai_retired")
        ):
            existing_types = {
                row.backend_type for row in store.list_connections(receipt["ai"])
            }
            for backend in kinds:
                legacy = sources[backend]
                record = receipt["connections"].get(backend)
                if record is None and (
                    legacy.secret or (entry is None and backend == active)
                ):
                    if backend in existing_types:
                        continue
                    schema = schema_lookup(backend)
                    enabled = (
                        entry is None
                        and receipt.get("engine") == receipt["ai"]
                        and backend == active
                    )
                    row, record = _create_connection(
                        store,
                        receipt["ai"],
                        backend,
                        legacy,
                        enabled,
                        schema,
                        digest_key,
                    )
                    receipt["connections"][backend] = record
                elif record is not None:
                    row = store.get_connection(record["id"], fresh=True)
                    if not _owns_connection(record, row, receipt["ai"], backend):
                        record["retired"] = True
                        continue
                    schema = schema_lookup(backend)
                else:
                    continue
                _sync_connection(store, row, legacy, record, digest_key, schema)
        encoded = json.dumps(receipt, sort_keys=True)
        if entry is None:
            store.session.add(
                TableTranslatorLegacyMigration(id=_RECEIPT_ID, receipt=encoded)
            )
        elif entry.receipt != encoded:
            entry.receipt = encoded
    return receipt


def _clear_retired_credentials(store, section, receipt, key) -> None:
    """Clear only the snapshot value this receipt imported, even after a failed save."""
    from app.config import write_config

    previous = {}
    pending, settled = {}, {}
    for backend, record in receipt.get("connections", {}).items():
        bound = record.get("bound_source")
        if not (record.get("retired") and record.get("bound") and bound) or record.get(
            "cleanup_done"
        ):
            continue
        setting, empty, _ = _LEGACY_CREDENTIALS[backend]
        current = getattr(section, setting, empty)
        if bound != _fingerprint(key, setting, current):
            settled[backend] = bound
            continue
        pending[backend] = bound
        previous[setting] = current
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
                logger.error(
                    "Unable to clear the retired legacy translator credential; will retry at startup"
                )
        if saved:
            settled.update(pending)
    if settled:
        with store.transaction():
            entry = _lock_receipt(store)
            updated = json.loads(entry.receipt)
            for backend, bound in settled.items():
                record = updated["connections"].get(backend)
                if (
                    record
                    and record.get("retired")
                    and record.get("bound_source") == bound
                ):
                    record["cleanup_done"] = True
            entry.receipt = json.dumps(updated, sort_keys=True)


def _backend_ready_for_config_cleanup(receipt: dict, backend: str) -> bool:
    """Whether a backend's legacy config.yaml keys can be removed safely."""
    if receipt.get("ai_retired"):
        return False
    record = (receipt.get("connections") or {}).get(backend)
    if record is None:
        return True
    if not receipt.get("ai_created_at"):
        return False
    if record.get("retired"):
        return bool(record.get("cleanup_done"))
    return bool(record.get("bound"))


def _cleanup_legacy_config_keys(store, section, receipt: dict) -> None:
    """Remove migrated pre-2.9 translator keys from config.yaml without touching live keys."""
    from app.config import remove_translator_setting_keys, write_config

    if receipt.get("select"):
        return
    to_remove = list(_LEGACY_CONFIG_KEYS_ALWAYS_RETIRE)
    cleaned_backends = []
    for backend, keys in _LEGACY_CONFIG_KEYS_BY_BACKEND.items():
        if _backend_ready_for_config_cleanup(receipt, backend):
            to_remove.extend(keys)
            cleaned_backends.append(backend)
    previous = {}
    for key in to_remove:
        if hasattr(section, key):
            previous[key] = getattr(section, key)
        elif isinstance(section, dict) and key in section:
            previous[key] = section[key]
    if not previous:
        return
    if remove_translator_setting_keys(list(previous)):
        saved = False
        try:
            saved = write_config() is True
        except Exception:
            pass
        if not saved:
            for key, value in previous.items():
                try:
                    setattr(section, key, value)
                except Exception:
                    if isinstance(section, dict):
                        section[key] = value
            logger.error(
                "Unable to persist cleanup of retired legacy translator settings; will retry at startup"
            )
            return
        if cleaned_backends:
            with store.transaction():
                entry = _lock_receipt(store)
                if entry is not None:
                    updated = json.loads(entry.receipt)
                    changed = False
                    for backend in cleaned_backends:
                        record = updated.get("connections", {}).get(backend)
                        if record and record.get("bound"):
                            if not record.get("retired"):
                                record["retired"] = True
                                changed = True
                            if not record.get("cleanup_done"):
                                record["cleanup_done"] = True
                                changed = True
                            if record.get("fields"):
                                record["fields"] = {}
                                changed = True
                    if changed:
                        entry.receipt = json.dumps(updated, sort_keys=True)


def record_legacy_connection_edit(store, row, public_fields, secret_fields) -> bool:
    """Record which values the user took over, in the same transaction as the save."""
    if (
        not (public_fields or secret_fields)
        or row.plugin_id
        or row.backend_type not in _LEGACY_CREDENTIALS
    ):
        return False
    entry = _lock_receipt(store)
    if entry is None:
        return False
    receipt = json.loads(entry.receipt)
    record = receipt["connections"].get(row.backend_type)
    if (
        record is None
        or not _owns_connection(record, row, receipt.get("ai"), row.backend_type)
        or not _owns_ai(receipt, store.get_instance(row.instance_id, fresh=True))
    ):
        return False
    for name in public_fields:
        record["fields"].pop(name, None)
    retired = _LEGACY_CREDENTIALS[row.backend_type][2] in secret_fields
    if retired:
        record["retired"] = True
    entry.receipt = json.dumps(receipt, sort_keys=True)
    return retired


def cleanup_legacy_credentials(store) -> None:
    """Retry clearing bound snapshots from the legacy settings after a committed edit."""
    from app.config import settings
    from discover.metadata import CONFIG_LOCK
    from secret_store import get_master_key

    with CONFIG_LOCK:
        entry = store.session.get(
            TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
        )
        if entry is not None:
            receipt = json.loads(entry.receipt)
            _clear_retired_credentials(
                store,
                settings.translator,
                receipt,
                get_master_key().encode(),
            )


def retire_legacy_credentials(
    store, *, connection=None, engine=None, plugin_id=None
) -> None:
    """Retire the migration owner after its connection, engine or plugin is deleted."""
    from discover.metadata import CONFIG_LOCK

    if plugin_id is not None and plugin_id != _AI:
        return
    with CONFIG_LOCK:
        with store.transaction():
            entry = _lock_receipt(store)
            if entry is None:
                return
            receipt = json.loads(entry.receipt)
            if plugin_id == _AI and receipt.get("ai_created_at"):
                _retire_ai(receipt)
            if engine is not None and engine == (
                receipt.get("ai"),
                receipt.get("ai_created_at"),
            ):
                _retire_ai(receipt)
            if connection is not None:
                connection_id, created_at, instance_id, backend = connection
                record = receipt["connections"].get(backend)
                if (
                    record is not None
                    and (record["id"], record.get("created_at"))
                    == (connection_id, created_at)
                    and _owns_ai(receipt, store.get_instance(instance_id, fresh=True))
                ):
                    record["retired"] = True
            updated = json.dumps(receipt, sort_keys=True)
            if entry.receipt != updated:
                entry.receipt = updated
        cleanup_legacy_credentials(store)


def start_legacy_migration(*, defer_google: bool = False) -> None:
    """Run from application boot, before jobs can use a migrated engine."""
    from app.config import settings
    from app.database import database
    from discover.metadata import CONFIG_LOCK
    from provider_hub.kinds import TRANSLATOR, kind_of
    from provider_hub.state import TRANSLATOR_MIGRATION_SUPPRESSED, load_state_strict
    from secret_store import get_master_key, persist_master_key

    from . import runtime_v2_enabled
    from .startup import may_select_google_default

    if not runtime_v2_enabled():
        return
    store = TranslatorStore(database)
    with store._pointer_cycle():
        state = load_state_strict()
        removing_plugins = frozenset(
            state.get(TRANSLATOR_MIGRATION_SUPPRESSED) or ()
        ) | {
            plugin_id
            for plugin_id, row in (state.get("installations") or {}).items()
            if isinstance(row, dict)
            and row.get("state") == "removed"
            and kind_of(row) == TRANSLATOR
        }
        # The receipt and any imported ciphertext must survive a restart with the same key.
        persist_master_key()
        key = get_master_key().encode()
        raw_translator_type = getattr(
            settings.translator, "translator_type", GOOGLE_PLUGIN_ID
        )
        google_default_allowed = _normalize_translator_type(
            raw_translator_type
        ) == GOOGLE_PLUGIN_ID and may_select_google_default(store)
        lingarr_row = (state.get("installations") or {}).get(_LINGARR_PLUGIN_ID)
        lingarr_installed = (
            isinstance(lingarr_row, dict)
            and lingarr_row.get("state") != "removed"
            and kind_of(lingarr_row) == TRANSLATOR
        )
        receipt = migrate_legacy_settings(
            settings.translator,
            store,
            digest_key=key,
            schema_lookup=_official_schema,
            defer_google=defer_google,
            google_default_allowed=google_default_allowed,
            removing_plugins=removing_plugins,
            lingarr_installed=lingarr_installed,
        )
        _clear_retired_credentials(store, settings.translator, receipt, key)
        google_default = receipt.get("google_default")
        if google_default and defer_google and google_default_allowed:
            # A pointer write from an earlier boot may still be pending. The staged release gets priority.
            return
        engine = receipt.get("engine")
        if engine is not None:
            instance = store.get_instance(engine, fresh=True)
            if instance is not None and instance.plugin_id in removing_plugins:
                # A removal supersedes the migration's pending selection.
                return
            if (
                instance is not None
                and _same_row(instance, engine, receipt.get("engine_created_at"))
                and not (receipt.get("ai_retired") and engine == receipt.get("ai"))
            ):
                if instance.plugin_id != _LINGARR_PLUGIN_ID and not store.plugin_active(
                    instance.plugin_id
                ):
                    HOLDS.hold_for_install(engine)
                else:
                    HOLDS.release_install(engine)
                if (
                    receipt.get("select")
                    and (not google_default or google_default_allowed)
                    and store.pointers() == (None, None)
                    and instance.enabled
                ):
                    store.set_pointer_pair(engine, None)
            # Keep the intent until the pointer write succeeded. A later user clear stays cleared.
            if receipt.get("select"):
                settle_legacy_selection(store)
                receipt = dict(receipt)
                receipt.pop("select", None)
        if receipt:
            with CONFIG_LOCK:
                _cleanup_legacy_config_keys(store, settings.translator, receipt)
