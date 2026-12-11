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

    def on_config_saved(self, plugin_id: str) -> None:
        _retire_worker(plugin_id)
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
        from ..manifest import ManifestValidationError, validate_plugin_bundle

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
        return validated


TRANSCRIBER_KIND = register_kind(TranscriberKind())
