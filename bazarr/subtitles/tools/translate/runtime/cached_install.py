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
from provider_hub.state import OFFICIAL_CATALOG_REPO, OFFICIAL_CATALOG_SOURCE_ID, load_state_strict, mutate_state

from .destinations import schema_for_backend
from .gate import HOLDS
from .legacy_migration import (LEGACY_ORIGINS, _fits_connection, _legacy_connections, _official_schema,
                               _verified_scope, owned_ai_connections)
from .store import CONNECTION, OFFICIAL_ENGINE_PLUGIN_ID

PLUGIN = OFFICIAL_ENGINE_PLUGIN_ID
SOURCE = OFFICIAL_CATALOG_SOURCE_ID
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
        return {"source": SOURCE, "version": self.entry["version"],
                "name": self.entry["name"], "plugin_id": PLUGIN}


def _verified_commit(state):
    source = state["catalog_sources"].get(SOURCE)
    if (not isinstance(source, dict) or source.get("trusted") is not True
            or source.get("enabled") is False or source.get("dev_ref")
            or source.get("signature_verified") is not True
            or source.get("catalog_signature") != catalog_feed.SIGNATURE_VERIFIED
            or source.get("catalog_channel") != catalog_feed.CHANNEL_MAIN
            or not catalog_feed.signed_feed_enabled()):
        return None
    feed = catalog_feed.feeds(state).get(catalog_feed.CHANNEL_MAIN)
    commit = source.get("catalog_signed_commit")
    if not isinstance(feed, dict) or not service._is_commit_sha(commit) or feed.get("source_commit") != commit:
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
    if (source["catalog_expires_at"] != feed.get("expires")
            or catalog_feed.supply_refusal(state, source)
            or service._revocations_stale(state, (catalog_feed.CHANNEL_MAIN,))):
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
        if (not isinstance(entry, dict) or entry.get("source") != SOURCE
                or entry.get("provider_id") != PLUGIN or entry.get("trusted") is not True
                or entry.get("resolved_commit") != commit
                or entry.get("catalog_list") != service.CATALOG_LIST_PLUGINS or catalog_kind_of(entry) != TRANSLATOR):
            continue
        manifest = entry.get("manifest")
        origin = manifest.get("source") if isinstance(manifest, dict) else None
        if (not isinstance(origin, dict) or origin.get("commit") != commit or origin.get("repo") != OFFICIAL_CATALOG_REPO
                or not isinstance(entry.get("name"), str) or manifest.get("version") != entry.get("version")
                or not usable(entry)):
            continue
        entries[key] = entry
    entry = service.select_entry(entries.values(), PLUGIN, usable=lambda entry: True)
    if entry is None:
        return None
    resolved = service._closure_of(state, entry, host)
    if len(resolved.members) != 1 or resolved.external or resolved.satisfied_by:
        return None
    plugin = resolved.members[0].plugin
    if plugin.artifact != PYTHON_BUNDLE or plugin.process != STDIO_WORKER or plugin.requires or plugin.extends:
        return None
    summary = service._catalog_install_summary(state, entry, resolved)
    automatic = (set(plugin.permissions) <= {"network"} and set(plugin.all_endpoints) <= set(LEGACY_ORIGINS.values())
                 and not consent._destination_fields(plugin))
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
    if legacy is None or schema is None or not _verified_scope(schema, store.settings_of(row), legacy):
        return None
    return legacy, schema


def _draft_fits(store, row, manifest):
    from .host_fields import host_of

    match = _legacy(store, row, manifest)
    if match is None:
        return False
    legacy, schema = match
    # A sidecar-only key cannot be read. It can be entered after an install.
    missing = legacy.secret_field if row.awaiting_secrets and not legacy.secret and row.enabled else None
    credential = (legacy.secret_field, legacy.secret) if row.awaiting_secrets and legacy.secret else None
    return _fits_connection(store, row, schema, store.settings_of(row), host_of(row),
                            credential=credential, pending=missing)


def _may_install(state):
    """A failed first install can retry. Other Hub lifecycle choices win."""
    row = state["installations"].get(PLUGIN)
    if PLUGIN in (state.get("kept_data") or {}):
        return False
    if PLUGIN not in state["installations"]:
        return True
    return (isinstance(row, dict) and row.get("state") == "failed" and row.get("source_id") == SOURCE
            and kind_of(row) == TRANSLATOR and row.get("origin") == "catalog" and row.get("trusted") is True
            and row.get("enabled") is not False and not row.get("active_version") and not row.get("staged_version")
            and not row.get("blocked") and not row.get("revoked"))


def _stamp(row):
    return {"id": row.id, "created_at": row.created_at.isoformat(), "revision": row.revision}


def _owner(row):
    return {"id": row.id, "created_at": row.created_at.isoformat()}


def _approved(request, row):
    return isinstance(request, dict) and request.get("connection") == _stamp(row)


def _identity(offer):
    return {"digest": offer.digest, "manifest": consent.digest_of(offer.entry["manifest"])}


def view(store, instance):
    """The missing plugin's actions for this migrated engine."""
    if instance.plugin_id != PLUGIN or not instance.enabled:
        return None
    state = load_state_strict()
    if not _may_install(state):
        return None
    rows = owned_ai_connections(store, instance)
    if not rows:
        return None
    record = state.get(STATE_KEY) or {}
    request = record.get("request")
    offer = candidate(state)
    rows = [{"id": row.id, "revision": row.revision, "backend_type": row.backend_type,
             "pending": _approved(request, row) and (offer is None or
                         request == {"connection": _stamp(row), **_identity(offer)}),
             "can_decline": (bool(row.enabled) or _approved(request, row)) and record.get("declined") != _owner(row),
             "can_install": offer is not None and _draft_fits(store, row, offer.entry["manifest"])}
            for row in rows]
    return {"offer": offer.view() if offer else None, "connections": rows}


def request_install(store, row, instance, digest):
    """Save explicit, release-bound consent for the next boot. An empty consent cancels it."""
    if not instance.enabled or row not in owned_ai_connections(store, instance):
        raise service.ProviderHubInstallError("This back end no longer belongs to the legacy translator migration.")
    stamp = _stamp(row)

    def save(state):
        record = state.setdefault(STATE_KEY, {})
        if digest is None:
            if _approved(record.get("request"), row):
                record.pop("request")
            if row.enabled:
                record["declined"] = _owner(row)
            return
        offer = candidate(state) if _may_install(state) else None
        if offer is None or not _draft_fits(store, row, offer.entry["manifest"]):
            raise service.ProviderHubInstallError("A verified compatible AI translator release is not available in the catalog cache.")
        if digest != offer.digest:
            raise service.ProviderHubConsentError(service.CONSENT_CHANGED_REASON, changed=True)
        record.update(attempts=0, next_attempt=0, request={"connection": stamp, **_identity(offer)})
        record.pop("declined", None)

    mutate_state(save)


def _reserve(state, now):
    record = state.setdefault(STATE_KEY, {})
    if not _may_install(state):
        return False
    # A clock correction cannot suppress an attempt longer than the maximum delay.
    next_attempt = record.get("next_attempt", 0)
    if type(next_attempt) in (float, int) and now < next_attempt <= now + MAX_BACKOFF:
        return False
    attempts = record.get("attempts", 0)
    attempts = min(max(attempts, 0) + 1, 7) if type(attempts) is int else 1
    record.update(attempts=attempts, next_attempt=now + min(BASE_BACKOFF * 2 ** (attempts - 1), MAX_BACKOFF))
    return True


def _finish_request(store, state, request, row):
    """Turn on the reviewed back end only after the receipt has bound its key."""
    from .host_fields import host_of

    installed = state["installations"].get(PLUGIN)
    schema = _official_schema(row.backend_type)
    if (schema is None or not isinstance(installed, dict)
            or request["manifest"] != consent.digest_of(installed["manifest"])):
        return
    match = _legacy(store, row, installed["manifest"])
    if (not row.enabled and not row.awaiting_secrets and match is not None
            and _fits_connection(store, row, schema, store.settings_of(row), host_of(row))):
        held = store.secrets_for_request((CONNECTION, row.id), frozenset({match[0].origin}))
        if held.get(match[0].secret_field):
            store.update_connection(row.id, schema=schema, enabled=True, expected_revision=row.revision,
                                    preserve_secrets=True)

    def clear(state):
        record = state.get(STATE_KEY) or {}
        if record.get("request") == request:
            record.pop("request")
    mutate_state(clear)


def authorized_stage(state, installation, *, check_owner=False):
    """A stage left by an interrupted boot still needs the same verified release and intent."""
    from . import runtime_v2_enabled

    authorization = installation.get("migration_install")
    if not runtime_v2_enabled() or not isinstance(authorization, dict):
        return False
    offer = candidate(state)
    if offer is None or offer.entry["manifest"] != installation.get("staged_manifest"):
        return False
    connection = authorization.get("connection")
    if not isinstance(connection, dict):
        return False
    record = state.get(STATE_KEY) or {}
    explicit = authorization.get("explicit") is True
    if explicit:
        if record.get("request") != {"connection": connection, **_identity(offer)}:
            return False
    elif not offer.automatic or record.get("declined") == {
        "id": connection.get("id"), "created_at": connection.get("created_at"),
    }:
        return False
    if not check_owner:
        return True

    from app.database import database
    from .store import TranslatorStore

    store = TranslatorStore(database)
    row = store.get_connection(connection.get("id"), fresh=True)
    instance = store.get_instance(row.instance_id, fresh=True) if row is not None else None
    return (instance is not None and instance.enabled and _stamp(row) == connection
            and row in owned_ai_connections(store, instance)
            and (explicit or (row.enabled and store.pointers()[0] == instance.id))
            and _draft_fits(store, row, offer.entry["manifest"]))


def retry_at_boot(store, *, reconcile=lambda: None):
    """Reserve at most one attempt per backoff window, then use the normal Hub stage and boot activation."""
    state = load_state_strict()
    record = state.get(STATE_KEY) or {}
    request = record.get("request")
    selected, _ = store.pointers()
    owners = [instance for instance in store.list_instances(PLUGIN) if instance.enabled]
    approved = next((row for instance in owners for row in owned_ai_connections(store, instance)
                     if _approved(request, row)), None)
    if approved is not None and _official_schema(approved.backend_type) is not None:
        _finish_request(store, state, request, approved)
        return
    if not _may_install(state):
        return
    engine = next((instance for instance in owners if instance.id == selected), None)
    current = next((row for row in owned_ai_connections(store, engine)
                    if row.enabled and record.get("declined") != _owner(row)), None) if engine is not None else None
    if approved is None and current is None:
        return
    row = approved if approved is not None else current
    HOLDS.hold_for_install(row.instance_id)
    if not mutate_state(lambda state: _reserve(state, _now())):
        return
    offer = candidate(load_state_strict())
    if offer is None:
        return
    explicit = approved is not None and request == {"connection": _stamp(row), **_identity(offer)}
    if (approved is not None and not explicit) or (not explicit and not offer.automatic):
        return
    if not _draft_fits(store, row, offer.entry["manifest"]):
        return
    expected = state["installations"].get(PLUGIN)

    def guard(state):
        record = state.get(STATE_KEY) or {}
        if (not _may_install(state) or state["installations"].get(PLUGIN) != expected
                or candidate(state) != offer or record.get("declined") == _owner(row)
                or (explicit and record.get("request") != request)):
            raise service.CatalogRegistrationChanged("The verified AI translator release changed before it was staged.")

    entry = offer.entry
    try:
        service.install_catalog_entry(SOURCE, PLUGIN, entry["version"], entry_key=offer.key,
                                      consent_digest=offer.digest, stage_guard=guard,
                                      migration_install={"connection": _stamp(row), "explicit": explicit},
                                      install_timeout=INSTALL_TIMEOUT, review_pending=not explicit)
        with datadir.release_lock:
            staged = load_state_strict()["installations"].get(PLUGIN)
            if (not staged or staged.get("state") != "staged" or staged.get("staged_manifest") != entry["manifest"]
                    or not service._boot_data_workers_ready(PLUGIN, staged)[0]
                    or not service.activate_release(PLUGIN, at_boot=True).activated):
                return
        reconcile()
        state = load_state_strict()
        if _official_schema(row.backend_type) is not None:
            if explicit and (fresh := store.get_connection(row.id, fresh=True)) is not None and _approved(request, fresh):
                _finish_request(store, state, request, fresh)
            HOLDS.release_install(row.instance_id)
    except service.ProviderHubInstallError:
        logger.warning("The official AI translator could not be installed from the catalog cache. See Plugin Hub activity.")
