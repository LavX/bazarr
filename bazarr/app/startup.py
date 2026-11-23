# coding=utf-8
"""Prepare the database and plugin runtimes before the server starts."""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def prepare_database_and_plugins(app) -> bool:
    """Upgrade the schema before starting workers and return registration status."""
    from app.config import settings
    from app.database import fix_languages_profiles_with_duplicate_ids, migrate_db, upgrade_languages_profile_values
    from provider_hub.startup import start_after_migrations

    migrate_db(app)
    try:
        # The first start after an upgrade has no translation runtime tables until now.
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime import run_startup_tasks
            run_startup_tasks()
    except Exception:  # pragma: no cover - must not prevent startup
        logger.exception("Unable to start the translation runtime after the migrations")
    upgrade_languages_profile_values()
    fix_languages_profiles_with_duplicate_ids()
    pending_google_release = None
    try:
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime.startup import pending_google_seed_release, start_google_from_seed
            if not start_google_from_seed():
                pending_google_release = pending_google_seed_release()
    except Exception:  # pragma: no cover - the engine must not prevent startup
        logger.exception("Unable to start the seeded Google Translate engine")
    registration_ok = start_after_migrations()
    if pending_google_release is not None:
        try:
            # The boot activation pass can finish an update deferred by the first hook.
            if start_google_from_seed(activated_release=pending_google_release):
                pending_google_release = None
        except Exception:  # pragma: no cover - the engine must not prevent startup
            logger.exception("Unable to select the activated seeded Google Translate engine")
    try:
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime.legacy_migration import start_legacy_migration
            start_legacy_migration(defer_google=pending_google_release is not None)
    except Exception:  # pragma: no cover - keep the legacy fallback available after a failed import
        logger.error("Unable to import the legacy translator settings; the import will retry at startup")
    else:
        if getattr(settings.translator, "runtime_v2", False) is True:
            try:
                from app.database import database
                from subtitles.tools.translate.runtime.cached_install import retry_at_boot
                from subtitles.tools.translate.runtime.store import TranslatorStore

                retry_at_boot(TranslatorStore(database), reconcile=start_legacy_migration)
            except Exception:  # pragma: no cover - a failed install must not prevent startup
                logger.error("Unable to reconcile the cached AI translator install")
    try:
        # A removal staged in the last run is finished by now: clear what the removed translators left.
        if getattr(settings.translator, "runtime_v2", False) is True:
            from subtitles.tools.translate.runtime import worker_binding
            worker_binding.sweep_removed_plugins()
    except Exception:  # pragma: no cover - must not prevent startup
        logger.exception("Unable to clear the folders of removed translators")
    return registration_ok
