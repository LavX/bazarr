# coding=utf-8
"""Shared base kind for live-attached, out-of-process worker plugins.

Any plugin kind that speaks the framed worker protocol, attaches and detaches
live, and declares optional host contributions (tasks, events, webhooks, UI
actions, selectable options) subclasses ``LiveWorkerKind`` with a few class
attributes instead of duplicating lifecycle boilerplate.
"""

from __future__ import annotations

import copy
import logging
import threading
from typing import Any, Mapping, Sequence

from . import ATTACH_LIVE, DETACH_LIVE, Kind
from .transcriber import _remove_run_dir

logger = logging.getLogger(__name__)


def dispatch_activated_hook(
    plugin_id: str, previous_manifest: Mapping[str, Any] | None
) -> None:
    """Invoke ``on_upgrade`` or ``on_install`` for a newly activated worker plugin."""
    from .. import plugin_host

    if isinstance(previous_manifest, Mapping):
        prev_version = str(previous_manifest.get("version") or "").strip()
        if prev_version:
            plugin_host.invoke_lifecycle_hook(
                plugin_id, "on_upgrade", from_version=prev_version
            )
    else:
        plugin_host.invoke_lifecycle_hook(plugin_id, "on_install")


def dispatch_removed_hook(plugin_id: str) -> None:
    """Invoke ``on_uninstall`` for a worker plugin being removed."""
    from .. import plugin_host

    plugin_host.invoke_lifecycle_hook(plugin_id, "on_uninstall")


def dispatch_enabled_changed_hook(
    plugin_id: str,
    enabled: bool,
    *,
    row: Mapping[str, Any] | None = None,
) -> None:
    """Invoke ``on_enable`` or ``on_disable`` when a worker plugin's enabled state changes."""
    from .. import plugin_host

    plugin_host.invoke_lifecycle_hook(
        plugin_id, "on_enable" if enabled else "on_disable", row=row
    )


def _manifest_settings_version(manifest: Mapping[str, Any] | None) -> int | None:
    if not isinstance(manifest, Mapping):
        return None
    raw = manifest.get("settings_version")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


def _manifest_secret_keys(manifest: Mapping[str, Any] | None) -> set[str]:
    keys: set[str] = set()
    if not isinstance(manifest, Mapping):
        return keys
    settings = manifest.get("settings")
    if isinstance(settings, Mapping):
        for item in settings.get("fields") or ():
            if isinstance(item, Mapping) and isinstance(item.get("key"), str):
                if item.get("type") == "secret" or item.get("secret") is True:
                    keys.add(item["key"])
    page = manifest.get("settings_page")
    if isinstance(page, Mapping):
        for section in page.get("sections") or ():
            if not isinstance(section, Mapping):
                continue
            for item in section.get("fields") or ():
                if (
                    isinstance(item, Mapping)
                    and isinstance(item.get("key"), str)
                    and item.get("type") == "secret"
                ):
                    keys.add(item["key"])
    return keys


def _emit_settings_update(noun: str) -> None:
    try:
        from app.event_handler import event_stream

        event_stream(type="settings")
    except Exception:
        logger.debug("Could not emit settings refresh event for %s change", noun)


def _refresh_contributions(
    plugin_id: str | None = None, *, async_scheduler: bool = False
) -> None:
    try:
        from .. import contributions

        contributions.invalidate(plugin_id)
    except Exception:
        logger.debug("Could not invalidate plugin contribution cache", exc_info=True)

    def _run_refresh() -> None:
        try:
            from ..hooks import scheduler as plugin_scheduler

            plugin_scheduler.refresh()
        except Exception:
            logger.warning("Could not refresh plugin scheduled tasks", exc_info=True)

    if async_scheduler:
        threading.Thread(
            target=_run_refresh,
            name="bazarr-plugin-sched-refresh",
            daemon=True,
        ).start()
    else:
        _run_refresh()


class LiveWorkerKind(Kind):
    """Reusable kind lifecycle for live sandboxed worker plugins."""

    kind_api: str = ""
    attach_policy = ATTACH_LIVE
    detach_policy = DETACH_LIVE
    defer_on_activated = True
    keeps_data = False
    supports_contributions = True
    public_ops: frozenset[str] = frozenset({"run", "run_action"})

    def validate_config(self, ctx: Any, new_config: Mapping[str, Any]) -> None:
        """Validate a draft config outside ``_SETTINGS_LOCK`` with ``heavy=False``."""
        from .. import contributions, plugin_host
        from ..plugin_host import PluginHostError

        result = plugin_host.call_plugin(
            ctx.plugin_id,
            "validate",
            {"config": dict(new_config)},
            timeout=15.0,
            heavy=False,
            network=False,
        )
        if not isinstance(result, Mapping):
            raise PluginHostError(
                "Plugin validate() did not return an object.",
                code="invalid_config",
                status_code=400,
            )
        if result.get("valid") is False:
            errors = result.get("errors")
            field_errors: dict[str, str] = {}
            if isinstance(errors, Mapping):
                field_errors = {str(k): str(v) for k, v in errors.items()}
                message = next(iter(field_errors.values()), "Invalid plugin settings.")
            elif isinstance(errors, list) and errors:
                message = "; ".join(str(item) for item in errors)
            else:
                message = str(result.get("message") or "Invalid plugin settings.")
            raise PluginHostError(
                message,
                code="invalid_config",
                status_code=400,
                field_errors=field_errors,
            )
        raw_contribs = result.get("contributions")
        if raw_contribs is None and self.supports_contributions:
            listed = plugin_host.call_plugin(
                ctx.plugin_id,
                "contributions",
                {"config": dict(new_config)},
                timeout=15.0,
                heavy=False,
                network=False,
            )
            raw_contribs = listed if isinstance(listed, Mapping) else {}
        if raw_contribs is not None and self.supports_contributions:
            try:
                contributions.validate_contributions(
                    ctx.plugin_id, raw_contribs, page=ctx.page
                )
            except ValueError as exc:
                raise PluginHostError(
                    str(exc), code="invalid_config", status_code=400
                ) from exc

    def detach(
        self,
        plugin_id: str,
        *,
        withdraw: bool,
        grace: float | None = None,
        release_key: str | None = None,
    ):
        from .. import plugin_host

        result = (
            plugin_host.plugin_detached(plugin_id)
            if withdraw
            else (plugin_host.plugin_changed(plugin_id) or [])
        )
        _refresh_contributions(plugin_id)
        return result

    def on_installed(
        self, plugin_id: str, missing_required: Sequence[str] = ()
    ) -> bool:
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)
        return True

    def _migrate_settings_if_needed(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
    ) -> str | None:
        from secret_store.crypto import is_encrypted

        from .. import plugin_host
        from .. import settings_schema as schema

        new_ver = _manifest_settings_version(manifest)
        if new_ver is None:
            return None
        prev_ver = _manifest_settings_version(previous_manifest)
        if previous_manifest is None and new_ver <= 1:
            return None
        try:
            ctx = plugin_host.context(
                plugin_id, kind=self.name, require_installed=False
            )
        except plugin_host.PluginHostError:
            return None
        secret_keys = (
            set(ctx.page.secret_keys)
            | _manifest_secret_keys(previous_manifest)
            | _manifest_secret_keys(manifest)
        )
        target_page = ctx.page
        raw_new_page = manifest.get("settings_page")
        if isinstance(raw_new_page, Mapping):
            try:
                target_page = schema.parse_settings_page(
                    dict(raw_new_page),
                    plugin_id=plugin_id,
                    kind_api=self.kind_api
                    or (
                        manifest.get("kind_api")
                        if isinstance(manifest.get("kind_api"), str)
                        else None
                    ),
                )
            except Exception:
                target_page = ctx.page
            secret_keys |= set(target_page.secret_keys)

        def _persist_from_ver(
            expected_stored: dict[str, Any] | None, version: int
        ) -> None:
            with plugin_host._SETTINGS_LOCK:
                current = dict(plugin_host.load_stored(ctx))
                if not current:
                    return
                if expected_stored is not None and current != expected_stored:
                    if "_settings_version" in current:
                        return
                if "_settings_version" not in current:
                    current["_settings_version"] = version
                    try:
                        plugin_host.write_stored(plugin_id, current)
                    except Exception:
                        logger.debug(
                            "Could not record prior settings_version for %s",
                            plugin_id,
                            exc_info=True,
                        )

        last_from_ver: int | None = None
        last_stored_ver_missing = False
        for _attempt in range(2):
            with plugin_host._SETTINGS_LOCK:
                stored_before = copy.deepcopy(dict(plugin_host.load_stored(ctx)))
                raw_stored_ver = stored_before.get("_settings_version")
                stored_ver = (
                    raw_stored_ver
                    if isinstance(raw_stored_ver, int)
                    and not isinstance(raw_stored_ver, bool)
                    and raw_stored_ver >= 1
                    else None
                )
                from_ver = stored_ver if stored_ver is not None else prev_ver
                if from_ver is None or from_ver >= new_ver:
                    return None
                if not stored_before:
                    return None
                last_from_ver = from_ver
                last_stored_ver_missing = stored_ver is None
                non_secrets = {
                    key: copy.deepcopy(value)
                    for key, value in stored_before.items()
                    if key != "_settings_version"
                    and key not in secret_keys
                    and not (isinstance(value, str) and is_encrypted(value))
                }
                if not non_secrets:
                    stamped = dict(stored_before)
                    stamped["_settings_version"] = new_ver
                    plugin_host.write_stored(plugin_id, stamped)
                    return None
                if ctx.row is not None and not plugin_host.is_live(ctx.row):
                    if stored_ver is None:
                        stamped = dict(stored_before)
                        stamped["_settings_version"] = from_ver
                        plugin_host.write_stored(plugin_id, stamped)
                    return (
                        f"Plugin settings need migration from version {from_ver} "
                        f"to {new_ver}; re-enable and review settings."
                    )
            try:
                result = plugin_host.call_plugin(
                    plugin_id,
                    "migrate",
                    {"from_version": from_ver, "settings": non_secrets},
                    secrets=None,
                    timeout=15.0,
                    heavy=False,
                    network=False,
                )
            except Exception:
                logger.warning(
                    "Could not migrate settings for plugin %s from version %s to %s",
                    plugin_id,
                    from_ver,
                    new_ver,
                    exc_info=True,
                )
                if stored_ver is None:
                    _persist_from_ver(stored_before, from_ver)
                return (
                    "Could not migrate plugin settings automatically; "
                    "please review the plugin settings."
                )
            if not isinstance(result, Mapping):
                logger.warning(
                    "Plugin %s migrate() returned non-object %s",
                    plugin_id,
                    type(result).__name__,
                )
                if stored_ver is None:
                    _persist_from_ver(stored_before, from_ver)
                return (
                    "Plugin settings migration returned an invalid response; "
                    "please review the plugin settings."
                )
            try:
                migrated_clean = schema.sanitize_config_patch(
                    target_page,
                    {
                        key: value
                        for key, value in result.items()
                        if key != "_settings_version" and key not in secret_keys
                    },
                )
            except schema.SettingsValidationError as exc:
                logger.warning(
                    "Plugin %s migrate() produced invalid settings: %s",
                    plugin_id,
                    exc,
                )
                if stored_ver is None:
                    _persist_from_ver(stored_before, from_ver)
                return f"Plugin settings migration produced invalid settings: {exc}"
            with plugin_host._SETTINGS_LOCK:
                current_stored = dict(plugin_host.load_stored(ctx))
                if current_stored != stored_before:
                    continue
                preserved = {
                    key: value
                    for key, value in current_stored.items()
                    if key in secret_keys
                    or (isinstance(value, str) and is_encrypted(value))
                }
                next_stored = {
                    **migrated_clean,
                    **preserved,
                    "_settings_version": new_ver,
                }
                plugin_host.write_stored(plugin_id, next_stored)
                return None
        if last_stored_ver_missing and last_from_ver is not None:
            _persist_from_ver(None, last_from_ver)
        logger.warning(
            "Plugin %s settings changed concurrently during migration to version %s",
            plugin_id,
            new_ver,
        )
        return (
            "Plugin settings changed during migration; "
            "please review the plugin settings."
        )

    def on_activated(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
    ) -> str | None:
        from .. import plugin_host

        plugin_host.plugin_activated(plugin_id)
        attention = self._migrate_settings_if_needed(
            plugin_id, previous_manifest, manifest
        )
        dispatch_activated_hook(plugin_id, previous_manifest)
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)
        return attention

    def on_attached_live(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
        *,
        draining: bool = False,
    ) -> None:
        from .. import plugin_host

        plugin_host.plugin_changed(plugin_id)
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)

    def on_removed(self, plugin_id: str) -> bool:
        from .. import plugin_host

        dispatch_removed_hook(plugin_id)
        plugin_host.plugin_changed(plugin_id)
        return True

    def after_removed(self, plugin_id: str, keep_data: bool = False) -> bool | None:
        cleaned = True if keep_data else _remove_run_dir(plugin_id)
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)
        return cleaned

    def removal_finished(self, plugin_id: str) -> None:
        _remove_run_dir(plugin_id)
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)

    def on_config_saved(self, plugin_id: str) -> None:
        from .. import plugin_host

        plugin_host.plugin_changed(plugin_id)
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)

    def set_enabled(self, installation: dict[str, Any], enabled: bool) -> bool:
        from .. import plugin_host

        installation["enabled"] = bool(enabled)
        plugin_id = str(installation.get("provider_id") or "")
        if plugin_id:
            plugin_host.plugin_changed(plugin_id)
            if enabled:
                manifest = installation.get("manifest")
                if not isinstance(manifest, dict):
                    row = plugin_host.installation(plugin_id)
                    manifest = row.get("manifest") if isinstance(row, Mapping) else None
                if isinstance(manifest, dict):
                    try:
                        attention = self._migrate_settings_if_needed(
                            plugin_id, None, manifest
                        )
                        if attention:
                            logger.warning(
                                "Deferred settings migration for %s: %s",
                                plugin_id,
                                attention,
                            )
                    except Exception:
                        logger.warning(
                            "Could not run deferred settings migration for %s",
                            plugin_id,
                            exc_info=True,
                        )
            _refresh_contributions(plugin_id, async_scheduler=True)
        _emit_settings_update(self.noun)
        return True

    def on_enabled_changed(
        self,
        plugin_id: str,
        enabled: bool,
        *,
        row: Mapping[str, Any] | None = None,
    ) -> None:
        dispatch_enabled_changed_hook(plugin_id, enabled, row=row)

    def smoke_test(
        self,
        validated,
        bundle_path,
        python_path,
        timeout: float | None = None,
        *,
        data_dir=None,
    ) -> None:
        from .. import plugin_host

        plugin_host.smoke_test_worker(
            validated,
            bundle_path,
            python_path,
            kind=self.name,
            timeout=timeout,
            data_dir=data_dir,
        )

    def validate_manifest(
        self,
        manifest: dict[str, Any],
        trusted: bool,
        *,
        allow_local_source: bool = False,
    ):
        from ..manifest import (
            ManifestValidationError,
            _ENTRY_MODULE_RE,
            _require_text,
            _validate_file_path,
            validate_plugin_bundle,
        )

        validated = validate_plugin_bundle(
            manifest, allow_local_source=allow_local_source
        )
        if validated.kind != self.name or validated.api_version != self.kind_api:
            raise ManifestValidationError(f"this is not a {self.kind_api} manifest")
        entry_module = _require_text(manifest.get("entry_module"), "entry_module")
        if not _ENTRY_MODULE_RE.match(entry_module):
            raise ManifestValidationError(
                "entry_module must be a simple Python module name"
            )
        entry_class = _require_text(manifest.get("entry_class"), "entry_class")
        if not _ENTRY_MODULE_RE.match(entry_class):
            raise ManifestValidationError(
                "entry_class must be a valid Python class name"
            )
        entry_file = _validate_file_path(f"{entry_module}.py")
        if entry_file not in validated.files:
            raise ManifestValidationError(
                f"entry_module must resolve to a declared file: {entry_file}"
            )
        return validated
