# coding=utf-8
"""Tests for the pure non-secret UI settings projection."""

from __future__ import annotations

from app.auth.principal import Principal
from app.auth.projection import (
    COMPUTED_UI_SETTINGS_KEYS,
    UI_SETTINGS_ALLOWLIST,
    allowlisted_paths,
    project_ui_settings,
)
from app.authz import PERMISSIONS
from secret_store.registry import (
    SYSTEM_SECRETS,
    USER_VISIBLE_SECRET_LISTS,
    USER_VISIBLE_SECRETS,
    WRITE_ONLY_SECRETS,
)


def _principal(permissions: frozenset[str]) -> Principal:
    return Principal(
        user_id=1,
        username="tester",
        role_slug="custom",
        permissions=permissions,
        auth_epoch=1,
        is_bootstrap=False,
        via="apikey",
    )


def _full_settings_with_secrets() -> dict[str, dict]:
    data: dict[str, dict] = {
        "general": {
            "instance_name": "Living Room Bazarr",
            "base_url": "/bazarr",
            "theme": "dark",
            "page_size": 50,
            "use_sonarr": True,
            "use_radarr": False,
            "use_sportarr": False,
            "metadata_language": "en-US",
            "hi_extension": "hi",
            "local_subtitle_score": 0,
            "use_embedded_subs": False,
            "embedded_subs_show_desired": True,
            "enabled_providers": ["opensubtitlescom"],
            "serie_default_enabled": True,
            "serie_default_profile": 2,
            "movie_default_enabled": False,
            "movie_default_profile": 1,
            "setup_complete": False,
            "postprocessing_cmd": "/usr/local/bin/secret.sh",
            "trusted_proxy": "10.0.0.1",
        },
        "discover": {
            "tmdb_configured": True,
            "tmdb_token_stored": True,
            "metadata_revision": "rev-1",
            "locale": "en-US",
            "tmdb_access_token": "secret-tmdb-token",
        },
        "languages": {"enabled": ["en", "hu"]},
        "subsync": {
            "max_offset_seconds": 60,
            "no_fix_framerate": True,
            "gss": True,
            "output_mode": "overwrite",
            "lapse_path": "/secret/path/lapse",
        },
        "translator": {
            "gemini_keys": ["sk-gemini-1"],
            "openrouter_api_key": "sk-openrouter-secret",
        },
        "auth": {
            "type": "form",
            "apikey": "super-secret-api-key",
            "username": "admin",
            "password": "pbkdf2:sha256:secret-hash",
        },
    }
    for path in (
        USER_VISIBLE_SECRETS
        | USER_VISIBLE_SECRET_LISTS
        | SYSTEM_SECRETS
        | WRITE_ONLY_SECRETS
    ):
        section, key = path.split(".", 1)
        data.setdefault(section, {})[key] = (
            ["secret-item"] if path in USER_VISIBLE_SECRET_LISTS else "secret-value"
        )
    return data


def test_projection_returns_exact_allowlisted_keys():
    admin = _principal(frozenset(PERMISSIONS))
    projected = project_ui_settings(_full_settings_with_secrets(), admin)

    assert set(projected.keys()) == set(UI_SETTINGS_ALLOWLIST.keys())
    for section, keys in UI_SETTINGS_ALLOWLIST.items():
        assert set(projected[section].keys()) == set(keys)
    assert projected["general"]["setup_complete"] is False
    assert projected["languages"]["enabled"] == ["en", "hu"]


def test_projection_forces_setup_complete_true_for_non_admins():
    searcher = _principal(frozenset({"discover.search"}))
    projected = project_ui_settings(_full_settings_with_secrets(), searcher)

    assert projected["general"]["setup_complete"] is True
    assert "postprocessing_cmd" not in projected["general"]
    assert "trusted_proxy" not in projected["general"]
    assert "tmdb_token_stored" not in projected["discover"]
    assert "auth" not in projected


def test_projection_excludes_every_secret_registry_tier():
    admin = _principal(frozenset(PERMISSIONS))
    full = _full_settings_with_secrets()
    projected = project_ui_settings(full, admin)

    projected_paths = {
        f"{section}.{key}"
        for section, mapping in projected.items()
        for key in mapping.keys()
    }
    all_secret_paths = (
        USER_VISIBLE_SECRETS
        | USER_VISIBLE_SECRET_LISTS
        | SYSTEM_SECRETS
        | WRITE_ONLY_SECRETS
    )
    assert projected_paths.isdisjoint(all_secret_paths)
    assert allowlisted_paths().isdisjoint(all_secret_paths)
    assert "secret-value" not in str(projected)
    assert "secret-item" not in str(projected)


def test_every_non_computed_allowlisted_key_exists_in_dynaconf_validators():
    from app import config

    validator_names = {
        str(name).lower()
        for validator in config.settings.validators
        for name in getattr(validator, "names", ())
    }
    non_computed = allowlisted_paths() - COMPUTED_UI_SETTINGS_KEYS
    missing = sorted(non_computed - validator_names)
    assert missing == []
