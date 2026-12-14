# coding=utf-8
"""The transcriber kind: plugins that transcribe video audio into subtitles (e.g. WhisperAI).

A transcriber plugin runs out of process under Bazarr+'s supervision using the
``bazarr.transcriber.v1`` SDK contract. Unlike subtitle providers, transcriber
plugins do not participate in the normal subtitle provider waterfall; they run
either on demand (via per-item transcription actions) or as the gated automatic
fallback when normal subtitle providers find no acceptable match.
"""

from __future__ import annotations

import logging
from typing import Any, Sequence

from . import ATTACH_LIVE, DETACH_LIVE, TRANSCRIBER, Kind, register_kind

logger = logging.getLogger(__name__)

TRANSCRIBER_KIND_API = "bazarr.transcriber.v1"


def _retire_worker(plugin_id: str) -> None:
    try:
        from subtitles import whisper_runtime

        whisper_runtime.plugin_changed(plugin_id)
    except Exception:
        logger.warning(
            "Could not retire the worker of transcriber %s",
            plugin_id,
            exc_info=True,
        )


def _emit_settings_update() -> None:
    try:
        from app.event_handler import event_stream

        event_stream(type="settings")
    except Exception:
        logger.debug("Could not emit settings refresh event for transcriber change")


def _remove_run_dir(plugin_id: str) -> bool:
    from .. import datadir
    from ..plugin_manifest import PLUGIN_ID_RE
    from ..state import provider_hub_dir

    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        return True
    root = provider_hub_dir()
    run_root = root / "run"
    target = run_root / plugin_id
    try:
        if run_root.is_symlink() or run_root.is_junction():
            logger.warning(
                "Refusing to remove transcriber run folder for %s: run dir is a link",
                plugin_id,
            )
            return False
        if not target.exists() and not target.is_symlink():
            return True
        if target.is_symlink() or target.is_junction():
            target.unlink()
            return True
        datadir.remove(target)
        return True
    except OSError:
        logger.warning(
            "Could not remove run folder for transcriber %s",
            plugin_id,
            exc_info=True,
        )
        return False


class TranscriberKind(Kind):
    name = TRANSCRIBER
    kind_apis = frozenset({TRANSCRIBER_KIND_API})
    attach_policy = ATTACH_LIVE
    detach_policy = DETACH_LIVE
    noun = "transcriber"
    keeps_data = False

    def detach(
        self,
        plugin_id: str,
        *,
        withdraw: bool,
        grace: float | None = None,
        release_key: str | None = None,
    ):
        from subtitles import whisper_runtime

        if not withdraw:
            whisper_runtime.plugin_changed(plugin_id)
            return []
        return whisper_runtime.plugin_detached(plugin_id, grace)

    def on_installed(
        self, plugin_id: str, missing_required: Sequence[str] = ()
    ) -> bool:
        try:
            from subtitles import whisper_runtime

            whisper_runtime.migrate_legacy_whisper_settings(plugin_id)
        except Exception:
            logger.warning(
                "Could not migrate legacy Whisper settings for transcriber %s",
                plugin_id,
                exc_info=True,
            )
        _emit_settings_update()
        return True

    def on_activated(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
    ) -> str | None:
        try:
            from subtitles import whisper_runtime

            whisper_runtime.migrate_legacy_whisper_settings(plugin_id)
            whisper_runtime.plugin_activated(plugin_id)
        except Exception:
            logger.warning(
                "Could not activate transcriber %s", plugin_id, exc_info=True
            )
        _emit_settings_update()
        return None

    def on_attached_live(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
        *,
        draining: bool = False,
    ) -> None:
        _retire_worker(plugin_id)
        _emit_settings_update()
        return None

    def on_removed(self, plugin_id: str) -> bool:
        _retire_worker(plugin_id)
        _emit_settings_update()
        return True

    def after_removed(self, plugin_id: str, keep_data: bool = False) -> bool | None:
        cleaned = True if keep_data else _remove_run_dir(plugin_id)
        _emit_settings_update()
        return cleaned

    def removal_finished(self, plugin_id: str) -> None:
        _remove_run_dir(plugin_id)
        _emit_settings_update()

    def on_config_saved(self, plugin_id: str) -> None:
        _retire_worker(plugin_id)
        _emit_settings_update()

    # Optional plugin-host hooks (provider_hub.plugin_host): a fallback page for an older manifest without
    # ``settings_page``, the store it used before per-plugin files, and the automatic-fallback switches.
    def legacy_settings_page(self, plugin_id: str) -> dict[str, Any] | None:
        from subtitles import whisper_runtime

        return whisper_runtime.legacy_settings_page(plugin_id)

    def legacy_settings_filename(self, plugin_id: str) -> str | None:
        from subtitles import whisper_runtime

        return whisper_runtime.legacy_settings_filename(plugin_id)

    def host_flags(self) -> dict[str, Any]:
        from subtitles import whisper_runtime

        return whisper_runtime.host_flags()

    def save_host_flags(self, values: dict[str, bool]) -> None:
        from subtitles import whisper_runtime

        whisper_runtime.save_host_flags(values)
        _emit_settings_update()

    def set_enabled(self, installation: dict[str, Any], enabled: bool) -> bool:
        installation["enabled"] = bool(enabled)
        plugin_id = str(installation.get("provider_id") or "")
        if plugin_id:
            _retire_worker(plugin_id)
        _emit_settings_update()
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
        from subtitles import whisper_runtime

        whisper_runtime.smoke_test_transcriber(
            validated, bundle_path, python_path, timeout=timeout, data_dir=data_dir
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
        if (
            validated.kind != TRANSCRIBER
            or validated.api_version != TRANSCRIBER_KIND_API
        ):
            raise ManifestValidationError(
                f"this is not a {TRANSCRIBER_KIND_API} manifest"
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


TRANSCRIBER_KIND = register_kind(TranscriberKind())
