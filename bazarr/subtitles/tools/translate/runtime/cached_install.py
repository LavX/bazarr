# coding=utf-8
"""Install the official AI engine for a 2.7 migration, using the signed Hub cache."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import time

from provider_hub import catalog_feed, consent, datadir, service
from provider_hub.kinds import TRANSLATOR, catalog_kind_of, kind_of
from provider_hub.manifest import ManifestValidationError
from provider_hub.plugin_manifest import PYTHON_BUNDLE, STDIO_WORKER
from provider_hub.state import (
    OFFICIAL_PLUGIN_CATALOG_REPO,
    OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
    load_state_strict,
    mutate_state,
)

from .destinations import schema_for_backend
from .gate import HOLDS
from .legacy_migration import (
    LEGACY_ORIGINS,
    _fits_connection,
    _legacy_connections,
    _verified_scope,
    cached_draft_settings,
    owned_ai_connections,
    reconcile_cached_connections,
    selected_migration_connection,
)
from .store import CONNECTION, OFFICIAL_ENGINE_PLUGIN_ID

PLUGIN = OFFICIAL_ENGINE_PLUGIN_ID
SOURCE = OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
STATE_KEY = "legacy_ai_install"
BASE_BACKOFF = 60
MAX_BACKOFF = 3600
INSTALL_TIMEOUT = 60
_now = time.time
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Offer:
    key: str
    entry: dict
    digest: str
    automatic: bool

    def view(self):
        return {
            "source": SOURCE,
            "version": self.entry["version"],
            "name": self.entry["name"],
            "plugin_id": PLUGIN,
        }


def _verified_commit(state):
    source = state["catalog_sources"].get(SOURCE)
    if (
        not isinstance(source, dict)
        or source.get("trusted") is not True
        or source.get("enabled") is False
        or source.get("dev_ref")
        or source.get("signature_verified") is not True
        or source.get("catalog_signature") != catalog_feed.SIGNATURE_VERIFIED
        or source.get("catalog_channel") != catalog_feed.CHANNEL_MAIN
        or not catalog_feed.signed_feed_enabled(SOURCE)
    ):
        return None
    feed = catalog_feed.feeds(state, SOURCE).get(catalog_feed.CHANNEL_MAIN)
    commit = source.get("catalog_signed_commit")
    if (
        not isinstance(feed, dict)
        or not service._is_commit_sha(commit)
        or feed.get("source_commit") != commit
    ):
        return None
    for field in ("signed_version", "key_file_version"):
        value = source.get("catalog_" + field)
        if type(value) is not int or value < 1 or value != feed.get(field):
            return None
    for value in (feed.get("not_before"), source.get("catalog_expires_at")):
        try:
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            return None
    if (
        source["catalog_expires_at"] != feed.get("expires")
        or catalog_feed.supply_refusal(state, source)
        or service._revocations_stale(
            state, (catalog_feed.CHANNEL_MAIN,), source_id=SOURCE
        )
    ):
        return None
    return commit


def candidate(state) -> Offer | None:
    """Select one installable release from the official signed plugins list."""
    commit = _verified_commit(state)
    if commit is None:
        return None
    host = service.current_host()
    usable = service._entry_usable(state, host)
    entries = {}
    for key, entry in state["catalog_entries"].items():
        if (
            not isinstance(entry, dict)
            or entry.get("source") != SOURCE
            or entry.get("provider_id") != PLUGIN
            or entry.get("trusted") is not True
            or entry.get("resolved_commit") != commit
            or entry.get("catalog_list") != service.CATALOG_LIST_PLUGINS
            or catalog_kind_of(entry) != TRANSLATOR
        ):
            continue
        manifest = entry.get("manifest")
        origin = manifest.get("source") if isinstance(manifest, dict) else None
        if (
            not isinstance(origin, dict)
            or origin.get("commit") != commit
            or origin.get("repo") != OFFICIAL_PLUGIN_CATALOG_REPO
            or not isinstance(entry.get("name"), str)
            or manifest.get("version") != entry.get("version")
            or not usable(entry)
        ):
            continue
        entries[key] = entry
    entry = service.select_entry(entries.values(), PLUGIN, usable=lambda entry: True)
    if entry is None:
        return None
    resolved = service._closure_of(state, entry, host)
    if len(resolved.members) != 1 or resolved.external or resolved.satisfied_by:
        return None
    plugin = resolved.members[0].plugin
    if (
        plugin.artifact != PYTHON_BUNDLE
        or plugin.process != STDIO_WORKER
        or plugin.requires
        or plugin.extends
    ):
        return None
    summary = service._catalog_install_summary(state, entry, resolved)
    # The official plugin offers an unconfigured OpenAI-compatible back end.
    # Migration never creates or enables it, and it must have no default destination.
    custom = dict(plugin.backend_fields).get("openai_compatible", ())
    automatic = (
        set(plugin.permissions) <= {"network"}
        and set(plugin.all_endpoints) <= set(LEGACY_ORIGINS.values())
        and consent._destination_fields(plugin) <= {"openai_compatible.base_url"}
        and not any(
            field.get("destination") and field.get("default") for field in custom
        )
    )
    key = next(key for key, item in entries.items() if item is entry)
    return Offer(key, entry, summary["digest"], automatic)


def _legacy(store, row, manifest):
    """Validate the saved draft against the release without making a worker request."""
    from app.config import settings

    legacy = _legacy_connections(settings.translator).get(row.backend_type)
    try:
        schema = schema_for_backend(manifest, row.backend_type)
    except ManifestValidationError:
        return None
    if (
        legacy is None
        or schema is None
        or not _verified_scope(schema, store.settings_of(row), legacy)
    ):
        return None
    return legacy, schema


def _draft_credential_presence(store, row, manifest, record):
    """Return whether a valid draft has its key, or None if it cannot install."""
    match = _legacy(store, row, manifest)
    if match is None:
        return None
    legacy, schema = match
    settings, host, missing = cached_draft_settings(store, row, legacy, schema)
    approved_with_key = (record.get("approved_with_key") or {}).get(
        row.backend_type
    ) == _owner(row)
    if not legacy.secret and (missing is None or approved_with_key):
        return None
    credential = (
        (legacy.secret_field, legacy.secret)
        if row.awaiting_secrets and legacy.secret
        else None
    )
    if _verified_scope(schema, settings, legacy) and _fits_connection(
        store, row, schema, settings, host, credential=credential, pending=missing
    ):
        return bool(legacy.secret)
    return None


def _may_install(state):
    """A failed first install can retry. Other Hub lifecycle choices win."""
    row = state["installations"].get(PLUGIN)
    if PLUGIN in (state.get("kept_data") or {}):
        return False
    if PLUGIN not in state["installations"]:
        return True
    return (
        isinstance(row, dict)
        and row.get("state") == "failed"
        and row.get("source_id") == SOURCE
        and kind_of(row) == TRANSLATOR
        and row.get("origin") == "catalog"
        and row.get("trusted") is True
        and row.get("enabled") is not False
        and not row.get("active_version")
        and not row.get("staged_version")
        and not row.get("blocked")
        and not row.get("revoked")
    )


def _stamp(row):
    return {
        "id": row.id,
        "created_at": row.created_at.isoformat(),
        "revision": row.revision,
    }


def _owner(row):
    return {"id": row.id, "created_at": row.created_at.isoformat()}


def _identity(offer):
    return {
        "digest": offer.digest,
        "manifest": consent.digest_of(offer.entry["manifest"]),
    }


def _request_for(request, row):
    connection = request.get("connection") if isinstance(request, dict) else None
    return isinstance(connection, dict) and all(
        connection.get(key) == value for key, value in _owner(row).items()
    )


def _request_matches(request, row, offer):
    return request == {"connection": _stamp(row), **_identity(offer)}


def _declined(record, row):
    owner = _owner(row)
    return owner == record.get("declined") or owner in record.get(
        "declined_connections", []
    )


def _migration_stage(state):
    row = state["installations"].get(PLUGIN)
    if (
        isinstance(row, dict)
        and row.get("state") == "staged"
        and isinstance(row.get("migration_install"), dict)
        and not row.get("active_version")
    ):
        return row
    return None


def view(store, instance):
    """Review and withdrawal stay available for a failed or migration-owned staged install."""
    if instance.plugin_id != PLUGIN or not instance.enabled:
        return None
    state = load_state_strict()
    staged = _migration_stage(state)
    if staged is None and not _may_install(state):
        return None
    rows = owned_ai_connections(store, instance)
    if not rows:
        return None
    record = state.get(STATE_KEY) or {}
    request = record.get("request")
    retry_at = _retry_at(record, _now())
    offer = candidate(state)
    staged_owner = (
        _stage_owner(state, staged, store, offer) if staged is not None else None
    )
    connections = []
    for row in rows:
        can_install = (
            offer is not None
            and _draft_credential_presence(store, row, offer.entry["manifest"], record)
            is not None
        )
        declined = _declined(record, row)
        # A request can still be withdrawn after its draft or release stops qualifying.
        connections.append(
            {
                "id": row.id,
                "revision": row.revision,
                "backend_type": row.backend_type,
                "pending": (
                    can_install
                    and not declined
                    and _request_matches(request, row, offer)
                    and (
                        staged is None
                        or (
                            staged_owner == row
                            and staged["migration_install"]["explicit"]
                        )
                    )
                ),
                "can_decline": (
                    not declined
                    and (
                        _request_for(request, row)
                        or (
                            staged is not None
                            and _request_for(staged["migration_install"], row)
                        )
                        or selected_migration_connection(store, instance, row)
                    )
                ),
                "can_install": can_install,
            }
        )
    return {
        "offer": offer.view() if offer else None,
        "retry_at": retry_at,
        "connections": connections,
        "staged_eligible": staged_owner is not None if staged is not None else None,
    }


def request_install(store, row, instance, digest):
    """Save explicit consent for this release and connection, or withdraw that choice."""
    if not instance.enabled or row not in owned_ai_connections(store, instance):
        raise service.ProviderHubInstallError(
            "This back end no longer belongs to the legacy translator migration."
        )
    stamp = _stamp(row)
    owner = _owner(row)

    def save(state):
        record = state.setdefault(STATE_KEY, {})
        stage = _migration_stage(state)
        if digest is None:
            if _request_for(record.get("request"), row):
                record.pop("request")
            declined = record.setdefault("declined_connections", [])
            if owner not in declined:
                declined.append(owner)
            if stage is not None and _request_for(stage["migration_install"], row):
                service._abandon_staged_release(
                    state, PLUGIN, stage, "The translator install was cancelled."
                )
            return
        offer = candidate(state) if stage is not None or _may_install(state) else None
        if offer is None:
            raise service.ProviderHubInstallError(
                "A verified compatible AI translator release is not available in the catalog cache."
            )
        presence = _draft_credential_presence(
            store, row, offer.entry["manifest"], record
        )
        if presence is None:
            raise service.ProviderHubInstallError(
                "Check this back end's saved settings and credential before installing."
            )
        if digest != offer.digest:
            raise service.ProviderHubConsentError(
                service.CONSENT_CHANGED_REASON, changed=True
            )
        request = {"connection": stamp, **_identity(offer)}
        if stage is not None and (
            stage["migration_install"] != {**request, "explicit": True}
            or stage.get("staged_manifest") != offer.entry["manifest"]
        ):
            service._abandon_staged_release(
                state, PLUGIN, stage, "A new translator install was reviewed."
            )
        record["request"] = request
        if presence:
            # Keep the owner stamp through withdrawal. A clear after this approval
            # cannot turn the same connection back into a first-key draft.
            record.setdefault("approved_with_key", {})[row.backend_type] = owner
        if record.get("declined") == owner:
            record.pop("declined")
        if owner in record.get("declined_connections", []):
            record["declined_connections"].remove(owner)

    mutate_state(save)


def _stage_owner(state, installation, store, offer, *, lock=False):
    """Return the still-authorized owner of this exact migration stage."""
    from . import runtime_v2_flag

    authorization = installation.get("migration_install")
    if (
        not runtime_v2_flag()
        or not isinstance(authorization, dict)
        or installation.get("source_id") != SOURCE
        or installation.get("origin") != "catalog"
        or kind_of(installation) != TRANSLATOR
        or installation.get("trusted") is not True
        or installation.get("enabled") is False
        or installation.get("active_version")
        or installation.get("blocked")
        or installation.get("revoked")
    ):
        return None
    if offer is None or offer.entry["manifest"] != installation.get("staged_manifest"):
        return None
    connection = authorization.get("connection")
    if not isinstance(connection, dict) or type(connection.get("id")) is not int:
        return None
    record = state.get(STATE_KEY) or {}
    explicit = authorization.get("explicit") is True
    if authorization != {
        "connection": connection,
        **_identity(offer),
        "explicit": explicit,
    }:
        return None
    request = record.get("request")
    if explicit and request != {"connection": connection, **_identity(offer)}:
        return None
    row = store.get_connection(connection["id"], fresh=True)
    instance = (
        store.get_instance(row.instance_id, fresh=True, lock=lock)
        if row is not None
        else None
    )
    if lock and instance is not None:
        row = store.get_connection(connection["id"], lock=True)
    if (
        instance is None
        or row is None
        or not instance.enabled
        or _stamp(row) != connection
        or _declined(record, row)
        or row not in owned_ai_connections(store, instance)
        or (
            not explicit
            and (
                not offer.automatic
                or _request_for(request, row)
                or not selected_migration_connection(store, instance, row)
            )
        )
        or _draft_credential_presence(store, row, offer.entry["manifest"], record)
        is None
    ):
        return None
    return row


def authorized_stage(state, installation):
    from app.database import database
    from . import runtime_v2_enabled
    from .store import TranslatorStore

    return (
        runtime_v2_enabled()
        and _stage_owner(
            state, installation, TranslatorStore(database), candidate(state)
        )
        is not None
    )


def apply_activation(state, installation, store, manifest):
    """Apply settings and consume consent only in the transaction that promotes this stage."""
    from .host_fields import host_of
    from .plugin_update import bring_up_to_date

    row = _stage_owner(state, installation, store, candidate(state), lock=True)
    if row is None:
        raise service.ProviderHubInstallError(
            "The cached translator release or its migration authorization changed."
        )
    explicit = installation["migration_install"]["explicit"]
    match = _legacy(store, row, manifest)
    if match is None or (not explicit and not row.enabled):
        raise service.ProviderHubInstallError(
            "The migrated back end does not fit the cached release."
        )
    legacy, schema = match
    reconcile_cached_connections(store, store.get_instance(row.instance_id), manifest)
    attention = bring_up_to_date(store, PLUGIN, manifest, preserve_pointers=True)
    if explicit and not row.enabled:
        if (
            row.awaiting_secrets
            or not _fits_connection(
                store, row, schema, store.settings_of(row), host_of(row)
            )
            or not store.secrets_for_request(
                (CONNECTION, row.id), frozenset({legacy.origin})
            ).get(legacy.secret_field)
        ):
            raise service.ProviderHubInstallError(
                "The reviewed back end no longer has a usable migrated credential."
            )
        store.update_connection(
            row.id,
            schema=schema,
            enabled=True,
            expected_revision=row.revision,
            preserve_secrets=True,
        )
    if explicit:
        state[STATE_KEY].pop("request")
    return attention


def promote_with_settings(promote):
    from sqlalchemy.orm import Session

    from app.database import database
    from provider_hub.state import StateNotReadyError, mutate_state_with_settings
    from .store import TranslatorStore
    from .transaction import _WRITE_LOCK, write_transaction

    store = TranslatorStore(database)

    # Match settings writes' lock order. The Hub transaction must never wait for a writer
    # holding the runtime lock while that writer waits on the database transaction.
    def commit(state, connection):
        with Session(
            bind=connection,
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        ) as session:
            with write_transaction(session):
                return promote(state, TranslatorStore(session))

    with store._pointer_cycle(), _WRITE_LOCK:
        try:
            result = mutate_state_with_settings(commit)
        except StateNotReadyError as error:
            raise service.ProviderHubInstallError(
                "The cached translator requires a writable Plugin Hub database."
            ) from error
    if result:
        store._refresh_scrubbing()
    return result


def _retry_at(record, now):
    next_attempt = record.get("next_attempt")
    return (
        next_attempt
        if type(next_attempt) in (float, int)
        and now < next_attempt <= now + MAX_BACKOFF
        else None
    )


def _reserve(state, expected, now):
    if state["installations"].get(PLUGIN) != expected:
        return False
    record = state.setdefault(STATE_KEY, {})
    if _retry_at(record, now) is not None:
        return False
    attempts = record.get("attempts", 0)
    attempts = min(max(attempts, 0) + 1, 7) if type(attempts) is int else 1
    record.update(
        attempts=attempts,
        next_attempt=now + min(BASE_BACKOFF * 2 ** (attempts - 1), MAX_BACKOFF),
    )
    return True


def _activate_staged():
    with datadir.release_lock:
        stage = _migration_stage(load_state_strict())
        if stage is not None and service._boot_data_workers_ready(PLUGIN, stage)[0]:
            return service.activate_release(PLUGIN, at_boot=True).activated
    return False


def retry_at_boot(store):
    """Reserve the retry before touching artifacts, and recover a stage through normal activation."""
    state = load_state_strict()
    expected = state["installations"].get(PLUGIN)
    staged = _migration_stage(state)
    if staged is not None:
        # Drop stale or withdrawn stages even when no retry is due.
        if not authorized_stage(state, staged) or mutate_state(
            lambda state: _reserve(state, expected, _now())
        ):
            if _activate_staged():
                row = store.get_connection(
                    staged["migration_install"]["connection"]["id"]
                )
                if row is not None:
                    HOLDS.release_install(row.instance_id)
        return
    if not _may_install(state):
        return
    record = state.get(STATE_KEY) or {}
    request = record.get("request")
    owners = [
        (instance, row)
        for instance in store.list_instances(PLUGIN)
        if instance.enabled
        for row in owned_ai_connections(store, instance)
    ]
    reviewed = next((row for _, row in owners if _request_for(request, row)), None)
    current = next(
        (
            row
            for instance, row in owners
            if selected_migration_connection(store, instance, row)
            and not _declined(record, row)
        ),
        None,
    )
    row = reviewed if reviewed is not None else current
    if (
        row is None
        or _declined(record, row)
        or not mutate_state(lambda state: _reserve(state, expected, _now()))
    ):
        return
    offer = candidate(load_state_strict())
    explicit = reviewed is not None
    if (
        offer is None
        or (explicit and not _request_matches(request, row, offer))
        or (not explicit and not offer.automatic)
        or _draft_credential_presence(store, row, offer.entry["manifest"], record)
        is None
    ):
        return
    HOLDS.hold_for_install(row.instance_id)
    authorization = {
        "connection": _stamp(row),
        **_identity(offer),
        "explicit": explicit,
    }

    def guard(state):
        record = state.get(STATE_KEY) or {}
        if (
            not _may_install(state)
            or state["installations"].get(PLUGIN) != expected
            or candidate(state) != offer
            or _declined(record, row)
            or (explicit and record.get("request") != request)
            or (not explicit and _request_for(record.get("request"), row))
        ):
            raise service.CatalogRegistrationChanged(
                "The verified AI translator release changed before it was staged."
            )

    entry = offer.entry
    try:
        service.install_catalog_entry(
            SOURCE,
            PLUGIN,
            entry["version"],
            entry_key=offer.key,
            consent_digest=offer.digest,
            stage_guard=guard,
            migration_install=authorization,
            install_timeout=INSTALL_TIMEOUT,
        )
        if _activate_staged():
            HOLDS.release_install(row.instance_id)
    except service.ProviderHubInstallError:
        logger.warning(
            "The official AI translator could not be installed from the catalog cache. See Plugin Hub activity."
        )
