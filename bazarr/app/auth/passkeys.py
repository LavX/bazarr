# coding=utf-8
"""WebAuthn / Passkeys registration, authentication, step-up reauth, and management."""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import delete, select, update
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.exceptions import (
    InvalidAuthenticationResponse,
    InvalidRegistrationResponse,
)
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.auth import store as auth_store
from app.auth.principal import Principal
from app.auth.service import (
    AuthServiceError,
    ConflictServiceError,
    ForbiddenServiceError,
    NotFoundServiceError,
    ValidationServiceError,
)
from app.database import TablePasskeyCredentials, TableUsers

logger = logging.getLogger(__name__)

CHALLENGE_SESSION_KEY = "passkey_challenge"
CHALLENGE_TTL_SECONDS = 300
_NICKNAME_MAX_LENGTH = 80
_RP_ID_ENV = "BAZARR_WEBAUTHN_RP_ID"
_ORIGIN_ENV = "BAZARR_WEBAUTHN_ORIGIN"
_ZERO_AAGUID = "00000000-0000-0000-0000-000000000000"
_MAX_CONSUMED_CHALLENGES = 4096

_challenge_lock = threading.Lock()
_consumed_challenges: OrderedDict[str, float] = OrderedDict()


def clear_consumed_challenges() -> None:
    """Clear in-memory consumed challenge tracking (for isolated tests)."""
    with _challenge_lock:
        _consumed_challenges.clear()


def _mark_challenge_consumed(challenge: str) -> bool:
    """Record ``challenge`` as consumed; return False if already used within TTL."""
    now = time.monotonic()
    with _challenge_lock:
        expired = [k for k, exp in _consumed_challenges.items() if exp <= now]
        for k in expired:
            _consumed_challenges.pop(k, None)
        if challenge in _consumed_challenges:
            return False
        _consumed_challenges[challenge] = now + CHALLENGE_TTL_SECONDS
        while len(_consumed_challenges) > _MAX_CONSUMED_CHALLENGES:
            _consumed_challenges.popitem(last=False)
        return True


class UnknownPasskeyError(NotFoundServiceError):
    """Raised when an assertion references a credential ID not stored in the DB."""

    def __init__(self, credential_id: str, rp_id: str) -> None:
        super().__init__(
            "Passkey is not registered on this server", code="unknown_credential"
        )
        self.credential_id = credential_id
        self.rp_id = rp_id


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc).isoformat()
    return str(value)


def _get_session(db_session: Any | None) -> Any:
    return auth_store.database if db_session is None else db_session


def _get_settings(settings_obj: Any | None) -> Any:
    if settings_obj is not None:
        return settings_obj
    from app.config import settings

    return settings


def b64url_encode(raw: bytes) -> str:
    """Encode bytes as unpadded Base64URL ASCII."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(encoded: str) -> bytes:
    """Decode padded or unpadded Base64URL ASCII into raw bytes."""
    cleaned = encoded.strip()
    if not cleaned:
        raise ValidationServiceError("Empty Base64URL credential identifier")
    padding = "=" * ((4 - len(cleaned) % 4) % 4)
    try:
        return base64.urlsafe_b64decode((cleaned + padding).encode("ascii"))
    except Exception as exc:
        raise ValidationServiceError("Invalid Base64URL value") from exc


def normalize_b64url(value: str) -> str:
    """Canonicalize any Base64URL string into unpadded form."""
    return b64url_encode(b64url_decode(value))


def _is_ip_literal(hostname: str) -> bool:
    cleaned = hostname.strip("[]")
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def _extract_host_without_port(host_header: str) -> str:
    raw = str(host_header or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end != -1:
            return raw[1:end].lower()
    if ":" in raw:
        return raw.rsplit(":", 1)[0].lower()
    return raw.lower()


def resolve_rp_config(
    req: Any, settings_obj: Any | None = None
) -> tuple[str, str, str]:
    """Derive ``(rp_id, rp_name, expected_origin)`` strictly from server configuration.

    Never reads client-supplied body parameters such as ``window.location.hostname``.
    Explicit ``BAZARR_WEBAUTHN_RP_ID`` / ``BAZARR_WEBAUTHN_ORIGIN`` env vars win when
    set; otherwise the server-validated ``req.scheme`` and ``req.host`` are used.
    """
    cfg = _get_settings(settings_obj)
    rp_name = (
        str(
            getattr(getattr(cfg, "general", None), "instance_name", None) or "Bazarr+"
        ).strip()
        or "Bazarr+"
    )

    configured_origin = os.environ.get(_ORIGIN_ENV, "").strip().rstrip("/")
    configured_rp_id = os.environ.get(_RP_ID_ENV, "").strip().lower()

    if configured_origin:
        parsed = urlparse(configured_origin)
        if not parsed.scheme or not parsed.hostname:
            raise ValidationServiceError("Configured WebAuthn origin is invalid")
        expected_origin = f"{parsed.scheme}://{parsed.netloc}"
        derived_host = parsed.hostname.lower()
    else:
        scheme = str(getattr(req, "scheme", "http") or "http").lower()
        host = str(getattr(req, "host", "") or "").strip()
        if not host:
            raise ValidationServiceError("Could not determine server host for passkeys")
        expected_origin = f"{scheme}://{host}"
        derived_host = _extract_host_without_port(host)

    rp_id = configured_rp_id or derived_host
    if not rp_id or _is_ip_literal(rp_id):
        raise ValidationServiceError(
            "Passkeys require a domain name or localhost rather than a raw IP address"
        )
    if (
        configured_rp_id
        and derived_host != configured_rp_id
        and not derived_host.endswith(f".{configured_rp_id}")
    ):
        raise ValidationServiceError(
            "Request host does not match the configured WebAuthn RP ID"
        )

    return rp_id, rp_name, expected_origin


def _parse_transports(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            return [str(t) for t in items if isinstance(t, str)]
    except (ValueError, TypeError):
        pass
    return []


def _to_transport_enums(transports: list[str]) -> list[AuthenticatorTransport] | None:
    valid: list[AuthenticatorTransport] = []
    for item in transports:
        try:
            valid.append(AuthenticatorTransport(item))
        except ValueError:
            continue
    return valid or None


def _serialize_credential(row: Any) -> dict[str, Any]:
    aaguid = str(row.aaguid or "").lower()
    return {
        "id": str(row.id),
        "nickname": str(row.nickname or ""),
        "aaguid": "" if aaguid == _ZERO_AAGUID else aaguid,
        "device_type": str(row.credential_device_type or "single_device"),
        "backed_up": bool(row.credential_backed_up),
        "transports": _parse_transports(str(row.transports or "[]")),
        "registered_at": _iso_or_none(row.registered_at),
        "last_used_at": _iso_or_none(row.last_used_at),
    }


def _resolve_user_row(db: Any, user_id: int) -> Any:
    if user_id > 0:
        row = db.execute(
            select(TableUsers).where(TableUsers.id == int(user_id))
        ).scalar_one_or_none()
    else:
        row = db.execute(
            select(TableUsers).where(TableUsers.is_bootstrap == 1)
        ).scalar_one_or_none()
    if row is None:
        raise NotFoundServiceError("User not found")
    return row


def _passkey_user_id_for(db: Any, user_id: int) -> str:
    existing = db.execute(
        select(TablePasskeyCredentials.passkey_user_id)
        .where(TablePasskeyCredentials.user_id == int(user_id))
        .limit(1)
    ).scalar_one_or_none()
    if existing:
        return str(existing)
    return b64url_encode(secrets.token_bytes(32))


def _store_challenge(
    flask_session: Any,
    *,
    challenge: bytes,
    purpose: str,
    expected_uv: str,
    rp_id: str,
    origin: str,
    user_id: int | None = None,
    passkey_user_id: str | None = None,
) -> None:
    flask_session[CHALLENGE_SESSION_KEY] = {
        "challenge": b64url_encode(challenge),
        "purpose": purpose,
        "expected_uv": expected_uv,
        "rp_id": rp_id,
        "origin": origin,
        "user_id": user_id,
        "passkey_user_id": passkey_user_id,
        "created_at": time.time(),
    }


def _consume_challenge(
    flask_session: Any,
    *,
    expected_purpose: str,
    expected_user_id: int | None = None,
) -> dict[str, Any]:
    state = flask_session.pop(CHALLENGE_SESSION_KEY, None)
    if not isinstance(state, dict):
        raise ValidationServiceError("No active passkey challenge; try again")
    created_at = float(state.get("created_at") or 0)
    if time.time() - created_at > CHALLENGE_TTL_SECONDS:
        raise ValidationServiceError("Passkey challenge expired; try again")
    if state.get("purpose") != expected_purpose:
        raise ValidationServiceError("Passkey challenge purpose mismatch")
    if expected_user_id is not None and state.get("user_id") != expected_user_id:
        raise ForbiddenServiceError("Passkey challenge belongs to a different user")
    challenge_b64 = str(state.get("challenge") or "")
    if not challenge_b64 or not _mark_challenge_consumed(challenge_b64):
        raise ValidationServiceError("Passkey challenge already used; try again")
    return state


def list_credentials(
    user_id: int,
    *,
    req: Any,
    db_session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    rows = (
        db.execute(
            select(TablePasskeyCredentials)
            .where(TablePasskeyCredentials.user_id == int(user.id))
            .order_by(TablePasskeyCredentials.registered_at.desc())
        )
        .scalars()
        .all()
    )
    try:
        rp_id, _rp_name, _origin = resolve_rp_config(req, settings_obj)
    except AuthServiceError:
        rp_id = ""
    passkey_uid = str(rows[0].passkey_user_id) if rows else ""
    return {
        "rp_id": rp_id,
        "passkey_user_id": passkey_uid,
        "username": str(user.username),
        "credentials": [_serialize_credential(row) for row in rows],
    }


def begin_registration(
    user_id: int,
    *,
    req: Any,
    flask_session: Any,
    db_session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    cfg = _get_settings(settings_obj)
    if getattr(getattr(cfg, "auth", None), "type", None) != "form":
        raise ConflictServiceError("Passkey registration requires form authentication")

    rp_id, rp_name, expected_origin = resolve_rp_config(req, cfg)
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    if int(user.enabled) != 1:
        raise ForbiddenServiceError("Account is disabled")

    existing_rows = (
        db.execute(
            select(TablePasskeyCredentials).where(
                TablePasskeyCredentials.user_id == int(user.id)
            )
        )
        .scalars()
        .all()
    )
    exclude = [
        PublicKeyCredentialDescriptor(
            id=b64url_decode(str(row.id)),
            transports=_to_transport_enums(_parse_transports(str(row.transports))),
        )
        for row in existing_rows
    ]
    passkey_uid = _passkey_user_id_for(db, int(user.id))
    expected_uv = UserVerificationRequirement.PREFERRED

    options = generate_registration_options(
        rp_id=rp_id,
        rp_name=rp_name,
        user_id=b64url_decode(passkey_uid),
        user_name=str(user.username),
        user_display_name=str(user.username),
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=expected_uv,
        ),
        exclude_credentials=exclude,
    )
    _store_challenge(
        flask_session,
        challenge=options.challenge,
        purpose="register",
        expected_uv=expected_uv.value,
        rp_id=rp_id,
        origin=expected_origin,
        user_id=int(user.id),
        passkey_user_id=passkey_uid,
    )
    return json.loads(options_to_json(options))


def finish_registration(
    user_id: int,
    credential_payload: dict[str, Any],
    *,
    nickname: str = "",
    flask_session: Any,
    db_session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    cfg = _get_settings(settings_obj)
    if getattr(getattr(cfg, "auth", None), "type", None) != "form":
        raise ConflictServiceError("Passkey registration requires form authentication")
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    if int(user.enabled) != 1:
        raise ForbiddenServiceError("Account is disabled")
    state = _consume_challenge(
        flask_session, expected_purpose="register", expected_user_id=int(user.id)
    )
    if not isinstance(credential_payload, dict):
        raise ValidationServiceError("Missing registration credential payload")

    expected_uv = str(state.get("expected_uv") or "preferred")
    try:
        verified = verify_registration_response(
            credential=credential_payload,
            expected_challenge=b64url_decode(str(state["challenge"])),
            expected_origin=str(state["origin"]),
            expected_rp_id=str(state["rp_id"]),
            require_user_verification=(expected_uv == "required"),
        )
    except InvalidRegistrationResponse as exc:
        raise ValidationServiceError(f"Passkey registration failed: {exc}") from exc

    cred_id = b64url_encode(verified.credential_id)
    existing = db.execute(
        select(TablePasskeyCredentials.id).where(TablePasskeyCredentials.id == cred_id)
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictServiceError("This passkey is already registered")

    raw_transports = (
        credential_payload.get("response", {}).get("transports")
        if isinstance(credential_payload.get("response"), dict)
        else None
    )
    transports = (
        [str(t) for t in raw_transports if isinstance(t, str)]
        if isinstance(raw_transports, list)
        else []
    )
    cleaned_nickname = str(nickname or "").strip()[:_NICKNAME_MAX_LENGTH] or "Passkey"
    aaguid = str(getattr(verified, "aaguid", "") or "").lower()
    if aaguid == _ZERO_AAGUID:
        aaguid = ""

    device_type = getattr(
        verified.credential_device_type, "value", str(verified.credential_device_type)
    )
    now = _utcnow()
    row = TablePasskeyCredentials(
        id=cred_id,
        user_id=int(user.id),
        passkey_user_id=str(
            state.get("passkey_user_id") or _passkey_user_id_for(db, int(user.id))
        ),
        credential_public_key=bytes(verified.credential_public_key),
        credential_device_type=str(device_type),
        credential_backed_up=1 if verified.credential_backed_up else 0,
        aaguid=aaguid,
        transports=json.dumps(transports),
        counter=int(verified.sign_count or 0),
        nickname=cleaned_nickname,
        registered_at=now,
        last_used_at=None,
    )
    db.add(row)
    db.flush()
    logger.info(
        "Auth audit: registered passkey %r for user %r (id=%s)",
        cleaned_nickname,
        user.username,
        user.id,
    )
    return _serialize_credential(row)


def begin_authentication(
    *,
    req: Any,
    flask_session: Any,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    cfg = _get_settings(settings_obj)
    if getattr(getattr(cfg, "auth", None), "type", None) != "form":
        raise ConflictServiceError("Passkey sign-in requires form authentication")

    rp_id, _rp_name, expected_origin = resolve_rp_config(req, cfg)
    expected_uv = UserVerificationRequirement.PREFERRED
    options = generate_authentication_options(
        rp_id=rp_id,
        user_verification=expected_uv,
    )
    _store_challenge(
        flask_session,
        challenge=options.challenge,
        purpose="authenticate",
        expected_uv=expected_uv.value,
        rp_id=rp_id,
        origin=expected_origin,
    )
    return json.loads(options_to_json(options))


def finish_authentication(
    credential_payload: dict[str, Any],
    *,
    flask_session: Any,
    db_session: Any | None = None,
    settings_obj: Any | None = None,
) -> Principal:
    cfg = _get_settings(settings_obj)
    if getattr(getattr(cfg, "auth", None), "type", None) != "form":
        raise ConflictServiceError("Passkey sign-in requires form authentication")

    state = _consume_challenge(flask_session, expected_purpose="authenticate")
    if not isinstance(credential_payload, dict):
        raise ValidationServiceError("Missing authentication credential payload")

    raw_id = credential_payload.get("id") or credential_payload.get("rawId")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValidationServiceError("Missing passkey credential ID")
    cred_id = normalize_b64url(raw_id)
    rp_id = str(state["rp_id"])

    db = _get_session(db_session)
    cred_row = db.execute(
        select(TablePasskeyCredentials).where(TablePasskeyCredentials.id == cred_id)
    ).scalar_one_or_none()
    if cred_row is None:
        raise UnknownPasskeyError(cred_id, rp_id)

    principal = auth_store.resolve_user_id(int(cred_row.user_id), via="passkey")
    if principal is None:
        raise ForbiddenServiceError("Account is disabled or unavailable")

    expected_uv = str(state.get("expected_uv") or "preferred")
    try:
        verified = verify_authentication_response(
            credential=credential_payload,
            expected_challenge=b64url_decode(str(state["challenge"])),
            expected_origin=str(state["origin"]),
            expected_rp_id=rp_id,
            credential_public_key=bytes(cred_row.credential_public_key),
            credential_current_sign_count=int(cred_row.counter or 0),
            require_user_verification=(expected_uv == "required"),
        )
    except InvalidAuthenticationResponse as exc:
        raise ForbiddenServiceError(f"Passkey verification failed: {exc}") from exc

    db.execute(
        update(TablePasskeyCredentials)
        .where(TablePasskeyCredentials.id == cred_id)
        .values(
            counter=int(verified.new_sign_count or 0),
            credential_backed_up=1 if verified.credential_backed_up else 0,
            last_used_at=_utcnow(),
        )
    )
    db.flush()
    return principal


def begin_reauth(
    user_id: int,
    *,
    req: Any,
    flask_session: Any,
    db_session: Any | None = None,
    settings_obj: Any | None = None,
) -> dict[str, Any]:
    rp_id, _rp_name, expected_origin = resolve_rp_config(req, settings_obj)
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    if int(user.enabled) != 1:
        raise ForbiddenServiceError("Account is disabled")
    rows = (
        db.execute(
            select(TablePasskeyCredentials).where(
                TablePasskeyCredentials.user_id == int(user.id)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        raise NotFoundServiceError("No passkeys registered for this account")

    allow = [
        PublicKeyCredentialDescriptor(
            id=b64url_decode(str(row.id)),
            transports=_to_transport_enums(_parse_transports(str(row.transports))),
        )
        for row in rows
    ]
    expected_uv = UserVerificationRequirement.PREFERRED
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=allow,
        user_verification=expected_uv,
    )
    _store_challenge(
        flask_session,
        challenge=options.challenge,
        purpose="reauth",
        expected_uv=expected_uv.value,
        rp_id=rp_id,
        origin=expected_origin,
        user_id=int(user.id),
    )
    return json.loads(options_to_json(options))


def finish_reauth(
    user_id: int,
    credential_payload: dict[str, Any],
    *,
    flask_session: Any,
    db_session: Any | None = None,
) -> Principal:
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    if int(user.enabled) != 1:
        raise ForbiddenServiceError("Account is disabled")
    principal = auth_store.resolve_user_id(int(user.id), via="passkey")
    if principal is None:
        raise ForbiddenServiceError("Account is disabled or unavailable")
    state = _consume_challenge(
        flask_session, expected_purpose="reauth", expected_user_id=int(user.id)
    )
    if not isinstance(credential_payload, dict):
        raise ValidationServiceError("Missing passkey assertion payload")

    raw_id = credential_payload.get("id") or credential_payload.get("rawId")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValidationServiceError("Missing passkey credential ID")
    cred_id = normalize_b64url(raw_id)
    rp_id = str(state["rp_id"])

    cred_row = db.execute(
        select(TablePasskeyCredentials).where(TablePasskeyCredentials.id == cred_id)
    ).scalar_one_or_none()
    if cred_row is None:
        raise UnknownPasskeyError(cred_id, rp_id)
    if int(cred_row.user_id) != int(user.id):
        raise ForbiddenServiceError("Passkey does not belong to the signed-in user")

    expected_uv = str(state.get("expected_uv") or "preferred")
    try:
        verified = verify_authentication_response(
            credential=credential_payload,
            expected_challenge=b64url_decode(str(state["challenge"])),
            expected_origin=str(state["origin"]),
            expected_rp_id=rp_id,
            credential_public_key=bytes(cred_row.credential_public_key),
            credential_current_sign_count=int(cred_row.counter or 0),
            require_user_verification=(expected_uv == "required"),
        )
    except InvalidAuthenticationResponse as exc:
        raise ForbiddenServiceError(f"Passkey verification failed: {exc}") from exc

    db.execute(
        update(TablePasskeyCredentials)
        .where(TablePasskeyCredentials.id == cred_id)
        .values(
            counter=int(verified.new_sign_count or 0),
            credential_backed_up=1 if verified.credential_backed_up else 0,
            last_used_at=_utcnow(),
        )
    )
    db.flush()
    return principal


def rename_credential(
    user_id: int,
    credential_id: str,
    nickname: str,
    *,
    db_session: Any | None = None,
) -> dict[str, Any]:
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    cred_id = normalize_b64url(credential_id)
    cleaned = str(nickname or "").strip()
    if not cleaned:
        raise ValidationServiceError("Nickname is required")
    if len(cleaned) > _NICKNAME_MAX_LENGTH:
        raise ValidationServiceError(
            f"Nickname must be at most {_NICKNAME_MAX_LENGTH} characters"
        )

    row = db.execute(
        select(TablePasskeyCredentials).where(
            TablePasskeyCredentials.id == cred_id,
            TablePasskeyCredentials.user_id == int(user.id),
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundServiceError("Passkey not found")

    db.execute(
        update(TablePasskeyCredentials)
        .where(TablePasskeyCredentials.id == cred_id)
        .values(nickname=cleaned)
    )
    db.flush()
    refreshed = db.execute(
        select(TablePasskeyCredentials).where(TablePasskeyCredentials.id == cred_id)
    ).scalar_one()
    return _serialize_credential(refreshed)


def delete_credential(
    user_id: int,
    credential_id: str,
    *,
    db_session: Any | None = None,
) -> None:
    db = _get_session(db_session)
    user = _resolve_user_row(db, user_id)
    cred_id = normalize_b64url(credential_id)

    row = db.execute(
        select(TablePasskeyCredentials).where(
            TablePasskeyCredentials.id == cred_id,
            TablePasskeyCredentials.user_id == int(user.id),
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundServiceError("Passkey not found")

    db.execute(
        delete(TablePasskeyCredentials).where(
            TablePasskeyCredentials.id == cred_id,
            TablePasskeyCredentials.user_id == int(user.id),
        )
    )
    db.flush()
    logger.info(
        "Auth audit: deleted passkey %r for user %r (id=%s)",
        row.nickname,
        user.username,
        user.id,
    )
