# coding=utf-8
"""REST endpoints for per-provider multi-account credential pools."""

from __future__ import annotations

import logging
from typing import Any, Mapping

from flask import request
from flask_restx import Namespace, Resource

from provider_hub.credential_pool import (
    NON_SECRET_ACCOUNT_KEYS,
    SENSITIVE_CREDENTIAL_KEYS,
    CredentialEntryNotFoundError,
    CredentialPoolError,
    DuplicateCredentialLabelError,
    create_entry,
    delete_entry,
    get_decrypted_entry,
    list_entries,
    record_call_failure,
    record_call_success,
    update_entry,
)

from ..utils import authenticate

logger = logging.getLogger(__name__)

api_ns_providers_credentials = Namespace(
    "ProvidersCredentials",
    description="Manage per-provider multi-account credential pools",
)


def _provider_schema_fields(
    provider_id: str,
) -> tuple[set[str] | None, set[str] | None]:
    """Return ``(secret_fields, override_fields)`` for SDK plugins or v1 catalog providers."""
    try:
        from provider_hub import plugin_host

        ctx, _cfg, _secrets = plugin_host.optional_context_config(provider_id)
        if ctx is not None:
            secret_fields: set[str] = set()
            override_fields: set[str] = set()
            page = getattr(ctx, "page", None)
            fields_map = getattr(page, "fields", None)
            if isinstance(fields_map, Mapping):
                for key, spec in fields_map.items():
                    if not isinstance(key, str) or not key:
                        continue
                    if getattr(spec, "host_only", False):
                        continue
                    lowered = key.lower()
                    if lowered in SENSITIVE_CREDENTIAL_KEYS or getattr(
                        spec, "secret", False
                    ):
                        secret_fields.add(key)
                        if lowered in NON_SECRET_ACCOUNT_KEYS:
                            override_fields.add(key)
                    else:
                        override_fields.add(key)
                return secret_fields, override_fields
            return None, None
    except Exception:
        pass

    # Fallback for v1 Provider Hub catalog providers registered via HubProxyProvider.
    try:
        from provider_hub import service as hub_service
        from subliminal_patch.extensions import provider_registry

        manifest: Any = None
        provider_cls = provider_registry[provider_id]
        if provider_cls is not None:
            manifest = getattr(provider_cls, "manifest", None)
        if manifest is None:
            rec = hub_service.get_provider(provider_id, redact=False)
            if isinstance(rec, Mapping):
                manifest = rec.get("manifest")
        if manifest is None:
            return None, None

        if isinstance(manifest, Mapping):
            raw_secrets = manifest.get("secret_fields") or ()
            config_schema = manifest.get("config_schema") or {}
        else:
            raw_secrets = getattr(manifest, "secret_fields", None) or ()
            config_schema = getattr(manifest, "config_schema", None) or {}

        manifest_secrets = {k for k in raw_secrets if isinstance(k, str) and k}
        props = (
            config_schema.get("properties")
            if isinstance(config_schema, Mapping)
            else None
        )
        prop_keys = (
            {k for k in props.keys() if isinstance(k, str) and k}
            if isinstance(props, Mapping)
            else set()
        )
        all_keys = manifest_secrets | prop_keys
        if not all_keys:
            return None, None

        v1_secrets: set[str] = set()
        v1_overrides: set[str] = set()
        for key in all_keys:
            lowered = key.lower()
            if lowered in SENSITIVE_CREDENTIAL_KEYS:
                v1_secrets.add(key)
            elif key in manifest_secrets:
                v1_secrets.add(key)
                if lowered in NON_SECRET_ACCOUNT_KEYS:
                    v1_overrides.add(key)
            else:
                v1_overrides.add(key)
        return v1_secrets, v1_overrides
    except Exception:
        return None, None


def _run_entry_test(provider_id: str, entry_id: int) -> tuple[bool, str]:
    """Run an isolated credential check for *entry_id* without mutating peer entries."""
    cred = get_decrypted_entry(provider_id, entry_id)
    try:
        from provider_hub import plugin_host

        ctx, cfg, _secrets = plugin_host.optional_context_config(provider_id)
        if ctx is not None:
            call_cfg = dict(cfg or {})
            if cred.non_secret_overrides:
                call_cfg.update(cred.non_secret_overrides)
            call_cfg["credential_slot_id"] = cred.slot_id
            endpoint_hint = (
                plugin_host._origin_hint(ctx, call_cfg)
                if getattr(ctx, "page", None) is not None
                else None
            )
            response = plugin_host.call_plugin(
                provider_id,
                "test",
                {"config": call_cfg},
                secrets=cred.secrets or None,
                endpoint_hint=endpoint_hint,
                timeout=15.0,
                network=True,
                allow_video_path_from_params=False,
            )
            if isinstance(response, Mapping) and response.get("ok") is False:
                msg = str(response.get("message") or "Credential test failed")
                return False, msg
            record_call_success(entry_id, is_download=False)
            return True, "Credential verified"
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code == "auth_required":
            record_call_failure(
                provider_id,
                entry_id,
                error_kind="auth_failed",
                error_code="auth_required",
            )
            return False, "Authentication failed for this credential"
        if code == "rate_limited":
            record_call_failure(
                provider_id,
                entry_id,
                error_kind="throttled",
                retry_after=getattr(exc, "retry_after", None),
                error_code="rate_limited",
            )
            return False, "Credential is currently rate-limited"
        if code == "download_limit":
            record_call_failure(
                provider_id,
                entry_id,
                error_kind="exhausted",
                error_code="download_limit",
            )
            return False, "Credential daily download limit reached"
        if code not in ("method_not_found", "unknown_op", "not_installed"):
            logger.debug(
                "Credential test for %s entry %s failed (%s)",
                provider_id,
                entry_id,
                type(exc).__name__,
            )
            return False, "Credential test failed"

    if not cred.secrets and not cred.non_secret_overrides:
        return False, "No credential fields configured"
    return (
        False,
        "Live credential test is not supported by this provider; entry state unchanged",
    )


@api_ns_providers_credentials.route("providers/<string:provider_id>/credentials")
class ProviderCredentialPoolList(Resource):
    @authenticate
    def get(self, provider_id: str):
        """List credential pool entries and health/quota telemetry (secrets masked)."""
        try:
            entries = list_entries(provider_id)
        except CredentialPoolError as err:
            return {"error": str(err)}, 400
        return {"data": entries}, 200

    @authenticate
    def post(self, provider_id: str):
        """Add an encrypted credential entry to *provider_id*'s pool."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"error": "JSON object body required"}, 400
        allowed_secrets, allowed_overrides = _provider_schema_fields(provider_id)
        try:
            entry = create_entry(
                provider_id,
                label=payload.get("label") or "",
                secrets=payload.get("secrets"),
                non_secret_overrides=payload.get("non_secret_overrides"),
                priority=payload.get("priority", 0),
                enabled=payload.get("enabled", True),
                allowed_secret_fields=allowed_secrets,
                allowed_override_fields=allowed_overrides,
            )
        except DuplicateCredentialLabelError as err:
            return {"error": str(err)}, 409
        except CredentialPoolError as err:
            return {"error": str(err)}, 400
        return {"data": entry}, 201


@api_ns_providers_credentials.route(
    "providers/<string:provider_id>/credentials/<int:entry_id>"
)
class ProviderCredentialPoolEntry(Resource):
    @authenticate
    def patch(self, provider_id: str, entry_id: int):
        """Update label, priority, enabled state, rotate/clear secrets, or reset cooldown."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"error": "JSON object body required"}, 400
        allowed_secrets, allowed_overrides = _provider_schema_fields(provider_id)
        try:
            entry = update_entry(
                provider_id,
                entry_id,
                label=payload.get("label") if "label" in payload else None,
                priority=payload.get("priority") if "priority" in payload else None,
                enabled=payload.get("enabled") if "enabled" in payload else None,
                secrets=payload.get("secrets") if "secrets" in payload else None,
                clear_secrets=(
                    payload.get("clear_secrets") if "clear_secrets" in payload else None
                ),
                non_secret_overrides=(
                    payload.get("non_secret_overrides")
                    if "non_secret_overrides" in payload
                    else None
                ),
                reset_cooldown=bool(payload.get("reset_cooldown", False)),
                allowed_secret_fields=allowed_secrets,
                allowed_override_fields=allowed_overrides,
            )
        except CredentialEntryNotFoundError as err:
            return {"error": str(err)}, 404
        except DuplicateCredentialLabelError as err:
            return {"error": str(err)}, 409
        except CredentialPoolError as err:
            return {"error": str(err)}, 400
        return {"data": entry}, 200

    @authenticate
    def delete(self, provider_id: str, entry_id: int):
        """Remove a credential entry from *provider_id*'s pool."""
        try:
            deleted = delete_entry(provider_id, entry_id)
        except CredentialPoolError as err:
            return {"error": str(err)}, 400
        if not deleted:
            return {"error": "Credential entry not found"}, 404
        return "", 204


@api_ns_providers_credentials.route(
    "providers/<string:provider_id>/credentials/<int:entry_id>/test"
)
class ProviderCredentialPoolTest(Resource):
    @authenticate
    def post(self, provider_id: str, entry_id: int):
        """Test a single pooled credential entry without mutating other entries."""
        try:
            ok, message = _run_entry_test(provider_id, entry_id)
            entries = list_entries(provider_id)
            entry_dto: dict[str, Any] | None = next(
                (item for item in entries if item["id"] == entry_id), None
            )
        except CredentialEntryNotFoundError as err:
            return {"error": str(err)}, 404
        except CredentialPoolError as err:
            return {"error": str(err)}, 400
        return {"ok": ok, "message": message, "entry": entry_dto}, 200
