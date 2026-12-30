# coding=utf-8
"""Provider Hub startup once the application database has migrated."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def start_after_migrations() -> bool:
    """Activate and register providers before pruning the configured provider lists."""
    from app.config import remove_settings_section, settings, write_config
    from subliminal_patch.extensions import provider_registry

    registration_ok = True
    try:
        from provider_hub.service import stage_enabled_providers_from_seed

        seeded = stage_enabled_providers_from_seed()
        if seeded:
            logger.info("Prepared seeded Provider Hub providers on startup: %s", seeded)
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to stage seeded Provider Hub providers on startup")
    try:
        from provider_hub.service import autoinstall_enabled_builtins

        auto_staged = autoinstall_enabled_builtins()
        if auto_staged:
            logger.info(
                "Provider Hub auto-installed from official catalog: %s", auto_staged
            )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to auto-install Provider Hub providers on startup")
    try:
        from provider_hub.service import activate_staged_installations

        activated = activate_staged_installations()
        if activated:
            logger.info(
                "Activated staged Provider Hub installations on startup: %s", activated
            )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception(
            "Unable to activate staged Provider Hub installations on startup"
        )
    try:
        from provider_hub.kinds.egress_proxy import boot_hold_if_configured

        held_egress = boot_hold_if_configured()
        if held_egress:
            logger.info(
                "Engaged boot-time fail-closed egress hold for plugin: %s", held_egress
            )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to check egress_proxy boot hold on startup")
    try:
        from provider_hub.service import ensure_autotranslate_settings_migrated

        if ensure_autotranslate_settings_migrated():
            logger.info(
                "Migrated legacy autotranslate settings into Provider Hub installation config"
            )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to migrate legacy autotranslate settings on startup")
    try:
        # Records the environments installations already use and flags the ones
        # that went missing. It runs no pip: repairing is never a boot step.
        from provider_hub.service import (
            enforce_activation_needs,
            reconcile_plugin_environments,
        )

        reconcile_plugin_environments()
        # A supplier whose environment just turned out to be missing does not run, so what relies on it is held
        # back too.
        enforce_activation_needs()
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to reconcile Provider Hub environments on startup")
    try:
        from provider_hub.service import clear_resolved_compatibility_failures

        cleared_compat = clear_resolved_compatibility_failures()
        if cleared_compat:
            logger.info(
                "Cleared resolved compatibility failures on startup: %s", cleared_compat
            )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception("Unable to clear resolved compatibility failures on startup")
    try:
        # A package uploaded for an install that never ran: its job did not
        # survive the restart, so nothing will install or remove it now.
        from provider_hub.service import discard_local_package_uploads

        discard_local_package_uploads()
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        logger.exception(
            "Unable to remove leftover Provider Hub package uploads on startup"
        )
    try:
        from provider_hub.registry import register_active_provider_classes

        registered = register_active_provider_classes()
        if registered:
            logger.info(
                "Registered Provider Hub plugins into provider registry: %s", registered
            )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        registration_ok = False
        logger.exception("Unable to register active Provider Hub providers on startup")
    try:
        from provider_hub.managed_services import start_managed_services

        started_services = start_managed_services()
        if started_services:
            logger.info("Registered managed services on startup: %s", started_services)
    except (
        Exception
    ):  # pragma: no cover - managed container setup must not prevent startup
        logger.exception("Unable to start managed services on startup")
    existing_providers = provider_registry.names()
    enabled_providers = settings.general.enabled_providers
    disabled_providers = list(
        getattr(settings.general, "disabled_providers", None) or []
    )
    # The providers whose installation exists but whose registration was refused. They
    # are not "gone": nothing below may drop their ids or their settings. When the set
    # cannot be read, nothing is dropped at all.
    try:
        from provider_hub.kinds import SUBTITLE_PROVIDER, catalog_kind_of, kind_of
        from provider_hub.migration import (
            OFFICIAL_CATALOG_PROVIDER_IDS,
            RETIRED_BUILT_IN_PROVIDER_IDS,
        )
        from provider_hub.registry import registration_incomplete, settings_cleanup_plan
        from provider_hub.seed import signed_provider_ids
        from provider_hub.state import OFFICIAL_CATALOG_SOURCE_ID, load_state_strict

        state = load_state_strict()
        installations = state.get("installations", {})
        awaiting_activation = {
            provider_id
            for provider_id, row in installations.items()
            if isinstance(row, dict)
            and kind_of(row) == SUBTITLE_PROVIDER
            and row.get("state") in ("staged", "failed")
            and not row.get("active_version")
        }
        floor_ids = signed_provider_ids()
        if floor_ids is None:
            # Keep known catalog choices when the image catalog cannot be verified.
            # A retired id still needs a verified floor or an installation of its own.
            official = state["catalog_sources"].get(OFFICIAL_CATALOG_SOURCE_ID) or {}
            cached_ids = set()
            cached_other_ids = set()
            if official.get("trusted") and not official.get("dev_ref"):
                # Reserved catalog ids can include translators and refused plugins.
                for entry in state["catalog_entries"].values():
                    if (
                        isinstance(entry, dict)
                        and entry.get("source") == OFFICIAL_CATALOG_SOURCE_ID
                        and isinstance(entry.get("provider_id"), str)
                        and isinstance(entry.get("manifest"), dict)
                    ):
                        target = (
                            cached_ids
                            if catalog_kind_of(entry) == SUBTITLE_PROVIDER
                            else cached_other_ids
                        )
                        target.add(entry["provider_id"])
            known_ids = OFFICIAL_CATALOG_PROVIDER_IDS - (cached_other_ids - cached_ids)
            floor_ids = (known_ids | cached_ids) - RETIRED_BUILT_IN_PROVIDER_IDS
        configured = set(enabled_providers) | set(disabled_providers)
        registration_incomplete_ids = (
            registration_incomplete()
            | awaiting_activation
            | ((configured & floor_ids) - set(existing_providers))
        )
    except Exception:  # pragma: no cover - hub failures must not prevent startup
        registration_ok = False
        logger.exception(
            "Unable to read which Provider Hub providers failed to register"
        )
    if registration_ok:
        if registration_incomplete_ids:
            logger.warning(
                "Provider Hub providers kept in the settings, their registration was refused: %s",
                ", ".join(sorted(registration_incomplete_ids)),
            )
        (
            settings.general.enabled_providers,
            settings.general.disabled_providers,
            stale_provider_sections,
        ) = settings_cleanup_plan(
            existing_providers,
            enabled_providers,
            disabled_providers,
            RETIRED_BUILT_IN_PROVIDER_IDS,
            lambda provider_id: hasattr(settings, provider_id),
            registration_incomplete_ids,
        )

        # Drop the config section a retired built-in provider left behind.
        #
        # A retired id has no provider class, no validators and no secret_store
        # paths left, so its section is unreachable settings: the Settings card went
        # with the provider and nothing reads the values. It is still serialized
        # into config.yaml and into every /api/system/settings response though, and
        # a credential written there by a build older than the secret store stays in
        # clear text forever, because the encrypt-at-rest walk only visits
        # registered paths. Unsetting the section is what closes that, and it is the
        # same treatment app.config already gives series_scores / movie_scores.
        #
        # Skipped for any retired id a trusted catalog plugin has adopted: Provider
        # Hub reads that plugin's credentials out of exactly this section, and the
        # registration above is what puts the id back in existing_providers.
        for stale_provider_section in stale_provider_sections:
            remove_settings_section(stale_provider_section)
        if stale_provider_sections:
            logger.info(
                "Removed leftover config sections of retired providers: %s",
                ", ".join(stale_provider_sections),
            )

        write_config()
    else:
        logger.warning(
            "Skipping provider list cleanup because Provider Hub registration failed"
        )

    # Initialize provider_priorities if not exists
    if (
        not hasattr(settings.general, "provider_priorities")
        or not settings.general.provider_priorities
    ):
        settings.general.provider_priorities = {}
        # Set default priorities based on current order in enabled_providers
        for idx, provider in enumerate(settings.general.enabled_providers):
            settings.general.provider_priorities[provider] = (idx + 1) * 10
        write_config()
    return registration_ok
