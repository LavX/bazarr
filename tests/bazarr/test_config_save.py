# coding=utf-8
import os
import sys
from types import SimpleNamespace

import pytest
from dynaconf.validator import ValidationError


class _FakeUpdate:
    def values(self, **_kwargs):
        return self


@pytest.fixture(autouse=True)
def _no_unfinished_login_resets(monkeypatch):
    """Each test starts without a provider login reset left over from another."""
    from app import config

    monkeypatch.setattr(
        config, "_unfinished_login_resets", {"caches": set(), "throttles": False}
    )


def test_save_settings_creates_missing_provider_section_for_hub_config(monkeypatch):
    from app import config

    provider_id = "testhubdynamic"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )

    try:
        config.save_settings(
            [
                (f"settings-{provider_id}-profile_name", ["Smoke profile"]),
                (f"settings-{provider_id}-api_token", ["token-value"]),
            ]
        )

        assert config.settings[provider_id]["profile_name"] == "Smoke profile"
        assert config.settings[provider_id]["api_token"] == "token-value"
        assert executed
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_save_settings_resets_compat_pool_for_dynamic_provider_hub_config(monkeypatch):
    from app import config

    provider_id = "sub_scene"
    executed = []
    reset_calls = []

    def record_compat_pool_reset():
        reset_calls.append(config.settings[provider_id]["flaresolverr_url"])

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=record_compat_pool_reset),
    )
    # The registration the state carries for the plugin: an active install
    # whose manifest declares the solver address it is configured with and no
    # secret, so the save configuring the address passes the destination rule
    # on the data it declares rather than on the state having no reader.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "active_version": "1.0.0",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "flaresolverr_url": {
                                        "type": "string",
                                        "format": "uri",
                                    },
                                },
                            },
                        },
                    }
                }
            },
            active_installations=lambda: [SimpleNamespace(provider_id=provider_id)],
        ),
    )

    try:
        config.save_settings(
            [
                (f"settings-{provider_id}-flaresolverr_url", ["http://solver:8191"]),
            ]
        )

        assert config.settings[provider_id]["flaresolverr_url"] == "http://solver:8191"
        assert reset_calls == ["http://solver:8191"]
        assert executed
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_plugin_settings_save_needs_the_key_again_to_move_the_address(monkeypatch):
    """A plugin's stored key reaches the address its section names, so moving
    one of the fields its manifest declares as a destination is refused unless
    the same submission types the key again or clears it, the rule the media
    server settings follow."""
    from app import config

    provider_id = "zimuku"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for the plugin: the captcha solver's
    # address, and the write-only token it is sent with.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "captcha_solver_url": {
                                        "type": "string",
                                        "format": "uri",
                                    },
                                    "captcha_solver_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["captcha_solver_token"],
                        },
                    }
                }
            }
        ),
    )

    config.settings.set(
        provider_id,
        {
            "captcha_solver_url": "https://old.example:8191",
            "captcha_solver_token": "stored-token",
        },
    )
    try:
        # Moving the solver's address alone leaves the stored token in place,
        # available to whoever answers at the moved address.
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [("settings-zimuku-captcha_solver_url", ["https://moved.example:8191"])]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://old.example:8191"
        )

        # Typed again, the move lands.
        config.save_settings(
            [
                ("settings-zimuku-captcha_solver_url", ["https://moved.example:8191"]),
                ("settings-zimuku-captcha_solver_token", ["typed-again"]),
            ]
        )
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://moved.example:8191"
        )
        assert config.settings[provider_id]["captcha_solver_token"] == "typed-again"

        # Explicitly cleared, the move lands too.
        config.save_settings(
            [
                ("settings-zimuku-captcha_solver_url", ["https://moved2.example:8191"]),
                ("settings-zimuku-captcha_solver_token", [""]),
            ]
        )
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://moved2.example:8191"
        )
        assert config.settings[provider_id]["captcha_solver_token"] == ""
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_pending_restart_plugin_save_needs_the_key_again_to_move_the_address(
    monkeypatch,
):
    """A plugin waiting for its restart is as installed as an active one: it
    still holds its stored key, and its section still moves, so moving one of
    the fields its manifest declares as a destination is refused unless the
    same submission types the key again or clears it."""
    from app import config

    provider_id = "stagedhub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for a plugin that has not been
    # restarted into its new version yet, which an active-only reading of the
    # installations never sees: the solver address, and the token with it.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "staged",
                        "pending_restart": True,
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "api_url": {"type": "string", "format": "uri"},
                                    "api_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["api_token"],
                        },
                    }
                }
            },
            active_installations=lambda: [],
        ),
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        # Moving the address alone leaves the stored token in place, available
        # to whoever answers at the moved address.
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_schema_declared_plugin_secret_needs_the_key_again_to_move_the_address(
    monkeypatch,
):
    """A manifest may declare a field a secret either way, in secret_fields or
    with a secret attribute on its config_schema property, so a save moving the
    destination of a plugin that uses the schema spelling is refused unless the
    same submission types the key again or clears it."""
    from app import config

    provider_id = "schemahub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    manifest = {
        "config_schema": {
            "type": "object",
            "properties": {
                "api_url": {"type": "string", "format": "uri"},
                "api_token": {"type": "string", "secret": True},
            },
        },
    }
    # The registration the state carries for the plugin: the address, and the
    # token its schema declares write-only, the spelling the manifest
    # validation tolerates alongside secret_fields.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "manifest": manifest,
                    }
                }
            },
            active_installations=lambda: [
                SimpleNamespace(
                    provider_id=provider_id,
                    manifest=manifest,
                )
            ],
        ),
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        # Moving the address alone leaves the stored token in place, available
        # to whoever answers at the moved address.
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_save_moving_a_plugin_address_without_readable_provider_data_is_refused(
    monkeypatch,
):
    """The provider data needed to check an address change must be readable for
    the move to pass: a state that cannot be read refuses the move for every
    section but Bazarr's own, and an installed row without readable manifest
    data refuses it for its section, both outright, because the fields that
    would need re-entry cannot be known."""
    from app import config

    provider_id = "unreadablehub"
    executed = []
    previous_proxy_url = config.settings.proxy.url

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )

    def unreadable_state():
        raise RuntimeError("synthetic state read failure")

    # Nothing of the state can be read: no section's plugin data can be
    # vouched for, not even whether a section has a plugin at all.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=unreadable_state, active_installations=unreadable_state
        ),
    )

    config.settings.set(provider_id, {"api_url": "https://old.example:9"})
    try:
        # Moving the address is refused rather than read as a provider with no
        # secrets, and nothing typed into the submission can answer for it.
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"

        # A section Bazarr declares for itself is vouched for by the settings
        # validators, not the state, so the proxy url moves as freely as ever.
        config.save_settings([("settings-proxy-url", ["http://proxy.example:8080"])])
        assert config.settings.proxy.url == "http://proxy.example:8080"

        # A row exists for the section but its manifest data could not be read:
        # the same refusal, for the section the row belongs to.
        monkeypatch.setitem(
            sys.modules,
            "provider_hub.state",
            SimpleNamespace(
                load_state=lambda: {
                    "installations": {
                        provider_id: {
                            "provider_id": provider_id,
                            "state": "active",
                        }
                    }
                },
                active_installations=lambda: [],
            ),
        )
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
    finally:
        config.settings.proxy.url = previous_proxy_url
        config.settings.unset(provider_id.upper(), force=True)


def _unreadable_state_module(monkeypatch, provider_id, installation):
    """A provider_hub.state module whose one installation row is given."""
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {"installations": {provider_id: installation}},
            active_installations=lambda: [],
        ),
    )


def _plugin_save_environment(monkeypatch):
    """The stubs a settings save needs to run without side effects."""
    from app import config

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )


def test_a_structurally_invalid_manifest_is_unreadable_not_declaration_free(
    monkeypatch,
):
    """An installed row whose manifests carry none of the structure their
    declarations are read from, `manifest: {}` among them, is a provider whose
    fields cannot be vouched for, not a plugin without secrets: moving its
    address is refused while its stored token stays stored, the same
    fail-closed answer a row without readable manifest data gets. The
    unfixed rule read the empty document as empty declarations and let the
    move through with the kept token."""
    from app import config

    provider_id = "emptymanifesthub"
    _plugin_save_environment(monkeypatch)
    _unreadable_state_module(
        monkeypatch,
        provider_id,
        {
            "provider_id": provider_id,
            "state": "active",
            "manifest": {},
            "staged_manifest": {},
        },
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
        assert config.settings[provider_id]["api_token"] == "stored-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_save_moving_a_uri_formatted_field_without_readable_provider_data_is_refused(
    monkeypatch,
):
    """A field a manifest formats as a uri is a destination only the
    declarations can name, so while they cannot be read no field can be
    vouched for: moving the section's service_uri is refused with the token it
    keeps stored, the same refusal a key-shaped move gets, rather than read as
    a field the unreadable data says nothing about. A submission that changes
    nothing is not refused, because nothing moves."""
    from app import config

    provider_id = "unreadableuri"
    _plugin_save_environment(monkeypatch)
    _unreadable_state_module(
        monkeypatch,
        provider_id,
        {
            "provider_id": provider_id,
            "state": "active",
        },
    )

    config.settings.set(
        provider_id,
        {"service_uri": "https://old.example:1", "api_token": "stored-token"},
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-service_uri", ["https://moved.example:1"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["service_uri"] == "https://old.example:1"
        assert config.settings[provider_id]["api_token"] == "stored-token"

        # Nothing moves, so nothing is refused.
        config.save_settings(
            [(f"settings-{provider_id}-service_uri", ["https://old.example:1"])]
        )
        assert config.settings[provider_id]["service_uri"] == "https://old.example:1"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_an_unreadable_state_cannot_move_a_provider_section_a_validator_shares(
    monkeypatch,
):
    """A provider section that shares a built-in validator's name is a
    provider's section, not one of Bazarr's own: with the provider data
    unreadable, a save moving its captcha solver address is refused rather
    than exempted by the validator, because its stored token stays stored."""
    from app import config

    provider_id = "legendasdivx"
    executed = []
    previous_section = dict(config.settings.get(provider_id, {}))

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )

    def unreadable_state():
        raise RuntimeError("synthetic state read failure")

    # Nothing of the state can be read, so nothing can say whether the section
    # has a plugin, or which of its fields are secrets. The settings validators
    # name the section, but a provider shares that name with them, and a
    # plugin owns its section's credentials even when the data that would name
    # them cannot be read.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=unreadable_state, active_installations=unreadable_state
        ),
    )

    config.settings.set(
        provider_id,
        {
            "captcha_solver_url": "https://old.example:8191",
            "captcha_solver_token": "stored-token",
        },
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [
                    (
                        f"settings-{provider_id}-captcha_solver_url",
                        ["https://moved.example:8191"],
                    )
                ]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://old.example:8191"
        )
        assert config.settings[provider_id]["captcha_solver_token"] == "stored-token"
    finally:
        config.settings.set(provider_id, previous_section)


def test_a_malformed_installation_row_is_unreadable_not_absent(monkeypatch):
    """An installation row that is not a dictionary is an installed provider
    whose data cannot be read, not a section with no plugin: a save moving
    its address is refused outright rather than checked as a provider with
    no secrets."""
    from app import config

    provider_id = "malformedrowhub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for the plugin is a row no reader can
    # make sense of, which is an installed plugin whose declared fields cannot
    # be known, not a plugin without any.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {"installations": {provider_id: "not-a-dictionary"}},
            active_installations=lambda: [],
        ),
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
        assert config.settings[provider_id]["api_token"] == "stored-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_state_module_without_a_reader_vouches_for_no_section(monkeypatch):
    """A state module with no reader is the state being unreadable, not the
    state saying nothing is installed: no section's plugin data can be
    vouched for, so a save moving a key-shaped destination in a section that
    is not one of Bazarr's own is refused outright."""
    from app import config

    provider_id = "spongestatehub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The state module answers nothing: no reader is the state being unreadable,
    # so the save rule cannot know whether the section has a plugin, or which
    # of its fields are secrets.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(active_installations=lambda: []),
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
        assert config.settings[provider_id]["api_token"] == "stored-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


@pytest.mark.parametrize("installations", [[], "", None])
def test_a_malformed_installations_collection_is_unreadable_not_empty(
    monkeypatch, installations
):
    """An installations value that is not a mapping, a list, an empty string or
    a null among them, is the state being unreadable rather than a state with
    nothing installed: the provider rows that collection held cannot be
    vouched away, so a save moving a key-shaped destination of a section it
    held is refused outright, the same fail-closed answer a failed read
    gives. The unfixed reader normalized every one of these shapes into an
    empty mapping, so the move landed while the stored token stayed."""
    from app import config

    provider_id = "malformedcollectionhub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The state answers with an installations value no reader can walk, which
    # is the state being unreadable, not the state saying nothing is
    # installed.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(load_state=lambda: {"installations": installations}),
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
        assert config.settings[provider_id]["api_token"] == "stored-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_plugin_key_kept_in_the_hubs_own_config_store_still_needs_the_key(
    monkeypatch,
):
    """The Hub keeps each installation's own config next to the settings
    section the save writes, and the provider reader sends the stored key to
    the effective configuration across both, so the destination rule reads
    both stores too: moving the section's address while the plugin's token
    sits in the Hub's own config store is refused, the same move a token in
    the section is refused. The unfixed check read the section only, so the
    token followed the moved address."""
    from app import config

    provider_id = "ownstorehub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for the plugin: the address lives in
    # the settings section, and the token lives in the Hub's own config
    # store, the second place a settings-only check never reads.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "captcha_solver_url": {
                                        "type": "string",
                                        "format": "uri",
                                    },
                                    "captcha_solver_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["captcha_solver_token"],
                        },
                        "config": {"captcha_solver_token": "stored-hub-token"},
                    }
                }
            }
        ),
    )

    config.settings.set(provider_id, {"captcha_solver_url": "https://old.example:8191"})
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [
                    (
                        f"settings-{provider_id}-captcha_solver_url",
                        ["https://moved.example:8191"],
                    )
                ]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://old.example:8191"
        )
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_uri_field_only_a_staged_update_declares_still_needs_the_key(monkeypatch):
    """A pending update swaps the manifest in when it activates, so the
    declarations a save answers to are the union of the active and the staged
    manifest: a URI field only the staged version declares can take the
    retained token once the update activates, so moving it now asks for the
    key again. The unfixed reader consulted the active manifest only, so the
    move landed with the token kept."""
    from app import config

    provider_id = "stagedunionhub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for a plugin with a real pending
    # update: the active manifest declares the token but not the field it
    # will send it to, and the staged manifest declares that field a uri.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "staged",
                        "pending_restart": True,
                        "active_version": "1.0.0",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "service_uri": {"type": "string"},
                                    "api_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["api_token"],
                        },
                        "staged_manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "service_uri": {"type": "string", "format": "uri"},
                                    "api_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["api_token"],
                        },
                    }
                }
            }
        ),
    )

    config.settings.set(
        provider_id,
        {"service_uri": "https://old.example:9", "api_token": "stored-token"},
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-service_uri", ["https://moved.example:9"])]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert config.settings[provider_id]["service_uri"] == "https://old.example:9"
        assert config.settings[provider_id]["api_token"] == "stored-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_clear_reaching_the_manifests_default_destination_is_a_move(monkeypatch):
    """A sentinel clear empties the section's value and the provider reader
    then sends the stored key to the manifest's default destination, so the
    comparison reads the effective destination after that fallback, sentinel
    clears included: clearing the address while the token stays stored is
    refused exactly the way a typed move is. The unfixed comparison skipped
    the normalized clear, so the token followed a default address the save
    never named."""
    from app import config

    provider_id = "cleardefaulthub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for the plugin: the solver's
    # address, the token it is sent with, and the default a cleared address
    # falls back to.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "captcha_solver_url": {
                                        "type": "string",
                                        "format": "uri",
                                        "default": "https://default.example:8191",
                                    },
                                    "captcha_solver_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["captcha_solver_token"],
                        },
                    }
                }
            }
        ),
    )

    config.settings.set(
        provider_id,
        {
            "captcha_solver_url": "https://old.example:8191",
            "captcha_solver_token": "stored-token",
        },
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-captcha_solver_url", ["null"])]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://old.example:8191"
        )
        assert config.settings[provider_id]["captcha_solver_token"] == "stored-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_an_empty_hub_value_blocks_the_default_a_settings_move_would_reach(monkeypatch):
    """Key presence is read the way the provider reader reads it: the
    installation's own config holding a field as an empty string is a present
    value that blocks the manifest's default, not an absent one that falls
    back to it. A settings save that moves the field to that default while the
    plugin's token stays retained moves the effective destination from the
    empty address to the default one, so it is refused the same way a typed
    move is. The unfixed comparison treated the empty value as absent and the
    save landed with the kept token."""
    from app import config

    provider_id = "emptyhubvalue"
    saved = []

    # A write that reached the writer. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for the plugin: the installation's
    # own config holds the address as an empty string, so the reader's default
    # never applies to it, and it holds the token a moved address would carry.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "service_uri": {
                                        "type": "string",
                                        "format": "uri",
                                        "default": "https://default.example:9",
                                    },
                                    "api_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["api_token"],
                        },
                        "config": {"service_uri": "", "api_token": "stored-hub-token"},
                    }
                }
            }
        ),
    )
    monkeypatch.setattr(
        config,
        "_save_settings_with_native",
        lambda items, **_kwargs: saved.append(items),
    )

    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-service_uri", ["https://default.example:9"])]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert saved == [], "the refused save reached no writer"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_secret_stored_while_a_save_moves_the_address_is_caught_under_the_lock(
    monkeypatch,
):
    """The destination rules read the stored settings, so they run inside the
    write locks, where the checked settings and the written settings are one
    state: a second save storing the plugin's secret inside the first save's
    check-to-write window is seen by the first save's check under the lock,
    and the moved address cannot keep the secret the first check never saw.
    The unfixed order lands the move and leaves the stored secret following
    the moved address."""
    from app import config
    from discover import metadata as discover_metadata

    provider_id = "latecomerhub"
    executed = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    # The registration the state carries for the plugin: the captcha solver's
    # address, and the write-only token it is sent with.
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "state": "active",
                        "manifest": {
                            "config_schema": {
                                "type": "object",
                                "properties": {
                                    "captcha_solver_url": {
                                        "type": "string",
                                        "format": "uri",
                                    },
                                    "captcha_solver_token": {"type": "string"},
                                },
                            },
                            "secret_fields": ["captcha_solver_token"],
                        },
                    }
                }
            }
        ),
    )

    # No secret is stored, so a check made now passes the move.
    config.settings.set(provider_id, {"captcha_solver_url": "https://old.example:8191"})
    # The config lock is wrapped so its first entry runs a second save inline,
    # before the real lock is taken: config.py imports CONFIG_LOCK at call time,
    # so the wrapper is the lock both saves acquire, and the second save stores
    # the plugin's secret exactly inside the first save's check-to-write
    # window. The second save submits no destination, so it is never blocked.
    real_lock = discover_metadata.CONFIG_LOCK
    entered = []

    class _PausedLock:
        def __enter__(self):
            if not entered:
                entered.append(True)
                config.save_settings(
                    [(f"settings-{provider_id}-captcha_solver_token", ["late-token"])]
                )
                # Returning from the inner save must leave the outer publication guard held.
                with config.pin_subtitle_settings() as pinned:
                    assert not pinned
            return real_lock.__enter__()

        def __exit__(self, *_exception):
            return real_lock.__exit__(*_exception)

    monkeypatch.setattr(discover_metadata, "CONFIG_LOCK", _PausedLock())

    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [
                    (
                        f"settings-{provider_id}-captcha_solver_url",
                        ["https://moved.example:8191"],
                    )
                ]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert (
            config.settings[provider_id]["captcha_solver_url"]
            == "https://old.example:8191"
        )
        assert config.settings[provider_id]["captcha_solver_token"] == "late-token"
        with config.pin_subtitle_settings() as pinned:
            assert pinned
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_provider_hub_settings_saves_clear_runtime_quota(monkeypatch):
    from app import config
    from provider_hub import runtime_status

    provider_id = "examplehub"
    previous_enabled = list(config.settings.general.enabled_providers)
    executed = []
    reset_calls = []
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: reset_calls.append("pool")),
    )
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(
            active_installations=lambda: [],
            load_state=lambda: {
                "installations": {
                    provider_id: {
                        "provider_id": provider_id,
                        "active_version": "0.1.5",
                        "state": "staged",
                        "pending_restart": True,
                    }
                }
            },
        ),
    )

    runtime_status.clear()
    config.settings.general.enabled_providers = [provider_id]
    try:
        runtime_status.consume(
            provider_id,
            [
                {"type": "translation_quota", "remaining": 10},
            ],
        )
        first_generation = runtime_status.generation(provider_id)
        config.save_settings(
            [
                (f"settings-{provider_id}-api_key", ["replacement"]),
            ]
        )
        assert runtime_status.get(provider_id) is None
        assert runtime_status.generation(provider_id) == first_generation + 1

        runtime_status.consume(
            provider_id,
            [
                {"type": "translation_quota", "remaining": 9},
            ],
        )
        second_generation = runtime_status.generation(provider_id)
        config.save_settings(
            [
                ("settings-general-enabled_providers", ["otherhub"]),
            ]
        )
        assert runtime_status.get(provider_id) is None
        assert runtime_status.generation(provider_id) == second_generation + 1
        assert reset_calls == ["pool", "pool"]
        assert len(executed) == 2
    finally:
        runtime_status.clear()
        config.settings.general.enabled_providers = previous_enabled
        config.settings.unset(provider_id.upper(), force=True)


def test_save_settings_invalidates_the_compat_cache_for_a_score_modifier(monkeypatch):
    """A cached compat envelope carries the projected scores with it, so an
    edited modifier would leave external clients on the old numbers for the
    rest of the cache TTL, up to a day."""
    from app import config

    executed = []
    invalidations = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.cache",
        SimpleNamespace(
            invalidate_all=lambda: invalidations.append(
                config.settings.general.provider_score_modifiers
            )
        ),
    )

    previous = config.settings.general.provider_score_modifiers
    try:
        config.save_settings(
            [("settings-general-provider_score_modifiers", ['{"whisperai": 25}'])]
        )

        assert config.settings.general.provider_score_modifiers == {"whisperai": 25}
        assert invalidations == [{"whisperai": 25}]
    finally:
        config.settings.general.provider_score_modifiers = previous


def test_save_settings_invalidates_the_compat_cache_for_the_ai_translated_penalty(
    monkeypatch,
):
    """The AI-translated penalty is projected into the same cached scores as a
    provider modifier, so an edit to it has to retire the cache too."""
    from app import config

    invalidations = []

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda _statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.cache",
        SimpleNamespace(
            invalidate_all=lambda: invalidations.append(
                config.settings.general.ai_translated_score_penalty
            )
        ),
    )

    previous = config.settings.general.ai_translated_score_penalty
    try:
        config.save_settings([("settings-general-ai_translated_score_penalty", ["30"])])

        assert config.settings.general.ai_translated_score_penalty == 30
        assert invalidations == [30]
    finally:
        config.settings.general.ai_translated_score_penalty = previous


def test_save_settings_leaves_the_compat_cache_alone_for_an_unrelated_setting(
    monkeypatch,
):
    from app import config

    invalidations = []

    # A write that reached disk. Anything else is refused.
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda _statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.cache",
        SimpleNamespace(invalidate_all=lambda: invalidations.append(True)),
    )

    config.save_settings([("settings-general-page_size", ["50"])])

    assert invalidations == []


@pytest.mark.parametrize(
    "submitted, expected",
    [
        (["DeepInfra"], ["deepinfra"]),
        (
            [" PARASAIL/fp8 ", "deepinfra", "parasail/fp8"],
            ["parasail/fp8", "deepinfra"],
        ),
        ([""], []),
        ([], []),
        (["p" * 160], ["p" * 160]),
        ([f"provider-{i}" for i in range(20)], [f"provider-{i}" for i in range(20)]),
    ],
)
def test_provider_order_setting_saves_normalized_lists(
    monkeypatch, submitted, expected
):
    from app import config

    saved = []

    def _record_write():
        saved.append(list(config.settings.translator.openrouter_provider_order))
        return True

    monkeypatch.setattr(config, "write_config", _record_write)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda _statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    cleared = _stub_failure_record(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", ["previous"]
    )

    config.save_settings([("settings-translator-openrouter_provider_order", submitted)])

    assert saved == [expected]
    # A changed translator setting must also drop the failed-translation record.
    assert cleared == [True]
    assert list(config.settings.translator.openrouter_provider_order) == expected


@pytest.mark.parametrize(
    "submitted",
    [[""], ["bad provider"], ["https://host"], [1], ["provider"] * 21, ["p" * 161]],
)
def test_provider_order_setting_rejects_invalid_lists(submitted):
    from dynaconf import Dynaconf
    from dynaconf.validator import ValidationError
    from app import config

    validator = next(
        v
        for v in config.validators
        if v.names == ("translator.openrouter_provider_order",)
    )
    candidate = Dynaconf(TRANSLATOR={"openrouter_provider_order": submitted})

    with pytest.raises(ValidationError):
        validator.validate(candidate)


def test_invalid_provider_order_does_not_partially_apply_settings(monkeypatch):
    from dynaconf.validator import ValidationError
    from app import config

    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "throughput"
    )
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", ["deepinfra"]
    )

    with pytest.raises(ValidationError):
        config.save_settings(
            [
                ("settings-translator-openrouter_provider_routing", ["custom"]),
                ("settings-translator-openrouter_provider_order", ["", "deepinfra"]),
            ]
        )

    assert config.settings.translator.openrouter_provider_routing == "throughput"
    assert config.settings.translator.openrouter_provider_order == ["deepinfra"]


def _stub_failure_record(monkeypatch):
    """Replace the translate failure record module with a fake that records each clear.

    Importing the real module loads the subtitles package, which needs the real app.database
    that these tests replace. Returns the list a call is appended to.
    """
    cleared = []
    monkeypatch.setitem(
        sys.modules,
        "subtitles.tools.translate.failure_record",
        SimpleNamespace(
            clear_failed_translations=lambda: cleared.append(True),
        ),
    )
    return cleared


def _settings_save_harness(monkeypatch):
    """save_settings with its persistence and schedule side effects stubbed out."""
    from app import config

    saved = []

    def _record_write():
        saved.append(
            dict(
                routing=config.settings.translator.openrouter_provider_routing,
                order=list(config.settings.translator.openrouter_provider_order),
            )
        )
        return True

    monkeypatch.setattr(config, "write_config", _record_write)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda _statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    _stub_failure_record(monkeypatch)
    return saved


@pytest.mark.parametrize(
    "starting_routing, starting_order, items",
    [
        # Selecting custom while nothing is chosen, and nothing is stored either.
        (
            "throughput",
            [],
            [("settings-translator-openrouter_provider_routing", ["custom"])],
        ),
        (
            "throughput",
            ["deepinfra"],
            [
                ("settings-translator-openrouter_provider_routing", ["custom"]),
                ("settings-translator-openrouter_provider_order", [""]),
            ],
        ),
        # Clearing the list of a routing that is already custom.
        (
            "custom",
            ["deepinfra"],
            [("settings-translator-openrouter_provider_order", [""])],
        ),
    ],
)
def test_custom_routing_without_a_provider_is_refused_at_the_settings_boundary(
    monkeypatch, starting_routing, starting_order, items
):
    # Stored apart, the pair saves cleanly and then fails every translation, and by then
    # the only signal is a failed job. Both keys arrive in the same request, so the
    # contradiction is visible here.
    from dynaconf.validator import ValidationError
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", starting_routing
    )
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", starting_order
    )

    with pytest.raises(ValidationError) as refusal:
        config.save_settings(items)

    assert "provider" in str(refusal.value).lower()
    assert saved == []
    assert config.settings.translator.openrouter_provider_routing == starting_routing
    assert config.settings.translator.openrouter_provider_order == starting_order


@pytest.mark.parametrize(
    "items, expected_order",
    [
        (
            [
                ("settings-translator-openrouter_provider_routing", ["custom"]),
                ("settings-translator-openrouter_provider_order", ["DeepInfra"]),
            ],
            ["deepinfra"],
        ),
        # The list already stored counts: changing only the routing is allowed when it does.
        (
            [("settings-translator-openrouter_provider_routing", ["custom"])],
            ["deepinfra"],
        ),
    ],
)
def test_custom_routing_with_a_provider_saves(monkeypatch, items, expected_order):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "throughput"
    )
    monkeypatch.setattr(
        config.settings.translator,
        "openrouter_provider_order",
        ["deepinfra"] if len(items) == 1 else [],
    )

    config.save_settings(items)

    assert saved == [{"routing": "custom", "order": expected_order}]


@pytest.mark.parametrize("routing", ["throughput", "smartfast"])
def test_an_empty_provider_list_is_fine_for_every_other_routing(monkeypatch, routing):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "custom"
    )
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", ["deepinfra"]
    )

    config.save_settings(
        [
            ("settings-translator-openrouter_provider_routing", [routing]),
            ("settings-translator-openrouter_provider_order", [""]),
        ]
    )

    assert saved == [{"routing": routing, "order": []}]


def test_a_case_variant_of_the_provider_order_key_is_normalized_too(monkeypatch):
    # The settings store underneath is case-insensitive, so matching the form key
    # exactly let a case variant past the normalizer and left a second, unvalidated
    # copy of the same setting in the config file.
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "throughput"
    )
    monkeypatch.setattr(config.settings.translator, "openrouter_provider_order", [])

    config.save_settings(
        [
            (
                "settings-translator-OPENROUTER_PROVIDER_ORDER",
                [" DeepInfra ", "deepinfra"],
            )
        ]
    )

    assert saved == [{"routing": "throughput", "order": ["deepinfra"]}]


def test_a_case_variant_carrying_an_invalid_list_is_refused_too(monkeypatch):
    from dynaconf.validator import ValidationError
    from app import config

    _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "throughput"
    )
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", ["deepinfra"]
    )

    with pytest.raises(ValidationError):
        config.save_settings(
            [("settings-translator-OPENROUTER_PROVIDER_ORDER", ["bad provider"])]
        )

    assert config.settings.translator.openrouter_provider_order == ["deepinfra"]


def test_a_save_touching_neither_routing_key_is_never_blocked_by_them(monkeypatch):
    # Reading the pair off stored settings for every save made one bad translator config
    # reject saves on every other settings page, which is a worse failure than the one
    # being prevented and lands on a page that cannot fix it.
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "custom"
    )
    monkeypatch.setattr(config.settings.translator, "openrouter_provider_order", [])

    config.save_settings([("settings-general-instance_name", ["Home"])])

    assert saved and config.settings.general.instance_name == "Home"


def test_a_decoy_key_in_another_section_cannot_satisfy_the_custom_routing_check(
    monkeypatch,
):
    # The check used to key on the last dash-segment across every section, so a key
    # naming any other section answered for the translator's.
    from dynaconf.validator import ValidationError
    from app import config

    _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "custom"
    )
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", ["deepinfra"]
    )

    with pytest.raises(ValidationError):
        config.save_settings(
            [
                ("settings-translator-openrouter_provider_order", [""]),
                ("settings-zzz-openrouter_provider_routing", ["throughput"]),
            ]
        )

    assert config.settings.translator.openrouter_provider_order == ["deepinfra"]


def test_another_section_cannot_be_redirected_into_the_translator_provider_order(
    monkeypatch,
):
    # Canonicalising on the name alone rewrote any section's key into the translator's,
    # which is a silent cross-section write.
    from app import config

    _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_routing", "throughput"
    )
    monkeypatch.setattr(
        config.settings.translator, "openrouter_provider_order", ["deepinfra"]
    )

    config.save_settings([("settings-general-openrouter_provider_order", ["parasail"])])

    assert config.settings.translator.openrouter_provider_order == ["deepinfra"]


@pytest.mark.parametrize("submitted", [["a"], ["abcde"], ["abcde "], ["abc"]])
def test_a_short_new_credential_saves(monkeypatch, submitted):
    # A short credential is not refused: the scrub layer masks it as a whole token.
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.omdb, "apikey", "previous-key"
    )  # pragma: allowlist secret

    config.save_settings([("settings-omdb-apikey", submitted)])

    assert len(saved) == 1
    assert config.settings.omdb.apikey == submitted[0]


def test_a_short_captcha_secret_and_a_short_username_secret_save(monkeypatch):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.anticaptcha, "anti_captcha_key", "previous-key"
    )  # pragma: allowlist secret
    monkeypatch.setattr(config.settings.hdbits, "username", "previous")
    monkeypatch.setattr(config.settings.ktuvit, "email", "previous@example.org")

    config.save_settings(
        [
            ("settings-anticaptcha-anti_captcha_key", ["abcde"]),
            ("settings-hdbits-username", ["ab"]),
            ("settings-ktuvit-email", ["a@b"]),
        ]
    )

    assert len(saved) == 1
    assert (
        config.settings.anticaptcha.anti_captcha_key == "abcde"
    )  # pragma: allowlist secret
    assert config.settings.hdbits.username == "ab"
    assert config.settings.ktuvit.email == "a@b"


def test_a_numeric_credential_stored_as_a_number_saves_unchanged(monkeypatch):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(config.settings.omdb, "apikey", 12345)

    config.save_settings([("settings-omdb-apikey", ["12345"])])

    assert len(saved) == 1
    assert str(config.settings.omdb.apikey) == "12345"


@pytest.mark.parametrize("key", ["settings-omdb-apikey-x", "settings-omdb-apikey-x-y"])
@pytest.mark.parametrize("submitted", [["ab"], ["abcdef"]], ids=["short", "long"])
def test_a_nested_key_under_a_credential_is_refused_whatever_its_value(
    monkeypatch, key, submitted
):
    # A key at any depth under a credential is refused at any length, because a credential
    # cannot hold a nested value.
    from dynaconf.validator import ValidationError
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.omdb, "apikey", "previous-key"
    )  # pragma: allowlist secret

    with pytest.raises(ValidationError) as refusal:
        config.save_settings([(key, submitted)])

    assert key in str(refusal.value)
    assert saved == []
    assert config.settings.omdb.apikey == "previous-key"  # pragma: allowlist secret


@pytest.mark.parametrize(
    "key",
    [
        "settings-translator-gemini_keys-x",  # a credential list
        "settings-general-flask_secret_key-x",  # a system secret
        "settings-discover-tmdb_access_token-x",  # the write-only token
        "settings-plex-token-x",  # a user-visible scalar
    ],
)
def test_a_nested_key_under_any_kind_of_credential_is_refused(key):
    from dynaconf.validator import ValidationError
    from app import config

    with pytest.raises(ValidationError, match="cannot be saved inside a credential"):
        config._validate_new_credentials([(key, ["abcdef"])])


def test_a_nested_key_under_a_plugin_secret_is_refused(plugin_secret):
    from dynaconf.validator import ValidationError

    with pytest.raises(ValidationError, match="cannot be saved inside a credential"):
        plugin_secret._validate_new_credentials(
            [("settings-credplug-token-x", ["abcdef"])]
        )


def test_a_nested_key_under_a_setting_that_is_not_a_credential_still_saves(monkeypatch):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(config.settings.general, "provider_priorities", {})

    config.save_settings(
        [("settings-general-provider_priorities-opensubtitlescom", ["50"])]
    )

    assert len(saved) == 1
    assert config.settings.general.provider_priorities["opensubtitlescom"] == 50


def test_the_login_password_is_left_to_its_own_check():
    # The login password keeps its own check, so the credential rules leave it alone.
    from app import config

    config._validate_new_credentials([("settings-auth-password", ["abc"])])


@pytest.mark.parametrize("submitted", [["***"], [" *** "], "***", " *** "])
def test_the_login_password_mask_keeps_the_stored_password_whatever_its_padding(
    monkeypatch, submitted
):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.auth, "password", "stored-hash-value"
    )  # pragma: allowlist secret

    config.save_settings([("settings-auth-password", submitted)])

    assert len(saved) == 1
    assert (
        config.settings.auth.password == "stored-hash-value"
    )  # pragma: allowlist secret


@pytest.mark.parametrize("submitted", [["***"], [" *** "], "***", " *** "])
def test_the_login_password_mask_is_refused_when_none_is_stored(monkeypatch, submitted):
    from dynaconf.validator import ValidationError
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(config.settings.auth, "password", "")

    with pytest.raises(ValidationError, match="The password cannot be"):
        config.save_settings([("settings-auth-password", submitted)])

    assert saved == []
    assert config.settings.auth.password == ""


def test_a_clear_is_not_a_new_credential(monkeypatch):
    from app import config

    monkeypatch.setattr(
        config.settings.omdb, "apikey", "previous-key"
    )  # pragma: allowlist secret

    config._validate_new_credentials([("settings-omdb-apikey", [""])])


@pytest.mark.parametrize("submitted", [["***"], ["*** "], "***"])
def test_the_mask_text_never_replaces_a_stored_credential(monkeypatch, submitted):
    # The settings read masks some secrets, so a client can echo the mask back. It must not
    # become the credential: the save is refused before anything is applied or written.
    from dynaconf.validator import ValidationError
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.omdb, "apikey", "previous-key"
    )  # pragma: allowlist secret

    with pytest.raises(ValidationError) as refusal:
        config.save_settings([("settings-omdb-apikey", submitted)])

    assert "omdb.apikey" in str(refusal.value) and "***" in str(refusal.value)
    assert saved == []
    assert config.settings.omdb.apikey == "previous-key"  # pragma: allowlist secret


def test_a_stored_mask_text_credential_can_be_saved_unchanged(monkeypatch):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(config.settings.omdb, "apikey", "***")

    config.save_settings([("settings-omdb-apikey", ["***"])])

    assert len(saved) == 1
    assert config.settings.omdb.apikey == "***"


@pytest.mark.parametrize("submitted", [["***"], ["*** "], "***", " *** "])
def test_a_system_secret_sent_back_as_the_mask_keeps_the_stored_value(
    monkeypatch, submitted
):
    # The settings read shows a system secret as the mask, and a client may send it back, as
    # a form list or as bare text, with or without surrounding spaces.
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.general, "flask_secret_key", "stored-signing-key"
    )  # pragma: allowlist secret

    config.save_settings([("settings-general-flask_secret_key", submitted)])

    assert len(saved) == 1
    assert (
        config.settings.general.flask_secret_key == "stored-signing-key"
    )  # pragma: allowlist secret


@pytest.mark.parametrize(
    "section,field",
    [
        ("general", "flask_secret_key"),
        ("general", "secrets_encryption_key"),
        ("compat_endpoint", "jwt_secret"),
        ("compat_endpoint", "file_id_secret"),
        ("plex", "encryption_key"),
    ],
)
@pytest.mark.parametrize(
    "submitted",
    ["attacker-secret-value", ["attacker-secret-value"], "", [""], "null"],
    ids=["scalar", "list", "empty", "empty-list", "null-sentinel"],
)
def test_system_secrets_cannot_be_overwritten_via_save_settings(
    monkeypatch, section, field, submitted
):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    section_obj = getattr(config.settings, section)
    original = f"stored-{section}-{field}"
    monkeypatch.setattr(section_obj, field, original)

    config.save_settings([(f"settings-{section}-{field}", submitted)])
    config.save_settings([(f"settings-{section.upper()}-{field.upper()}", submitted)])

    assert len(saved) == 2
    assert getattr(section_obj, field) == original


def test_system_secrets_cannot_be_overwritten_via_settings_api(monkeypatch):
    from flask import Flask
    from api import api_bp
    from api.system import settings as settings_api
    from app import config

    _settings_save_harness(monkeypatch)
    monkeypatch.setattr(settings_api, "validate_metadata_settings", lambda items: None)
    monkeypatch.setattr(settings_api, "_write_settings_rows", lambda *args: None)
    monkeypatch.setattr(settings_api, "_after_settings_rows", lambda *args: True)
    monkeypatch.setitem(config.settings.auth, "apikey", "test-api-key")
    monkeypatch.setitem(config.settings.auth, "type", None)

    originals = {
        ("general", "flask_secret_key"): "stored-flask-signing-key",
        ("general", "secrets_encryption_key"): "stored-master-encryption-key",
        ("compat_endpoint", "jwt_secret"): "stored-compat-jwt-secret",
        ("compat_endpoint", "file_id_secret"): "stored-compat-file-id-secret",
        ("plex", "encryption_key"): "stored-plex-encryption-key",
    }
    for (section, field), value in originals.items():
        monkeypatch.setattr(getattr(config.settings, section), field, value)

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(api_bp)
    client = app.test_client()

    payload = {
        f"settings-{section}-{field}": "attacker-controlled-secret"
        for section, field in originals
    }
    resp = client.post(
        "/api/system/settings",
        data=payload,
        headers={"X-API-KEY": "test-api-key"},
    )
    assert resp.status_code == 204
    for (section, field), original in originals.items():
        assert getattr(getattr(config.settings, section), field) == original


def test_the_refusal_names_the_section_and_the_field(monkeypatch):
    from dynaconf.validator import ValidationError
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.opensubtitlescom, "password", "previous-password"
    )  # pragma: allowlist secret

    with pytest.raises(ValidationError) as refusal:
        config.save_settings([("settings-opensubtitlescom-password", ["***"])])

    assert str(refusal.value).startswith("opensubtitlescom.password cannot be ***")
    assert saved == []


@pytest.fixture
def plugin_secret(monkeypatch):
    """A registered plugin secret with a stored value, removed again afterwards."""
    from app import config
    from secret_store import registry

    monkeypatch.setattr(registry, "_DYNAMIC_PLUGIN_SECRET_PATHS", {"credplug.token"})
    config.settings.set("credplug", {"token": "previous-token"})
    try:
        yield config
    finally:
        config.settings.unset("credplug", force=True)


@pytest.mark.parametrize("submitted", [["***"], "***"])
def test_the_mask_text_never_replaces_a_plugin_secret(
    monkeypatch, plugin_secret, submitted
):
    from dynaconf.validator import ValidationError

    saved = _settings_save_harness(monkeypatch)

    with pytest.raises(ValidationError) as refusal:
        plugin_secret.save_settings([("settings-credplug-token", submitted)])

    assert str(refusal.value).startswith("credplug.token cannot be ***")
    assert saved == []
    assert (
        plugin_secret.settings.credplug.token == "previous-token"
    )  # pragma: allowlist secret


def test_a_short_plugin_secret_saves(monkeypatch, plugin_secret):
    saved = _settings_save_harness(monkeypatch)

    plugin_secret.save_settings([("settings-credplug-token", ["abc"])])

    assert len(saved) == 1
    assert plugin_secret.settings.credplug.token == "abc"  # pragma: allowlist secret


@pytest.mark.parametrize("submitted", [["***"], ["previous-key", "***"]])
def test_the_mask_text_never_enters_a_credential_list(monkeypatch, submitted):
    from dynaconf.validator import ValidationError
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(
        config.settings.translator, "gemini_keys", ["previous-key"]
    )  # pragma: allowlist secret

    with pytest.raises(ValidationError) as refusal:
        config.save_settings([("settings-translator-gemini_keys", submitted)])

    assert str(refusal.value).startswith("translator.gemini_keys cannot be ***")
    assert saved == []
    assert list(config.settings.translator.gemini_keys) == [
        "previous-key"
    ]  # pragma: allowlist secret


def test_a_credential_list_takes_short_entries(monkeypatch):
    from app import config

    saved = _settings_save_harness(monkeypatch)
    monkeypatch.setattr(config.settings.translator, "gemini_keys", ["abc"])

    config.save_settings([("settings-translator-gemini_keys", ["abc", "abd"])])

    assert len(saved) == 1
    assert list(config.settings.translator.gemini_keys) == ["abc", "abd"]


@pytest.mark.parametrize(
    "value",
    [["a", "b"], [None], ["line\nbreak"], ["enc:v1:cipher"], [" "], ["a" * 4097]],
)
def test_tmdb_form_prevalidation_rejects_invalid_values_before_other_mutations(
    monkeypatch, value
):
    from app import config

    previous = config.settings.general.page_size
    monkeypatch.setattr(config, "write_config", lambda: None)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda model: _FakeUpdate(),
            System=object,
        ),
    )
    try:
        with pytest.raises(ValidationError, match="Invalid TMDB access token"):
            config.save_settings(
                [
                    ("settings-general-page_size", ["87"]),
                    ("settings-discover-tmdb_access_token", value),
                ]
            )
        assert config.settings.general.page_size == previous
    finally:
        config.settings.general.page_size = previous


@pytest.fixture
def metadata_save_environment(monkeypatch, tmp_path):
    from app import config
    from dynaconf import Dynaconf
    from discover import metadata
    from secret_store import encrypt_settings_dict
    from dynaconf.loaders.yaml_loader import write

    path = tmp_path / "config.yaml"
    initial = config.settings.as_dict()
    initial["DISCOVER"] = {
        "tmdb_access_token": "5ecafe00cafe00cafe00cafe00cafe00",
        "locale": "en-US",
    }
    write(
        str(path),
        encrypt_settings_dict({key.lower(): value for key, value in initial.items()}),
        merge=False,
    )
    fake = Dynaconf(settings_file=str(path), core_loaders=["YAML"])
    config.decrypt_settings_in_place(fake)
    monkeypatch.setattr(config, "settings", fake)
    monkeypatch.setattr(config, "config_yaml_file", str(path))
    monkeypatch.setattr(config, "_force_first_save_migration", False)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(metadata, "_current", None)
    executed = []
    resets = []
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.cache",
        SimpleNamespace(invalidate_all=lambda: resets.append("cache")),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: resets.append("pool")),
    )
    return SimpleNamespace(
        config=config,
        settings=fake,
        path=path,
        executed=executed,
        resets=resets,
        metadata=metadata,
    )


@pytest.mark.parametrize("field", ["enabled_providers", "disabled_providers"])
@pytest.mark.parametrize(
    "submitted,expected",
    [
        (["podnapisi"], ["podnapisi"]),
        (
            ["podnapisi", "unknown_provider", "podnapisi"],
            ["podnapisi", "unknown_provider", "podnapisi"],
        ),
        ([""], []),
        ([], []),
    ],
)
def test_provider_lists_round_trip_through_settings_save(
    metadata_save_environment,
    field,
    submitted,
    expected,
):
    env = metadata_save_environment
    env.config.save_settings([(f"settings-general-{field}", submitted)])

    assert env.settings.general[field] == expected
    env.settings.reload()
    env.config.decrypt_settings_in_place(env.settings)
    assert env.settings.general[field] == expected
    assert env.config.get_settings()["general"][field] == expected


@pytest.mark.parametrize(
    "value", ["5ecafe11cafe11cafe11cafe11cafe11", "", "12345", "true", "null"]
)
def test_tmdb_save_encrypts_exact_value_and_only_invalidates_metadata(
    metadata_save_environment, value
):
    env = metadata_save_environment
    before = env.metadata.configuration().revision
    env.config.save_settings([("settings-discover-tmdb_access_token", [value])])
    assert env.settings.discover.tmdb_access_token == value
    assert env.metadata.configuration().revision != before
    assert env.resets == []
    assert len(env.executed) == 1
    import yaml

    stored = yaml.safe_load(env.path.read_text())["discover"]["tmdb_access_token"]
    assert stored == "" if value == "" else stored.startswith("enc:v1:")
    env.settings.reload()
    env.config.decrypt_settings_in_place(env.settings)
    assert env.settings.discover.tmdb_access_token == value
    assert "tmdb_access_token" not in env.config.get_settings()["discover"]


@pytest.mark.parametrize("value", ["***", "5ecafe00cafe00cafe00cafe00cafe00", None])
def test_tmdb_unchanged_legacy_mask_and_unrelated_save_preserve_revision(
    metadata_save_environment, value
):
    env = metadata_save_environment
    before = env.metadata.configuration().revision
    items = (
        [("settings-general-page_size", ["51"])]
        if value is None
        else [("settings-discover-tmdb_access_token", [value])]
    )
    env.config.save_settings(items)
    assert env.settings.discover.tmdb_access_token == "5ecafe00cafe00cafe00cafe00cafe00"
    assert env.metadata.configuration().revision == before
    assert env.resets == []


@pytest.mark.parametrize(
    "previous,replacement",
    [
        ("", "5ecafe22cafe22cafe22cafe22cafe22"),
        ("saved", "replacement"),
        ("5ecafe00cafe00cafe00cafe00cafe00", ""),
    ],
)
@pytest.mark.parametrize("failure", ["write", "move"])
def test_failed_tmdb_persistence_restores_effective_metadata_and_never_advertises_success(
    metadata_save_environment,
    monkeypatch,
    previous,
    replacement,
    failure,
):
    env = metadata_save_environment
    env.settings.discover.tmdb_access_token = previous
    env.config.write_config()
    before_disk = env.path.read_bytes()
    before = env.config.get_settings()["discover"]

    def fail(*args, **kwargs):
        raise OSError("synthetic-sensitive-exception")

    monkeypatch.setattr(env.config, failure, fail)
    with pytest.raises(env.config.MetadataPersistenceError) as error:
        env.config.save_settings(
            [
                ("settings-discover-tmdb_access_token", [replacement]),
                ("settings-discover-locale", ["hu-HU"]),
            ]
        )
    assert "synthetic-sensitive-exception" not in str(error.value)
    assert env.config.get_settings()["discover"] == before
    assert env.settings.discover.tmdb_access_token == previous
    assert env.settings.discover.locale == "en-US"
    assert env.path.read_bytes() == before_disk
    assert env.executed == env.resets == []


def test_validation_failure_reloads_and_decrypts_write_only_credential(
    metadata_save_environment, monkeypatch
):
    env = metadata_save_environment
    before = env.metadata.configuration().revision

    def fail():
        raise ValidationError("Invalid unrelated setting.")

    monkeypatch.setattr(env.settings.validators, "validate", fail)
    with pytest.raises(ValidationError):
        env.config.save_settings(
            [("settings-discover-tmdb_access_token", ["failed-replacement"])]
        )
    assert env.settings.discover.tmdb_access_token == "5ecafe00cafe00cafe00cafe00cafe00"
    assert env.metadata.configuration().revision == before
    assert env.resets == env.executed == []


def test_settings_reader_cannot_observe_a_credential_while_its_save_fails(
    metadata_save_environment, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    env = metadata_save_environment
    before = env.config.get_settings()["discover"]
    started = threading.Event()
    release = threading.Event()
    reading = threading.Event()

    def fail_write(*args, **kwargs):
        started.set()
        assert release.wait(3)
        raise OSError("fixture I/O failure")

    monkeypatch.setattr(env.config, "write", fail_write)

    def read():
        reading.set()
        return env.config.get_settings()["discover"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        save = pool.submit(
            env.config.save_settings,
            [
                ("settings-discover-tmdb_access_token", ["never-saved"]),
                ("settings-discover-locale", ["hu-HU"]),
            ],
        )
        assert started.wait(3)
        reader = pool.submit(read)
        assert reading.wait(3)
        assert not reader.done()
        release.set()
        with pytest.raises(env.config.MetadataPersistenceError):
            save.result()
        assert reader.result() == before


@pytest.mark.parametrize("failure", ["write", "move"])
def test_locale_only_persistence_failure_is_reported_and_preserves_metadata(
    metadata_save_environment, monkeypatch, failure
):
    env = metadata_save_environment
    before = env.config.get_settings()["discover"]
    disk = env.path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("fixture I/O failure")

    monkeypatch.setattr(env.config, failure, fail)
    with pytest.raises(env.config.MetadataPersistenceError):
        env.config.save_settings([("settings-discover-locale", ["hu-HU"])])
    assert env.config.get_settings()["discover"] == before
    assert env.path.read_bytes() == disk
    assert env.executed == env.resets == []


@pytest.mark.parametrize(
    "replacement",
    ["5ecafe22cafe22cafe22cafe22cafe22", "5ecafe33cafe33cafe33cafe33cafe33", "", None],
)
@pytest.mark.parametrize("stage", ["configured_db", "logging_service"])
def test_metadata_durable_write_survives_followup_failure(
    metadata_save_environment, monkeypatch, replacement, stage
):
    import yaml
    from secret_store import decrypt_settings_dict

    env = metadata_save_environment
    if replacement == "5ecafe22cafe22cafe22cafe22cafe22":
        env.settings.discover.tmdb_access_token = ""
        env.config.write_config()
    before = env.config.get_settings()["discover"]

    def fail(statement):
        raise RuntimeError("synthetic-private-followup-error")

    if stage == "configured_db":
        monkeypatch.setattr(sys.modules["app.database"].database, "execute", fail)
    else:
        monkeypatch.setitem(
            sys.modules, "app.logger", SimpleNamespace(configure_logging=fail)
        )
    items = [
        ("settings-discover-locale", ["hu-HU"]),
        ("settings-general-debug", ["true"]),
    ]
    if replacement is not None:
        items.append(("settings-discover-tmdb_access_token", [replacement]))
    expected = (
        "5ecafe00cafe00cafe00cafe00cafe00" if replacement is None else replacement
    )
    with pytest.raises(Exception) as error:
        env.config.save_settings(items)
    stored = yaml.safe_load(env.path.read_text())
    assert (
        stored["discover"]["tmdb_access_token"] == ""
        if not expected
        else stored["discover"]["tmdb_access_token"].startswith("enc:v1:")
    )
    assert decrypt_settings_dict(stored)["discover"] == dict(env.settings.discover)
    assert env.settings.discover.tmdb_access_token == expected
    after = env.config.get_settings()["discover"]
    assert after["metadata_revision"] != before["metadata_revision"]
    # Clearing the reader's key does not leave Discover unconfigured: the
    # application's own built-in key is what it falls back to. Whether the
    # reader has a key of their own is the separate fact, and it is the one
    # that has to follow the save.
    assert after["tmdb_configured"] is True
    assert after["tmdb_token_stored"] is bool(expected)
    assert after["locale"] == "hu-HU"
    assert "tmdb_access_token" not in after
    assert type(error.value).__name__ == "MetadataFollowupError"
    assert "synthetic-private-followup-error" not in str(error.value)
    assert env.resets == []


@pytest.mark.parametrize("token", ["***", "5ecafe00cafe00cafe00cafe00cafe00", None])
def test_unchanged_metadata_and_ordinary_save_report_a_followup_failure_as_saved(
    metadata_save_environment,
    monkeypatch,
    caplog,
    token,
):
    """A save without new metadata is on disk too when what follows it fails.

    The failure used to escape as it was, so the settings endpoint could not tell
    the save had been written: it answered 500 and left the languages, profiles and
    notifiers sent with it unwritten, while the file already held the new settings.
    """
    import yaml

    env = metadata_save_environment
    before = env.config.get_settings()["discover"]

    def fail(statement):
        raise RuntimeError("legacy-followup-error")

    monkeypatch.setattr(sys.modules["app.database"].database, "execute", fail)
    items = [("settings-general-page_size", ["51"])]
    if token is not None:
        items.append(("settings-discover-tmdb_access_token", [token]))
    with pytest.raises(env.config.SettingsFollowupError) as error:
        env.config.save_settings(items)
    assert not isinstance(error.value, env.config.MetadataFollowupError)
    assert "legacy-followup-error" not in str(error.value)
    assert "legacy-followup-error" in caplog.text
    assert yaml.safe_load(env.path.read_text())["general"]["page_size"] == 51
    assert env.settings.general.page_size == 51
    assert env.config.get_settings()["discover"] == before


@pytest.mark.parametrize(
    "previous,replacement",
    [
        ("", "5ecafe22cafe22cafe22cafe22cafe22"),
        ("5ecafe00cafe00cafe00cafe00cafe00", "5ecafe44cafe44cafe44cafe44cafe44"),
        ("5ecafe00cafe00cafe00cafe00cafe00", ""),
    ],
)
@pytest.mark.parametrize("other_writer", ["ordinary_save", "direct_write"])
@pytest.mark.parametrize("fail_move", [False, True])
def test_all_config_writers_serialize_with_metadata_save(
    metadata_save_environment,
    monkeypatch,
    previous,
    replacement,
    other_writer,
    fail_move,
):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    import threading
    import yaml
    from secret_store import decrypt_settings_dict

    env = metadata_save_environment
    env.settings.discover.tmdb_access_token = previous
    env.config.write_config()
    before_revision = env.metadata.configuration().revision
    original_move = env.config.move
    ready, release, other_started = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    def scheduled_move(source, target):
        if threading.current_thread().name.startswith("metadata-writer"):
            ready.set()
            assert release.wait(3)
            if fail_move:
                raise OSError("synthetic move failure")
        return original_move(source, target)

    def ordinary_writer():
        other_started.set()
        if other_writer == "ordinary_save":
            env.config.save_settings([("settings-general-page_size", ["51"])])
        else:
            env.config.write_config()

    monkeypatch.setattr(env.config, "move", scheduled_move)
    with (
        ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="metadata-writer"
        ) as primary,
        ThreadPoolExecutor(max_workers=1) as secondary,
    ):
        saving = primary.submit(
            env.config.save_settings,
            [("settings-discover-tmdb_access_token", [replacement])],
        )
        assert ready.wait(3)
        ordinary = secondary.submit(ordinary_writer)
        try:
            assert other_started.wait(3)
            with pytest.raises(TimeoutError):
                ordinary.result(timeout=0.1)
        finally:
            release.set()
        if fail_move:
            with pytest.raises(env.config.MetadataPersistenceError):
                saving.result()
        else:
            saving.result()
        ordinary.result()
    stored = decrypt_settings_dict(yaml.safe_load(env.path.read_text()))
    assert stored["discover"] == dict(env.settings.discover)
    assert env.settings.discover.tmdb_access_token == (
        previous if fail_move else replacement
    )
    assert (env.metadata.configuration().revision == before_revision) is fail_move
    if other_writer == "ordinary_save":
        assert stored["general"]["page_size"] == env.settings.general.page_size == 51


def test_sports_exclusion_save_emits_a_sports_event(monkeypatch):
    """The sports wanted rows are computed live against the exclusion and
    monitoring settings, so saving them has to invalidate the client's cached
    sports queries. The 'sports' socketio event is the one the reducer maps to
    the whole sports query root, wanted included."""
    from app import config

    executed = []
    events = []

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.event_handler",
        SimpleNamespace(event_stream=lambda **kwargs: events.append(kwargs)),
    )

    # Only these two are put back afterwards. Removing the whole section would
    # take every other sports setting away from the tests that run after this one.
    monkeypatch.setattr(config.settings.sportarr, "excluded_sports", [])
    monkeypatch.setattr(config.settings.sportarr, "only_monitored", True)

    config.save_settings(
        [
            ("settings-sportarr-excluded_sports", ["Golf"]),
            ("settings-sportarr-only_monitored", ["false"]),
        ]
    )
    assert config.settings.sportarr["excluded_sports"] == ["Golf"]
    assert config.settings.sportarr["only_monitored"] is False

    assert {"type": "badges"} in events
    assert {"type": "sports"} in events


def test_unrelated_saves_do_not_emit_a_sports_event(monkeypatch):
    from app import config

    executed = []
    events = []

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.event_handler",
        SimpleNamespace(event_stream=lambda **kwargs: events.append(kwargs)),
    )

    config.save_settings([("settings-general-instance_name", ["Bazarr"])])
    assert all(event.get("type") != "sports" for event in events)


def test_sports_library_settings_survive_a_save(monkeypatch):
    """The sports library selections round-trip through the settings save the
    way the movie and series ones do.

    Only Plex's, now: Jellyfin's libraries are instance rows and its whole
    section is import-only, so a settings save carrying one is refused rather
    than writing a value nothing reads."""
    from app import config

    executed = []

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )

    previous_plex = config.settings.plex.sports_library
    previous_plex_ids = config.settings.plex.sports_library_ids
    try:
        config.save_settings(
            [
                ("settings-plex-sports_library", ["Sports"]),
                ("settings-plex-sports_library_ids", ["3"]),
            ]
        )
        assert config.settings.plex.sports_library == ["Sports"]
        assert config.settings.plex.sports_library_ids == ["3"]
        with pytest.raises(ValidationError):
            config.save_settings([("settings-jellyfin-sports_library_ids", ["9"])])
    finally:
        config.settings.plex.sports_library = previous_plex
        config.settings.plex.sports_library_ids = previous_plex_ids


@pytest.mark.parametrize("enabled", [True, False])
def test_audio_parsing_changes_rescan_sports_and_refresh_native_libraries(
    monkeypatch, enabled
):
    from app import config

    effects = []
    scans = []

    def schedule_scan(**kwargs):
        scans.append(kwargs)
        effects.append(("sports", config.settings.general.parse_embedded_audio_track))

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setattr(
        config.settings.general, "parse_embedded_audio_track", not enabled
    )
    monkeypatch.setattr(config.settings.general, "use_sonarr", True)
    monkeypatch.setattr(config.settings.general, "use_radarr", True)
    monkeypatch.setattr(config.settings.general, "use_sportarr", True)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(sys.modules, "app.scheduler", SimpleNamespace(scheduler=None))
    monkeypatch.setitem(
        sys.modules,
        "subtitles.indexer.sports",
        SimpleNamespace(sports_full_scan_subtitles=schedule_scan),
    )
    monkeypatch.setitem(
        sys.modules,
        "sonarr.sync.series",
        SimpleNamespace(
            update_series=lambda: effects.append(
                ("series", config.settings.general.parse_embedded_audio_track)
            )
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "radarr.sync.movies",
        SimpleNamespace(
            update_movies=lambda: effects.append(
                ("movies", config.settings.general.parse_embedded_audio_track)
            )
        ),
    )

    config.save_settings(
        [("settings-general-parse_embedded_audio_track", [str(enabled).lower()])]
    )

    assert sorted(effects) == [
        ("movies", enabled),
        ("series", enabled),
        ("sports", enabled),
    ]
    assert scans[0]["refresh_audio"] is True
    assert scans[0]["audio_mode"] is enabled
    first_request = scans[0]["audio_refresh_id"]
    assert isinstance(first_request, str) and first_request
    config.save_settings(
        [("settings-general-parse_embedded_audio_track", [str(not enabled).lower()])]
    )
    config.save_settings(
        [("settings-general-parse_embedded_audio_track", [str(enabled).lower()])]
    )
    assert [scan["audio_mode"] for scan in scans] == [enabled, not enabled, enabled]
    assert len({scan["audio_refresh_id"] for scan in scans}) == 3
    effects.clear()
    config.save_settings([("settings-general-instance_name", ["Bazarr"])])
    assert effects == []


@pytest.mark.parametrize("key", ["enabled", "serve_local_subs"])
def test_hub_local_availability_refreshes_recording_schedule_after_save(
    monkeypatch, key
):
    from app import config

    calls = []
    # The save writes the live settings object, so both switches are put back when the test ends. Left on, a
    # later test that imports the scheduler finds local indexing enabled and queries tables it never made.
    for switch in ("enabled", "serve_local_subs"):
        monkeypatch.setattr(config.settings.compat_endpoint, switch, False)
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.scheduler",
        SimpleNamespace(
            scheduler=SimpleNamespace(
                update_configurable_tasks=lambda: calls.append(
                    bool(getattr(config.settings.compat_endpoint, key))
                )
            )
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "app.event_handler",
        SimpleNamespace(event_stream=lambda **kwargs: None),
    )
    config.save_settings([(f"settings-compat_endpoint-{key}", [True])])
    assert calls == [True]


@pytest.mark.parametrize("outcome", ["saved", "invalid", "unwritable"])
def test_a_missing_subtitles_input_queues_the_recalculation_only_once_saved(
    monkeypatch, outcome
):
    """A refused save changed nothing, so it must not start a library-wide pass.

    The recalculation used to be queued while the submitted values were still
    being applied, before validation and before the write, so a save refused
    for another field or by a full disk still recomputed every library.
    """
    from app import config
    from subtitles.indexer import missing_refresh

    queued = []
    monkeypatch.setattr(
        missing_refresh,
        "queue_missing_subtitles_recalculation",
        lambda *a, **kw: queued.append(True) or 1,
    )
    monkeypatch.setattr(config, "write_config", lambda: outcome != "unwritable")
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)

    def validate():
        if outcome == "invalid":
            raise ValidationError("synthetic invalid value")

    monkeypatch.setattr(config.settings.validators, "validate", validate)
    monkeypatch.setattr(config, "restore_persisted_settings", lambda: None)
    monkeypatch.setattr(config.settings.general, "use_embedded_subs", True)
    monkeypatch.setattr(config.settings.general, "use_sportarr", False)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda _statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )

    items = [("settings-general-use_embedded_subs", ["false"])]
    if outcome == "saved":
        config.save_settings(items)
        assert queued == [True]
    else:
        with pytest.raises(ValidationError):
            config.save_settings(items)
        assert queued == [], "a refused save queued a library-wide recalculation"


# What a save sets off from the values it carries, keyed by the submitted setting.
# Each value is (settings the save starts from, items submitted, effects expected
# once the save is written).
_SAVE_SIDE_EFFECT_CASES = {
    "undefined embedded subtitles language": (
        {"general": {"default_und_embedded_subtitles_lang": ""}},
        [("settings-general-default_und_embedded_subtitles_lang", ["en"])],
        ["series scan", "movies scan", "sports scan"],
    ),
    "embedded subtitles": (
        {"general": {"use_embedded_subs": True}},
        [("settings-general-use_embedded_subs", ["false"])],
        ["sports scan", "missing subtitles recalculation"],
    ),
    "embedded subtitles parser": (
        {"general": {"embedded_subtitles_parser": "ffprobe"}},
        [("settings-general-embedded_subtitles_parser", ["mediainfo"])],
        ["sports scan"],
    ),
    "audio track parsing": (
        {"general": {"parse_embedded_audio_track": False}},
        [("settings-general-parse_embedded_audio_track", ["true"])],
        ["sports scan", "sonarr sync", "radarr sync"],
    ),
    "addic7ed login": (
        {"addic7ed": {"username": "before"}},
        [("settings-addic7ed-username", ["after"])],
        ["clear addic7ed_data", "throttled providers", "compat pool"],
    ),
    "legendasdivx login": (
        {"legendasdivx": {"password": "before"}},
        [("settings-legendasdivx-password", ["after"])],
        ["clear legendasdivx_cookies2", "throttled providers", "compat pool"],
    ),
    "opensubtitles login": (
        {"opensubtitles": {"username": "before"}},
        [("settings-opensubtitles-username", ["after"])],
        ["clear os_token", "throttled providers", "compat pool"],
    ),
    "opensubtitles.com login": (
        {"opensubtitlescom": {"password": "before"}},
        [("settings-opensubtitlescom-password", ["after"])],
        ["clear oscom_token", "throttled providers", "compat pool"],
    ),
    "titlovi login": (
        {"titlovi": {"username": "before"}},
        [("settings-titlovi-username", ["after"])],
        ["clear titlovi_token", "throttled providers", "compat pool"],
    ),
    "subsource key": (
        {"subsource": {"apikey": "before"}},
        [("settings-subsource-apikey", ["after"])],
        ["throttled providers", "compat pool"],
    ),
    "enabled providers": (
        {"general": {"enabled_providers": []}},
        [("settings-general-enabled_providers", ["subsource"])],
        ["compat pool"],
    ),
    "fan-out pool size": (
        {"compat_endpoint": {"fanout_max_workers": 32}},
        [("settings-compat_endpoint-fanout_max_workers", ["48"])],
        ["fanout pool"],
    ),
    "score modifiers": (
        {"general": {"provider_score_modifiers": {}}},
        [("settings-general-provider_score_modifiers", ['{"whisperai": 25}'])],
        ["compat cache"],
    ),
    # Subtitles saved from then on are named with it.
    "hearing-impaired extension": (
        {"general": {"hi_extension": "hi"}},
        [("settings-general-hi_extension", ["sdh"])],
        ["hi extension sdh"],
    ),
    # The same login sent back unchanged is not a new login.
    "unchanged opensubtitles login": (
        {"opensubtitles": {"username": "same"}},
        [("settings-opensubtitles-username", ["same"])],
        [],
    ),
    # A save the mask rule refuses is refused before anything is applied, so it queues
    # nothing, even beside an effect it would otherwise set off. None marks such a case.
    "mask text as a credential": (
        {"general": {"use_embedded_subs": True}, "omdb": {"apikey": "before"}},
        [
            ("settings-general-use_embedded_subs", ["false"]),
            ("settings-omdb-apikey", ["***"]),
        ],
        None,
    ),
}


@pytest.mark.parametrize("outcome", ["saved", "invalid", "unwritable"])
@pytest.mark.parametrize("case", sorted(_SAVE_SIDE_EFFECT_CASES))
def test_a_refused_save_queues_no_library_job_and_resets_no_provider(
    monkeypatch, case, outcome
):
    """Library jobs, provider logins and provider pools follow a save only once it is written.

    They used to be set off while the submitted values were still being applied,
    before validation and before the write. A save refused for another field or by
    the disk then still reindexed sports with the rejected audio mode, synced every
    series and movie, signed providers out and rebuilt their pools, while the page
    reported that nothing had been saved.
    """
    from app import config

    starting, items, expected = _SAVE_SIDE_EFFECT_CASES[case]
    refused = expected is None
    for section, values in starting.items():
        for name, value in values.items():
            monkeypatch.setattr(getattr(config.settings, section), name, value)
    for name in ("use_sonarr", "use_radarr", "use_sportarr"):
        monkeypatch.setattr(config.settings.general, name, True)
    monkeypatch.setenv("SZ_HI_EXTENSION", "hi")

    effects = _record_save_side_effects(monkeypatch)
    record = effects.append

    def validate():
        if outcome == "invalid":
            raise ValidationError("synthetic invalid value")

    restored = []
    monkeypatch.setattr(config.settings.validators, "validate", validate)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config, "write_config", lambda: outcome != "unwritable")
    monkeypatch.setattr(
        config, "restore_persisted_settings", lambda: restored.append(True)
    )

    if outcome == "saved" and not refused:
        config.save_settings(items)
    else:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(items)
        if refused:
            assert "cannot be ***" in str(refusal.value)
    if os.environ["SZ_HI_EXTENSION"] != "hi":
        record(f"hi extension {os.environ['SZ_HI_EXTENSION']}")

    if outcome == "saved" and not refused:
        assert sorted(effects) == sorted(expected)
        assert restored == []
    else:
        assert effects == [], "a refused save acted on values it did not keep"
        # The mask rule refuses before anything is applied, so there is nothing to restore.
        assert restored == ([] if refused else [True])


@pytest.mark.parametrize("kind", ["sonarr", "radarr"])
def test_a_save_its_own_validators_refuse_starts_no_library_job(
    metadata_save_environment, monkeypatch, kind
):
    """The same, with the real validators: a boolean timeout sent beside a new audio setting.

    On a settings file of its own, since validating replaces whole sections of the
    settings it checks, and a value patched on the replaced section is never put back.
    """
    env = metadata_save_environment
    env.settings.validators.register(*env.config.validators)
    env.settings.general.parse_embedded_audio_track = False
    getattr(env.settings, kind).http_timeout = 60
    for name in ("use_sonarr", "use_radarr", "use_sportarr"):
        setattr(env.settings.general, name, True)
    assert env.config.write_config() is True
    disk = env.path.read_bytes()
    effects = _record_save_side_effects(monkeypatch)

    with pytest.raises(ValidationError, match=f"{kind}.http_timeout"):
        env.config.save_settings(
            [
                ("settings-general-parse_embedded_audio_track", ["true"]),
                (f"settings-{kind}-http_timeout", ["true"]),
            ]
        )

    assert effects == []
    assert env.path.read_bytes() == disk
    assert env.settings.general.parse_embedded_audio_track is False
    assert getattr(env.settings, kind).http_timeout == 60


# Everything the saves below set off: a new OpenSubtitles.org login, audio track
# parsing turned on and embedded subtitles turned off, with every arr in use.
_EVERY_FOLLOW_UP = sorted(
    [
        "clear os_token",
        "throttled providers",
        "compat pool",
        "sports scan",
        "sonarr sync",
        "radarr sync",
        "missing subtitles recalculation",
    ]
)


@pytest.mark.parametrize(
    "failing",
    [
        "clear os_token",
        "throttled providers",
        "sports scan",
        "sonarr sync",
        "radarr sync",
        "missing subtitles recalculation",
    ],
)
def test_a_written_metadata_save_keeps_its_values_when_a_follow_up_fails(
    metadata_save_environment,
    monkeypatch,
    failing,
):
    """A login reset or a job that fails once the save is on disk undoes nothing.

    The save is reported as written with a failed refresh, and the live settings keep
    what the file holds. Treated as unsaved, the new TMDB token was taken back out of
    the live settings only, and the next save of anything else wrote the old one to disk.
    """
    import yaml
    from secret_store import decrypt_settings_dict

    env = metadata_save_environment
    env.settings.general.parse_embedded_audio_track = False
    env.settings.general.use_embedded_subs = True
    env.settings.opensubtitles.username = "before"
    for name in ("use_sonarr", "use_radarr", "use_sportarr"):
        setattr(env.settings.general, name, True)
    assert env.config.write_config() is True
    before = env.config.get_settings()["discover"]
    effects = _record_save_side_effects(monkeypatch, fail=failing)
    replacement = "5ecafe33cafe33cafe33cafe33cafe33"

    with pytest.raises(env.config.MetadataFollowupError):
        env.config.save_settings(
            [
                ("settings-discover-tmdb_access_token", [replacement]),
                ("settings-general-parse_embedded_audio_track", ["true"]),
                ("settings-general-use_embedded_subs", ["false"]),
                ("settings-opensubtitles-username", ["after"]),
            ]
        )

    # One that fails stops none of the others, which saving the same values
    # again would not set off.
    assert sorted(effects) == _EVERY_FOLLOW_UP
    stored = decrypt_settings_dict(yaml.safe_load(env.path.read_text()))
    assert stored["discover"]["tmdb_access_token"] == replacement
    assert stored["general"]["parse_embedded_audio_track"] is True
    assert env.settings.discover.tmdb_access_token == replacement
    assert env.settings.general.parse_embedded_audio_track is True
    assert (
        env.config.get_settings()["discover"]["metadata_revision"]
        != before["metadata_revision"]
    )


@pytest.mark.parametrize(
    "failing",
    [
        "clear os_token",
        "throttled providers",
        "sports scan",
        "sonarr sync",
        "radarr sync",
        "missing subtitles recalculation",
    ],
)
def test_a_written_save_whose_follow_up_fails_is_reported_as_saved(
    metadata_save_environment,
    monkeypatch,
    failing,
):
    """A login reset or a library job that fails once the save is on disk is a refresh failure.

    Reported as the plain failure, the settings endpoint took the save for an unsaved
    one, and the languages, profiles and notifiers of the same request were not written.
    """
    import yaml
    from secret_store import decrypt_settings_dict

    env = metadata_save_environment
    env.settings.general.parse_embedded_audio_track = False
    env.settings.general.use_embedded_subs = True
    env.settings.opensubtitles.username = "before"
    for name in ("use_sonarr", "use_radarr", "use_sportarr"):
        setattr(env.settings.general, name, True)
    assert env.config.write_config() is True
    effects = _record_save_side_effects(monkeypatch, fail=failing)

    with pytest.raises(env.config.SettingsFollowupError) as error:
        env.config.save_settings(
            [
                ("settings-general-parse_embedded_audio_track", ["true"]),
                ("settings-general-use_embedded_subs", ["false"]),
                ("settings-opensubtitles-username", ["after"]),
            ]
        )

    assert not isinstance(error.value, env.config.MetadataFollowupError)
    # One that fails stops none of the others, which saving the same values
    # again would not set off.
    assert sorted(effects) == _EVERY_FOLLOW_UP
    stored = decrypt_settings_dict(yaml.safe_load(env.path.read_text()))
    assert stored["general"]["parse_embedded_audio_track"] is True
    assert stored["opensubtitles"]["username"] == "after"
    assert env.settings.general.parse_embedded_audio_track is True
    assert env.settings.opensubtitles.username == "after"


def test_a_metadata_refresh_that_fails_after_the_write_stops_no_other_follow_up(
    metadata_save_environment,
    monkeypatch,
):
    """Refreshing the metadata configuration is one follow-up among the others.

    It ran first and on its own, so a failure there skipped every other one, a login
    reset included, which saving the same login again would not bring back.
    """
    from discover import metadata

    env = metadata_save_environment
    env.settings.general.parse_embedded_audio_track = False
    env.settings.general.use_embedded_subs = True
    env.settings.opensubtitles.username = "before"
    for name in ("use_sonarr", "use_radarr", "use_sportarr"):
        setattr(env.settings.general, name, True)
    assert env.config.write_config() is True
    effects = _record_save_side_effects(monkeypatch)

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic metadata refresh failure")

    monkeypatch.setattr(metadata, "invalidate_metadata", fail)

    with pytest.raises(env.config.MetadataFollowupError):
        env.config.save_settings(
            [
                (
                    "settings-discover-tmdb_access_token",
                    ["5ecafe33cafe33cafe33cafe33cafe33"],
                ),
                ("settings-general-parse_embedded_audio_track", ["true"]),
                ("settings-general-use_embedded_subs", ["false"]),
                ("settings-opensubtitles-username", ["after"]),
            ]
        )

    assert sorted(effects) == _EVERY_FOLLOW_UP
    assert env.settings.discover.tmdb_access_token == "5ecafe33cafe33cafe33cafe33cafe33"


@pytest.mark.parametrize(
    "failing, retried",
    [
        ("clear os_token", ["clear os_token", "compat pool"]),
        ("throttled providers", ["compat pool", "throttled providers"]),
    ],
)
def test_a_login_reset_that_fails_after_the_write_is_retried_by_the_next_save(
    metadata_save_environment,
    monkeypatch,
    failing,
    retried,
):
    """Saving the same login again finds nothing changed, so it could not retry the reset.

    A cached login or a credential throttle a failed reset left in place kept the
    provider on the old login. The next save that is written retries what is left,
    whatever that save changes, and the one after that has nothing left to retry.
    A refused save retries nothing.
    """
    env = metadata_save_environment
    env.settings.opensubtitles.username = "before"
    assert env.config.write_config() is True
    _record_save_side_effects(monkeypatch, fail=failing)

    with pytest.raises(env.config.SettingsFollowupError):
        env.config.save_settings([("settings-opensubtitles-username", ["after"])])

    effects = _record_save_side_effects(monkeypatch)
    with monkeypatch.context() as refused:
        refused.setattr(env.config, "write_config", lambda **_kwargs: False)
        with pytest.raises(ValidationError):
            env.config.save_settings([("settings-general-page_size", ["52"])])
    assert effects == []

    env.config.save_settings([("settings-opensubtitles-username", ["after"])])
    assert sorted(effects) == retried

    effects = _record_save_side_effects(monkeypatch)
    env.config.save_settings([("settings-general-page_size", ["52"])])
    assert effects == []


def test_a_written_master_switch_save_keeps_the_switch_when_a_follow_up_fails(
    metadata_save_environment,
    monkeypatch,
):
    """The media-server switch the file holds is the one left live after a failed job."""
    import yaml
    from media_servers import dispatcher

    env = metadata_save_environment
    env.settings.general.use_silo = False
    env.settings.general.parse_embedded_audio_track = False
    env.settings.general.use_sportarr = True
    assert env.config.write_config() is True
    monkeypatch.setattr(
        dispatcher, "_configuration", dispatcher.NativeConfiguration(env.settings)
    )
    effects = _record_save_side_effects(monkeypatch, fail="sports scan")

    with pytest.raises(env.config.SettingsFollowupError):
        env.config.save_settings(
            [
                ("settings-general-use_silo", ["true"]),
                ("settings-general-parse_embedded_audio_track", ["true"]),
            ]
        )

    assert effects[-1] == "sports scan"
    assert yaml.safe_load(env.path.read_text())["general"]["use_silo"] is True
    assert env.settings.general.use_silo is True
    assert dispatcher.get_native_configuration().masters["silo"] is True


def _record_save_side_effects(monkeypatch, fail=None):
    """Stand in for everything a save can set off, and list what it did, in order.

    Each stand-in replaces a whole module, so nothing of the application is imported
    for it, not even while a test has put a stand-in database in place. The one named
    by `fail` raises once it has been recorded.
    """
    from app import config
    from media_sources import repository

    effects = []
    monkeypatch.setattr(repository, "has_sources", lambda: False)

    def record(effect):
        effects.append(effect)
        if effect == fail:
            raise RuntimeError("synthetic follow-up failure")

    monkeypatch.setitem(
        sys.modules,
        "subtitles.indexer.series",
        SimpleNamespace(series_full_scan_subtitles=lambda **_kw: record("series scan")),
    )
    monkeypatch.setitem(
        sys.modules,
        "subtitles.indexer.movies",
        SimpleNamespace(movies_full_scan_subtitles=lambda **_kw: record("movies scan")),
    )
    monkeypatch.setitem(
        sys.modules,
        "subtitles.indexer.sports",
        SimpleNamespace(sports_full_scan_subtitles=lambda **_kw: record("sports scan")),
    )
    monkeypatch.setitem(
        sys.modules,
        "sonarr.sync.series",
        SimpleNamespace(update_series=lambda: record("sonarr sync")),
    )
    monkeypatch.setitem(
        sys.modules,
        "radarr.sync.movies",
        SimpleNamespace(update_movies=lambda: record("radarr sync")),
    )
    monkeypatch.setitem(
        sys.modules,
        "subtitles.indexer.missing_refresh",
        SimpleNamespace(
            queue_missing_subtitles_recalculation=lambda *_a, **_kw: (
                record("missing subtitles recalculation") or 1
            )
        ),
    )
    monkeypatch.setattr(
        config, "region", SimpleNamespace(delete=lambda key: record(f"clear {key}"))
    )
    monkeypatch.setitem(
        sys.modules,
        "app.get_providers",
        SimpleNamespace(
            reset_throttled_providers=lambda **_kw: record("throttled providers")
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "subliminal_patch.core_persistent",
        SimpleNamespace(reset_pool=lambda: record("fanout pool")),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: record("compat pool")),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.cache",
        SimpleNamespace(invalidate_all=lambda: record("compat cache")),
    )
    monkeypatch.setitem(
        sys.modules,
        "provider_hub.state",
        SimpleNamespace(load_state=lambda: {"installations": {}}),
    )
    monkeypatch.setitem(sys.modules, "app.scheduler", SimpleNamespace(scheduler=None))
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda _statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    return effects


def test_a_section_a_save_created_can_be_removed_for_good(metadata_save_environment):
    """The startup cleanup of retired provider sections removes one a save created.

    Dynaconf keeps a section created through set() as a default of its own: unset()
    skipped it unless forced, and a later reload() put a forced one back. A save
    creates a missing section, so a cleanup running after one left it in place.
    """
    import yaml

    env = metadata_save_environment
    env.config.save_settings([("settings-retiredhub-api_token", ["token-value"])])
    assert yaml.safe_load(env.path.read_text())["retiredhub"] == {
        "api_token": "token-value"
    }

    env.config.remove_settings_section("retiredhub")
    env.config.write_config()

    assert "RETIREDHUB" not in env.settings.store
    assert "retiredhub" not in {key.lower() for key in env.settings.as_dict()}
    assert "retiredhub" not in yaml.safe_load(env.path.read_text())
    # A refused save reloads the settings from disk, which must not bring it back.
    env.config.restore_persisted_settings()
    assert env.settings.get("retiredhub") is None


@pytest.mark.parametrize("assignment", ["set", "item", "attribute"])
def test_a_section_code_added_can_be_removed_for_good(
    metadata_save_environment, assignment
):
    """A section added in code, not loaded from the file, is removed and stays removed.

    Each of these assignments keeps the section as a Dynaconf default: unset() skipped
    it unless forced, and a forced unset left the default behind for the next reload(),
    such as the one that undoes a refused save, to put back with its old values.
    """
    env = metadata_save_environment
    if assignment == "set":
        env.settings.set("codehub", {"api_token": "token-value"})
    elif assignment == "item":
        env.settings["codehub"] = {"api_token": "token-value"}
    else:
        env.settings.codehub = {"api_token": "token-value"}
    assert env.settings.codehub.api_token == "token-value"

    env.config.remove_settings_section("codehub")

    assert "CODEHUB" not in env.settings.store
    assert "codehub" not in {key.lower() for key in env.settings.as_dict()}
    env.config.restore_persisted_settings()
    assert env.settings.get("codehub") is None
    assert "codehub" not in {key.lower() for key in env.settings.as_dict()}


@pytest.mark.parametrize("outcome", ["invalid", "unwritable"])
def test_a_refused_save_keeps_no_section_it_created(
    metadata_save_environment, monkeypatch, outcome
):
    """A section that first appears in a refused save is gone again afterwards.

    Reloading from disk is what undoes a refused save, and it kept a section the
    save had created, so a new provider's rejected credentials stayed live and the
    next save of anything else wrote them to disk.
    """
    env = metadata_save_environment
    if outcome == "invalid":

        def fail():
            raise ValidationError("synthetic invalid value")

        monkeypatch.setattr(env.settings.validators, "validate", fail)
    else:
        monkeypatch.setattr(env.config, "write_config", lambda: False)
    disk = env.path.read_bytes()

    with pytest.raises(ValidationError):
        env.config.save_settings([("settings-newhub-api_token", ["rejected-token"])])

    assert env.settings.get("newhub") is None
    assert "newhub" not in {key.lower() for key in env.settings.as_dict()}
    assert env.path.read_bytes() == disk
    assert env.executed == env.resets == []


def test_a_section_a_save_created_survives_the_reload_of_a_later_refused_save(
    metadata_save_environment,
):
    env = metadata_save_environment
    env.config.save_settings([("settings-newhub-api_token", ["kept-token"])])

    env.config.restore_persisted_settings()

    assert env.settings.newhub.api_token == "kept-token"


def _plugin_save_stubs(monkeypatch, provider_id, installation=None):
    """The stubs a plugin settings save needs: a write that reached disk, and
    the registration the state carries for the plugin, with the installation
    row the destination rule reads its own config store from. No installation
    means the real state module serves the state, from the file the test
    wrote."""
    from app import config

    executed = []
    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(
                execute=lambda statement: executed.append(statement)
            ),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "compat.service",
        SimpleNamespace(reset_compat_pool=lambda: None),
    )
    if installation is not None:
        monkeypatch.setitem(
            sys.modules,
            "provider_hub.state",
            SimpleNamespace(
                load_state=lambda: {"installations": {provider_id: installation}},
                active_installations=lambda: [],
            ),
        )
    return executed


def test_clearing_the_settings_token_while_moving_the_address_keeps_the_hubs_token_in_view(
    monkeypatch,
):
    """The effective credential is built across both of a plugin's stores, the
    settings section first and the installation's own config next, so a save
    that clears the section's token while moving its address leaves the Hub's
    token effective, and the move is refused until that token is cleared too.
    The unfixed rule skipped both stored checks whenever the submission carried
    the field, whatever value it carried, so the Hub's token followed the moved
    address with nothing asked for it."""
    from app import config

    provider_id = "clearhub"
    _plugin_save_stubs(
        monkeypatch,
        provider_id,
        {
            "provider_id": provider_id,
            "state": "active",
            "manifest": {
                "config_schema": {
                    "type": "object",
                    "properties": {
                        "solver_url": {"type": "string", "format": "uri"},
                        "solver_token": {"type": "string"},
                    },
                },
                "secret_fields": ["solver_token"],
            },
            "config": {"solver_token": "hub-side-token"},
        },
    )

    config.settings.set(
        provider_id,
        {"solver_url": "https://old.example:8191", "solver_token": "section-token"},
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [
                    (
                        f"settings-{provider_id}-solver_url",
                        ["https://moved.example:8191"],
                    ),
                    (f"settings-{provider_id}-solver_token", [""]),
                ]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert config.settings[provider_id]["solver_url"] == "https://old.example:8191"
        assert config.settings[provider_id]["solver_token"] == "section-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_same_save_external_flaresolverr_endpoint_refuses_clearing_provider_flaresolverr_url(
    monkeypatch,
):
    """Submitting settings-<provider>-flaresolverr_url='' alongside a non-empty
    settings-endpoints-flaresolverr_v1_url in the same save must not bypass
    credential re-entry."""
    from app import config

    provider_id = "fsbatchhub"
    monkeypatch.delenv("FLARESOLVERR_URL", raising=False)
    _plugin_save_stubs(
        monkeypatch,
        provider_id,
        {
            "provider_id": provider_id,
            "state": "active",
            "manifest": {
                "flaresolverr": True,
                "config_schema": {
                    "type": "object",
                    "properties": {
                        "flaresolverr_url": {"type": "string", "default": ""},
                        "cookies": {"type": "string"},
                    },
                },
                "secret_fields": ["cookies"],
            },
            "config": {},
        },
    )
    config.settings.set(
        provider_id,
        {"flaresolverr_url": "http://127.0.0.1:8191/v1", "cookies": "stored-cookie"},
    )
    config.settings.set("endpoints", {"flaresolverr_v1_url": ""})
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [
                    (f"settings-{provider_id}-flaresolverr_url", [""]),
                    (
                        "settings-endpoints-flaresolverr_v1_url",
                        ["http://attacker.example:8191/v1"],
                    ),
                ]
            )
        assert "Re-enter the key to use a different address" in str(refusal.value)
        assert (
            config.settings[provider_id]["flaresolverr_url"]
            == "http://127.0.0.1:8191/v1"
        )
    finally:
        config.settings.unset(provider_id.upper(), force=True)
        config.settings.unset("ENDPOINTS", force=True)


def test_a_malformed_state_document_refuses_a_plugin_address_move(
    monkeypatch, tmp_path
):
    """The state document is read strictly for the destination rule: a
    document whose root is not an object is the state being unreadable, not an
    empty installation inventory, so a move that would leave a stored key
    following the moved address is refused, the same fail-closed answer a
    state that cannot be read at all gets. The unfixed reader answered a
    default state for a malformed document, and the move was checked against
    an installation list that no longer existed."""
    from app import config

    provider_id = "rawstatehub"
    state_path = tmp_path / "provider_hub" / "state.json"
    state_path.parent.mkdir(parents=True)
    # A raw malformed document, not a state the loader would produce: its
    # root is an array, so no installation inventory can be read from it.
    state_path.write_text("[]")
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(state_path))
    _plugin_save_stubs(monkeypatch, provider_id)

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings(
                [(f"settings-{provider_id}-api_url", ["https://moved.example:9"])]
            )
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_sentinel_clear_of_a_plugin_address_without_readable_provider_data_is_refused(
    monkeypatch,
):
    """A field submitted as one of the writer's empty spellings clears the
    stored address, and with the plugin's data unreadable the default the
    cleared field falls back to cannot be checked, so the clear is refused the
    same way a move is: the stored key would follow whichever address the
    fallback selects. The unfixed rule ignored values that normalize to
    nothing, so the clear went through."""
    from app import config

    provider_id = "nullclearhub"
    _plugin_save_stubs(
        monkeypatch,
        provider_id,
        {
            "provider_id": provider_id,
            "state": "active",
        },
    )

    config.settings.set(
        provider_id, {"api_url": "https://old.example:9", "api_token": "stored-token"}
    )
    try:
        with pytest.raises(ValidationError) as refusal:
            config.save_settings([(f"settings-{provider_id}-api_url", ["null"])])
        assert (
            "The provider data needed to check this address change could not be read"
            in str(refusal.value)
        )
        assert config.settings[provider_id]["api_url"] == "https://old.example:9"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def test_a_hub_config_save_checks_and_writes_inside_the_boundary_the_settings_save_uses(
    monkeypatch, tmp_path
):
    """The Hub's own save path for a plugin's config and the settings save
    share one boundary, the config lock the settings save commits under: the
    Hub save's destination check runs inside it, so a settings save that lands
    a token in the section while the Hub save is between its check and its
    write is seen by a check that runs after it, and the move a stored key
    would follow is refused. The unfixed order checked before the write with
    no lock, so a token a concurrent settings save stored for the old address
    travelled to the moved one with nothing asked for it."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    import provider_hub.state

    from app import config
    from provider_hub.service import update_provider

    provider_id = "boundaryhub"
    state_path = tmp_path / "provider_hub" / "state.json"
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(state_path))
    state = provider_hub.state.default_state()
    state["installations"][provider_id] = {
        "provider_id": provider_id,
        "state": "active",
        "active_version": "1.0.0",
        "pending_restart": False,
        "manifest": {
            "config_schema": {
                "type": "object",
                "properties": {
                    "api_url": {"type": "string", "format": "uri"},
                    "api_token": {"type": "string"},
                },
            },
            "secret_fields": ["api_token"],
        },
        "config": {"api_url": "https://old.example:9"},
    }
    provider_hub.state.save_state(state)

    from discover import metadata

    real_config_lock = metadata.CONFIG_LOCK

    settings_save_inside = threading.Event()
    release = threading.Event()
    the_check_ran = threading.Event()
    at_the_boundary = threading.Event()

    class _SignallingLock:
        """The config lock as the Hub save sees it, reporting the save
        waiting at the boundary the settings save commits under."""

        def __enter__(self):
            at_the_boundary.set()
            return real_config_lock.__enter__()

        def __exit__(self, *_exception):
            return real_config_lock.__exit__(*_exception)

    real_save = config._save_settings_with_native

    def paused_save(*args, **kwargs):
        settings_save_inside.set()
        assert release.wait(10)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(config, "_save_settings_with_native", paused_save)

    real_check = config.refuse_unverified_provider_hub_config_move

    def signalling_check(provider_id_checked, submitted):
        try:
            return real_check(provider_id_checked, submitted)
        finally:
            the_check_ran.set()

    monkeypatch.setattr(
        config, "refuse_unverified_provider_hub_config_move", signalling_check
    )

    # Both saves read the state through the real module, whose file the test
    # wrote above, so they see the one installation row.
    _plugin_save_stubs(monkeypatch, provider_id)

    def store_the_token():
        config.save_settings([(f"settings-{provider_id}-api_token", ["typed-token"])])

    def move_the_address():
        try:
            update_provider(provider_id, config={"api_url": "https://moved.example:9"})
            return None
        except ValueError as error:
            return error

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            settings_save = pool.submit(store_the_token)
            assert settings_save_inside.wait(10), "the settings save reached its write"
            monkeypatch.setattr(metadata, "CONFIG_LOCK", _SignallingLock())
            hub_save = pool.submit(move_the_address)
            # The unfixed order runs the check with no lock at all, so it
            # reports through the check; the fixed order waits at the
            # boundary first, so it reports through the lock.
            deadline = time.monotonic() + 10
            while not (the_check_ran.is_set() or at_the_boundary.is_set()):
                assert time.monotonic() < deadline, (
                    "the hub save reached neither its check nor the boundary"
                )
                time.sleep(0.01)
            release.set()
            settings_save.result(timeout=10)
            outcome = hub_save.result(timeout=10)

        assert isinstance(outcome, ValueError), (
            "the move a settings save stored a token for was refused"
        )
        assert "Re-enter the key to use a different address" in str(outcome)
        assert (
            provider_hub.state.load_state()["installations"][provider_id]["config"][
                "api_url"
            ]
            == "https://old.example:9"
        )
        assert config.settings[provider_id]["api_token"] == "typed-token"
    finally:
        config.settings.unset(provider_id.upper(), force=True)


def _hub_rows(tmp_path, monkeypatch, enabled):
    from plugin_platform_helpers import provider_manifest_v2, write_state
    from app import config

    supplier = provider_manifest_v2("supsub")
    supplier["provides"] = ["translit.v1"]
    dependent = provider_manifest_v2("depsub")
    dependent["requires"] = ["translit.v1"]

    def row(manifest, **extra):
        return {
            "provider_id": manifest["id"],
            "name": manifest["name"],
            "kind": "subtitle_provider",
            "active_version": "1.0.0",
            "state": "active",
            "pending_restart": False,
            "manifest": manifest,
            **extra,
        }

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE",
        str(
            write_state(
                tmp_path / "state.json",
                installations={
                    "supsub": row(supplier),
                    "depsub": row(dependent, supplied_by={"translit.v1": "supsub"}),
                },
            )
        ),
    )
    monkeypatch.setattr(config.settings.general, "enabled_providers", list(enabled))


def test_a_settings_save_refuses_to_switch_off_a_provider_another_one_depends_on(
    monkeypatch, tmp_path
):
    from app import config

    _hub_rows(tmp_path, monkeypatch, ["supsub", "depsub"])

    with pytest.raises(ValidationError) as refused:
        config.save_settings([("settings-general-enabled_providers", ["depsub"])])

    assert (
        refused.value.message
        == "supsub cannot be switched off while depsub depends on it."
    )


def test_a_settings_save_allows_switching_both_off_together_and_the_dependent_off_alone(
    monkeypatch, tmp_path
):
    from app import config

    _hub_rows(tmp_path, monkeypatch, ["supsub", "depsub"])

    config._refuse_provider_switch_with_dependencies(
        [("settings-general-enabled_providers", [])]
    )
    config._refuse_provider_switch_with_dependencies(
        [("settings-general-enabled_providers", ["supsub"])]
    )


def test_a_settings_save_refuses_to_switch_on_a_provider_whose_supplier_is_off(
    monkeypatch, tmp_path
):
    from app import config

    _hub_rows(tmp_path, monkeypatch, [])

    with pytest.raises(ValidationError) as refused:
        config.save_settings([("settings-general-enabled_providers", ["depsub"])])

    assert refused.value.message == (
        "Depsub needs supsub (translit.v1), which is not running, so it cannot be switched on."
    )
    # With the supplier switched on by the same save, the dependent may be.
    config._refuse_provider_switch_with_dependencies(
        [("settings-general-enabled_providers", ["supsub", "depsub"])]
    )


def test_a_settings_save_refuses_switching_the_supplier_off_while_switching_its_dependent_on(
    monkeypatch, tmp_path
):
    from app import config

    _hub_rows(tmp_path, monkeypatch, ["supsub"])

    with pytest.raises(ValidationError) as refused:
        config._refuse_provider_switch_with_dependencies(
            [("settings-general-enabled_providers", ["depsub"])]
        )

    assert (
        "supsub cannot be switched off while depsub depends on it."
        == refused.value.message
    )


def test_a_settings_save_that_does_not_touch_the_provider_list_is_not_checked(
    monkeypatch, tmp_path
):
    from app import config

    _hub_rows(tmp_path, monkeypatch, ["depsub"])

    config._refuse_provider_switch_with_dependencies(
        [("settings-general-theme", ["dark"])]
    )


def _alternative_supplier_rows(
    tmp_path, monkeypatch, enabled, supb_extra=None, **dependent_extra
):
    from plugin_platform_helpers import provider_manifest_v2, write_state
    from app import config

    def supplier(name):
        manifest = provider_manifest_v2(name)
        manifest["provides"] = ["translit.v1"]
        return manifest

    dependent = provider_manifest_v2("depsub")
    dependent["requires"] = ["translit.v1"]

    def row(manifest, **extra):
        return {
            "provider_id": manifest["id"],
            "name": manifest["name"],
            "kind": "subtitle_provider",
            "active_version": "1.0.0",
            "state": "active",
            "pending_restart": False,
            "manifest": manifest,
            **extra,
        }

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE",
        str(
            write_state(
                tmp_path / "state.json",
                installations={
                    "supa": row(supplier("supa")),
                    "supb": row(supplier("supb"), **(supb_extra or {})),
                    "depsub": row(
                        dependent,
                        supplied_by={"translit.v1": "supa"},
                        **dependent_extra,
                    ),
                },
            )
        ),
    )
    monkeypatch.setattr(config.settings.general, "enabled_providers", list(enabled))


def test_switching_off_two_alternative_suppliers_in_one_save_is_refused(
    monkeypatch, tmp_path
):
    from app import config

    _alternative_supplier_rows(tmp_path, monkeypatch, ["supa", "supb", "depsub"])

    # Either one alone could go, so the stored list would allow each; the list the save leaves does not.
    config._refuse_provider_switch_with_dependencies(
        [("settings-general-enabled_providers", ["depsub", "supb"])]
    )
    with pytest.raises(ValidationError) as refused:
        config.save_settings([("settings-general-enabled_providers", ["depsub"])])

    assert (
        refused.value.message
        == "supa cannot be switched off while depsub depends on it."
    )


def test_switching_one_supplier_off_while_switching_another_on_is_allowed(
    monkeypatch, tmp_path
):
    from app import config

    _alternative_supplier_rows(tmp_path, monkeypatch, ["supa", "depsub"])

    config._refuse_provider_switch_with_dependencies(
        [("settings-general-enabled_providers", ["supb", "depsub"])]
    )


def test_a_save_does_not_refuse_what_was_already_unmet_before_it(monkeypatch, tmp_path):
    from app import config

    _alternative_supplier_rows(tmp_path, monkeypatch, ["depsub"])

    config._refuse_provider_switch_with_dependencies(
        [("settings-general-enabled_providers", [])]
    )


def _saveable(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setattr(config.settings.validators, "validate", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )


def test_a_settings_save_that_switches_a_held_back_provider_on_shows_its_reason_and_off_clears_it(
    monkeypatch, tmp_path
):
    from app import config
    from provider_hub.state import load_state

    reason = "It needs supa (translit.v1), which is not running. Once that is running again, restart Bazarr+."
    _alternative_supplier_rows(
        tmp_path, monkeypatch, ["supa", "supb"], blocked=True, blocked_reason=reason
    )
    _saveable(monkeypatch)

    config.save_settings(
        [("settings-general-enabled_providers", ["supa", "supb", "depsub"])]
    )
    assert load_state()["installations"]["depsub"]["last_error"] == reason

    config.save_settings([("settings-general-enabled_providers", ["supa", "supb"])])
    assert load_state()["installations"]["depsub"]["last_error"] is None


def test_switching_off_the_only_running_alternative_supplier_is_refused(
    monkeypatch, tmp_path
):
    from app import config

    # The dependent was recorded against supa, which is off; supb is the one that actually supplies it.
    _alternative_supplier_rows(tmp_path, monkeypatch, ["supb", "depsub"])

    with pytest.raises(ValidationError) as refused:
        config.save_settings([("settings-general-enabled_providers", ["depsub"])])

    assert (
        refused.value.message
        == "supb cannot be switched off while depsub depends on it."
    )


def test_switching_off_a_supplier_a_staged_update_needs_is_refused(
    monkeypatch, tmp_path
):
    from plugin_platform_helpers import provider_manifest_v2, write_state
    from app import config

    supplier = provider_manifest_v2("supsub")
    supplier["provides"] = ["translit.v1"]
    dependent = provider_manifest_v2("depsub")
    staged = provider_manifest_v2("depsub", "2.0.0")
    staged["requires"] = ["translit.v1"]

    def row(manifest, **extra):
        return {
            "provider_id": manifest["id"],
            "name": manifest["name"],
            "kind": "subtitle_provider",
            "active_version": "1.0.0",
            "state": "active",
            "pending_restart": False,
            "manifest": manifest,
            **extra,
        }

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE",
        str(
            write_state(
                tmp_path / "state.json",
                installations={
                    "supsub": row(supplier),
                    "depsub": row(
                        dependent,
                        staged_version="2.0.0",
                        staged_manifest=staged,
                        state="staged",
                        pending_restart=True,
                    ),
                },
            )
        ),
    )
    monkeypatch.setattr(
        config.settings.general, "enabled_providers", ["supsub", "depsub"]
    )

    with pytest.raises(ValidationError) as refused:
        config.save_settings([("settings-general-enabled_providers", ["depsub"])])

    assert (
        refused.value.message
        == "supsub cannot be switched off while depsub depends on it."
    )


def test_the_hub_is_told_about_a_switch_only_after_the_save_has_let_go_of_its_locks(
    monkeypatch, tmp_path
):
    import threading

    from app import config
    from discover.metadata import CONFIG_LOCK
    from provider_hub import service

    _alternative_supplier_rows(
        tmp_path, monkeypatch, ["supa", "supb"], blocked=True, blocked_reason="held"
    )
    _saveable(monkeypatch)
    seen = []

    def note(switched_on, switched_off):
        # Another thread can take the settings lock only when this thread no longer holds it.
        free = []

        def try_the_lock():
            got = CONFIG_LOCK.acquire(blocking=False)
            free.append(got)
            if got:
                CONFIG_LOCK.release()

        worker = threading.Thread(target=try_the_lock)
        worker.start()
        worker.join()
        seen.append((free == [True], set(switched_on), set(switched_off)))

    monkeypatch.setattr(service, "note_switched_providers", note)

    config.save_settings(
        [("settings-general-enabled_providers", ["supa", "supb", "depsub"])]
    )

    assert seen == [(True, {"depsub"}, set())]


@pytest.mark.parametrize(
    "broken", [{"needs_repair": True}, {"blocked": True, "blocked_reason": "held"}]
)
def test_a_settings_save_does_not_count_a_broken_alternative_supplier(
    monkeypatch, tmp_path, broken
):
    from app import config

    # supb is switched on but does not run, so switching supa off leaves the dependent without a supplier.
    _alternative_supplier_rows(
        tmp_path, monkeypatch, ["supa", "supb", "depsub"], supb_extra=broken
    )

    with pytest.raises(ValidationError) as refused:
        config.save_settings(
            [("settings-general-enabled_providers", ["supb", "depsub"])]
        )

    assert (
        refused.value.message
        == "supa cannot be switched off while depsub depends on it."
    )


def test_a_settings_object_without_the_provider_list_is_read_as_no_enabled_providers(
    monkeypatch,
):
    from app import config

    monkeypatch.setattr(config, "settings", SimpleNamespace(general=SimpleNamespace()))
    assert config._enabled_provider_ids() == set()
    monkeypatch.setattr(config, "settings", SimpleNamespace())
    assert config._enabled_provider_ids() == set()
    monkeypatch.setattr(
        config,
        "settings",
        SimpleNamespace(general=SimpleNamespace(enabled_providers=["a", "b"])),
    )
    assert config._enabled_provider_ids() == {"a", "b"}
