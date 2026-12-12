# coding=utf-8
"""Prepare the database and plugin runtimes before the server starts."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

LEGACY_TRANSLATOR_DRAIN_JOB_ID = "legacy_translator_drain"


def prepare_database_and_plugins(app, *, legacy_drain_scheduler=None) -> bool:
    """Upgrade the schema before starting workers and return registration status."""
    from app.config import settings
    from app.database import (
        fix_languages_profiles_with_duplicate_ids,
        migrate_db,
        upgrade_languages_profile_values,
    )
    from provider_hub.startup import start_after_migrations

    runtime_v2 = getattr(settings.translator, "runtime_v2", False) is True
    drain_candidate = False
    if legacy_drain_scheduler is not None and runtime_v2:
        from subtitles.tools.translate.runtime.legacy_drain import (
            has_legacy_sidecar_config,
        )

        drain_candidate = has_legacy_sidecar_config(settings.translator)
        if drain_candidate:
            from subtitles.tools.translate.runtime.gate import HOLDS
            from subtitles.tools.translate.runtime.store import (
                OFFICIAL_ENGINE_PLUGIN_ID,
            )

            HOLDS.pause_plugin_for_drain(OFFICIAL_ENGINE_PLUGIN_ID)
    migrate_db(app)
    if legacy_drain_scheduler is not None and runtime_v2:
        from app.database import database
        from subtitles.tools.translate.runtime.gate import HOLDS
        from subtitles.tools.translate.runtime.legacy_drain import (
            has_pending_drain_receipt,
            start_watching,
        )
        from subtitles.tools.translate.runtime.store import OFFICIAL_ENGINE_PLUGIN_ID

        if not drain_candidate:
            try:
                drain_candidate = has_pending_drain_receipt(database)
            except Exception:
                logger.exception("Unable to inspect legacy translator drain state")
        if drain_candidate:
            HOLDS.pause_plugin_for_drain(OFFICIAL_ENGINE_PLUGIN_ID)
            try:
                start_watching(legacy_drain_scheduler)
            except (
                Exception
            ):  # the AI engine remains held until its state can be verified
                logger.error("Unable to schedule the legacy translator drain")
    try:
        # The first start after an upgrade has no translation runtime tables until now.
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime import run_startup_tasks

            run_startup_tasks()
    except Exception:  # pragma: no cover - must not prevent startup
        logger.exception("Unable to start the translation runtime after the migrations")
    upgrade_languages_profile_values()
    fix_languages_profiles_with_duplicate_ids()
    try:
        # An interrupted rollback can have settings that still describe the replaced release.
        from provider_hub.service import resume_rollback_activations

        resume_rollback_activations()
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to resume Provider Hub rollback activation")
    pending_google_release = None
    try:
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime.startup import (
                pending_google_seed_release,
                start_google_from_seed,
            )

            if not start_google_from_seed():
                pending_google_release = pending_google_seed_release()
    except Exception:  # pragma: no cover - the engine must not prevent startup
        logger.exception("Unable to start the seeded Google Translate engine")
    try:
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime.startup import (
                start_ai_translator_from_seed,
            )

            start_ai_translator_from_seed()
    except Exception:  # pragma: no cover - the engine must not prevent startup
        logger.exception("Unable to start the seeded AI Subtitle Translator engine")
    registration_ok = start_after_migrations()
    if pending_google_release is not None:
        try:
            # The boot activation pass can finish an update deferred by the first hook.
            if start_google_from_seed(activated_release=pending_google_release):
                pending_google_release = None
        except Exception:  # pragma: no cover - the engine must not prevent startup
            logger.exception(
                "Unable to select the activated seeded Google Translate engine"
            )
    try:
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime.legacy_migration import (
                start_legacy_migration,
            )

            start_legacy_migration(defer_google=pending_google_release is not None)
    except (
        Exception
    ):  # pragma: no cover - keep the legacy fallback available after a failed import
        logger.error(
            "Unable to import the legacy translator settings; the import will retry at startup"
        )
    else:
        if getattr(settings.translator, "runtime_v2", False) is True:
            try:
                from app.database import database
                from subtitles.tools.translate.runtime.cached_install import (
                    retry_at_boot,
                )
                from subtitles.tools.translate.runtime.store import TranslatorStore

                retry_at_boot(TranslatorStore(database))
            except (
                Exception
            ):  # pragma: no cover - a failed install must not prevent startup
                logger.error("Unable to reconcile the cached AI translator install")
    try:
        # A removal staged in the last run is finished by now: clear what the removed translators left.
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime import worker_binding

            worker_binding.sweep_removed_plugins()
    except Exception:  # pragma: no cover - must not prevent startup
        logger.exception("Unable to clear the folders of removed translators")
    return registration_ok
