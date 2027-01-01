# coding=utf-8
"""Pure non-secret UI settings projection for the session bootstrap payload."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.auth.principal import Principal

# Every key the shell and shared components may read without admin access.
# Adding a key here widens what every signed-in role sees; keep secrets out.
UI_SETTINGS_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "general": (
        "instance_name",
        "base_url",
        "theme",
        "page_size",
        "use_sonarr",
        "use_radarr",
        "use_sportarr",
        "metadata_language",
        "hi_extension",
        "local_subtitle_score",
        "use_embedded_subs",
        "embedded_subs_show_desired",
        "enabled_providers",
        "serie_default_enabled",
        "serie_default_profile",
        "movie_default_enabled",
        "movie_default_profile",
        "setup_complete",
    ),
    "discover": (
        "tmdb_configured",
        "metadata_revision",
        "locale",
    ),
    "languages": ("enabled",),
    "subsync": (
        "max_offset_seconds",
        "no_fix_framerate",
        "gss",
        "output_mode",
    ),
}

# Allowlisted keys computed from metadata/database state rather than stored
# directly as dynaconf validators.
COMPUTED_UI_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "discover.tmdb_configured",
        "discover.metadata_revision",
        "languages.enabled",
    }
)


def allowlisted_paths() -> frozenset[str]:
    """Return every allowlisted ``section.key`` path."""
    return frozenset(
        f"{section}.{key}"
        for section, keys in UI_SETTINGS_ALLOWLIST.items()
        for key in keys
    )


def _copy_value(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return {k: _copy_value(v) for k, v in value.items()}
    return value


def project_ui_settings(
    settings_dict: Mapping[str, Any],
    principal: Principal,
    *,
    enabled_languages: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Project only non-secret UI settings for ``principal``.

    ``general.setup_complete`` is forced ``True`` for every non-admin principal
    so restricted users never see or trigger the admin onboarding wizard.
    """
    lowered_sections: dict[str, Mapping[str, Any]] = {}
    for raw_section, raw_mapping in settings_dict.items():
        if isinstance(raw_mapping, Mapping):
            lowered_sections[str(raw_section).lower()] = {
                str(k).lower(): v for k, v in raw_mapping.items()
            }

    projected: dict[str, dict[str, Any]] = {}
    for section, keys in UI_SETTINGS_ALLOWLIST.items():
        source_section = lowered_sections.get(section, {})
        section_out: dict[str, Any] = {}
        for key in keys:
            if section == "languages" and key == "enabled":
                if enabled_languages is not None:
                    section_out[key] = list(enabled_languages)
                else:
                    raw = source_section.get("enabled", [])
                    section_out[key] = _copy_value(raw) if raw is not None else []
                continue
            if key in source_section:
                section_out[key] = _copy_value(source_section[key])
        projected[section] = section_out

    if "admin" not in principal.permissions:
        projected.setdefault("general", {})["setup_complete"] = True

    return projected
