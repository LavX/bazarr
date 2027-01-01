# coding=utf-8
"""The universal plugin host: settings store, worker calls and actions for any plugin with a settings page.

A plugin declares its settings form, test, option lists, actions, local assets
and managed-service lease in ``plugin.json`` (``settings_page``, validated by
settings_schema). This module runs all of it from that declaration alone:

* an encrypted per-plugin settings store at ``<config>/plugin_settings/<id>.json``;
* supervised, sandboxed worker calls with a per-plugin operation lock, exact
  revalidation after the lock wait, cancellation and a minimal port policy;
* executable and read-file grants a field asks for, checked against every
  writable, configuration, hub and protected path;
* the local assets a plugin needs before an offline call, downloaded through
  its own network action strictly inside its ``models`` folder;
* an ephemeral managed-service lease when the config selects the service mode.

A kind may add a few optional hooks on its Kind object (``legacy_settings_page``,
``legacy_settings_filename``, ``host_flags``, ``save_host_flags``). Nothing here
names any one plugin.
"""

from __future__ import annotations

import contextvars
import copy
import json
import logging
import os
import re
import shutil
import stat
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Callable, Iterable, Iterator, Mapping

from . import settings_schema as schema
from .kinds import TRANSCRIBER, get_kind, kind_of, known_kinds
from .manifest import ManifestValidationError
from .plugin_manifest import PLUGIN_ID_RE
from .sdk_dist.bazarr_plugin_sdk import spillover as _sdk_spillover

logger = logging.getLogger(__name__)

SETTINGS_DIRNAME = "plugin_settings"
_ENTRY_PART_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_CLASS_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
WRAPPED_KEY = "__bazarr_sdk_value__"
IN_DATA_KEY = "__bazarr_sdk_json_in_data__"
DEFAULT_PORTS = frozenset({80, 443})
SERVICE_ACTIONS = schema.RESERVED_ACTION_IDS

TEST_TIMEOUT = 130.0
LIGHT_TIMEOUT = 60.0
HEAVY_TIMEOUT = 3600.0

_VALID_GGML_MAGICS = frozenset(
    {b"lmgg", b"fmgg", b"tjgg", b"ggml", b"ggmf", b"ggjt", b"GGUF"}
)
_RESULT_KEYS = frozenset(
    {
        "ok",
        "pending",
        "message",
        "latency_ms",
        "server",
        "service_id",
        "prepare",
        "details",
    }
)

_POOL_LOCK = threading.Lock()
_ACTIVE_SESSIONS: dict[str, Any] = {}
_WITHDRAWN_PLUGINS: set[str] = set()
_OP_LOCKS_GUARD = threading.Lock()
_OP_LOCKS: dict[str, threading.Lock] = {}
_SETTINGS_LOCK = threading.RLock()


_ERROR_STATUS_MAP: dict[str, int] = {
    "invalid": 400,
    "invalid_request": 400,
    "invalid_config": 400,
    "auth_required": 401,
    "budget_exceeded": 402,
    "denied": 403,
    "unauthorized": 403,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "rate_limited": 429,
    "cancelled": 499,
    "unavailable": 503,
    "not_configured": 503,
    "dependency_unavailable": 503,
    "timeout": 504,
}


def status_code_for_error(code: str, default: int = 502) -> int:
    """Return the HTTP status code mapped from a plugin or host error code."""
    return _ERROR_STATUS_MAP.get(str(code or "").strip().lower(), default)


class PluginHostError(RuntimeError):
    """A plugin host operation failed; carries the API code and HTTP status."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "internal",
        status_code: int | None = None,
        field_errors: Mapping[str, str] | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = (
            status_code_for_error(code) if status_code is None else status_code
        )
        self.field_errors = dict(field_errors or {})
        self.retry_after = retry_after


@dataclass(frozen=True)
class ResolvedWorker:
    plugin_id: str
    interpreter: Path
    bundle: Path
    entry: str
    manifest: Mapping[str, Any]
    kind: str = ""
    data_key: str | None = None


@dataclass(frozen=True)
class PluginContext:
    plugin_id: str
    kind: str
    row: Mapping[str, Any] | None
    page: schema.SettingsPage

    @property
    def name(self) -> str:
        manifest = (self.row or {}).get("manifest")
        if isinstance(manifest, Mapping) and isinstance(manifest.get("name"), str):
            return str(manifest["name"])
        return self.page.title

    @property
    def kind_api(self) -> str | None:
        manifest = (self.row or {}).get("manifest")
        value = manifest.get("kind_api") if isinstance(manifest, Mapping) else None
        return value if isinstance(value, str) else None


def _unavailable(message: str, status: int = 503) -> PluginHostError:
    return PluginHostError(message, code="unavailable", status_code=status)


def _invalid(
    message: str, field_errors: Mapping[str, str] | None = None
) -> PluginHostError:
    return PluginHostError(
        message, code="invalid_config", status_code=400, field_errors=field_errors
    )


def _cancelled() -> PluginHostError:
    return PluginHostError(
        "The request was cancelled.", code="cancelled", status_code=499
    )


def _conflict(message: str) -> PluginHostError:
    return PluginHostError(message, code="conflict", status_code=409)


# --------------------------------------------------------------------------- installations


def load_installations() -> dict[str, Any]:
    try:
        from . import state as hub_state

        installations = hub_state.load_state().get("installations")
        return installations if isinstance(installations, dict) else {}
    except Exception:
        return {}


def installation(
    plugin_id: str, installations: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """The installed row of ``plugin_id`` (not removed), or None."""
    rows = installations if installations is not None else load_installations()
    row = rows.get(plugin_id) if isinstance(plugin_id, str) else None
    if isinstance(row, dict) and row.get("state") != "removed":
        return row
    return None


def is_live(row: Mapping[str, Any] | None) -> bool:
    if not isinstance(row, Mapping):
        return False
    pid = str(row.get("provider_id") or "")
    if pid and pid in _WITHDRAWN_PLUGINS:
        return False
    return bool(
        row.get("enabled", True)
        and row.get("active_version")
        and row.get("state") == "active"
        and not row.get("revoked")
        and not row.get("blocked")
    )


def _row_version(row: Mapping[str, Any] | None) -> str | None:
    if not isinstance(row, Mapping):
        return None
    return row.get("active_version") or row.get("staged_version")


def _kind_hook(kind: str, name: str) -> Callable[..., Any] | None:
    try:
        hook = getattr(get_kind(kind), name, None)
    except Exception:
        return None
    return hook if callable(hook) else None


def settings_page_for(
    plugin_id: str, row: Mapping[str, Any] | None, kind: str | None = None
) -> schema.SettingsPage | None:
    """The plugin's declared settings page, or the kind's legacy page for an older manifest that has none."""
    manifest = row.get("manifest") if isinstance(row, Mapping) else None
    manifest = manifest if isinstance(manifest, Mapping) else {}
    kind_api = (
        manifest.get("kind_api") if isinstance(manifest.get("kind_api"), str) else None
    )
    try:
        if manifest.get("settings_page") is not None:
            return schema.parse_settings_page(
                manifest["settings_page"], plugin_id=plugin_id, kind_api=kind_api
            )
        resolved_kind = kind or (kind_of(row) if isinstance(row, Mapping) else None)
        hook = (
            _kind_hook(resolved_kind, "legacy_settings_page") if resolved_kind else None
        )
        legacy = hook(plugin_id) if hook is not None else None
        if legacy is None:
            return None
        return schema.parse_settings_page(
            legacy, plugin_id=plugin_id, kind_api=kind_api
        )
    except ManifestValidationError:
        logger.warning(
            "The settings page of plugin %s is invalid", plugin_id, exc_info=True
        )
        return None


def context(
    plugin_id: str,
    *,
    kind: str | None = None,
    require_installed: bool = True,
    installations: Mapping[str, Any] | None = None,
) -> PluginContext:
    """Everything the host needs to serve ``plugin_id``'s settings page; raises PluginHostError 404."""
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.match(plugin_id):
        raise PluginHostError("Plugin not found.", code="not_found", status_code=404)
    row = installation(plugin_id, installations)
    if row is not None and kind_of(row) not in known_kinds():
        row = None
    if row is None and require_installed:
        raise PluginHostError("Plugin not found.", code="not_found", status_code=404)
    resolved_kind = kind_of(row) if row is not None else (kind or "")
    page = settings_page_for(plugin_id, row, resolved_kind or None)
    if page is None:
        if row is None:
            raise PluginHostError(
                "Plugin not found.", code="not_found", status_code=404
            )
        raise PluginHostError(
            "This plugin has no settings page.",
            code="no_settings_page",
            status_code=404,
        )
    return PluginContext(plugin_id, resolved_kind, row, page)


# --------------------------------------------------------------------------- settings store


def _config_dir() -> Path:
    from app.get_args import args

    return Path(args.config_dir)


def settings_dir() -> Path:
    return _config_dir() / SETTINGS_DIRNAME


def settings_path(plugin_id: str) -> Path:
    if not PLUGIN_ID_RE.match(plugin_id or ""):
        raise PluginHostError("Plugin not found.", code="not_found", status_code=404)
    return settings_dir() / f"{plugin_id}.json"


def legacy_settings_path(plugin_id: str, kind: str) -> Path | None:
    hook = _kind_hook(kind, "legacy_settings_filename") if kind else None
    name = hook(plugin_id) if hook is not None else None
    if (
        not isinstance(name, str)
        or not name
        or "/" in name
        or "\\" in name
        or name.startswith(".")
    ):
        return None
    return _config_dir() / name


def encrypt_secret(plaintext: str) -> str:
    from secret_store.crypto import (
        encrypt_secret as _encrypt,
        is_encrypted,
        persist_master_key,
    )
    from secret_store.scrub import add_runtime_secret_values

    cleaned = plaintext.strip()
    if not cleaned:
        return ""
    if is_encrypted(cleaned):
        return cleaned
    persist_master_key()
    encrypted = _encrypt(cleaned)
    if not encrypted or not is_encrypted(encrypted):
        raise PluginHostError(
            "Unable to encrypt a plugin secret for storage.",
            code="internal",
            status_code=500,
        )
    add_runtime_secret_values([cleaned])
    return encrypted


def decrypt_secret(stored_value: Any) -> str:
    if not isinstance(stored_value, str) or not stored_value.strip():
        return ""
    from secret_store.crypto import decrypt_secret as _decrypt
    from secret_store.scrub import add_runtime_secret_values

    cleaned = str(_decrypt(stored_value.strip()) or "").strip()
    if cleaned:
        add_runtime_secret_values([cleaned])
    return cleaned


def _write_json_0600(path: Path, data: Mapping[str, Any]) -> None:
    payload = json.dumps(dict(data), indent=2, sort_keys=True).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink():
        raise PluginHostError(
            "Refusing to write plugin settings through a link.",
            code="internal",
            status_code=500,
        )
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(os.fspath(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_stored(plugin_id: str, data: Mapping[str, Any]) -> None:
    with _SETTINGS_LOCK:
        _write_json_0600(settings_path(plugin_id), data)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Could not read plugin settings at %s", path, exc_info=True)
        return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _seed_from_row(ctx: PluginContext) -> dict[str, Any]:
    """Values the plugin's Plugin Hub row already carries for declared fields (a first-read migration)."""
    row = ctx.row
    raw_cfg = row.get("config") if isinstance(row, Mapping) else None
    if not isinstance(raw_cfg, Mapping) or not raw_cfg:
        return {}
    try:
        from . import service as hub_service
        from . import state as hub_state

        effective, _ = hub_service._effective_installation_config(
            dict(row or {}), dict(hub_state.load_state())
        )
        effective = dict(effective) if isinstance(effective, Mapping) else dict(raw_cfg)
    except Exception:
        effective = dict(raw_cfg)
    seeded: dict[str, Any] = {}
    for key, value in effective.items():
        spec = ctx.page.fields.get(key)
        if spec is None or value is None:
            continue
        if spec.secret:
            try:
                plain = decrypt_secret(value)
                if plain:
                    seeded[key] = encrypt_secret(plain)
            except Exception:
                logger.warning("Could not migrate a secret of plugin %s", ctx.plugin_id)
            continue
        try:
            seeded[key] = schema.coerce_value(spec, value)
        except ValueError:
            continue
    return seeded


def load_stored(ctx: PluginContext) -> dict[str, Any]:
    """The stored settings of a plugin (secrets still encrypted), migrating an older store on first read."""
    with _SETTINGS_LOCK:
        try:
            path = settings_path(ctx.plugin_id)
        except Exception:
            return {}
        current = _read_json(path)
        if current is not None:
            return current
        legacy = legacy_settings_path(ctx.plugin_id, ctx.kind)
        migrated = _read_json(legacy) if legacy is not None else None
        if not migrated:
            migrated = _seed_from_row(ctx)
        if migrated:
            try:
                _write_json_0600(path, migrated)
            except (OSError, PluginHostError):
                logger.debug(
                    "Could not persist migrated plugin settings", exc_info=True
                )
        return dict(migrated or {})


def effective_config(ctx: PluginContext) -> tuple[dict[str, Any], dict[str, str]]:
    """Declared defaults overlaid with stored values, and the decrypted secrets."""
    config = ctx.page.defaults()
    secrets: dict[str, str] = {}
    for key, value in load_stored(ctx).items():
        spec = ctx.page.fields.get(key)
        if spec is None or value is None:
            continue
        if spec.secret:
            try:
                plain = decrypt_secret(value)
            except Exception:
                logger.warning(
                    "Could not decrypt a stored secret of plugin %s", ctx.plugin_id
                )
                plain = ""
            if plain:
                secrets[key] = plain
            continue
        try:
            config[key] = schema.coerce_value(spec, value)
        except ValueError:
            continue
    return config, secrets


def _draft_parts(draft: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], Any, Any]:
    draft = draft if isinstance(draft, Mapping) else {}
    config = draft.get("config")
    if config is not None and not isinstance(config, Mapping):
        raise _invalid("config must be an object")
    secrets = draft.get("secrets")
    if secrets is not None and not isinstance(secrets, Mapping):
        raise _invalid("secrets must be an object")
    clear = draft.get("clear_secrets")
    if clear is not None and not isinstance(clear, list):
        raise _invalid("clear_secrets must be a list")
    return config or {}, secrets, clear


def _validated(callable_: Callable[[], Any]) -> Any:
    try:
        return callable_()
    except schema.SettingsValidationError as exc:
        raise _invalid(str(exc), exc.field_errors) from exc


def merge_draft(
    ctx: PluginContext, draft: Mapping[str, Any] | None
) -> tuple[dict[str, Any], dict[str, str]]:
    """The saved config and secrets with an unsaved draft on top, for a test, an option list or an action."""
    base_config, base_secrets = effective_config(ctx)
    config_patch, secrets_patch, clear = _draft_parts(draft)
    patch = _validated(lambda: schema.sanitize_config_patch(ctx.page, config_patch))
    values, cleared = _validated(
        lambda: schema.sanitize_secret_patch(ctx.page, secrets_patch, clear)
    )
    merged = {**base_config, **patch}
    secrets = {k: v for k, v in base_secrets.items() if k not in cleared}
    for key in schema.origin_bound_to_clear(ctx.page, base_config, merged, values):
        secrets.pop(key, None)
    secrets.update(values)
    return merged, secrets


def _stamp_settings_version(ctx: PluginContext, stored: dict[str, Any]) -> None:
    manifest = (ctx.row or {}).get("manifest") if isinstance(ctx.row, Mapping) else None
    raw = manifest.get("settings_version") if isinstance(manifest, Mapping) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        stored["_settings_version"] = raw


def save_plugin_settings(
    plugin_id: str,
    payload: Mapping[str, Any],
    *,
    kind: str | None = None,
    require_installed: bool = True,
) -> dict[str, Any]:
    """Validate a draft against the manifest, store it encrypted, apply kind host flags; return the settings."""
    ctx = context(plugin_id, kind=kind, require_installed=require_installed)
    config_patch, secrets_patch, clear = _draft_parts(payload)
    patch = _validated(lambda: schema.sanitize_config_patch(ctx.page, config_patch))
    values, cleared = _validated(
        lambda: schema.sanitize_secret_patch(ctx.page, secrets_patch, clear)
    )
    host_flags = payload.get("host_flags")
    if host_flags is not None and not isinstance(host_flags, Mapping):
        raise _invalid("host_flags must be an object")
    if patch or values or cleared:
        validate_hook = (
            _kind_hook(ctx.kind, "validate_config")
            if (patch and ctx.kind and ctx.row is not None)
            else None
        )
        if validate_hook is not None:
            saved = False
            for _attempt in range(2):
                with _SETTINGS_LOCK:
                    stored_before = copy.deepcopy(dict(load_stored(ctx)))
                    old_config, _ = effective_config(ctx)
                    new_config = {**old_config, **patch}
                if is_live(ctx.row):
                    try:
                        validate_hook(ctx, new_config)
                    except schema.SettingsValidationError as exc:
                        raise _invalid(str(exc), exc.field_errors) from exc
                else:
                    logger.debug(
                        "Skipping worker-backed config validation for inactive plugin %s",
                        ctx.plugin_id,
                    )
                with _SETTINGS_LOCK:
                    current_stored = dict(load_stored(ctx))
                    if current_stored != stored_before:
                        continue
                    drop = cleared | schema.origin_bound_to_clear(
                        ctx.page, old_config, new_config, values
                    )
                    current_stored.update(patch)
                    for key in drop:
                        current_stored.pop(key, None)
                    for key, value in values.items():
                        current_stored[key] = encrypt_secret(value)
                    _stamp_settings_version(ctx, current_stored)
                    write_stored(ctx.plugin_id, current_stored)
                    saved = True
                    break
            if not saved:
                raise _conflict(
                    "Plugin settings changed concurrently. Please save again."
                )
        else:
            with _SETTINGS_LOCK:
                stored = dict(load_stored(ctx))
                old_config, _ = effective_config(ctx)
                new_config = {**old_config, **patch}
                drop = cleared | schema.origin_bound_to_clear(
                    ctx.page, old_config, new_config, values
                )
                stored.update(patch)
                for key in drop:
                    stored.pop(key, None)
                for key, value in values.items():
                    stored[key] = encrypt_secret(value)
                _stamp_settings_version(ctx, stored)
                write_stored(ctx.plugin_id, stored)
        saved_hook = (
            _kind_hook(ctx.kind, "on_config_saved")
            if (ctx.kind and ctx.row is not None)
            else None
        )
        if saved_hook is not None:
            try:
                saved_hook(ctx.plugin_id)
            except Exception:
                logger.warning(
                    "Could not run on_config_saved hook for plugin %s",
                    ctx.plugin_id,
                    exc_info=True,
                )
    if host_flags:
        hook = _kind_hook(ctx.kind, "save_host_flags") if ctx.kind else None
        if hook is not None:
            hook({str(k): schema.coerce_bool(v) for k, v in host_flags.items()})
    return get_plugin_settings(
        plugin_id, kind=kind, require_installed=require_installed
    )


# --------------------------------------------------------------------------- managed services


def _managed() -> Any:
    from . import managed_services

    return managed_services


def _service_error(exc: Exception) -> PluginHostError:
    if isinstance(exc, PluginHostError):
        return exc
    return PluginHostError(
        str(getattr(exc, "message", "") or exc)
        or "The managed service is unavailable.",
        code=str(getattr(exc, "code", "") or "unavailable"),
        status_code=int(getattr(exc, "status_code", 0) or 503),
    )


def linked_services(
    ctx: PluginContext,
    config: Mapping[str, Any],
    *,
    include_image_inspect: bool = False,
    selected_id: str | None = None,
) -> dict[str, Any] | None:
    """The managed services that can serve this page's capability, with the selected one."""
    capability = ctx.page.service_capability
    if not capability:
        return None
    try:
        status = dict(
            _managed().list_managed_services_for_capability(
                capability, include_image_inspect=include_image_inspect
            )
        )
    except Exception as exc:
        logger.debug("Could not read managed service status", exc_info=True)
        status = {
            "managed_containers_available": False,
            "managed_containers_reason": str(exc)
            or "Managed services are unavailable.",
            "services": [],
        }
    status.setdefault("services", [])
    wanted = selected_id
    if wanted is None and ctx.page.service_field:
        wanted = str(config.get(ctx.page.service_field) or "") or None
    result: dict[str, Any] = {"capability": capability, **status}
    if wanted:
        for row in status["services"]:
            if isinstance(row, Mapping) and row.get("id") == wanted:
                result["selected"] = dict(row)
                break
    return result


def _usable(row: Mapping[str, Any]) -> bool:
    return bool(row.get("installed") and row.get("enabled") and row.get("active"))


def resolve_service_id(ctx: PluginContext, config: Mapping[str, Any]) -> str:
    """The managed service to lease: the one the config names, or the first usable one."""
    status = linked_services(ctx, config) or {"services": []}
    rows = [row for row in status["services"] if isinstance(row, Mapping)]
    preferred = (
        str(config.get(ctx.page.service_field) or "").strip().lower()
        if ctx.page.service_field
        else ""
    )
    if preferred:
        if not any(row.get("id") == preferred for row in rows):
            raise _invalid(f"Unknown service plugin: {preferred}")
        return preferred
    for row in rows:
        if _usable(row):
            return str(row["id"])
    raise _unavailable(
        f"No managed service plugin providing {ctx.page.service_capability} is installed. "
        "Install one in Plugin Hub."
    )


@contextmanager
def service_lease(ctx: PluginContext, service_id: str) -> Iterator[Any]:
    """An ephemeral lease on ``service_id`` for this plugin, closed on exit."""
    from . import leases

    capability = str(ctx.page.service_capability)
    try:
        lease = leases.open_managed_strict(
            capability, ctx.plugin_id, service_id=service_id
        )
    except PluginHostError:
        raise
    except Exception as exc:
        raise _unavailable(str(exc) or type(exc).__name__) from exc
    if lease is None:
        status = linked_services(ctx, {}) or {}
        if status.get("managed_containers_available") is False:
            reason = str(status.get("managed_containers_reason") or "").strip()
            raise _unavailable(
                f"Managed containers are not available on this host: {reason}".rstrip(
                    ": "
                )
            )
        raise _unavailable(
            f"Service plugin '{service_id}' is not installed, active and ready. Enable it in Plugin Hub."
        )
    with lease:
        yield lease


def leased_config(
    ctx: PluginContext, config: Mapping[str, Any], url: str, service_id: str
) -> dict[str, Any]:
    """The config a leased call sends: the lease address as origin, no local file paths."""
    leased = dict(config)
    if ctx.page.origin_field:
        leased[ctx.page.origin_field] = url
    if ctx.page.service_field:
        leased[ctx.page.service_field] = service_id
    for key, spec in ctx.page.fields.items():
        if spec.grant == "read_file":
            leased[key] = ""
    return leased


def _service_phase(
    ctx: PluginContext, service_id: str
) -> tuple[str, Any, Mapping[str, Any]]:
    del ctx
    try:
        row = _managed().get_managed_service_status(
            service_id, include_image_inspect=True
        )
    except Exception as exc:
        raise _service_error(exc) from exc
    row_map: Mapping[str, Any] = row if isinstance(row, Mapping) else {}
    raw_prepare = row_map.get("prepare")
    prepare: Mapping[str, Any] = raw_prepare if isinstance(raw_prepare, Mapping) else {}
    return str(prepare.get("phase") or "idle"), row_map.get("image_present"), row_map


def prepare_service(service_id: str, *, name: str | None = None) -> dict[str, Any]:
    try:
        result = dict(_managed().prepare_managed_service(service_id))
    except Exception as exc:
        raise _service_error(exc) from exc
    prepare = result.get("prepare")
    phase = str(prepare.get("phase") or "") if isinstance(prepare, Mapping) else ""
    if phase in ("pulling", "starting"):
        service_name = (
            name
            or (str(result.get("name")).strip() if result.get("name") else None)
            or None
        )
        try:
            from . import jobs as hub_jobs

            job_id = hub_jobs.queue_prepare_service(service_id, name=service_name)
            if job_id:
                result["job_id"] = job_id
        except Exception:
            logger.debug(
                "Could not mirror service prepare for %s in Jobs",
                service_id,
                exc_info=True,
            )
    return result


# --------------------------------------------------------------------------- availability


def plugin_availability(
    ctx: PluginContext, config: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """installed / enabled / active / configured / available / reason, from the page alone."""
    row = ctx.row
    base = {
        "plugin_id": ctx.plugin_id,
        "version": _row_version(row),
        "installed": row is not None,
        "enabled": bool(row.get("enabled", True)) if row is not None else False,
        "active": False,
        "configured": False,
        "available": False,
        "reason": "",
    }
    if row is None:
        return {
            **base,
            "reason": f"{ctx.name} is not installed. Install it from Plugin Hub.",
        }
    base["active"] = bool(
        row.get("active_version")
        and row.get("state") == "active"
        and not row.get("revoked")
        and not row.get("blocked")
        and ctx.plugin_id not in _WITHDRAWN_PLUGINS
    )
    if not base["enabled"]:
        return {**base, "reason": f"{ctx.name} is disabled in Plugin Hub."}
    if not base["active"]:
        return {**base, "reason": f"{ctx.name} is not active."}
    if config is None:
        try:
            config, _ = effective_config(ctx)
        except Exception:
            config = ctx.page.defaults()
    if ctx.page.service_selected(config):
        status = linked_services(ctx, config) or {}
        if not status.get("managed_containers_available"):
            reason = str(status.get("managed_containers_reason") or "").strip()
            return {
                **base,
                "reason": reason
                or "Managed containers are not available on this host.",
            }
        preferred = (
            str(config.get(ctx.page.service_field) or "")
            if ctx.page.service_field
            else ""
        )
        usable = [
            row
            for row in status.get("services", ())
            if isinstance(row, Mapping)
            and (not preferred or row.get("id") == preferred)
            and _usable(row)
        ]
        if not any(row.get("ready") for row in usable):
            reason = (
                "The managed service plugin is not ready yet."
                if usable
                else "Install and enable a managed service plugin in Plugin Hub."
            )
            return {**base, "reason": reason}
    else:
        for key, spec in ctx.page.fields.items():
            if (
                spec.required
                and not spec.secret
                and ctx.page.field_visible(key, config)
                and config.get(key) in (None, "")
            ):
                return {**base, "reason": f"{spec.label} is not configured."}
    return {**base, "configured": True, "available": True}


def _host_flags(kind: str) -> dict[str, Any] | None:
    hook = _kind_hook(kind, "host_flags") if kind else None
    if hook is None:
        return None
    flags = hook()
    return dict(flags) if isinstance(flags, Mapping) and flags.get("flags") else None


def _ui_settings_panel_for(
    plugin_id: str, name: str, row: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Return the sandboxed UI settings panel descriptor when the active plugin declares one."""
    if row is None or not is_live(row):
        return None
    manifest = row.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    ui = manifest.get("ui")
    if not isinstance(ui, Mapping):
        return None
    panel = ui.get("settings_panel")
    if not isinstance(panel, Mapping):
        return None
    raw_entry = panel.get("entry") or ui.get("entry")
    if not isinstance(raw_entry, str) or not raw_entry.startswith("ui/"):
        return None
    rel = raw_entry[len("ui/") :]
    if not rel or "\\" in rel or "\x00" in rel or ".." in Path(rel).parts:
        return None
    if not rel.lower().endswith(".html"):
        return None
    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, Mapping) or raw_entry not in manifest_files:
        return None
    label = panel.get("label")
    from urllib.parse import quote

    encoded_rel = "/".join(quote(seg, safe="") for seg in rel.split("/"))
    return {
        "url": f"/api/plugins/{quote(plugin_id, safe='')}/ui/{encoded_rel}",
        "label": str(label) if isinstance(label, str) and label.strip() else name,
        "full_bleed": panel.get("full_bleed") is True,
    }


def _ui_settings_panel(ctx: PluginContext) -> dict[str, Any] | None:
    """Return the sandboxed UI settings panel descriptor when the active plugin declares one."""
    return _ui_settings_panel_for(ctx.plugin_id, ctx.name, ctx.row)


def _panel_only_settings(
    plugin_id: str,
    installations: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return a panel-only settings payload when an installed plugin has ``ui.settings_panel`` and no ``settings_page``."""
    row = installation(plugin_id, installations)
    if row is None or kind_of(row) not in known_kinds():
        return None
    manifest = row.get("manifest")
    name = (
        str(manifest["name"])
        if isinstance(manifest, Mapping) and isinstance(manifest.get("name"), str)
        else plugin_id
    )
    panel = _ui_settings_panel_for(plugin_id, name, row)
    if panel is None:
        return None
    resolved_kind = kind_of(row)
    enabled = bool(row.get("enabled", True))
    active = bool(
        row.get("active_version")
        and row.get("state") == "active"
        and not row.get("revoked")
        and not row.get("blocked")
        and plugin_id not in _WITHDRAWN_PLUGINS
    )
    reason = ""
    if not enabled:
        reason = f"{name} is disabled in Plugin Hub."
    elif not active:
        reason = f"{name} is not active."
    available = enabled and active
    return {
        "plugin_id": plugin_id,
        "version": _row_version(row),
        "installed": True,
        "enabled": enabled,
        "active": active,
        "configured": available,
        "available": available,
        "reason": reason,
        "name": name,
        "kind": resolved_kind,
        "settings_page": None,
        "config": {},
        "secrets_configured": {},
        "linked_services": None,
        "host_flags": _host_flags(resolved_kind),
        "trusted": bool(row.get("trusted") is True),
        "ui_settings_panel": panel,
    }


def get_plugin_settings(
    plugin_id: str,
    *,
    kind: str | None = None,
    require_installed: bool = True,
    include_image_inspect: bool = True,
) -> dict[str, Any]:
    try:
        ctx = context(plugin_id, kind=kind, require_installed=require_installed)
    except PluginHostError as exc:
        if exc.code == "no_settings_page":
            panel_settings = _panel_only_settings(plugin_id)
            if panel_settings is not None:
                return panel_settings
        raise
    try:
        config, secrets = effective_config(ctx)
    except Exception:
        logger.warning(
            "Could not read the settings of plugin %s", plugin_id, exc_info=True
        )
        config, secrets = ctx.page.defaults(), {}
    availability = plugin_availability(ctx, config)
    return {
        **availability,
        "name": ctx.name,
        "kind": ctx.kind,
        "settings_page": ctx.page.as_json(),
        "config": config,
        "secrets_configured": {
            key: bool(secrets.get(key)) for key in ctx.page.secret_keys
        },
        "linked_services": linked_services(
            ctx, config, include_image_inspect=include_image_inspect
        ),
        "host_flags": _host_flags(ctx.kind),
        "trusted": bool(ctx.row is not None and ctx.row.get("trusted") is True),
        "ui_settings_panel": _ui_settings_panel(ctx),
    }


def list_settings_pages() -> list[dict[str, Any]]:
    """Every installed plugin that has a settings page, for the Settings menu."""
    installations = load_installations()
    pages: list[dict[str, Any]] = []
    for plugin_id in sorted(installations):
        try:
            ctx = context(plugin_id, installations=installations)
        except PluginHostError as exc:
            if exc.code == "no_settings_page":
                panel_settings = _panel_only_settings(
                    plugin_id, installations=installations
                )
                if panel_settings is not None:
                    panel = panel_settings["ui_settings_panel"]
                    pages.append(
                        {
                            "plugin_id": plugin_id,
                            "slug": plugin_id,
                            "title": str(panel.get("label") or panel_settings["name"]),
                            "kind": panel_settings["kind"],
                            "enabled": panel_settings["enabled"],
                            "available": panel_settings["available"],
                            "version": panel_settings["version"],
                            "route": f"/settings/plugins/{plugin_id}",
                        }
                    )
            continue
        availability = plugin_availability(ctx)
        pages.append(
            {
                "plugin_id": plugin_id,
                "slug": ctx.page.slug,
                "title": ctx.page.title,
                "kind": ctx.kind,
                "enabled": availability["enabled"],
                "available": availability["available"],
                "version": availability["version"],
                "route": f"/settings/plugins/{plugin_id}",
            }
        )
    pages.sort(key=lambda item: (item["title"].lower(), item["plugin_id"]))
    return pages


# --------------------------------------------------------------------------- worker calls


def op_lock(plugin_id: str) -> threading.Lock:
    with _OP_LOCKS_GUARD:
        lock = _OP_LOCKS.get(plugin_id)
        if lock is None:
            lock = _OP_LOCKS[plugin_id] = threading.Lock()
        return lock


@contextmanager
def held_op_lock(
    plugin_id: str, cancel_check: Callable[[], bool] | None = None
) -> Iterator[None]:
    """Hold the plugin's operation lock, giving up when the caller cancels while it waits."""
    lock = op_lock(plugin_id)
    acquired = False
    while not acquired:
        if cancel_check and cancel_check():
            raise _cancelled()
        acquired = lock.acquire(timeout=0.25)
    try:
        yield
    finally:
        lock.release()


def require_live(
    plugin_id: str, installations: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The installation of exactly ``plugin_id`` when it is enabled and active; raises PluginHostError."""
    row = installation(plugin_id, installations)
    if row is None:
        raise _unavailable(f"Plugin '{plugin_id}' is not installed.")
    name = str((row.get("manifest") or {}).get("name") or plugin_id)
    if not row.get("enabled", True):
        raise _unavailable(f"{name} is disabled in Plugin Hub.")
    if not is_live(row):
        raise _unavailable(f"{name} is not active.")
    return row


def resolve_worker(
    plugin_id: str, row: Mapping[str, Any] | None = None
) -> ResolvedWorker | None:
    from .seed import resolve_paths
    from .state import provider_hub_dir

    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.match(plugin_id):
        return None
    row = row if row is not None else installation(plugin_id)
    if row is None or not is_live(row):
        return None
    bundle, python, manifest = (
        row.get("active_path"),
        row.get("python_path"),
        row.get("manifest"),
    )
    if not bundle or not python or not isinstance(manifest, dict):
        return None
    module, name = manifest.get("entry_module"), manifest.get("entry_class")
    if (
        not isinstance(module, str)
        or not isinstance(name, str)
        or not _ENTRY_PART_RE.match(module)
        or not _CLASS_NAME_RE.match(name)
    ):
        return None
    paths = resolve_paths(provider_hub_dir(), manifest, bundle, python)
    if paths is None:
        return None
    bundle_path, python_path = paths
    data_key = row.get("active_data_key")
    return ResolvedWorker(
        plugin_id=plugin_id,
        interpreter=python_path,
        bundle=bundle_path,
        entry=f"{module}:{name}",
        manifest=manifest,
        kind=kind_of(row),
        data_key=data_key if isinstance(data_key, str) and data_key else None,
    )


def require_worker(plugin_id: str, *, allow_disabled: bool = False) -> ResolvedWorker:
    if allow_disabled:
        row = installation(plugin_id)
        if row is None:
            raise _unavailable(f"Plugin '{plugin_id}' is not installed.")
        name = str((row.get("manifest") or {}).get("name") or plugin_id)
        if (
            not row.get("active_version")
            or row.get("state") != "active"
            or row.get("revoked")
            or row.get("blocked")
            or plugin_id in _WITHDRAWN_PLUGINS
        ):
            raise _unavailable(f"{name} is not active.")
        resolved = resolve_worker(
            plugin_id, {**row, "provider_id": plugin_id, "enabled": True}
        )
    else:
        row = require_live(plugin_id)
        resolved = resolve_worker(plugin_id, row)
    if resolved is None:
        name = str((row.get("manifest") or {}).get("name") or plugin_id)
        raise _unavailable(f"{name} has no active release.")
    return resolved


def plugin_dirs(plugin_id: str) -> tuple[Path, Path]:
    """The plugin's run folder and its persistent data folder."""
    from .state import provider_hub_dir

    run_dir = provider_hub_dir() / "run" / plugin_id
    return run_dir, run_dir / "data"


def _sdk_root() -> Path:
    return Path(__file__).resolve().parent / "sdk_dist"


def _reserved_ports() -> set[int]:
    try:
        from .provider_roots import own_ports

        return set(own_ports())
    except Exception:
        return set()


def _secret_files(config_dir: Path) -> list[Path]:
    try:
        from .worker import _secret_files as hub_secret_files

        return list(hub_secret_files(config_dir))
    except Exception:
        return []


def _is_path_inside(path: Path | str, roots: Iterable[Path | str]) -> bool:
    try:
        real_target = os.path.realpath(path)
    except OSError:
        return False
    for root in roots:
        try:
            real_root = os.path.realpath(root)
        except OSError:
            continue
        if not real_root or real_root == "/":
            continue
        if real_target == real_root or real_target.startswith(
            real_root.rstrip("/") + "/"
        ):
            return True
    return False


def allowed_read_roots(
    plugin_id: str, data_dir: Path, config_dir: Path
) -> tuple[Path, ...]:
    roots = [data_dir, config_dir / "models", config_dir / f"{plugin_id}_models"]
    if Path("/models").is_dir():
        roots.append(Path("/models"))
    return tuple(roots)


def validate_read_file(
    raw_path: str, allowed_roots: Iterable[Path], extensions: Iterable[str] = ()
) -> Path:
    """A regular, non-symlink file inside an allowed folder, with an allowed extension."""
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise _invalid("The file path is invalid.")
    path = Path(cleaned)
    if not path.is_absolute():
        raise _invalid("The file path must be absolute.")
    allowed_ext = tuple(extensions)
    if allowed_ext and path.suffix.lower() not in allowed_ext:
        raise _invalid(f"The file must end with {' or '.join(allowed_ext)}.")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise _invalid(f"The file does not exist: {cleaned}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise _invalid("The file must be a regular non-symlink file.")
    real_target = os.path.realpath(path)
    if os.path.normpath(os.fspath(path)) != real_target:
        raise _invalid("The file path must not traverse symlinks.")
    allowed_real = [
        os.path.realpath(root) for root in allowed_roots if not Path(root).is_symlink()
    ]
    if not any(
        real_target.startswith(root.rstrip("/") + "/")
        for root in allowed_real
        if root and root != "/"
    ):
        raise _invalid("The file must reside inside the plugin data or models folder.")
    return Path(real_target)


def field_grants(
    ctx: PluginContext, config: Mapping[str, Any], data_dir: Path
) -> tuple[list[Path], list[Path]]:
    """Read files and executables the visible granted fields of ``config`` ask for (lexical candidates)."""
    config_dir = _config_dir()
    read_files: list[Path] = []
    execute_files: list[Path] = []
    for key, spec in ctx.page.fields.items():
        if spec.grant is None or not ctx.page.field_visible(key, config):
            continue
        value = str(config.get(key) or "").strip()
        if not value:
            continue
        if spec.grant == "read_file":
            read_files.append(
                validate_read_file(
                    value,
                    allowed_read_roots(ctx.plugin_id, data_dir, config_dir),
                    spec.extensions,
                )
            )
            continue
        names = {name.lower() for name in spec.executable_names}
        if "\x00" in value or value.lower() in names:
            continue
        path = Path(value)
        if not path.is_absolute() or path.name.lower() not in names:
            continue
        execute_files.append(path)
        execute_files.extend(path.with_name(name) for name in spec.companion_names)
    return read_files, execute_files


def manifest_has_permission(
    manifest: Mapping[str, Any] | None, permission: str
) -> bool:
    """Return True when ``manifest`` explicitly declares ``permission``."""
    if not isinstance(manifest, Mapping):
        return False
    perms = manifest.get("permissions")
    return isinstance(perms, (list, tuple)) and permission in perms


def worker_spec(
    resolved: ResolvedWorker,
    data: Path,
    temp: Path,
    ports: frozenset[int],
    *,
    video_path: str | os.PathLike[str] | None = None,
    allow_media_write: bool = False,
    extra_read_files: Iterable[str | os.PathLike[str]] = (),
    extra_execute_files: Iterable[str | os.PathLike[str]] = (),
    companion_names: Mapping[str, tuple[str, ...]] | None = None,
    granted_host_calls: Iterable[str] = (),
    egress_proxy_url: str | None = None,
    egress_router_port: int | None = None,
    egress_kill_switch: bool = False,
    leased_ports: Iterable[int] = (),
):
    """The sandboxed RuntimeSpec of one worker process."""
    from app.get_args import args
    from .provider_roots import backup_folders, binary_folders
    from .runtime.environment import worker_environment
    from .sandbox.policy import (
        DEFAULT_PATH,
        Limits,
        PROVIDER_EXTRA_READ_PATHS,
        PROVIDER_LIMITS,
        RuntimeSpec,
        SandboxPolicy,
        _trace,
        provider_tree_grants,
    )
    from .state import provider_hub_dir

    for folder in (data, temp):
        if folder.is_symlink():
            raise PluginHostError(
                f"Refusing to use symlinked plugin directory: {folder}", status_code=500
            )
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if folder.is_symlink():
            raise PluginHostError(
                f"Refusing to use symlinked plugin directory: {folder}", status_code=500
            )
        if os.name != "nt":
            try:
                os.chmod(folder, 0o700)
            except OSError:
                pass

    sdk_root = _sdk_root()
    config_dir = Path(args.config_dir)
    backups = backup_folders()
    shields = [config_dir, *backups]
    managed_binaries = config_dir / "managed" / "bin"
    is_transcriber = resolved.kind == TRANSCRIBER
    extra_ro: list[Any] = [
        resolved.bundle,
        sdk_root,
        *PROVIDER_EXTRA_READ_PATHS,
    ]
    tool_dirs: list[str] = []
    if is_transcriber:
        extra_ro.append(managed_binaries)
        bin_dirs = binary_folders()
        granted_bin_dirs = list(provider_tree_grants(bin_dirs, shields))
        extra_ro.extend(granted_bin_dirs)
        tool_dirs.extend(granted_bin_dirs)
        managed_real = os.path.realpath(managed_binaries)
        for folder in bin_dirs:
            real_folder = os.path.realpath(folder)
            if (
                real_folder == managed_real
                or real_folder.startswith(managed_real.rstrip("/") + "/")
            ) and folder not in tool_dirs:
                tool_dirs.append(folder)

    protected: list[Path] = [
        config_dir / "config",
        config_dir / "db",
        config_dir / SETTINGS_DIRNAME,
        *_secret_files(config_dir),
        *backups,
    ]
    legacy = (
        legacy_settings_path(resolved.plugin_id, resolved.kind)
        if resolved.kind
        else None
    )
    if legacy is not None:
        protected.append(legacy)
    hub_dir = provider_hub_dir()

    media_write_dir: Path | None = None
    media_write_lexical_dir: str | None = None
    if (
        allow_media_write
        and manifest_has_permission(resolved.manifest, "media_write")
        and video_path is not None
        and str(video_path).strip()
    ):
        raw_vpath = os.fspath(video_path)
        if (
            "\x00" in raw_vpath
            or not os.path.isabs(raw_vpath)
            or ".." in re.split(r"[\\/]", raw_vpath)
        ):
            raise PluginHostError(
                "Refusing media_write on invalid video path.",
                code="denied",
                status_code=403,
            )
        vpath = Path(raw_vpath)
        try:
            vst = os.lstat(vpath)
        except OSError as exc:
            raise PluginHostError(
                f"Target video file does not exist: {vpath}",
                code="not_found",
                status_code=404,
            ) from exc
        if stat.S_ISLNK(vst.st_mode) or not stat.S_ISREG(vst.st_mode):
            raise PluginHostError(
                f"Refusing media_write on symlinked or non-regular video path: {vpath}",
                code="denied",
                status_code=403,
            )
        media_write_lexical_dir = os.path.normpath(
            os.path.abspath(os.fspath(vpath.parent))
        )
        candidate_dir = Path(os.path.realpath(media_write_lexical_dir))
        if not candidate_dir.is_dir() or os.fspath(candidate_dir) == "/":
            raise PluginHostError(
                "Refusing media_write on invalid target media directory.",
                code="denied",
                status_code=403,
            )
        disallowed_write_roots = [config_dir, hub_dir, *protected, data, temp]
        if _is_path_inside(candidate_dir, disallowed_write_roots) or any(
            _is_path_inside(root, (candidate_dir,)) for root in disallowed_write_roots
        ):
            raise PluginHostError(
                "Refusing media_write on protected host directory.",
                code="denied",
                status_code=403,
            )
        media_write_dir = candidate_dir

    read_files: list[str | os.PathLike[str]] = []
    if media_write_dir is None:
        if video_path is not None and str(video_path).strip():
            vpath = Path(os.fspath(video_path))
            if vpath.is_file():
                read_files.append(vpath)
        read_files.extend(item for item in extra_read_files if str(item).strip())
    else:
        for item in extra_read_files:
            if not str(item).strip():
                continue
            if _is_path_inside(os.fspath(item), (media_write_dir,)):
                continue
            read_files.append(item)

    writable_roots_list = [
        os.path.normpath(os.path.abspath(os.fspath(data))),
        os.path.normpath(os.path.abspath(os.fspath(temp))),
        os.path.realpath(os.fspath(data)),
        os.path.realpath(os.fspath(temp)),
    ]
    read_write_paths: list[Path] = [data, temp]
    disallowed_exec_roots = [config_dir, hub_dir, *protected, data, temp]
    if media_write_dir is not None:
        read_write_paths.append(media_write_dir)
        disallowed_exec_roots.append(media_write_dir)
        writable_roots_list.extend(
            [
                media_write_lexical_dir or os.fspath(media_write_dir),
                os.fspath(media_write_dir),
            ]
        )
    writable_roots = tuple(writable_roots_list)
    allowed_exec_roots = [managed_binaries]

    def can_grant(candidate: Path) -> str | None:
        lexical = os.path.normpath(os.path.abspath(os.fspath(candidate)))
        resolved_target, tainted = _trace(lexical, writable_roots)
        if tainted:
            return None
        for form in (Path(lexical), Path(resolved_target)):
            if _is_path_inside(form, disallowed_exec_roots) and not _is_path_inside(
                form, allowed_exec_roots
            ):
                return None
        try:
            st = os.stat(resolved_target)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        if os.name != "nt" and not (st.st_mode & 0o111):
            return None
        return resolved_target

    execute_files: list[Path] = []
    seen: set[str] = set()
    companions = {
        os.path.normpath(os.path.abspath(k)): tuple(v)
        for k, v in (companion_names or {}).items()
    }
    for item in extra_execute_files:
        if not str(item).strip():
            continue
        candidate = Path(os.fspath(item))
        target = can_grant(candidate)
        if target is None:
            continue
        if target not in seen:
            seen.add(target)
            execute_files.append(candidate)
        # A symlinked tool's companions sit next to the real file, not next to the link.
        if Path(target) != candidate:
            norm_candidate = os.path.normpath(os.path.abspath(os.fspath(candidate)))
            for name in companions.get(norm_candidate, ()):
                sibling = Path(target).with_name(name)
                sibling_target = can_grant(sibling)
                if sibling_target is not None and sibling_target not in seen:
                    seen.add(sibling_target)
                    execute_files.append(sibling)

    effective_ports = ports
    include_dns_tcp = True
    reserved = _reserved_ports()
    effective_proxy_url: str | None = None
    if egress_proxy_url and egress_router_port is not None and len(ports) > 0:
        effective_proxy_url = egress_proxy_url
        reserved = reserved - {int(egress_router_port)}
        if egress_kill_switch:
            # Landlock ABI >= 4 Kill-Switch: physically restrict TCP connect to
            # only the host loopback EgressProxyRouter and any host-leased fronts.
            effective_ports = frozenset(
                {int(egress_router_port), *(int(p) for p in leased_ports if p)}
            )
            include_dns_tcp = False
        else:
            effective_ports = frozenset(ports | {int(egress_router_port)})

    policy = SandboxPolicy.for_interpreter(
        resolved.interpreter,
        read_only=extra_ro,
        read_write=read_write_paths,
        read_files=read_files,
        execute_files=execute_files,
        connect_ports=effective_ports,
        reserved_ports=reserved,
        protected_paths=protected,
        include_dns_tcp=include_dns_tcp,
    )
    default_path_entries = set(DEFAULT_PATH.split(":"))
    interp_bin = os.fspath(resolved.interpreter.parent)
    path_prepend: list[str] = [
        interp_bin,
        *(
            folder
            for folder in tool_dirs
            if folder and folder != interp_bin and folder not in default_path_entries
        ),
    ]
    env = worker_environment(
        resolved.kind,
        home=data,
        tmpdir=temp,
        path_prepend=path_prepend,
        extra={
            "BAZARR_PLUGIN_DATA_DIR": os.fspath(data),
            "BAZARR_PLUGIN_TEMP_DIR": os.fspath(temp),
            "BAZARR_HOST_CALLS": json.dumps(
                sorted({str(name) for name in granted_host_calls if name})
            ),
        },
        egress_proxy_url=effective_proxy_url,
    )
    if is_transcriber:
        limits = PROVIDER_LIMITS
    elif media_write_dir is not None:
        # A plugin that rewrites the video writes a file as large as the video itself.
        limits = Limits(fsize=None)
    else:
        limits = Limits()
    return RuntimeSpec(
        interpreter=os.fspath(resolved.interpreter),
        args=(
            "-I",
            "-B",
            os.fspath(sdk_root / "bazarr_plugin_sdk" / "_bootstrap.py"),
            "--entry",
            resolved.entry,
            "--path",
            os.fspath(resolved.bundle),
        ),
        cwd=os.fspath(resolved.bundle),
        env=env,
        policy=policy,
        limits=limits,
        seccomp=True,
        block_mptcp=True,
        require_capabilities=True,
        allow_proxy_env=bool(effective_proxy_url),
    )


def _sandbox_spawn_options() -> tuple[Any, bool]:
    """Return ``(probe, require_sandbox)`` for universal plugin worker launches.

    When ``general.provider_hub_sandbox`` is enabled on Linux, fail closed
    whenever the host reports Landlock ABI >= ``MIN_ENFORCED_ABI`` or the probe
    failed / the canary escaped, instead of silently downgrading to declared
    mode. Non-Linux hosts, kernels where Landlock is genuinely absent, and
    ABI 1-2 kernels whose filesystem canary passed continue to use declared
    fallback.
    """
    from . import sandbox as sandbox_mod
    from .sandbox import landlock
    from .sandbox.spawn import MIN_ENFORCED_ABI

    if not sandbox_mod.provider_profile_enabled():
        return None, False
    if not landlock.is_supported_platform():
        return None, False
    probe = sandbox_mod.probe_sandbox()
    if probe.absent:
        return probe, False
    if 0 < probe.abi < MIN_ENFORCED_ABI and probe.reads_verified:
        return probe, False
    return probe, True


def unpack_result(result) -> Any:
    raw = result.result
    if isinstance(raw, dict) and raw.get(IN_DATA_KEY) is True:
        raw = json.loads((result.data or b"").decode("utf-8"))
    if isinstance(raw, dict) and WRAPPED_KEY in raw:
        return raw[WRAPPED_KEY]
    return raw


def translate_worker_error(exc: Exception) -> PluginHostError:
    from .runtime.errors import RequestCancelled, RequestFailed, RequestTimeout

    if isinstance(exc, PluginHostError):
        return exc
    if isinstance(exc, RequestCancelled):
        return PluginHostError(
            str(exc) or "The request was cancelled.", code="cancelled", status_code=499
        )
    if isinstance(exc, RequestTimeout):
        return PluginHostError(
            str(exc) or "The plugin did not answer in time.",
            code="dependency_unavailable",
            status_code=504,
        )
    if isinstance(exc, RequestFailed):
        code = str(getattr(exc, "code", "") or "internal")
        return PluginHostError(
            str(exc) or "Plugin worker error",
            code=code,
            status_code=status_code_for_error(code),
            retry_after=getattr(exc, "retry_after", None),
        )
    return PluginHostError(str(exc) or "Plugin worker error", code="internal")


def call_ports(
    *, network: bool, endpoint_hints: Iterable[str | None] = ()
) -> frozenset[int]:
    """Outbound TCP ports for one call: the hinted origins, plus 80/443 for a network action."""
    hinted = schema.ports_of(hint for hint in endpoint_hints if hint)
    base = (DEFAULT_PORTS | hinted) if network else hinted
    return frozenset(base - _reserved_ports())


def _call_config(params: Mapping[str, Any]) -> Mapping[str, Any] | None:
    cfg = params.get("config")
    if not isinstance(cfg, Mapping):
        request = params.get("request")
        cfg = request.get("config") if isinstance(request, Mapping) else None
    return cfg if isinstance(cfg, Mapping) else None


def call_plugin(
    plugin_id: str,
    op: str,
    params: dict[str, Any],
    *,
    secrets: Mapping[str, str] | None = None,
    endpoint_hint: str | None = None,
    timeout: float = LIGHT_TIMEOUT,
    video_path: str | os.PathLike[str] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    heavy: bool = False,
    network: bool = False,
    apply_grants: bool = True,
    skip_op_lock: bool = False,
    allow_video_path_from_params: bool = True,
    allow_media_write: bool = False,
    extra_read_files: Iterable[str | os.PathLike[str]] = (),
    host_calls: Mapping[str, Callable[..., Any]] | None = None,
    job_id: int | None = None,
    spillover_io: bool = False,
    allow_disabled: bool = False,
) -> Any:
    """Run one operation of exactly ``plugin_id`` in a fresh sandboxed worker."""
    from . import capabilities as hub_capabilities
    from .runtime.errors import HostCallError
    from .runtime.pool import launcher_spawn
    from .runtime.session import SessionLimits, WorkerSession

    resolved = (
        require_worker(plugin_id, allow_disabled=True)
        if allow_disabled
        else require_worker(plugin_id)
    )
    run_dir, data_dir = plugin_dirs(plugin_id)
    cfg = _call_config(params)
    host_supplied_video_path = video_path
    if video_path is None and allow_video_path_from_params:
        request = params.get("request")
        if isinstance(request, Mapping) and request.get("video_path"):
            video_path = str(request["video_path"])
    grant_media_write = bool(
        allow_media_write
        and not allow_video_path_from_params
        and host_supplied_video_path is not None
    )
    ports = call_ports(network=network, endpoint_hints=[endpoint_hint])

    lock = op_lock(plugin_id) if heavy and not skip_op_lock else None
    acquired = False
    if lock is not None:
        while not acquired:
            if cancel_check and cancel_check():
                raise _cancelled()
            acquired = lock.acquire(timeout=0.25)

    call_dir = run_dir / "call" / uuid.uuid4().hex[:12]
    temp_dir = call_dir / "tmp"
    session = None
    call_cancel_event: threading.Event | None = None
    session_key = f"{plugin_id}:{call_dir.name}"
    try:
        if cancel_check and cancel_check():
            raise _cancelled()
        if acquired:
            # Re-check this exact installation after the wait: a plugin switched off, removed or revoked
            # meanwhile stops queued work instead of running on.
            resolved = (
                require_worker(plugin_id, allow_disabled=True)
                if allow_disabled
                else require_worker(plugin_id)
            )
        read_files: list[Path] = [
            Path(os.fspath(item)) for item in extra_read_files if str(item).strip()
        ]
        execute_files: list[Path] = []
        companions: dict[str, tuple[str, ...]] = {}
        if apply_grants and cfg is not None:
            try:
                ctx = context(plugin_id)
            except PluginHostError:
                ctx = None
            if ctx is not None:
                granted_reads, execute_files = field_grants(ctx, cfg, data_dir)
                read_files.extend(granted_reads)
                for spec in ctx.page.fields.values():
                    if spec.grant == "executable":
                        value = str(cfg.get(spec.key) or "").strip()
                        if value:
                            companions[value] = spec.companion_names

        effective_media_write = bool(
            grant_media_write
            and manifest_has_permission(resolved.manifest, "media_write")
        )

        temp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        call_cancel_event = threading.Event()
        raw_host_calls = (
            dict(host_calls)
            if host_calls is not None
            else hub_capabilities.host_call_handlers(
                {
                    "provider_id": plugin_id,
                    "manifest": resolved.manifest,
                },
                call_temp_dir=temp_dir,
                on_progress=on_progress,
                job_id=job_id,
            )
        )

        caller_ctx = contextvars.copy_context()

        def _wrap_host_call(fn: Callable[..., Any]) -> Callable[[Any], Any]:
            def _dispatch(call: Any) -> Any:
                req_remaining = call.session.request_remaining_timeout(call.request_id)
                eff_timeout = float(timeout if req_remaining is None else req_remaining)
                req_cancel = call.session.request_cancel_event(call.request_id)
                eff_cancel = (
                    hub_capabilities._combine_cancel_events(
                        req_cancel, call_cancel_event
                    )
                    or call_cancel_event
                )
                try:
                    return caller_ctx.copy().run(
                        fn, call.params, eff_timeout, eff_cancel
                    )
                except HostCallError:
                    raise
                except Exception as err:
                    code = getattr(err, "code", None)
                    message = getattr(err, "message", None)
                    if isinstance(code, str) and isinstance(message, str):
                        raise HostCallError(code, message) from err
                    raise

            return _dispatch

        session_host_calls = {
            name: _wrap_host_call(fn) for name, fn in raw_host_calls.items()
        }
        egress_worker_id: str | None = None
        egress_proxy_url: str | None = None
        egress_router_port: int | None = None
        egress_kill_switch = False
        leased_ports: tuple[int, ...] = ()
        if len(ports) > 0:
            from urllib.parse import urlsplit as _urlsplit

            from .egress_router import _is_local_hostname
            from .kinds.egress_proxy import worker_egress_binding

            leased_targets: list[tuple[str, int]] = []
            if endpoint_hint and isinstance(endpoint_hint, str):
                try:
                    parsed_hint = _urlsplit(endpoint_hint.strip())
                    hint_host = (parsed_hint.hostname or "").lower().strip("[]")
                    hint_port = parsed_hint.port or (
                        443
                        if parsed_hint.scheme.lower() == "https"
                        else (80 if parsed_hint.scheme.lower() == "http" else None)
                    )
                    if hint_host and hint_port and _is_local_hostname(hint_host):
                        leased_targets.append((hint_host, int(hint_port)))
                        leased_ports = (int(hint_port),)
                except ValueError:
                    pass

            candidate_wid = f"plugin-{resolved.plugin_id}-{uuid.uuid4().hex[:12]}"
            egress_proxy_url, egress_router_port, egress_kill_switch = (
                worker_egress_binding(
                    candidate_wid,
                    kind=resolved.kind,
                    leased_targets=leased_targets,
                )
            )
            if egress_proxy_url is not None:
                egress_worker_id = candidate_wid

        probe, require_sandbox = _sandbox_spawn_options()
        spawn = launcher_spawn(
            lambda: worker_spec(
                resolved,
                data_dir,
                temp_dir,
                ports,
                video_path=video_path,
                allow_media_write=effective_media_write,
                extra_read_files=read_files,
                extra_execute_files=execute_files,
                companion_names=companions,
                granted_host_calls=sorted(raw_host_calls),
                egress_proxy_url=egress_proxy_url,
                egress_router_port=egress_router_port,
                egress_kill_switch=egress_kill_switch,
                leased_ports=leased_ports,
            ),
            probe=probe,
            require_sandbox=require_sandbox,
        )
        limits = SessionLimits(handshake_timeout=min(30.0, max(5.0, float(timeout))))
        session = WorkerSession(
            spawn=spawn,
            kind=resolved.kind,
            limits=limits,
            name=plugin_id,
            host_calls=session_host_calls or None,
        )
        with _POOL_LOCK:
            if plugin_id in _WITHDRAWN_PLUGINS:
                raise _unavailable(f"Plugin '{plugin_id}' is not active.")
            _ACTIVE_SESSIONS[session_key] = session
        wire_secrets = dict(secrets or {}) or None
        if wire_secrets is not None:
            raw_kind_api = (
                resolved.manifest.get("kind_api")
                if isinstance(resolved.manifest.get("kind_api"), str)
                else ""
            )
            if not raw_kind_api and resolved.kind:
                try:
                    kind_obj = get_kind(resolved.kind)
                    raw_kind_api = str(getattr(kind_obj, "kind_api", "") or "")
                    if not raw_kind_api:
                        kind_apis = sorted(
                            str(api)
                            for api in getattr(kind_obj, "kind_apis", ())
                            if api
                        )
                        if kind_apis:
                            raw_kind_api = kind_apis[-1]
                except Exception:
                    raw_kind_api = ""
            if not raw_kind_api and resolved.kind:
                try:
                    import importlib

                    from .sdk_dist.bazarr_plugin_sdk import kinds as sdk_kinds

                    for api, module_name in sorted(sdk_kinds._KIND_MODULES.items()):
                        sdk_mod: Any = importlib.import_module(
                            f"provider_hub.sdk_dist.{module_name}"
                        )
                        sdk_spec = getattr(sdk_mod, "SPEC", None)
                        if (
                            sdk_spec is not None
                            and getattr(sdk_spec, "wire_kind", None) == resolved.kind
                        ):
                            raw_kind_api = api
                            break
                except Exception:
                    raw_kind_api = ""
            if raw_kind_api:
                method_spec = schema.sdk_method_specs(raw_kind_api).get(op)
                if (
                    method_spec is not None
                    and not getattr(method_spec, "secrets", False)
                    and not getattr(method_spec, "embed_secrets_in", None)
                ):
                    wire_secrets = None

        submit_params = params
        if spillover_io and isinstance(params.get("request"), Mapping):
            try:
                packed_req = _sdk_spillover.pack_fields(
                    temp_dir,
                    params["request"],
                    file_key="content_file",
                    keys=("content_b64", "srt_b64", "content"),
                    prefix="req_content",
                )
            except _sdk_spillover.SpilloverError as exc:
                raise PluginHostError(
                    str(exc),
                    code="invalid_config" if exc.code == "invalid" else "internal",
                    status_code=400 if exc.code == "invalid" else 500,
                ) from exc
            submit_params = {**params, "request": packed_req}

        session.start()
        handle = session.submit(
            op,
            submit_params,
            timeout=float(timeout),
            secrets=wire_secrets,
            on_progress=on_progress,
        )
        add_done = getattr(handle, "add_done_callback", None)
        if callable(add_done):
            add_done(call_cancel_event.set)
        if cancel_check is not None:
            while True:
                if cancel_check():
                    call_cancel_event.set()
                    handle.cancel("cancelled")
                    raise _cancelled()
                try:
                    result = handle.wait(timeout=0.5)
                    break
                except TimeoutError:
                    continue
        else:
            result = handle.wait(timeout=float(timeout) + 5.0)
        unpacked = unpack_result(result)
        if spillover_io and isinstance(unpacked, Mapping):
            try:
                unpacked = _sdk_spillover.unpack_fields(
                    temp_dir,
                    unpacked,
                    file_keys=("content_file", "result_file"),
                    allowed_keys=("content_b64", "srt_b64", "content", "lines"),
                )
            except _sdk_spillover.SpilloverError as exc:
                raise PluginHostError(
                    str(exc),
                    code="internal",
                    status_code=502,
                ) from exc
        return unpacked
    except Exception as exc:
        raise translate_worker_error(exc) from exc
    finally:
        if call_cancel_event is not None:
            call_cancel_event.set()
        egress_wid = locals().get("egress_worker_id")
        if egress_wid:
            from .kinds.egress_proxy import release_worker_egress_binding

            release_worker_egress_binding(egress_wid)
        with _POOL_LOCK:
            _ACTIVE_SESSIONS.pop(session_key, None)
        if session is not None:
            try:
                session.close()
            except Exception:
                logger.debug("Ignoring plugin worker close error", exc_info=True)
        shutil.rmtree(call_dir, ignore_errors=True)
        if acquired and lock is not None:
            lock.release()


# --------------------------------------------------------------------------- local assets


def _valid_cached_file(
    path: Path, models_root: Path, *, ggml_magic: bool = False
) -> bool:
    """A regular, non-empty, non-symlink file under ``models_root`` (with a GGML header when asked)."""
    if models_root.is_symlink() or models_root.parent.is_symlink():
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return False
    real_target = os.path.realpath(path)
    real_root = os.path.realpath(models_root)
    if (
        not real_root
        or real_root == "/"
        or not real_target.startswith(real_root.rstrip("/") + "/")
    ):
        return False
    if ggml_magic:
        try:
            with open(real_target, "rb") as handle:
                header = handle.read(4)
        except OSError:
            return False
        if len(header) < 4 or header not in _VALID_GGML_MAGICS:
            return False
    return True


def missing_local_assets(
    ctx: PluginContext, config: Mapping[str, Any], models_dir: Path
) -> list[tuple[str, schema.ActionSpec]]:
    """The assets the page's rules require for ``config`` that are not cached yet, with their download action."""
    missing: list[tuple[str, schema.ActionSpec]] = []
    seen: set[str] = set()
    for rule in ctx.page.local_assets:
        if not schema.evaluate_when(ctx.page, rule.when, config):
            continue
        action = ctx.page.actions[rule.download_action]
        if rule.asset_id is not None and rule.relative_path is not None:
            asset = rule.asset_id
            present = _valid_cached_file(
                models_dir / rule.relative_path, models_dir, ggml_magic=rule.ggml_magic
            )
        else:
            spec = ctx.page.fields[str(rule.model_field)]
            model = str(config.get(spec.key) or "").strip() or str(
                rule.default_model or spec.default or ""
            )
            if rule.allowed_models and model not in rule.allowed_models:
                model = str(rule.default_model)
            if (
                not model
                or (rule.skip_prefix and model.startswith(rule.skip_prefix))
                or not schema.MODEL_SLUG_RE.match(model)
            ):
                continue
            asset = model
            if rule.file_template is not None:
                present = _valid_cached_file(
                    models_dir / rule.file_template.replace("{model}", model),
                    models_dir,
                    ggml_magic=rule.ggml_magic,
                )
            else:
                folder = models_dir / str(rule.dir_template).replace("{model}", model)
                present = all(
                    _valid_cached_file(
                        folder / name, models_dir, ggml_magic=rule.ggml_magic
                    )
                    for name in rule.required_files
                )
        if not present and asset not in seen:
            seen.add(asset)
            missing.append((asset, action))
    return missing


def method_params(
    ctx: PluginContext, op: str, values: Mapping[str, Any], config: Mapping[str, Any]
) -> dict[str, Any]:
    """Worker params for ``op``: the names its SDK method declares, other values folded into ``config``."""
    specs = schema.sdk_method_specs(ctx.kind_api or "") if ctx.kind_api else {}
    raw_declared = getattr(specs.get(op), "params", ()) or ()
    declared: tuple[str, ...] = tuple(str(name) for name in raw_declared)
    if not declared:
        return {**values, "config": dict(config)}
    params: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    for key, value in values.items():
        if key in declared:
            params[key] = value
        elif key != "config" and key not in ctx.page.fields:
            # Never let an action value override a validated settings field (grants, origin binding).
            extra[key] = value
    if "config" in declared:
        params["config"] = {**dict(config), **extra}
    missing = [
        name for name in declared if name not in params or params[name] in (None, "")
    ]
    if missing:
        raise _invalid(f"{missing[0]} is required.")
    return params


def optional_context_config(
    plugin_id: str,
) -> tuple[PluginContext | None, dict[str, Any], dict[str, str]]:
    """Return ``(ctx, cfg, secrets)``, allowing settings-less plugins (404 from ``context``)."""
    try:
        ctx = context(plugin_id)
        cfg, secrets = effective_config(ctx)
        return ctx, cfg, secrets
    except PluginHostError as exc:
        if exc.status_code == 404:
            return None, {}, {}
        raise


def _secrets_for(
    ctx: PluginContext, config: Mapping[str, Any], secrets: Mapping[str, str]
) -> dict[str, str] | None:
    """Secrets visible for ``config``; origin-bound secrets go only when the origin field is visible and set."""
    origin = ctx.page.origin_field
    origin_visible = bool(origin and ctx.page.field_visible(origin, config))
    origin_set = origin_visible and bool(str(config.get(origin or "") or "").strip())
    filtered: dict[str, str] = {}
    for key, value in secrets.items():
        spec = ctx.page.fields.get(key)
        if spec is None or not spec.secret or spec.host_only or not value:
            continue
        if not ctx.page.field_visible(key, config):
            continue
        if spec.origin_bound_secret and not origin_set:
            continue
        filtered[key] = value
    return filtered or None


def _origin_hint(ctx: PluginContext, config: Mapping[str, Any]) -> str | None:
    origin = ctx.page.origin_field
    if origin and ctx.page.field_visible(origin, config):
        return str(config.get(origin) or "") or None
    return None


def execute(
    plugin_id: str,
    op: str,
    build_params: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    config: Mapping[str, Any] | None = None,
    secrets: Mapping[str, str] | None = None,
    timeout: float | Callable[[Mapping[str, Any]], float] = 3630.0,
    video_path: str | os.PathLike[str] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    heavy: bool = True,
) -> Any:
    """Run a kind's main operation: lock, revalidate, reload settings, then lease or fetch assets."""
    ctx = context(plugin_id)
    require_live(plugin_id)
    lock_cm = held_op_lock(plugin_id, cancel_check) if heavy else _null_lock()
    with lock_cm:
        if cancel_check and cancel_check():
            raise _cancelled()
        require_live(plugin_id)
        ctx = context(plugin_id)
        if config is None or secrets is None:
            fresh_config, fresh_secrets = effective_config(ctx)
            active_config: Mapping[str, Any] = (
                fresh_config if config is None else config
            )
            active_secrets: Mapping[str, str] = (
                fresh_secrets if secrets is None else secrets
            )
        else:
            active_config = config
            active_secrets = secrets
        effective_timeout = (
            float(timeout(active_config)) if callable(timeout) else float(timeout)
        )
        if ctx.page.service_selected(active_config):
            service_id = resolve_service_id(ctx, active_config)
            with service_lease(ctx, service_id) as lease:
                url = lease.url()
                cfg = leased_config(
                    ctx, active_config, url, lease.service_id or service_id
                )
                return call_plugin(
                    plugin_id,
                    op,
                    build_params(cfg),
                    secrets=None,
                    endpoint_hint=url,
                    timeout=effective_timeout,
                    video_path=video_path,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                    heavy=heavy,
                    skip_op_lock=True,
                )
        _, data_dir = plugin_dirs(plugin_id)
        for asset, action in missing_local_assets(
            ctx, active_config, data_dir / "models"
        ):
            if cancel_check and cancel_check():
                raise _cancelled()
            call_plugin(
                plugin_id,
                action.op,
                method_params(ctx, action.op, {"model": asset}, active_config),
                secrets=None,
                timeout=max(600.0, effective_timeout),
                on_progress=on_progress,
                cancel_check=cancel_check,
                heavy=action.heavy,
                network=True,
                apply_grants=False,
                skip_op_lock=True,
            )
        if cancel_check and cancel_check():
            raise _cancelled()
        return call_plugin(
            plugin_id,
            op,
            build_params(dict(active_config)),
            secrets=_secrets_for(ctx, active_config, active_secrets),
            endpoint_hint=_origin_hint(ctx, active_config),
            timeout=effective_timeout,
            video_path=video_path,
            on_progress=on_progress,
            cancel_check=cancel_check,
            heavy=heavy,
            skip_op_lock=True,
        )


@contextmanager
def _null_lock() -> Iterator[None]:
    yield


# --------------------------------------------------------------------------- page operations


def _details(result: Mapping[str, Any]) -> list[dict[str, str]]:
    details: list[dict[str, str]] = []
    for key, value in result.items():
        if key in _RESULT_KEYS or value is None or isinstance(value, Mapping):
            continue
        if isinstance(value, (list, tuple)):
            if (
                not all(isinstance(item, (str, int, float)) for item in value)
                or not value
            ):
                continue
            text = ", ".join(str(item) for item in value)
        elif isinstance(value, bool):
            text = "Yes" if value else "No"
        else:
            text = str(value)
        details.append({"label": key.replace("_", " ").capitalize(), "value": text})
    return details


def _normalize_test(result: Any, extra: Mapping[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = (
        dict(result) if isinstance(result, Mapping) else {"ok": bool(result)}
    )
    body.setdefault("ok", True)
    body.setdefault("message", "")
    body.update(extra)
    if "details" not in body:
        body["details"] = _details(body)
    return body


def test_plugin(
    plugin_id: str,
    draft: Mapping[str, Any] | None = None,
    *,
    kind: str | None = None,
) -> dict[str, Any]:
    """Test a draft config through the plugin's worker, leasing the managed service when selected."""
    ctx = context(plugin_id, kind=kind)
    config, secrets = merge_draft(ctx, draft)
    op = ctx.page.test_op
    if not ctx.page.service_selected(config):
        result = call_plugin(
            plugin_id,
            op,
            method_params(ctx, op, {}, config),
            secrets=_secrets_for(ctx, config, secrets),
            endpoint_hint=_origin_hint(ctx, config),
            timeout=TEST_TIMEOUT,
        )
        return _normalize_test(result, {"pending": False})
    service_id = resolve_service_id(ctx, config)
    phase, image_present, row = _service_phase(ctx, service_id)
    name = str(row.get("name") or service_id)
    if phase in ("pulling", "starting") or image_present is False:
        prepared = prepare_service(service_id)
        prepare = (
            prepared.get("prepare")
            if isinstance(prepared.get("prepare"), Mapping)
            else None
        )
        return {
            "ok": False,
            "pending": True,
            "service_id": service_id,
            "server": name,
            "latency_ms": 0,
            "message": str(
                (prepare or {}).get("message")
                or "Pulling and starting the service container in the background..."
            ),
            "prepare": prepare,
            "details": [],
        }
    require_live(plugin_id)
    try:
        with service_lease(ctx, service_id) as lease:
            url = lease.url()
            leased_id = lease.service_id or service_id
            result = call_plugin(
                plugin_id,
                op,
                method_params(ctx, op, {}, leased_config(ctx, config, url, leased_id)),
                secrets=None,
                endpoint_hint=url,
                timeout=TEST_TIMEOUT,
            )
    except Exception:
        _invalidate_prepare(service_id)
        raise
    try:
        _managed().mark_managed_service_ready(leased_id)
    except Exception:
        logger.debug("Could not mark service %s ready", leased_id, exc_info=True)
    return _normalize_test(result, {"pending": False, "service_id": leased_id})


def _invalidate_prepare(service_id: str, *, cancel: bool = False) -> None:
    try:
        _managed().invalidate_managed_service_prepare(service_id, cancel=cancel)
    except Exception:
        logger.debug(
            "Could not reset the prepare state of %s", service_id, exc_info=True
        )


def list_plugin_options(
    plugin_id: str,
    field_key: str,
    draft: Mapping[str, Any] | None = None,
    *,
    kind: str | None = None,
) -> list[Any]:
    """The live options of one field, fetched through the field's ``options_op``."""
    ctx = context(plugin_id, kind=kind)
    spec = ctx.page.fields.get(field_key) if isinstance(field_key, str) else None
    if spec is None or not spec.options_op:
        raise _invalid(f"Field {field_key} has no live options.")
    op = spec.options_op
    config, secrets = merge_draft(ctx, draft)
    if ctx.page.service_selected(config):
        service_id = resolve_service_id(ctx, config)
        phase, image_present, row = _service_phase(ctx, service_id)
        if phase in ("pulling", "starting"):
            raw_prepare = row.get("prepare")
            prepare: Mapping[str, Any] = (
                raw_prepare if isinstance(raw_prepare, Mapping) else {}
            )
            raise _unavailable(
                str(
                    prepare.get("message")
                    or "The service container is still being prepared. Wait until setup completes."
                )
            )
        if image_present is False:
            raise _unavailable(
                "The service container image has not been pulled yet. Pull and start it first."
            )
        require_live(plugin_id)
        with service_lease(ctx, service_id) as lease:
            url = lease.url()
            result = call_plugin(
                plugin_id,
                op,
                method_params(
                    ctx,
                    op,
                    {"field": field_key},
                    leased_config(ctx, config, url, lease.service_id or service_id),
                ),
                secrets=None,
                endpoint_hint=url,
                timeout=TEST_TIMEOUT,
                apply_grants=False,
            )
    else:
        result = call_plugin(
            plugin_id,
            op,
            method_params(ctx, op, {"field": field_key}, config),
            secrets=_secrets_for(ctx, config, secrets),
            endpoint_hint=_origin_hint(ctx, config),
            timeout=TEST_TIMEOUT,
            apply_grants=False,
        )
    return list(result) if isinstance(result, list) else []


def _service_action(
    ctx: PluginContext, action_id: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    if not ctx.page.service_capability:
        raise PluginHostError("Unknown action.", code="not_found", status_code=404)
    config, _ = merge_draft(ctx, payload)
    requested = str(payload.get("service_id") or "").strip().lower() or None
    if action_id == "prepare_service":
        service_id = requested
        if service_id is None:
            service_id = resolve_service_id(ctx, config)
        elif not any(
            row.get("id") == service_id
            for row in (linked_services(ctx, config) or {}).get("services", ())
        ):
            raise _invalid(f"Unknown service plugin: {service_id}")
        prepare_service(service_id)
        requested = service_id
    status = linked_services(
        ctx, config, include_image_inspect=True, selected_id=requested
    )
    return status or {}


def _prepare_action_call(
    plugin_id: str,
    action_id: str,
    payload: Mapping[str, Any],
    *,
    kind: str | None = None,
) -> tuple[
    PluginContext, schema.ActionSpec, dict[str, Any], dict[str, str] | None, list[str]
]:
    ctx = context(plugin_id, kind=kind)
    action = ctx.page.actions.get(action_id) if isinstance(action_id, str) else None
    if action is None:
        raise PluginHostError("Unknown action.", code="not_found", status_code=404)
    config, secrets = merge_draft(ctx, payload)
    if ctx.page.service_selected(config):
        raise _invalid(
            f"{action.label} is not available while the managed service mode is selected."
        )
    if not schema.evaluate_when(ctx.page, action.visible_when, config):
        raise _invalid(f"{action.label} is not available for the current settings.")
    raw_params = payload.get("params") or {}
    if not isinstance(raw_params, Mapping):
        raise _invalid("params must be an object")
    values: dict[str, Any] = {}
    field_key = payload.get("field")
    value = payload.get("value")
    if (
        isinstance(field_key, str)
        and field_key in ctx.page.fields
        and value not in (None, "")
    ):
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise _invalid("value must be a string or a number")
        values[field_key] = str(value).strip()
    values.update(
        {key: item for key, item in action.params.items() if item not in (None, "")}
    )
    input_errors: dict[str, str] = {}
    for spec in action.inputs:
        item = raw_params.get(spec.key)
        if item in (None, ""):
            if spec.required and spec.key not in values:
                input_errors[spec.key] = f"{spec.label} is required."
            continue
        if (
            not isinstance(item, str)
            or "\x00" in item
            or len(item) > schema.MAX_TEXT_LENGTH
        ):
            input_errors[spec.key] = f"{spec.label} is invalid."
            continue
        cleaned = item.strip()
        if not cleaned:
            if spec.required and spec.key not in values:
                input_errors[spec.key] = f"{spec.label} is required."
            continue
        if spec.pattern is not None and not spec.pattern.fullmatch(cleaned):
            input_errors[spec.key] = f"{spec.label} does not match the expected format."
            continue
        values[spec.key] = cleaned
    if input_errors:
        raise _invalid(next(iter(input_errors.values())), input_errors)
    params = method_params(ctx, action.op, values, config)
    hints = (
        [
            item
            for item in params.values()
            if isinstance(item, str)
            and item.lower().startswith(("https://", "http://"))
        ]
        if action.network
        else []
    )
    action_secrets: dict[str, str] | None = None
    if action.network:
        # Network actions open ports 80/443 and arbitrary hint URLs, so never send
        # origin-bound secrets that belong exclusively to origin_field.
        visible_secrets = _secrets_for(ctx, config, secrets) or {}
        action_secrets = {
            key: val
            for key, val in visible_secrets.items()
            if not ctx.page.fields[key].origin_bound_secret
        } or None
    return ctx, action, params, action_secrets, hints


def prepare_plugin_action_job(
    plugin_id: str,
    action_id: str,
    payload: Mapping[str, Any] | None = None,
    *,
    kind: str | None = None,
) -> tuple[PluginContext, schema.ActionSpec]:
    """Validate an action request synchronously before queueing it on Jobs."""
    payload = payload if isinstance(payload, Mapping) else {}
    ctx, action, _params, _secrets, _hints = _prepare_action_call(
        plugin_id, action_id, payload, kind=kind
    )
    return ctx, action


def run_plugin_action(
    plugin_id: str,
    action_id: str,
    payload: Mapping[str, Any] | None = None,
    *,
    kind: str | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run a manifest-declared action, or a built-in managed-service action."""
    payload = payload if isinstance(payload, Mapping) else {}
    if action_id in SERVICE_ACTIONS:
        ctx = context(plugin_id, kind=kind)
        return _service_action(ctx, action_id, payload)
    _ctx, action, params, action_secrets, hints = _prepare_action_call(
        plugin_id, action_id, payload, kind=kind
    )
    result = call_plugin(
        plugin_id,
        action.op,
        params,
        secrets=action_secrets,
        endpoint_hint=hints[0] if hints else None,
        timeout=HEAVY_TIMEOUT if action.heavy or action.network else LIGHT_TIMEOUT,
        on_progress=on_progress,
        cancel_check=cancel_check,
        heavy=action.heavy,
        network=action.network,
        apply_grants=False,
    )
    body: dict[str, Any] = (
        dict(result) if isinstance(result, Mapping) else {"value": result}
    )
    body.setdefault("ok", True)
    if action.result_field and body.get("value") in (None, ""):
        if body.get(action.result_field) not in (None, ""):
            body["value"] = body[action.result_field]
    return body


# --------------------------------------------------------------------------- lifecycle


def smoke_test_worker(
    validated,
    bundle_path: Path,
    python_path: Path,
    *,
    kind: str,
    timeout: float | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Start a staged plugin once and verify the handshake and ``describe()``."""
    from . import datadir
    from .runtime.pool import WorkerPool, launcher_spawn
    from .runtime.session import SessionLimits, WorkerSession

    manifest = validated.raw
    resolved = ResolvedWorker(
        validated.provider_id,
        Path(python_path),
        Path(bundle_path),
        f"{manifest['entry_module']}:{manifest['entry_class']}",
        manifest,
        kind=kind,
    )
    base_dir = (
        Path(data_dir)
        if data_dir is not None
        else Path(mkdtemp(prefix=".plugin-smoke-"))
    )
    base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(mkdtemp(prefix=".smoke-", dir=base_dir.parent))
    session = None
    try:
        probe, require_sandbox = _sandbox_spawn_options()
        spawn = launcher_spawn(
            lambda: worker_spec(resolved, base_dir, temporary, frozenset()),
            probe=probe,
            require_sandbox=require_sandbox,
        )
        limits = (
            SessionLimits()
            if timeout is None
            else SessionLimits(handshake_timeout=float(timeout))
        )
        session = WorkerSession(
            spawn=spawn, kind=kind, limits=limits, name=validated.provider_id
        )
        session.start()
        handle = session.submit(
            "describe", {}, timeout=min(15.0, float(timeout or 15.0))
        )
        info = unpack_result(handle.wait(timeout=min(20.0, float(timeout or 20.0))))
        if not isinstance(info, dict):
            raise RuntimeError("describe() did not return a dict")
        return info
    finally:
        try:
            if session is not None:
                session.close()
        finally:
            process = session.process if session is not None else None
            if process is not None and (
                process.returncode is None
                or (session is not None and not session.teardown_confirmed)
                or not WorkerPool._cleanup_confirmed(process)
            ):
                raise datadir.ProbeWorkerUnconfirmed(
                    "The plugin check could not stop every process using plugin data"
                )
            datadir.remove(temporary)
            if data_dir is None:
                datadir.remove(base_dir)


LIFECYCLE_HOOK_OPS = frozenset(
    {"on_install", "on_upgrade", "on_uninstall", "on_enable", "on_disable"}
)
_UNSUPPORTED_HOOK_CODES = frozenset(
    {"unknown_op", "not_found", "method_not_found", "unsupported", "not_implemented"}
)
LIFECYCLE_HOOK_TIMEOUT = 15.0


def invoke_lifecycle_hook(
    plugin_id: str,
    hook: str,
    *,
    from_version: str | None = None,
    row: Mapping[str, Any] | None = None,
    timeout: float = LIFECYCLE_HOOK_TIMEOUT,
) -> bool:
    """Invoke an optional lifecycle hook on a worker plugin without passing secrets.

    Returns True when the hook succeeded and False when the plugin is not runnable,
    does not implement the hook, or the hook failed (logged as a warning so install,
    upgrade, enable, disable, and uninstall are never blocked).
    """
    if hook not in LIFECYCLE_HOOK_OPS:
        raise ValueError(f"Unsupported lifecycle hook: {hook!r}")
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.match(plugin_id):
        return False
    target_row = row if row is not None else installation(plugin_id)
    if not isinstance(target_row, Mapping):
        return False
    if (
        not target_row.get("active_version")
        or target_row.get("state") != "active"
        or target_row.get("revoked")
        or target_row.get("blocked")
        or plugin_id in _WITHDRAWN_PLUGINS
    ):
        return False
    allow_disabled = hook in ("on_disable", "on_uninstall")
    if not allow_disabled and not target_row.get("enabled", True):
        return False
    check_row: dict[str, Any] = {**target_row, "provider_id": plugin_id}
    if allow_disabled:
        check_row["enabled"] = True
    if resolve_worker(plugin_id, check_row) is None:
        return False

    params: dict[str, Any] = (
        {"from_version": str(from_version or "")} if hook == "on_upgrade" else {}
    )
    call_kwargs: dict[str, Any] = {
        "secrets": None,
        "timeout": timeout,
        "heavy": False,
        "network": False,
        "apply_grants": False,
    }
    if allow_disabled:
        call_kwargs["allow_disabled"] = True
    try:
        call_plugin(plugin_id, hook, params, **call_kwargs)
        return True
    except PluginHostError as exc:
        if str(exc.code or "").strip().lower() in _UNSUPPORTED_HOOK_CODES:
            logger.debug(
                "Plugin %s does not implement lifecycle hook %s (%s)",
                plugin_id,
                hook,
                exc.code,
            )
        else:
            logger.warning(
                "Lifecycle hook %s failed for plugin %s (%s): %s",
                hook,
                plugin_id,
                exc.code,
                exc.message,
            )
        return False
    except Exception:
        logger.warning(
            "Lifecycle hook %s failed for plugin %s",
            hook,
            plugin_id,
            exc_info=True,
        )
        return False


def plugin_changed(plugin_id: str) -> None:
    """Close in-flight sessions of ``plugin_id`` and cancel any service prepare it owns."""
    _invalidate_prepare(plugin_id, cancel=True)
    with _POOL_LOCK:
        sessions = [
            sess
            for key, sess in list(_ACTIVE_SESSIONS.items())
            if key.startswith(f"{plugin_id}:")
        ]
    for sess in sessions:
        try:
            sess.close()
        except Exception:
            logger.debug("Ignoring plugin session close error", exc_info=True)


def plugin_activated(plugin_id: str) -> None:
    _WITHDRAWN_PLUGINS.discard(plugin_id)
    plugin_changed(plugin_id)


def plugin_detached(plugin_id: str) -> list[threading.Thread]:
    _WITHDRAWN_PLUGINS.add(plugin_id)
    plugin_changed(plugin_id)
    return []


class PluginWorkerHost:
    """Object facade over the universal plugin host operations."""

    list_settings_pages = staticmethod(list_settings_pages)
    get_plugin_settings = staticmethod(get_plugin_settings)
    save_plugin_settings = staticmethod(save_plugin_settings)
    test_plugin = staticmethod(test_plugin)
    list_plugin_options = staticmethod(list_plugin_options)
    run_plugin_action = staticmethod(run_plugin_action)
    call_plugin = staticmethod(call_plugin)
    execute = staticmethod(execute)
    smoke_test_worker = staticmethod(smoke_test_worker)
    invoke_lifecycle_hook = staticmethod(invoke_lifecycle_hook)
    plugin_changed = staticmethod(plugin_changed)
    plugin_activated = staticmethod(plugin_activated)
    plugin_detached = staticmethod(plugin_detached)


default_host = PluginWorkerHost()
