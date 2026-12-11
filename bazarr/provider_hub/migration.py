# coding=utf-8
from __future__ import annotations

# Built-in provider ids that a TRUSTED Provider Hub catalog entry is allowed to
# replace ("shadow"). Shadowing a built-in is otherwise rejected; only entries from
# a trusted/official catalog source whose id is on this list may take over a built-in
# provider. Untrusted catalogs can never replace a built-in regardless of id.
MIGRATED_BUILT_IN_PROVIDER_IDS = frozenset(
    {
        "addic7ed",
        "animekalesi",
        "animesubinfo",
        "animetosho",
        "assrt",
        "autotranslate",
        "avistaz",
        "betaseries",
        "bsplayer",
        "cinemaz",
        "embeddedsubtitles",
        "gestdown",
        "greeksubs",
        "greeksubtitles",
        "hdbits",
        "jimaku",
        "karagarga",
        "ktuvit",
        "legendasdivx",
        "legendasnet",
        "napiprojekt",
        "napisy24",
        "nekur",
        "opensubtitles",
        "opensubtitlescom",
        "pipocas",
        "prijevodionline",
        "regielive",
        "shooter",
        "soustitreseu",
        "subclub",
        "subdl",
        "subf2m",
        "subs4free",
        "subs4series",
        "subsarr",
        "subsource",
        "subsro",
        "subssabbz",
        "subsunacs",
        "subsynchro",
        "subtis",
        "subtitrarinoi",
        "subtitriid",
        "subtitulamostv",
        "subx",
        "supersubtitles",
        "titlovi",
        "titrari",
        "titulky",
        "turkcealtyaziorg",
        "tvsubtitles",
        "whisperai",
        "wizdom",
        "yavkanet",
        "yifysubtitles",
        "zimuku",
    }
)


# Built-in provider ids whose module has been deleted. Deleting it drops the id
# from provider_registry.names(), and that is the dynamic half of the shadow gate,
# so the id would otherwise fall out of the built-in set entirely and the next
# plugin to ask for it would get it. These ids stay claimed instead.
#
# Ids here are registry keys, which is the provider module name, not the class's
# provider_name attribute (argenteamdump registered as "argenteamdump" while its
# provider_name read "argenteam_dump").
#
# This is a separate set from the migration allowlist above and stays separate:
# migration carries its own auto-install and rename semantics for a built-in that
# a catalog entry takes over, while this one only keeps a dead id spoken for.
RETIRED_BUILT_IN_PROVIDER_IDS = frozenset(
    {
        "argenteamdump",
        "hosszupuska",
        "podnapisi",
        "subdivx",
        "subscene",
        "subscene_cloudscraper",
        "subscenter",
        "tusubtitulo",
        "xsubs",
    }
)


# Provider ids the official catalog publishes, as of this release. Only the
# official catalog may install or update them. The ids of the official source's
# last trusted refresh are added at run time; this snapshot keeps them reserved
# before that first refresh and after an id leaves the catalog.
OFFICIAL_CATALOG_PROVIDER_IDS = frozenset(
    {
        "addic7ed",
        "animekalesi",
        "animesubinfo",
        "animetosho",
        "animetosho_xyz",
        "assrt",
        "autotranslate",
        "avistaz",
        "betaseries",
        "bollynook",
        "bsplayer",
        "cinemaz",
        "embeddedsubtitles",
        "fansubs",
        "gestdown",
        "greeksubs",
        "greeksubtitles",
        "hdbits",
        "isubtitles",
        "jimaku",
        "karagarga",
        "kitsunekko",
        "ktuvit",
        "legendasdivx",
        "legendasnet",
        "moviesubtitles",
        "my_subs",
        "napiprojekt",
        "napisy24",
        "nekur",
        "opensubtitles",
        "opensubtitlescom",
        "pipocas",
        "prijevodionline",
        "regielive",
        "shooter",
        "smokehub",
        "soustitreseu",
        "sub_scene",
        "subcentral",
        "subclub",
        "subdl",
        "subf2m",
        "subhd",
        "subs4free",
        "subs4series",
        "subsarr",
        "subsource",
        "subsro",
        "subssabbz",
        "subsunacs",
        "subsynchro",
        "subtis",
        "subtitlecat",
        "subtitlestar",
        "subtitrarinoi",
        "subtitriid",
        "subtitulamostv",
        "subx",
        "supersubtitles",
        "titlovi",
        "titrari",
        "titulky",
        "tsukihime",
        "turkcealtyaziorg",
        "tvsubtitles",
        "whisperai",
        "wizdom",
        "yavkanet",
        "yifysubtitles",
        "zimuku",
    }
)


# Official non-provider plugin ids shipped by Bazarr+ or its official catalog.
OFFICIAL_CATALOG_PLUGIN_IDS = frozenset(
    {
        "ai_translator",
        "google_translate",
        "flaresolverr",
        "flaresolverr_native",
        "ai_harness",
    }
)


# Built-in non-provider integration ids that no plugin source may impersonate.
RESERVED_BUILT_IN_PLUGIN_IDS = frozenset(
    {
        "lingarr",
    }
)


# Both sets are shadowable, by a trusted source only. Catalog plugins are the
# provider mechanism going forward, so a trusted catalog entry adopting a migrated
# or a retired built-in id is the intended path, not an attack: "trusted" means
# the entry came from a catalog source marked trusted AND its manifest hash
# matched. What the gate exists to stop is an UNTRUSTED plugin impersonating a
# well-known provider id, and that stays blocked for every id in either set.
_TRUSTED_SHADOWABLE_PROVIDER_IDS = (
    MIGRATED_BUILT_IN_PROVIDER_IDS | RETIRED_BUILT_IN_PROVIDER_IDS
)


def can_shadow_built_in_provider(provider_id: str, trusted: bool) -> bool:
    return bool(trusted) and str(provider_id or "") in _TRUSTED_SHADOWABLE_PROVIDER_IDS


def validation_built_in_provider_ids(
    provider_id: str,
    built_in_provider_ids: set[str] | None,
    trusted: bool,
) -> set[str]:
    provider_ids = set(built_in_provider_ids or set())
    if can_shadow_built_in_provider(provider_id, trusted):
        provider_ids.discard(str(provider_id or ""))
    return provider_ids


def _csv_from_setting(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return ",".join(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, (list, tuple)):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip()


def migrate_autotranslate_settings(state: dict, settings_obj=None) -> bool:
    """Copy ``settings.autotranslate.*`` into the plugin's config idempotently.

    Only keys absent from ``installation["config"]`` are populated so any setting
    already stored on the plugin installation is preserved across restarts.
    Returns True when ``state`` was modified.
    """
    installations = state.get("installations") if isinstance(state, dict) else None
    if not isinstance(installations, dict):
        return False
    row = installations.get("autotranslate")
    if not isinstance(row, dict):
        return False

    if settings_obj is None:
        from app.config import settings as settings_obj

    section = (
        settings_obj.get("autotranslate")
        if hasattr(settings_obj, "get")
        else getattr(settings_obj, "autotranslate", None)
    )
    if section is None:
        return False

    def read_field(name: str, default):
        if hasattr(section, "get"):
            val = section.get(name)
            return default if val is None else val
        val = getattr(section, name, None)
        return default if val is None else val

    desired = {
        "source_priority": str(
            read_field("source_priority", "external_first") or "external_first"
        ),
        "preferred_source_languages": _csv_from_setting(
            read_field("preferred_source_languages", ["en"])
        ),
        "allow_any_source_language": bool(
            read_field("allow_any_source_language", True)
        ),
        "verify_source_language": bool(read_field("verify_source_language", True)),
        "hi_fallback": bool(read_field("hi_fallback", True)),
        "included_codecs": _csv_from_setting(read_field("included_codecs", [])),
        "timeout": int(read_field("timeout", 600) or 600),
    }

    config = row.get("config")
    if not isinstance(config, dict):
        config = {}
        row["config"] = config
        changed = True
    else:
        changed = False

    for key, value in desired.items():
        if key not in config:
            config[key] = value
            changed = True
    return changed
