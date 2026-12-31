# coding=utf-8


def profile_item_language_code(item):
    language = item.get("language")
    if not language:
        return None
    if item.get("forced") == "True":
        return f"{language}:forced"
    if item.get("hi") == "True":
        return f"{language}:hi"
    return language


def build_translate_from_map(profile):
    translate_from_map = {}
    if not profile:
        return translate_from_map

    for item in profile.get("items", []):
        source = item.get("translate_from")
        target = profile_item_language_code(item)
        if source and target:
            translate_from_map[target] = {
                "from": source,
                "hi": item.get("hi") == "True",
                "forced": item.get("forced") == "True",
            }

    return translate_from_map


class CombineRuleError(ValueError):
    pass


_VALID_FORMATS = ("srt", "ass")


def validate_combine_rule(rule, items):
    """Raise CombineRuleError if the rule is invalid against the profile items.
    Used by the profile-save API endpoint."""
    if not isinstance(rule, dict):
        raise CombineRuleError("combine rule must be an object")
    languages = rule.get("languages") or []
    fmt = rule.get("format")
    if not isinstance(languages, list) or not (2 <= len(languages) <= 3):
        raise CombineRuleError("combine.languages must have 2 to 3 entries")
    if len(set(languages)) != len(languages):
        raise CombineRuleError("combine.languages must be distinct")
    if fmt not in _VALID_FORMATS:
        raise CombineRuleError(f"combine.format must be one of {_VALID_FORMATS}")
    item_codes = {it.get("language") for it in (items or [])}
    for code in languages:
        if code not in item_codes:
            raise CombineRuleError(
                f"combine.languages entry {code!r} not in profile items"
            )


def get_combine_rule(profile):
    """Return the validated combine rule for the profile, or None.
    Silently returns None on invalid rules so an orphan rule does not
    crash the pipeline."""
    if not profile:
        return None
    rule = profile.get("combine")
    if not rule:
        return None
    try:
        validate_combine_rule(rule, profile.get("items") or [])
    except CombineRuleError:
        return None
    return {"languages": list(rule["languages"]), "format": rule["format"]}


class ProfilePluginOptionError(ValueError):
    pass


import json as _json  # noqa: E402
import re as _re  # noqa: E402

_OPTION_SLOT_RE = _re.compile(r"\A[a-z][a-z0-9_.-]{0,63}\Z")
_OPTION_SLUG_RE = _re.compile(r"\A[a-z][a-z0-9_.-]{0,63}\Z")
_OPTION_QUALIFIED_RE = _re.compile(r"\A[a-z][a-z0-9_-]{0,63}:[a-z][a-z0-9_.-]{0,63}\Z")
_RESERVED_OPTION_SLOTS = frozenset({"constructor", "__proto__", "prototype"})

ANIME_PREF_KEYS = (
    "prefer_ass",
    "ignore_signs_only_tracks",
    "avoid_dubtitles",
)
ANIME_PREF_STORAGE_MAP = {key: f"_{key}" for key in ANIME_PREF_KEYS}
ANIME_PREF_STORAGE_KEYS = frozenset(ANIME_PREF_STORAGE_MAP.values())


def split_stored_profile_options(raw):
    """Split raw DB ``plugin_options`` JSON into ``(plugin_options, anime_prefs)``.

    Core opt-in anime preferences are persisted under ``_``-prefixed keys inside
    ``TableLanguagesProfiles.plugin_options`` (zero Alembic migrations) and never
    leak into the public ``plugin_options`` slot dictionary.
    """
    anime_prefs = {key: False for key in ANIME_PREF_KEYS}
    if not raw:
        return {}, anime_prefs
    parsed = raw
    if isinstance(raw, str):
        try:
            parsed = _json.loads(raw)
        except (TypeError, ValueError):
            return {}, anime_prefs
    if not isinstance(parsed, dict):
        return {}, anime_prefs

    for key, storage_key in ANIME_PREF_STORAGE_MAP.items():
        if storage_key in parsed:
            anime_prefs[key] = parsed[storage_key] is True
    plugin_opts = {
        slot: value
        for slot, value in parsed.items()
        if (
            isinstance(slot, str)
            and slot not in ANIME_PREF_STORAGE_KEYS
            and not slot.startswith("_")
            and isinstance(value, str)
            and slot
            and value
        )
    }
    return plugin_opts, anime_prefs


def validate_profile_anime_prefs(item):
    """Validate optional boolean anime preference fields on a profile payload.

    Returns ``(present_keys, validated_bools)`` where ``present_keys`` lists which
    of ``ANIME_PREF_KEYS`` were explicitly supplied in *item*.
    """
    present = set()
    values = {}
    if not isinstance(item, dict):
        return present, values
    for key in ANIME_PREF_KEYS:
        if key not in item:
            continue
        present.add(key)
        raw_val = item[key]
        if raw_val is None:
            values[key] = False
        elif isinstance(raw_val, bool):
            values[key] = raw_val
        else:
            raise ProfilePluginOptionError(f"{key} must be a boolean or null")
    return present, values


def encode_profile_storage_options(plugin_options, anime_prefs):
    """Encode validated plugin_options and opt-in anime_prefs for DB storage."""
    payload = dict(plugin_options or {})
    for key, storage_key in ANIME_PREF_STORAGE_MAP.items():
        if bool((anime_prefs or {}).get(key)):
            payload[storage_key] = True
    return _json.dumps(payload, sort_keys=True) if payload else None


def extract_profile_anime_prefs(profile):
    """Return ``{prefer_ass, ignore_signs_only_tracks, avoid_dubtitles}`` for *profile*."""
    defaults = {key: False for key in ANIME_PREF_KEYS}
    if not profile:
        return defaults
    if isinstance(profile, dict):
        _, from_storage = split_stored_profile_options(profile.get("plugin_options"))
        return {
            key: bool(profile[key]) if key in profile else from_storage[key]
            for key in ANIME_PREF_KEYS
        }
    _, from_storage = split_stored_profile_options(
        getattr(profile, "plugin_options", None)
    )
    return {
        key: bool(getattr(profile, key)) if hasattr(profile, key) else from_storage[key]
        for key in ANIME_PREF_KEYS
    }


def validate_profile_plugin_options(options):
    """Validate optional per-slot Language Profile plugin options.

    Accepts None or a mapping from slot keys to string or null option IDs.
    Strips empty and null entries and returns a normalized ``dict[str, str]``.
    """
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise ProfilePluginOptionError("plugin_options must be an object or null")
    normalized = {}
    for slot, value in options.items():
        if isinstance(slot, str) and slot in _RESERVED_OPTION_SLOTS:
            raise ProfilePluginOptionError(
                f"plugin_options slot {slot!r} is a reserved key"
            )
        if not isinstance(slot, str) or not _OPTION_SLOT_RE.match(slot):
            raise ProfilePluginOptionError(
                f"plugin_options slot {slot!r} must be a lowercase identifier"
            )
        if value is None:
            continue
        if not isinstance(value, str):
            raise ProfilePluginOptionError(
                f"plugin_options[{slot!r}] must be a string or null"
            )
        cleaned = value.strip()
        if not cleaned:
            continue
        if not (_OPTION_SLUG_RE.match(cleaned) or _OPTION_QUALIFIED_RE.match(cleaned)):
            raise ProfilePluginOptionError(
                f"plugin_options[{slot!r}] must be an option slug or '<plugin_id>:<option_id>'"
            )
        normalized[slot] = cleaned
    return normalized


def get_profile_plugin_options(profile):
    """Return the validated ``plugin_options`` mapping for a profile, or ``{}``."""
    if not profile:
        return {}
    raw = (
        profile.get("plugin_options")
        if isinstance(profile, dict)
        else getattr(profile, "plugin_options", None)
    )
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except ValueError:
            return {}
    if isinstance(raw, dict):
        raw = {
            slot: value
            for slot, value in raw.items()
            if not (isinstance(slot, str) and slot in _RESERVED_OPTION_SLOTS)
        }
    try:
        return validate_profile_plugin_options(raw)
    except ProfilePluginOptionError:
        return {}
