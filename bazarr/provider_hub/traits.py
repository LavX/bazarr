# coding=utf-8
"""Manifest-declared metadata traits for subtitle providers.

Legacy fallback sets cover only providers that shipped before manifest traits
existed (``autotranslate`` and ``whisperai``). Every newer provider declares its
own traits in ``provider.json`` or ``plugin.json``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

LEGACY_GENERATED_PROVIDERS = frozenset({"autotranslate", "whisperai"})
LEGACY_SKIP_AUTO_TRANSLATE = frozenset({"autotranslate"})
LEGACY_FALLBACK_PROVIDERS = frozenset({"autotranslate", "whisperai"})
LEGACY_FALLBACK_PRIORITY_OFFSETS: Mapping[str, int] = {
    "autotranslate": 900,
    "whisperai": 1900,
}


@dataclass(frozen=True)
class ProviderTraits:
    generated_subtitle: bool = False
    skip_auto_translate: bool = False
    provider_tier: str = "regular"
    default_priority_offset: int = 0
    local_only: bool = False
    host_workflow: bool = False
    native_alternative_titles: bool = False


def traits_from_manifest(
    provider_name: str, manifest: Mapping[str, Any] | None
) -> ProviderTraits:
    name = str(provider_name or "")
    raw = manifest if isinstance(manifest, Mapping) else {}
    if "generated_subtitle" in raw:
        generated = bool(raw.get("generated_subtitle"))
    else:
        generated = name in LEGACY_GENERATED_PROVIDERS
    if "skip_auto_translate" in raw:
        skip_auto = bool(raw.get("skip_auto_translate"))
    else:
        skip_auto = name in LEGACY_SKIP_AUTO_TRANSLATE
    raw_tier = raw.get("provider_tier")
    if raw_tier in ("regular", "fallback"):
        tier = str(raw_tier)
    else:
        tier = "fallback" if name in LEGACY_FALLBACK_PROVIDERS else "regular"
    raw_offset = raw.get("default_priority_offset")
    if isinstance(raw_offset, int) and not isinstance(raw_offset, bool):
        offset = raw_offset
    else:
        offset = int(LEGACY_FALLBACK_PRIORITY_OFFSETS.get(name, 0))
    local_only = bool(raw.get("local_only"))
    requires = raw.get("requires")
    host_workflow = bool(raw.get("host_workflow")) or (
        isinstance(requires, (list, tuple)) and "host.workflow.v1" in requires
    )
    native_alternative_titles = bool(raw.get("native_alternative_titles"))
    return ProviderTraits(
        generated_subtitle=generated,
        skip_auto_translate=skip_auto,
        provider_tier=tier,
        default_priority_offset=offset,
        local_only=local_only,
        host_workflow=host_workflow,
        native_alternative_titles=native_alternative_titles,
    )


def _lookup_manifest(provider_name: str) -> Mapping[str, Any] | None:
    try:
        from . import state

        installations = state.load_state().get("installations")
        if isinstance(installations, Mapping):
            row = installations.get(provider_name)
            if isinstance(row, Mapping):
                manifest = row.get("manifest")
                if isinstance(manifest, Mapping):
                    return manifest
    except Exception:
        return None
    return None


def provider_traits(
    provider_name: str, manifest: Mapping[str, Any] | None = None
) -> ProviderTraits:
    """Resolve generic provider traits, falling back to legacy defaults only for pre-trait providers."""
    if manifest is None:
        manifest = _lookup_manifest(provider_name)
    return traits_from_manifest(provider_name, manifest)


def is_generated_subtitle_provider(provider_name: str) -> bool:
    return provider_traits(provider_name).generated_subtitle


def is_skip_auto_translate_provider(provider_name: str) -> bool:
    return provider_traits(provider_name).skip_auto_translate


def is_fallback_provider(provider_name: str) -> bool:
    return provider_traits(provider_name).provider_tier == "fallback"


def is_host_workflow_provider(provider_name: str) -> bool:
    return provider_traits(provider_name).host_workflow


def is_installation_active_and_enabled(
    plugin_id: str, row: Mapping[str, Any] | None
) -> bool:
    """True when a stored installation row is active, live, and enabled for its kind."""
    if not isinstance(row, Mapping):
        return False
    from . import plugin_host
    from .kinds import get_kind, kind_of

    entry = dict(row)
    if plugin_id and not entry.get("provider_id"):
        entry["provider_id"] = plugin_id
    if not plugin_host.is_live(entry):
        return False
    try:
        kind = get_kind(kind_of(entry))
    except Exception:
        return bool(entry.get("enabled", True))
    return bool(kind.is_enabled(entry))


def has_enabled_workflow_provider() -> bool:
    """True when any installed, enabled, active provider declares ``host_workflow`` / ``host.plugins.v1``."""
    try:
        from . import state

        installations = state.load_state().get("installations")
        if not isinstance(installations, Mapping):
            return False
        for name, row in installations.items():
            if not is_installation_active_and_enabled(str(name), row):
                continue
            manifest = row.get("manifest") if isinstance(row, Mapping) else None
            if traits_from_manifest(
                str(name), manifest if isinstance(manifest, Mapping) else None
            ).host_workflow:
                return True
    except Exception:
        return False
    return False
