# coding=utf-8
"""Generic multi-account provider credential pool storage, rotation, and quota tracking.

Stores encrypted per-provider credential entries in ``table_provider_credential_pools``,
registers decrypted values with ``secret_store.scrub``, selects the healthiest entry per
request with priority + budget + round-robin ordering, and isolates rate limits / auth
failures per entry so healthy peer keys continue serving without stalling the provider.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Collection, Mapping

from sqlalchemy import and_, case, delete, func, select, update

from app.database import TableProviderCredentialPools, database
from secret_store.crypto import decrypt_secret, encrypt_secret, persist_master_key
from secret_store.scrub import add_database_secret_values

logger = logging.getLogger(__name__)

VALID_POOL_STATES = frozenset({"active", "throttled", "exhausted", "auth_failed"})
_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_FIELD_KEY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")
_RESERVED_KEYS = frozenset(
    {"__proto__", "constructor", "prototype", "credential_slot_id"}
)
SENSITIVE_CREDENTIAL_KEYS = frozenset(
    {"apikey", "api_key", "token", "passkey", "secret", "password", "cookies"}
)
NON_SECRET_ACCOUNT_KEYS = frozenset({"username", "user", "email", "account"})

DEFAULT_THROTTLED_SECONDS = 900.0
DEFAULT_AUTH_FAILED_SECONDS = 86400.0
MAX_RETRY_AFTER_SECONDS = 86400.0
MIN_RETRY_AFTER_SECONDS = 5.0


class CredentialPoolError(ValueError):
    """Validation error on a credential pool operation."""


class DuplicateCredentialLabelError(CredentialPoolError):
    """Raised when a provider already has a pool entry with the same label."""


class CredentialEntryNotFoundError(CredentialPoolError):
    """Raised when a pool entry does not exist for the requested provider."""


@dataclass(frozen=True)
class SelectedCredential:
    entry_id: int
    provider_id: str
    label: str
    slot_id: str
    secrets: dict[str, str]
    non_secret_overrides: dict[str, Any]


def utcnow_naive() -> datetime:
    """Return current UTC timestamp as naive datetime matching Bazarr DB columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def next_utc_midnight(now: datetime | None = None) -> datetime:
    """Return the next UTC midnight after *now* as naive UTC datetime."""
    ts = now or utcnow_naive()
    return (ts + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def credential_slot_id(entry_id: int) -> str:
    """Deterministic opaque session slot id derived from entry PK (never secrets)."""
    digest = hashlib.sha256(
        f"bazarr-cred-slot:{int(entry_id)}".encode("utf-8")
    ).hexdigest()
    return f"slot-{digest[:16]}"


def normalize_provider_id(provider_id: str) -> str:
    pid = str(provider_id or "").strip().lower()
    if not pid or not _PROVIDER_ID_RE.match(pid):
        raise CredentialPoolError("Invalid provider_id")
    return pid


def _validate_field_map(
    raw: Any,
    *,
    name: str,
    allowed_keys: Collection[str] | None = None,
    strings_only: bool = False,
    forbid_sensitive: bool = False,
) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise CredentialPoolError(f"{name} must be an object")
    out: dict[str, Any] = {}
    allowed_set = set(allowed_keys) if allowed_keys is not None else None
    for k, v in raw.items():
        if not isinstance(k, str) or not _FIELD_KEY_RE.match(k) or k in _RESERVED_KEYS:
            raise CredentialPoolError(f"Invalid key in {name}: {k!r}")
        if forbid_sensitive and k.lower() in SENSITIVE_CREDENTIAL_KEYS:
            raise CredentialPoolError(
                f"Sensitive field {k!r} must be stored in secrets, not {name}"
            )
        if allowed_set is not None and k not in allowed_set:
            raise CredentialPoolError(f"Unsupported field in {name}: {k!r}")
        if strings_only:
            if v is None:
                out[k] = ""
            elif isinstance(v, str):
                out[k] = v
            else:
                raise CredentialPoolError(f"{name}.{k} must be a string")
        else:
            if isinstance(v, (str, int, float, bool)) or v is None:
                out[k] = v
            else:
                raise CredentialPoolError(f"{name}.{k} must be a scalar value")
    return out


def encrypt_secret_map(secrets: Mapping[str, str]) -> str:
    """Encrypt every non-empty secret value via secret_store.crypto."""
    non_empty = {k: v for k, v in secrets.items() if isinstance(v, str) and v}
    if non_empty:
        persist_master_key()
    encrypted = {k: encrypt_secret(v) for k, v in non_empty.items()}
    return json.dumps(encrypted, sort_keys=True)


def decrypt_secret_map(raw_json: str | None) -> dict[str, str]:
    """Decrypt stored encrypted_secrets_json into a plaintext key/value map."""
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v:
            continue
        try:
            decrypted = decrypt_secret(v)
        except Exception:
            logger.warning("Could not decrypt pooled credential field %s; skipping", k)
            continue
        if isinstance(decrypted, str) and decrypted:
            out[k] = decrypted
    return out


def _parse_overrides(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _effective_state(row: Any, now: datetime) -> tuple[str, datetime | None]:
    state = str(getattr(row, "state", "active") or "active")
    cooldown_until = getattr(row, "cooldown_until", None)
    if state in ("throttled", "exhausted") and (
        cooldown_until is None or cooldown_until <= now
    ):
        return "active", None
    if state == "auth_failed" and cooldown_until is not None and cooldown_until <= now:
        return "active", None
    return state, cooldown_until


def serialize_entry(row: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Return API-safe dict for *row* with secrets masked as booleans only."""
    ts = now or utcnow_naive()
    state, cooldown_until = _effective_state(row, ts)
    cooldown_seconds = 0
    if cooldown_until is not None and cooldown_until > ts:
        cooldown_seconds = int((cooldown_until - ts).total_seconds())

    raw_secrets = getattr(row, "encrypted_secrets_json", None)
    secrets_configured: dict[str, bool] = {}
    if isinstance(raw_secrets, str) and raw_secrets:
        try:
            parsed = json.loads(raw_secrets)
            if isinstance(parsed, dict):
                secrets_configured = {
                    str(k): True
                    for k, v in parsed.items()
                    if isinstance(k, str) and isinstance(v, str) and v
                }
        except (TypeError, ValueError):
            secrets_configured = {}

    daily_used = int(getattr(row, "daily_used", 0) or 0)
    daily_reset_at = getattr(row, "daily_reset_at", None)
    if daily_reset_at is not None and daily_reset_at <= ts:
        daily_used = 0

    def _iso(dt: datetime | None) -> str | None:
        return dt.replace(tzinfo=timezone.utc).isoformat() if dt is not None else None

    return {
        "id": int(getattr(row, "id")),
        "provider_id": str(getattr(row, "provider_id")),
        "label": str(getattr(row, "label")),
        "enabled": bool(getattr(row, "enabled")),
        "priority": int(getattr(row, "priority", 0) or 0),
        "secrets_configured": secrets_configured,
        "non_secret_overrides": _parse_overrides(
            getattr(row, "non_secret_overrides_json", None)
        ),
        "state": state,
        "cooldown_until": _iso(cooldown_until),
        "cooldown_remaining_seconds": cooldown_seconds,
        "daily_limit_observed": getattr(row, "daily_limit_observed", None),
        "daily_used": daily_used,
        "daily_reset_at": _iso(daily_reset_at),
        "rate_limit_remaining": getattr(row, "rate_limit_remaining", None),
        "rate_limit_reset_at": _iso(getattr(row, "rate_limit_reset_at", None)),
        "last_used_at": _iso(getattr(row, "last_used_at", None)),
        "last_error_code": getattr(row, "last_error_code", None),
        "created_at": _iso(getattr(row, "created_at", None)),
        "updated_at": _iso(getattr(row, "updated_at", None)),
    }


def _notify_provider_unthrottled(provider_id: str) -> None:
    try:
        from app.get_providers import forget_provider_throttle

        forget_provider_throttle(provider_id)
    except Exception:
        logger.debug(
            "Could not clear provider throttle for %s after credential pool update",
            provider_id,
            exc_info=True,
        )


def list_entries(
    provider_id: str, *, now: datetime | None = None, session: Any = None
) -> list[dict[str, Any]]:
    pid = normalize_provider_id(provider_id)
    db = session or database
    rows = (
        db.execute(
            select(TableProviderCredentialPools)
            .where(TableProviderCredentialPools.provider_id == pid)
            .order_by(
                TableProviderCredentialPools.priority.asc(),
                TableProviderCredentialPools.id.asc(),
            )
        )
        .scalars()
        .all()
    )
    ts = now or utcnow_naive()
    return [serialize_entry(row, now=ts) for row in rows]


def create_entry(
    provider_id: str,
    *,
    label: str,
    secrets: Mapping[str, Any] | None = None,
    non_secret_overrides: Mapping[str, Any] | None = None,
    priority: int = 0,
    enabled: bool = True,
    allowed_secret_fields: Collection[str] | None = None,
    allowed_override_fields: Collection[str] | None = None,
    now: datetime | None = None,
    session: Any = None,
) -> dict[str, Any]:
    pid = normalize_provider_id(provider_id)
    clean_label = str(label or "").strip()
    if not clean_label or len(clean_label) > 100:
        raise CredentialPoolError("label must be 1 to 100 characters")
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise CredentialPoolError("priority must be an integer")
    if not isinstance(enabled, bool):
        raise CredentialPoolError("enabled must be a boolean")

    clean_secrets = _validate_field_map(
        secrets, name="secrets", allowed_keys=allowed_secret_fields, strings_only=True
    )
    clean_overrides = _validate_field_map(
        non_secret_overrides,
        name="non_secret_overrides",
        allowed_keys=allowed_override_fields,
        strings_only=False,
        forbid_sensitive=True,
    )
    non_empty_secrets = {k: v for k, v in clean_secrets.items() if v}
    if not non_empty_secrets and not clean_overrides:
        raise CredentialPoolError(
            "At least one credential secret or account field is required"
        )

    db = session or database
    dup = db.execute(
        select(TableProviderCredentialPools.id).where(
            TableProviderCredentialPools.provider_id == pid,
            TableProviderCredentialPools.label == clean_label,
        )
    ).first()
    if dup is not None:
        raise DuplicateCredentialLabelError(
            f"A credential entry named '{clean_label}' already exists for {pid}"
        )

    ts = now or utcnow_naive()
    row = TableProviderCredentialPools(
        provider_id=pid,
        label=clean_label,
        enabled=enabled,
        priority=priority,
        encrypted_secrets_json=encrypt_secret_map(non_empty_secrets),
        non_secret_overrides_json=(
            json.dumps(clean_overrides, sort_keys=True) if clean_overrides else None
        ),
        state="active",
        daily_used=0,
        created_at=ts,
        updated_at=ts,
    )
    db.add(row)
    db.flush()

    if non_empty_secrets:
        add_database_secret_values(non_empty_secrets.values())
    if enabled:
        _notify_provider_unthrottled(pid)
    return serialize_entry(row, now=ts)


def update_entry(
    provider_id: str,
    entry_id: int,
    *,
    label: str | None = None,
    priority: int | None = None,
    enabled: bool | None = None,
    secrets: Mapping[str, Any] | None = None,
    clear_secrets: Collection[str] | None = None,
    non_secret_overrides: Mapping[str, Any] | None = None,
    reset_cooldown: bool = False,
    allowed_secret_fields: Collection[str] | None = None,
    allowed_override_fields: Collection[str] | None = None,
    now: datetime | None = None,
    session: Any = None,
) -> dict[str, Any]:
    pid = normalize_provider_id(provider_id)
    db = session or database
    row = db.execute(
        select(TableProviderCredentialPools).where(
            TableProviderCredentialPools.provider_id == pid,
            TableProviderCredentialPools.id == int(entry_id),
        )
    ).scalar_one_or_none()
    if row is None:
        raise CredentialEntryNotFoundError("Credential entry not found")

    ts = now or utcnow_naive()
    values: dict[str, Any] = {"updated_at": ts}
    became_healthy = False

    if label is not None:
        clean_label = str(label).strip()
        if not clean_label or len(clean_label) > 100:
            raise CredentialPoolError("label must be 1 to 100 characters")
        if clean_label != row.label:
            dup = db.execute(
                select(TableProviderCredentialPools.id).where(
                    TableProviderCredentialPools.provider_id == pid,
                    TableProviderCredentialPools.label == clean_label,
                    TableProviderCredentialPools.id != int(entry_id),
                )
            ).first()
            if dup is not None:
                raise DuplicateCredentialLabelError(
                    f"A credential entry named '{clean_label}' already exists for {pid}"
                )
            values["label"] = clean_label

    if priority is not None:
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise CredentialPoolError("priority must be an integer")
        values["priority"] = priority

    if enabled is not None:
        if not isinstance(enabled, bool):
            raise CredentialPoolError("enabled must be a boolean")
        values["enabled"] = enabled
        if enabled:
            became_healthy = True

    new_plaintext_to_scrub: list[str] = []
    final_secrets = decrypt_secret_map(getattr(row, "encrypted_secrets_json", None))
    final_overrides = _parse_overrides(getattr(row, "non_secret_overrides_json", None))

    if secrets is not None or clear_secrets is not None:
        if clear_secrets is not None:
            if isinstance(clear_secrets, (str, bytes)) or not isinstance(
                clear_secrets, (list, tuple, set, frozenset)
            ):
                raise CredentialPoolError("clear_secrets must be a list of field names")
            for key in clear_secrets:
                if not isinstance(key, str):
                    raise CredentialPoolError(
                        "clear_secrets must contain only string field names"
                    )
                final_secrets.pop(key, None)
        if secrets is not None:
            validated_secrets = _validate_field_map(
                secrets,
                name="secrets",
                allowed_keys=allowed_secret_fields,
                strings_only=True,
            )
            for k, v in validated_secrets.items():
                if v == "":
                    final_secrets.pop(k, None)
                else:
                    final_secrets[k] = v
                    new_plaintext_to_scrub.append(v)
        values["encrypted_secrets_json"] = encrypt_secret_map(final_secrets)
        # Updating secrets on an auth-failed entry resets its auth failure state.
        if getattr(row, "state", None) == "auth_failed":
            values["state"] = "active"
            values["cooldown_until"] = None
            values["last_error_code"] = None
            became_healthy = True

    if non_secret_overrides is not None:
        final_overrides = _validate_field_map(
            non_secret_overrides,
            name="non_secret_overrides",
            allowed_keys=allowed_override_fields,
            strings_only=False,
            forbid_sensitive=True,
        )
        values["non_secret_overrides_json"] = (
            json.dumps(final_overrides, sort_keys=True) if final_overrides else None
        )

    if (
        secrets is not None
        or clear_secrets is not None
        or non_secret_overrides is not None
    ) and (not final_secrets and not final_overrides):
        raise CredentialPoolError(
            "At least one credential secret or account field is required"
        )

    if reset_cooldown:
        values["state"] = "active"
        values["cooldown_until"] = None
        values["last_error_code"] = None
        became_healthy = True

    db.execute(
        update(TableProviderCredentialPools)
        .where(
            TableProviderCredentialPools.provider_id == pid,
            TableProviderCredentialPools.id == int(entry_id),
        )
        .values(**values)
    )
    db.flush()

    if new_plaintext_to_scrub:
        add_database_secret_values(new_plaintext_to_scrub)
    if became_healthy:
        _notify_provider_unthrottled(pid)

    updated_row = db.execute(
        select(TableProviderCredentialPools).where(
            TableProviderCredentialPools.provider_id == pid,
            TableProviderCredentialPools.id == int(entry_id),
        )
    ).scalar_one()
    return serialize_entry(updated_row, now=ts)


def delete_entry(provider_id: str, entry_id: int, *, session: Any = None) -> bool:
    pid = normalize_provider_id(provider_id)
    db = session or database
    result = db.execute(
        delete(TableProviderCredentialPools).where(
            and_(
                TableProviderCredentialPools.provider_id == pid,
                TableProviderCredentialPools.id == int(entry_id),
            )
        )
    )
    return int(getattr(result, "rowcount", 0) or 0) > 0


def get_decrypted_entry(
    provider_id: str, entry_id: int, *, session: Any = None
) -> SelectedCredential:
    pid = normalize_provider_id(provider_id)
    db = session or database
    row = db.execute(
        select(TableProviderCredentialPools).where(
            TableProviderCredentialPools.provider_id == pid,
            TableProviderCredentialPools.id == int(entry_id),
        )
    ).scalar_one_or_none()
    if row is None:
        raise CredentialEntryNotFoundError("Credential entry not found")
    eid = int(getattr(row, "id"))
    secrets = decrypt_secret_map(getattr(row, "encrypted_secrets_json", None))
    if secrets:
        add_database_secret_values(secrets.values())
    return SelectedCredential(
        entry_id=eid,
        provider_id=pid,
        label=str(getattr(row, "label")),
        slot_id=credential_slot_id(eid),
        secrets=secrets,
        non_secret_overrides=_parse_overrides(
            getattr(row, "non_secret_overrides_json", None)
        ),
    )


def has_configured_pool(provider_id: str, *, session: Any = None) -> bool:
    try:
        pid = normalize_provider_id(provider_id)
    except CredentialPoolError:
        return False
    db = session or database
    try:
        row = db.execute(
            select(TableProviderCredentialPools.id)
            .where(
                TableProviderCredentialPools.provider_id == pid,
                TableProviderCredentialPools.enabled.is_(True),
            )
            .limit(1)
        ).first()
        return row is not None
    except Exception:
        return False


def has_healthy_pooled_credential(
    provider_id: str,
    *,
    exclude_entry_ids: Collection[int] = (),
    now: datetime | None = None,
    session: Any = None,
) -> bool:
    try:
        pid = normalize_provider_id(provider_id)
    except CredentialPoolError:
        return False
    db = session or database
    ts = now or utcnow_naive()
    excluded = {int(eid) for eid in exclude_entry_ids}
    try:
        rows = (
            db.execute(
                select(TableProviderCredentialPools).where(
                    TableProviderCredentialPools.provider_id == pid,
                    TableProviderCredentialPools.enabled.is_(True),
                )
            )
            .scalars()
            .all()
        )
    except Exception:
        return False
    for row in rows:
        if int(getattr(row, "id")) in excluded:
            continue
        state, _ = _effective_state(row, ts)
        if state == "active":
            return True
    return False


def select_credential(
    provider_id: str,
    *,
    exclude_entry_ids: Collection[int] = (),
    now: datetime | None = None,
    session: Any = None,
) -> SelectedCredential | None:
    """Select the healthiest enabled credential entry using priority, budget, and round-robin."""
    try:
        pid = normalize_provider_id(provider_id)
    except CredentialPoolError:
        return None
    db = session or database
    ts = now or utcnow_naive()
    excluded = {int(eid) for eid in exclude_entry_ids}

    rows = (
        db.execute(
            select(TableProviderCredentialPools).where(
                TableProviderCredentialPools.provider_id == pid,
                TableProviderCredentialPools.enabled.is_(True),
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return None

    candidates: list[Any] = []
    for row in rows:
        eid = int(getattr(row, "id"))
        state, _ = _effective_state(row, ts)
        # Auto-recover expired cooldowns in DB so telemetry stays fresh.
        if state == "active" and getattr(row, "state", "active") != "active":
            db.execute(
                update(TableProviderCredentialPools)
                .where(TableProviderCredentialPools.id == eid)
                .values(state="active", cooldown_until=None, updated_at=ts)
            )
        daily_reset_at = getattr(row, "daily_reset_at", None)
        if (
            daily_reset_at is not None
            and daily_reset_at <= ts
            and (getattr(row, "daily_used", 0) or 0) > 0
        ):
            db.execute(
                update(TableProviderCredentialPools)
                .where(TableProviderCredentialPools.id == eid)
                .values(daily_used=0, daily_reset_at=None, updated_at=ts)
            )
        if eid in excluded or state != "active":
            continue
        candidates.append(row)

    if not candidates:
        return None

    def _remaining_budget(row: Any) -> int | None:
        rl_rem = getattr(row, "rate_limit_remaining", None)
        rl_reset = getattr(row, "rate_limit_reset_at", None)
        if rl_rem is not None and (rl_reset is None or rl_reset > ts):
            return int(rl_rem)
        limit = getattr(row, "daily_limit_observed", None)
        if limit is not None:
            used = int(getattr(row, "daily_used", 0) or 0)
            return max(0, int(limit) - used)
        return None

    def _sort_key(row: Any):
        priority = int(getattr(row, "priority", 0) or 0)
        last_used = getattr(row, "last_used_at", None)
        # Equal-priority peers round-robin by least-recently-used; tie-break by remaining budget then id.
        budget = _remaining_budget(row)
        has_budget_zero = 1 if budget == 0 else 0
        return (
            priority,
            has_budget_zero,
            last_used is not None,
            last_used or datetime.min,
            -(budget if budget is not None else -1),
            int(getattr(row, "id")),
        )

    candidates.sort(key=_sort_key)
    chosen = candidates[0]
    chosen_id = int(getattr(chosen, "id"))
    db.execute(
        update(TableProviderCredentialPools)
        .where(TableProviderCredentialPools.id == chosen_id)
        .values(last_used_at=ts, updated_at=ts)
    )
    db.flush()

    secrets = decrypt_secret_map(getattr(chosen, "encrypted_secrets_json", None))
    if secrets:
        add_database_secret_values(secrets.values())
    return SelectedCredential(
        entry_id=chosen_id,
        provider_id=pid,
        label=str(getattr(chosen, "label")),
        slot_id=credential_slot_id(chosen_id),
        secrets=secrets,
        non_secret_overrides=_parse_overrides(
            getattr(chosen, "non_secret_overrides_json", None)
        ),
    )


def record_call_success(
    entry_id: int,
    *,
    is_download: bool = False,
    quota_headers: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    session: Any = None,
) -> None:
    """Record a successful provider call and update learned daily/rate-limit telemetry."""
    db = session or database
    row = db.execute(
        select(TableProviderCredentialPools).where(
            TableProviderCredentialPools.id == int(entry_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return
    ts = now or utcnow_naive()
    values: dict[str, Any] = {
        "state": "active",
        "cooldown_until": None,
        "last_error_code": None,
        "last_used_at": ts,
        "updated_at": ts,
    }
    reset_expired = and_(
        TableProviderCredentialPools.daily_reset_at.is_not(None),
        TableProviderCredentialPools.daily_reset_at <= ts,
    )
    if is_download:
        next_midnight = next_utc_midnight(ts)
        values["daily_used"] = case(
            (reset_expired, 1),
            else_=func.coalesce(TableProviderCredentialPools.daily_used, 0) + 1,
        )
        values["daily_reset_at"] = case(
            (
                reset_expired | TableProviderCredentialPools.daily_reset_at.is_(None),
                next_midnight,
            ),
            else_=TableProviderCredentialPools.daily_reset_at,
        )
    else:
        values["daily_used"] = case(
            (reset_expired, 0),
            else_=func.coalesce(TableProviderCredentialPools.daily_used, 0),
        )
        values["daily_reset_at"] = case(
            (reset_expired, None),
            else_=TableProviderCredentialPools.daily_reset_at,
        )

    if isinstance(quota_headers, Mapping):
        lowered = {str(k).lower(): v for k, v in quota_headers.items()}
        for key in ("x-ratelimit-remaining", "ratelimit-remaining"):
            if key in lowered:
                try:
                    values["rate_limit_remaining"] = max(0, int(lowered[key]))
                except (TypeError, ValueError):
                    pass
        for key in ("x-ratelimit-limit", "ratelimit-limit", "daily_limit"):
            if key in lowered:
                try:
                    val = int(lowered[key])
                    if val > 0:
                        values["daily_limit_observed"] = val
                except (TypeError, ValueError):
                    pass
        for key in ("x-ratelimit-reset", "ratelimit-reset"):
            if key in lowered:
                try:
                    raw_reset = float(lowered[key])
                    if raw_reset > 1_000_000_000:
                        values["rate_limit_reset_at"] = datetime.fromtimestamp(
                            raw_reset, tz=timezone.utc
                        ).replace(tzinfo=None)
                    elif raw_reset > 0:
                        values["rate_limit_reset_at"] = ts + timedelta(
                            seconds=min(raw_reset, MAX_RETRY_AFTER_SECONDS)
                        )
                except (TypeError, ValueError, OSError):
                    pass

    db.execute(
        update(TableProviderCredentialPools)
        .where(TableProviderCredentialPools.id == int(entry_id))
        .values(**values)
    )
    db.flush()


def record_call_failure(
    provider_id: str,
    entry_id: int,
    *,
    error_kind: str,
    retry_after: float | None = None,
    error_code: str | None = None,
    now: datetime | None = None,
    session: Any = None,
) -> bool:
    """Mark *entry_id* throttled/exhausted/auth_failed and return if healthy peers remain."""
    pid = normalize_provider_id(provider_id)
    if error_kind not in ("throttled", "exhausted", "auth_failed"):
        error_kind = "throttled"
    db = session or database
    ts = now or utcnow_naive()

    clamped_retry: float | None = None
    if retry_after is not None:
        try:
            clamped_retry = max(
                MIN_RETRY_AFTER_SECONDS,
                min(MAX_RETRY_AFTER_SECONDS, float(retry_after)),
            )
        except (TypeError, ValueError):
            clamped_retry = None

    values: dict[str, Any] = {
        "state": error_kind,
        "last_error_code": (str(error_code)[:64] if error_code else error_kind),
        "updated_at": ts,
    }
    if error_kind == "throttled":
        values["cooldown_until"] = ts + timedelta(
            seconds=clamped_retry or DEFAULT_THROTTLED_SECONDS
        )
        values["rate_limit_remaining"] = 0
        values["rate_limit_reset_at"] = values["cooldown_until"]
    elif error_kind == "exhausted":
        reset_at = (
            ts + timedelta(seconds=clamped_retry)
            if clamped_retry is not None
            else next_utc_midnight(ts)
        )
        values["cooldown_until"] = reset_at
        values["daily_reset_at"] = reset_at
    else:
        values["cooldown_until"] = ts + timedelta(
            seconds=clamped_retry or DEFAULT_AUTH_FAILED_SECONDS
        )

    db.execute(
        update(TableProviderCredentialPools)
        .where(
            TableProviderCredentialPools.provider_id == pid,
            TableProviderCredentialPools.id == int(entry_id),
        )
        .values(**values)
    )
    db.flush()

    return has_healthy_pooled_credential(
        pid, exclude_entry_ids=(int(entry_id),), now=ts, session=db
    )
