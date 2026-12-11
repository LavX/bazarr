import os
import tempfile

import pytest
import yaml
from dynaconf import Dynaconf
from dynaconf.validator import ValidationError

# Pull the real validators list from the application config module.
# This is the source of truth: the same Validator objects registered
# into the production `settings` singleton at startup.
from app.config import validators as app_validators


def _compat_validators():
    """Return only the compat_endpoint validators from the real config list."""
    return [
        v for v in app_validators if any("compat_endpoint" in name for name in v.names)
    ]


def _make_settings(config_data: dict) -> Dynaconf:
    """Fresh, isolated Dynaconf instance loaded from a temp YAML file and
    pre-registered with the real compat_endpoint validators from config.py.
    """
    tmp_dir = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp_dir, "config.yaml")
    with open(cfg_path, "w") as f:
        yaml.dump(config_data, f)
    s = Dynaconf(
        settings_file=cfg_path, core_loaders=["YAML"], apply_default_on_none=True
    )
    s.validators.register(*_compat_validators())
    return s


def test_defaults_when_no_config_present():
    """Empty config: validators apply defaults (enabled=False, empty secrets)
    and do not raise."""
    tmp_dir = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp_dir, "config.yaml")
    open(cfg_path, "w").close()

    s = Dynaconf(
        settings_file=cfg_path, core_loaders=["YAML"], apply_default_on_none=True
    )
    s.validators.register(*_compat_validators())

    s.validators.validate_all()
    assert s.compat_endpoint.enabled is False


def test_save_with_enabled_true_and_empty_secrets_is_allowed():
    """The save-time path must accept enabled=True with empty secrets.
    Secret length is enforced at blueprint registration (boot_hmac_selftest),
    NOT at save time -- saving must not reject a first-time enable just
    because secrets haven't been auto-generated yet."""
    s = _make_settings(
        {
            "compat_endpoint": {
                "enabled": True,
                "token": "",
                "jwt_secret": "",
                "file_id_secret": "",
            }
        }
    )
    s.validators.validate_all()  # must NOT raise
    assert s.compat_endpoint.enabled is True


def test_ttl_bounds_enforced():
    """Numeric TTL validators still fire (gte/lte) regardless of enabled."""
    s = _make_settings(
        {
            "compat_endpoint": {
                "cache_ttl_seconds": 5,  # below gte=60
            }
        }
    )
    with pytest.raises(ValidationError):
        s.validators.validate_all()


def test_ttl_bounds_accept_valid_value():
    s = _make_settings(
        {
            "compat_endpoint": {
                "cache_ttl_seconds": 1800,
                "search_timeout_seconds": 25,
            }
        }
    )
    s.validators.validate_all()
    assert s.compat_endpoint.cache_ttl_seconds == 1800


def test_serve_local_subs_default_true():
    """Empty config: serve_local_subs defaults to True (the new flag is on
    by default for any operator who does not explicitly disable it)."""
    s = _make_settings({})
    s.validators.validate_all()
    assert s.compat_endpoint.serve_local_subs is True


def test_serve_local_subs_explicit_false_is_respected():
    s = _make_settings({"compat_endpoint": {"serve_local_subs": False}})
    s.validators.validate_all()
    assert s.compat_endpoint.serve_local_subs is False


def test_serve_local_subs_rejects_non_bool():
    s = _make_settings({"compat_endpoint": {"serve_local_subs": "yes please"}})
    with pytest.raises(ValidationError):
        s.validators.validate_all()


# The search deadline default rose from 20 to 40 seconds. Startup writes every
# default into config.yaml, so an existing install has the old 20 saved.


def test_saved_old_default_search_timeout_moves_to_40_once():
    from app.config import migrate_search_timeout_default

    s = _make_settings(
        {
            "compat_endpoint": {"search_timeout_seconds": 20, "cache_ttl_seconds": 900},
        }
    )
    assert migrate_search_timeout_default(s) is True
    s.validators.validate_all()
    assert s.compat_endpoint.search_timeout_seconds == 40
    assert s.compat_endpoint.search_timeout_migrated is True
    # The rest of the section is untouched.
    assert s.compat_endpoint.cache_ttl_seconds == 900


def test_search_timeout_set_to_20_after_the_move_is_kept():
    from app.config import migrate_search_timeout_default

    s = _make_settings(
        {
            "compat_endpoint": {
                "search_timeout_seconds": 20,
                "search_timeout_migrated": True,
            },
        }
    )
    assert migrate_search_timeout_default(s) is False
    s.validators.validate_all()
    assert s.compat_endpoint.search_timeout_seconds == 20
    assert s.compat_endpoint.search_timeout_migrated is True


def test_search_timeout_the_user_chose_is_kept():
    from app.config import migrate_search_timeout_default

    s = _make_settings({"compat_endpoint": {"search_timeout_seconds": 35}})
    assert migrate_search_timeout_default(s) is False
    s.validators.validate_all()
    assert s.compat_endpoint.search_timeout_seconds == 35
    assert s.compat_endpoint.search_timeout_migrated is True


def test_fresh_install_gets_40_and_the_marker():
    tmp_dir = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp_dir, "config.yaml")
    open(cfg_path, "w").close()

    s = Dynaconf(
        settings_file=cfg_path, core_loaders=["YAML"], apply_default_on_none=True
    )
    s.validators.register(*_compat_validators())
    s.validators.validate_all()
    assert s.compat_endpoint.search_timeout_seconds == 40
    assert s.compat_endpoint.search_timeout_migrated is True
