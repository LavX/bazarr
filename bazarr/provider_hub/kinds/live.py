# coding=utf-8
"""Shared base kind for live-attached, out-of-process worker plugins.

Any plugin kind that speaks the framed worker protocol, attaches and detaches
live, and declares optional host contributions (tasks, events, webhooks, UI
actions, selectable options) subclasses ``LiveWorkerKind`` with a few class
attributes instead of duplicating lifecycle boilerplate.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Mapping, Sequence

from . import ATTACH_LIVE, DETACH_LIVE, Kind
from .transcriber import _remove_run_dir

logger = logging.getLogger(__name__)


def _emit_settings_update(noun: str) -> None:
    try:
        from app.event_handler import event_stream

        event_stream(type="settings")
    except Exception:
        logger.debug("Could not emit settings refresh event for %s change", noun)


def _refresh_contributions(plugin_id: str | None = None, *, async_scheduler: bool = False) -> None:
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

    def on_activated(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
    ) -> str | None:
        from .. import plugin_host

        plugin_host.plugin_activated(plugin_id)
        _refresh_contributions(plugin_id)
        _emit_settings_update(self.noun)
        return None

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
            _refresh_contributions(plugin_id, async_scheduler=True)
        _emit_settings_update(self.noun)
        return True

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
            raise ManifestValidationError(
                f"this is not a {self.kind_api} manifest"
            )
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
