# coding=utf-8
"""Manifest v2: the shared envelope, schema-2 providers and non-Python files."""

import pytest

from plugin_platform_helpers import (
    archive_runtime,
    oci_runtime,
    provider_manifest_v1,
    provider_manifest_v2,
    service_manifest,
)


def _parse(manifest):
    from provider_hub.plugin_manifest import parse_plugin_manifest

    return parse_plugin_manifest(manifest)


def test_a_schema_1_provider_lifts_into_the_envelope_with_its_old_meaning():
    plugin = _parse(provider_manifest_v1("legacyhub"))

    assert (plugin.plugin_id, plugin.kind, plugin.kind_api) == (
        "legacyhub",
        "subtitle_provider",
        "bazarr.subtitle_provider.v1",
    )
    assert (plugin.platforms, plugin.artifact, plugin.process) == (
        ("any",),
        "python",
        "worker",
    )
    assert (plugin.requires, plugin.provides, plugin.extends, plugin.permissions) == (
        (),
        (),
        None,
        (),
    )


def test_the_schema_2_envelope_reads_every_field():
    plugin = _parse(
        service_manifest(
            "ai_translator",
            min_host_version="2.8.0-rc.1",
            platforms=["linux-x86_64", "linux-aarch64"],
            runtime={"artifact": "python", "process": "worker"},
            settings={
                "fields": [
                    {"key": "model", "type": "options"},
                    {"key": "api_key", "type": "secret"},
                ]
            },
            settings_version=3,
            requires=["llm.openai.v1", "host.ffmpeg.v1"],
            provides=["ai_translator.backend.v1"],
            permissions=["network", "data_dir"],
        )
    )

    assert plugin.kind_api_major == 1
    assert plugin.min_host_version == "2.8.0-rc.1"
    assert plugin.platforms == ("linux-x86_64", "linux-aarch64")
    assert plugin.settings_version == 3
    assert [field["key"] for field in plugin.settings_fields] == ["model", "api_key"]
    assert plugin.requires == ("llm.openai.v1", "host.ffmpeg.v1")
    assert plugin.permissions == ("data_dir", "network")


def test_extends_names_the_parent_and_its_extension_point():
    plugin = _parse(
        service_manifest(
            "cli_backend",
            extends={"id": "ai_translator", "capability": "ai_translator.backend.v1"},
        )
    )

    assert (plugin.extends.plugin_id, plugin.extends.capability) == (
        "ai_translator",
        "ai_translator.backend.v1",
    )


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"schema_version": 3}, "schema_version must be 1 or 2"),
        ({"id": "Bad Id"}, "id must use lowercase plugin id syntax"),
        ({"provider_id": "other"}, "provider_id, when present, must equal id"),
        ({"kind": "Bad Kind"}, "kind must use lowercase kind syntax"),
        ({"kind_api": "service.v1"}, "kind_api must look like"),
        ({"min_host_version": "v2"}, "must be a semantic version"),
        ({"platforms": ["beos"]}, "unknown platform"),
        ({"platforms": ["any", "linux-x86_64"]}, "lists 'any' together"),
        (
            {"runtime": {"artifact": "oci", "process": "worker"}},
            "not a supported combination",
        ),
        ({"permissions": ["root"]}, "unknown permission"),
        ({"requires": ["flaresolverr"]}, "must look like name.v1"),
        ({"provides": ["host.ffmpeg.v1"]}, "cannot provide a host capability"),
        (
            {"extends": {"id": "exampleservice", "capability": "x.backend.v1"}},
            "cannot extend itself",
        ),
        ({"settings_version": 1}, "settings_version is set but there are no settings"),
        ({"settings": {"fields": []}}, "settings_version must be a positive integer"),
        (
            {
                "settings": {
                    "fields": [
                        {"key": "a", "type": "text"},
                        {"key": "a", "type": "text"},
                    ]
                },
                "settings_version": 1,
            },
            "declared twice",
        ),
        ({"endpoints": "https://openrouter.ai:443"}, "must be a list of strings"),
        (
            {
                "login": {
                    "argv": ["vendor"],
                    "flow": "device_code",
                    "paths": ["token.json"],
                }
            },
            "login needs the interactive_login permission",
        ),
        (
            {
                "login": {
                    "argv": "vendor",
                    "flow": "device_code",
                    "paths": ["token.json"],
                },
                "permissions": ["interactive_login"],
            },
            "login.argv must be a list",
        ),
        (
            {
                "login": {
                    "argv": ["vendor"],
                    "flow": "browser",
                    "paths": ["token.json"],
                },
                "permissions": ["interactive_login"],
            },
            "login.flow must be one of device_code or paste_code",
        ),
        (
            {
                "login": {
                    "argv": ["vendor"],
                    "flow": "device_code",
                    "paths": ["../token.json"],
                },
                "permissions": ["interactive_login"],
            },
            "login.paths entry",
        ),
        (
            {
                "login": {
                    "argv": ["vendor"],
                    "flow": "device_code",
                    "paths": ["token.json"],
                    "timeout": 30,
                },
                "permissions": ["interactive_login"],
            },
            "login names an unknown key: timeout",
        ),
    ],
)
def test_the_envelope_refuses_what_it_cannot_honour(overrides, reason):
    from provider_hub.manifest import ManifestValidationError

    with pytest.raises(ManifestValidationError, match=reason):
        _parse(service_manifest(**overrides))


@pytest.mark.parametrize(
    "fields",
    [archive_runtime("worker"), archive_runtime("daemon"), oci_runtime()],
    ids=["archive worker", "archive daemon", "oci daemon"],
)
def test_a_declared_runtime_pair_is_read_as_declared(fields):
    plugin = _parse(service_manifest(**fields))

    assert (plugin.artifact, plugin.process) == (
        fields["runtime"]["artifact"],
        fields["runtime"]["process"],
    )


@pytest.mark.parametrize("process", ["worker", "daemon"])
def test_an_archive_runtime_must_name_the_platforms_it_is_built_for(process):
    from provider_hub.manifest import ManifestValidationError

    if process == "daemon":
        base = archive_runtime("daemon")
        runtime = {
            **base["runtime"],
            "archives": {
                k: v
                for k, v in base["runtime"]["archives"].items()
                if k in ("linux-x86_64", "linux-aarch64")
            },
        }
        named = _parse(
            service_manifest(
                runtime=runtime,
                platforms=["linux-x86_64", "linux-aarch64"],
                permissions=["binaries"],
            )
        )
    else:
        runtime = {"artifact": "archive", "process": process}
        named = _parse(
            service_manifest(
                runtime=runtime, platforms=["linux-x86_64", "linux-aarch64"]
            )
        )
    assert named.platforms == ("linux-x86_64", "linux-aarch64")
    for platforms in ({}, {"platforms": ["any"]}):
        with pytest.raises(
            ManifestValidationError,
            match="ships a native build per platform, so platforms must name",
        ):
            _parse(service_manifest(runtime=runtime, **platforms))


def test_archive_daemon_validates_binaries_permission_and_archive_pins():
    from provider_hub.manifest import ManifestValidationError

    valid = archive_runtime("daemon")
    parsed = _parse(service_manifest(**valid))
    assert parsed.memory_request == 1073741824
    assert parsed.archive_for("linux-x86_64").entrypoint == "daemon/daemon"
    assert parsed.archive_for("windows-x86_64").format == "zip"
    assert parsed.archive_for("unknown") is None

    with pytest.raises(
        ManifestValidationError, match="permissions must include binaries"
    ):
        _parse(service_manifest(runtime=valid["runtime"], platforms=valid["platforms"]))

    missing_plat = {
        **valid["runtime"],
        "archives": {"linux-x86_64": valid["runtime"]["archives"]["linux-x86_64"]},
    }
    with pytest.raises(ManifestValidationError, match="one asset for each platform"):
        _parse(
            service_manifest(
                runtime=missing_plat,
                platforms=["linux-x86_64", "windows-x86_64"],
                permissions=["binaries"],
            )
        )

    bad_url = {
        "artifact": "archive",
        "process": "daemon",
        "archives": {
            "linux-x86_64": {
                **valid["runtime"]["archives"]["linux-x86_64"],
                "url": "http://example.org/a.tgz",
            }
        },
    }
    with pytest.raises(ManifestValidationError, match="must use https"):
        _parse(
            service_manifest(
                runtime=bad_url, platforms=["linux-x86_64"], permissions=["binaries"]
            )
        )

    bad_entry = {
        "artifact": "archive",
        "process": "daemon",
        "archives": {
            "linux-x86_64": {
                **valid["runtime"]["archives"]["linux-x86_64"],
                "entrypoint": "../evil",
            }
        },
    }
    with pytest.raises(ManifestValidationError, match="relative POSIX path"):
        _parse(
            service_manifest(
                runtime=bad_entry, platforms=["linux-x86_64"], permissions=["binaries"]
            )
        )


def test_an_oci_runtime_must_declare_the_docker_permission():
    from provider_hub.manifest import ManifestValidationError

    runtime = oci_runtime()["runtime"]
    assert _parse(
        service_manifest(runtime=runtime, permissions=["docker", "network"])
    ).permissions == ("docker", "network")
    for permissions in ({}, {"permissions": ["network"]}):
        with pytest.raises(
            ManifestValidationError,
            match="starts a managed container, so permissions must include docker",
        ):
            _parse(service_manifest(runtime=runtime, **permissions))


def test_unknown_top_level_keys_are_kept_and_ignored():
    plugin = _parse(service_manifest(future_field=["vendor", "login"]))

    assert plugin.raw["future_field"] == ["vendor", "login"]


def test_a_schema_2_login_reads_its_argv_flow_and_paths():
    login = {
        "argv": ["vendor", "login"],
        "flow": "device_code",
        "paths": ["auth/token.json"],
    }
    plugin = _parse(service_manifest(login=login, permissions=["interactive_login"]))

    assert plugin.login == login


def test_a_schema_2_provider_validates_and_reads_as_a_provider():
    from provider_hub.manifest import validate_manifest

    validated = validate_manifest(
        provider_manifest_v2("modernhub"), built_in_provider_ids=set()
    )

    assert validated.provider_id == "modernhub"
    assert validated.raw["provider_id"] == "modernhub"
    assert (validated.kind, validated.schema_version) == ("subtitle_provider", 2)


@pytest.mark.parametrize(
    "overrides,reason",
    [
        (
            {"kind": "test_service", "kind_api": "bazarr.test_service.v1"},
            "is a test_service plugin, not a subtitle provider",
        ),
        (
            {"kind_api": "bazarr.subtitle_provider.v9"},
            "unsupported subtitle provider contract",
        ),
        (
            {"settings": {"fields": []}, "settings_version": 1},
            "declares config_schema, not settings",
        ),
    ],
)
def test_a_schema_2_provider_refuses_what_a_provider_cannot_be(overrides, reason):
    from provider_hub.manifest import ManifestValidationError, validate_manifest

    with pytest.raises(ManifestValidationError, match=reason):
        validate_manifest(
            provider_manifest_v2("modernhub", **overrides), built_in_provider_ids=set()
        )


def test_a_schema_2_bundle_may_carry_declared_data_files(tmp_path):
    from provider_hub.bundle import verify_bundle_tree
    from provider_hub.manifest import validate_manifest

    payloads = {
        "provider.py": b"class ExampleProvider: pass\n",
        "data/languages.json": b"{}",
    }
    validated = validate_manifest(
        provider_manifest_v2("modernhub", file_payloads=payloads),
        built_in_provider_ids=set(),
    )
    for relative, content in payloads.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_bytes(content)

    verify_bundle_tree(validated, tmp_path)


def test_undeclared_files_stay_refused_in_either_schema(tmp_path):
    from provider_hub.bundle import BundleValidationError, verify_bundle_tree
    from provider_hub.manifest import validate_manifest

    payloads = {"provider.py": b"class ExampleProvider: pass\n"}
    for manifest in (
        provider_manifest_v1("legacyhub"),
        provider_manifest_v2("modernhub", file_payloads=payloads),
    ):
        root = tmp_path / manifest.get("id", manifest.get("provider_id"))
        root.mkdir()
        (root / "provider.py").write_bytes(payloads["provider.py"])
        (root / "extra.bin").write_bytes(b"\0")
        with pytest.raises(
            BundleValidationError, match="undeclared bundle file|unexpected bundle file"
        ):
            verify_bundle_tree(
                validate_manifest(manifest, built_in_provider_ids=set()), root
            )


def test_schema_1_still_refuses_data_files():
    from provider_hub.manifest import ManifestValidationError, validate_manifest

    payloads = {"provider.py": b"x = 1\n", "data.json": b"{}"}
    with pytest.raises(ManifestValidationError, match="only .py files are allowed"):
        validate_manifest(
            provider_manifest_v1("legacyhub", file_payloads=payloads),
            built_in_provider_ids=set(),
        )


def test_no_bundle_may_declare_the_hosts_manifest_file():
    from provider_hub.manifest import ManifestValidationError, validate_manifest

    payloads = {"provider.py": b"x = 1\n", "provider.json": b"{}"}
    with pytest.raises(ManifestValidationError, match="reserved for the host"):
        validate_manifest(
            provider_manifest_v2("modernhub", file_payloads=payloads),
            built_in_provider_ids=set(),
        )


@pytest.mark.parametrize(
    "origin",
    [
        "api.example.com",
        "ftp://api.example.com:443",
        "https://api.example.com",
        "https://api.example.com:443/path",
        "https://localhost:443",
        "https://API.example.com:443",
        "https://api.example.com:0",
        "https://api.example.com:99999",
    ],
)
def test_endpoints_are_full_origins(origin):
    from provider_hub.manifest import ManifestValidationError

    with pytest.raises(
        ManifestValidationError, match="must be an origin written as scheme://host:port"
    ):
        _parse(service_manifest(endpoints=[origin]))
    assert _parse(
        service_manifest(endpoints=["https://openrouter.ai:443"])
    ).endpoints == ("https://openrouter.ai:443",)


@pytest.mark.parametrize("tags", [["cp3.14"], ["CP314"], ["pp310"]])
def test_python_tags_are_cpython_tags_or_py3(tags):
    from provider_hub.manifest import ManifestValidationError

    with pytest.raises(
        ManifestValidationError, match="must be a tag such as cp314 or py3"
    ):
        _parse(service_manifest(python_tags=tags))
    assert _parse(service_manifest(python_tags=["cp313", "cp314"])).python_tags == (
        "cp313",
        "cp314",
    )


def _multi_backend(**types):
    return service_manifest(
        "multi", settings_version=1, settings={"fields": [], "backend_types": types}
    )


def test_endpoints_are_listed_per_back_end_type():
    from provider_hub.manifest import ManifestValidationError

    plugin = _parse(
        _multi_backend(
            openrouter={
                "endpoints": ["https://openrouter.ai:443"],
                "fields": [{"key": "api_key", "type": "secret"}],
            },
            gemini={
                "endpoints": ["https://generativelanguage.googleapis.com:443"],
                "fields": [{"key": "api_keys", "type": "key_list"}],
            },
            openai_compatible={
                "fields": [{"key": "base_url", "type": "text", "destination": True}]
            },
        )
    )

    assert plugin.backend_endpoints == (
        ("gemini", ("https://generativelanguage.googleapis.com:443",)),
        ("openai_compatible", ()),
        ("openrouter", ("https://openrouter.ai:443",)),
    )
    assert plugin.all_endpoints == (
        "https://generativelanguage.googleapis.com:443",
        "https://openrouter.ai:443",
    )
    assert dict(plugin.backend_fields)["openai_compatible"][0]["destination"] is True
    with pytest.raises(
        ManifestValidationError, match="must be an origin written as scheme://host:port"
    ):
        _parse(_multi_backend(openrouter={"endpoints": ["openrouter.ai"]}))
    with pytest.raises(ManifestValidationError, match="settings.backend_types"):
        _parse(
            service_manifest(
                "multi",
                settings_version=1,
                settings={"fields": [], "backend_types": ["gemini"]},
            )
        )


@pytest.mark.parametrize(
    "key", ["model", "price_input_per_million", "price_output_per_million"]
)
@pytest.mark.parametrize(
    "declaration",
    [
        {"type": "secret"},
        {"type": "text", "secret": True},
        {"type": "text", "destination": True},
        {"type": "options", "destination": True},
    ],
)
def test_a_back_end_cannot_declare_a_host_field_as_a_secret_or_an_address(
    key, declaration
):
    from provider_hub.manifest import ManifestValidationError

    with pytest.raises(
        ManifestValidationError, match="kept by the host as a plain value"
    ):
        _parse(_multi_backend(gemini={"fields": [{"key": key, **declaration}]}))


def test_a_back_end_may_still_label_a_host_field_and_other_keys_may_be_secrets():
    plugin = _parse(
        _multi_backend(
            gemini={
                "fields": [
                    {
                        "key": "model",
                        "type": "options",
                        "label": "Model",
                        "required": True,
                    },
                    {"key": "price_input_per_million", "type": "number", "min": 0},
                    {"key": "api_key", "type": "secret"},
                ]
            }
        )
    )
    assert [item["key"] for item in dict(plugin.backend_fields)["gemini"]] == [
        "model",
        "price_input_per_million",
        "api_key",
    ]
    # The engine's own fields are not the host's: a plugin may call one of them model.
    _parse(
        service_manifest(
            "single",
            settings_version=1,
            settings={"fields": [{"key": "model", "type": "secret"}]},
        )
    )


@pytest.mark.parametrize(
    "kind",
    ["options", "number", "integer", "toggle", "choice", "list", "orderable_list"],
)
def test_the_secret_flag_is_refused_on_a_field_type_the_host_would_draw_as_plain(kind):
    from provider_hub.manifest import ManifestValidationError

    with pytest.raises(ManifestValidationError, match="marked secret"):
        _parse(
            _multi_backend(
                gemini={"fields": [{"key": "thing", "type": kind, "secret": True}]}
            )
        )
    manifest = service_manifest(
        "single",
        settings_version=1,
        settings={"fields": [{"key": "thing", "type": kind, "secret": True}]},
    )
    with pytest.raises(ManifestValidationError, match="marked secret"):
        _parse(manifest)


@pytest.mark.parametrize("kind", ["text", "secret", "key_list"])
def test_the_secret_flag_is_kept_on_the_types_the_host_draws_masked(kind):
    plugin = _parse(
        _multi_backend(
            gemini={"fields": [{"key": "thing", "type": kind, "secret": True}]}
        )
    )
    assert dict(plugin.backend_fields)["gemini"][0]["secret"] is True


def test_a_schema_2_secret_field_is_known_to_the_secret_registry():
    from secret_store.registry import manifest_secret_fields

    manifest = _multi_backend(
        gemini={"fields": [{"key": "api_keys", "type": "key_list", "secret": True}]}
    )
    manifest["settings"]["fields"] = [
        {"key": "token", "type": "secret"},
        {"key": "mode", "type": "choice"},
    ]

    assert manifest_secret_fields(manifest) == {"token", "api_keys"}


def test_a_plugin_of_another_kind_validates_through_the_shared_bundle_checks():
    from provider_hub.manifest import ManifestValidationError, validate_plugin_bundle

    validated = validate_plugin_bundle(service_manifest("exampleservice"))

    assert (validated.provider_id, validated.kind, validated.schema_version) == (
        "exampleservice",
        "test_service",
        2,
    )
    with pytest.raises(ManifestValidationError, match="files must not be empty"):
        validate_plugin_bundle(dict(service_manifest("exampleservice"), files={}))
    with pytest.raises(
        ManifestValidationError, match="source.commit must be an immutable commit SHA"
    ):
        validate_plugin_bundle(
            service_manifest(
                "exampleservice",
                source={
                    "type": "github",
                    "repo": "LavX/bazarr-provider-catalog",
                    "ref": "main",
                    "commit": "main",
                },
            )
        )


# An oci runtime is pinned by the digest of its multi-arch index, never by a tag.


def _oci(**changes):
    runtime = dict(oci_runtime()["runtime"])
    for key, value in changes.items():
        if value is None:
            runtime.pop(key, None)
        else:
            runtime[key] = value
    return service_manifest(runtime=runtime, permissions=["docker"])


def test_an_oci_runtime_reads_its_image_and_index_digest_into_a_pinned_reference():
    plugin = _parse(service_manifest(**oci_runtime()))

    assert plugin.oci_image == "ghcr.io/example/daemon"
    assert plugin.oci_index_digest == "sha256:" + "ab" * 32
    assert plugin.oci_reference == "ghcr.io/example/daemon@sha256:" + "ab" * 32


def test_other_runtimes_carry_no_image_pin():
    plugin = _parse(service_manifest())

    assert (plugin.oci_image, plugin.oci_index_digest, plugin.oci_reference) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/example/daemon",
        "example/daemon",
        "daemon",
        "localhost:5000/team/daemon",
        "registry.example.com/a/b_c.d-e",
    ],
)
def test_an_oci_image_may_be_written_with_or_without_a_registry(image):
    assert _parse(_oci(image=image)).oci_image == image


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"image": None}, "runtime.image must name the image"),
        ({"image": ""}, "runtime.image must name the image"),
        ({"image": 5}, "runtime.image must name the image"),
        ({"image": "ghcr.io/example/daemon:latest"}, "must not name a tag"),
        ({"image": "daemon:1.2.3"}, "must not name a tag"),
        ({"image": "localhost:5000/daemon:latest"}, "must not name a tag"),
        (
            {"image": "ghcr.io/example/daemon@sha256:" + "ab" * 32},
            "must not carry a digest",
        ),
        ({"image": "Example/Daemon"}, "must be an image name"),
        ({"image": "ghcr.io//daemon"}, "must be an image name"),
        ({"image": "x " * 3}, "must be an image name"),
        ({"image": "a/" * 200 + "b"}, "must be an image name"),
        ({"index_digest": None}, "runtime.index_digest is required"),
        ({"index_digest": ""}, "runtime.index_digest is required"),
        ({"index_digest": "latest"}, "must be a sha256 digest"),
        ({"index_digest": "sha256:" + "ab" * 31}, "must be a sha256 digest"),
        ({"index_digest": "sha256:" + "AB" * 32}, "must be a sha256 digest"),
        ({"index_digest": "sha512:" + "ab" * 64}, "must be a sha256 digest"),
        ({"index_digest": "ab" * 32}, "must be a sha256 digest"),
        ({"index_digest": ["sha256:" + "ab" * 32]}, "runtime.index_digest is required"),
        ({"index_digest": "sha256:" + "ab" * 32 + "\n"}, "must be a sha256 digest"),
        ({"image": "ghcr.io/example/daemon\n"}, "must be an image name"),
    ],
)
def test_an_oci_runtime_with_a_missing_malformed_or_tag_only_pin_is_refused_with_the_reason(
    fields, message
):
    from provider_hub.manifest import ManifestValidationError

    with pytest.raises(ManifestValidationError, match=message):
        _parse(_oci(**fields))


def test_an_image_pin_on_a_runtime_that_is_not_oci_is_ignored_like_any_unknown_key():
    plugin = _parse(
        service_manifest(
            runtime={"artifact": "python", "process": "worker", "index_digest": "x"}
        )
    )

    assert plugin.oci_reference is None


def test_media_panel_types_canonical_set_and_validation():
    import hashlib

    from provider_hub.manifest import ManifestValidationError
    from provider_hub.plugin_manifest import MEDIA_PANEL_TYPES, UI_MEDIA_TYPES

    assert MEDIA_PANEL_TYPES == frozenset(
        {"movie", "series", "episode", "source", "sports", "sports_event"}
    )
    assert UI_MEDIA_TYPES == MEDIA_PANEL_TYPES

    html_sha = hashlib.sha256(b"<html></html>").hexdigest()
    py_sha = hashlib.sha256(b"class Ext: pass\n").hexdigest()

    def _ext(media_types: list[str]) -> dict:
        return {
            "schema_version": 2,
            "id": "panel_ext",
            "name": "Panel Ext",
            "version": "1.0.0",
            "kind": "extension",
            "kind_api": "bazarr.extension.v1",
            "platforms": ["any"],
            "python_tags": ["py3"],
            "runtime": {"artifact": "python", "process": "worker"},
            "entry_module": "ext",
            "entry_class": "Ext",
            "files": {"ext.py": py_sha, "ui/index.html": html_sha},
            "ui": {
                "entry": "ui/index.html",
                "media_panel": {"label": "Panel", "media_types": media_types},
            },
        }

    all_types = ["movie", "series", "episode", "source", "sports", "sports_event"]
    parsed = _parse(_ext(all_types))
    assert parsed.ui is not None
    assert parsed.ui["media_panel"]["media_types"] == all_types
    assert parsed.ui["media_panel"]["icon"] == "puzzle"
    for unsupported in ("source_group", "show", ""):
        with pytest.raises(ManifestValidationError, match="unsupported types"):
            _parse(_ext([unsupported]))


def test_ui_pages_widgets_and_media_panel_validation():
    import hashlib

    from provider_hub.manifest import ManifestValidationError
    from provider_hub.plugin_manifest import (
        UI_ICON_ALLOWLIST,
        UI_KEYS,
        UI_MAX_PAGES,
        UI_MAX_WIDGETS,
        UI_SLOT_LABEL_MAX,
        UI_WIDGET_HEIGHT_DEFAULT,
        UI_WIDGET_HEIGHT_MAX,
        UI_WIDGET_HEIGHT_MIN,
        UI_WIDGET_SIZES,
    )

    assert UI_KEYS == frozenset(
        {"entry", "media_panel", "settings_panel", "pages", "widgets"}
    )
    assert (UI_MAX_PAGES, UI_MAX_WIDGETS, UI_SLOT_LABEL_MAX) == (2, 2, 48)
    assert (UI_WIDGET_HEIGHT_MIN, UI_WIDGET_HEIGHT_MAX, UI_WIDGET_HEIGHT_DEFAULT) == (
        160,
        480,
        240,
    )
    assert UI_WIDGET_SIZES == frozenset({"half", "full"})
    assert len(UI_ICON_ALLOWLIST) == 16

    html_sha = hashlib.sha256(b"<html></html>").hexdigest()
    py_sha = hashlib.sha256(b"class Ext: pass\n").hexdigest()
    base_files = {
        "ext.py": py_sha,
        "ui/index.html": html_sha,
        "ui/settings.html": html_sha,
        "ui/page.html": html_sha,
        "ui/widget.html": html_sha,
    }

    def _manifest(ui: dict, files: dict | None = None) -> dict:
        return {
            "schema_version": 2,
            "id": "slot_ext",
            "name": "Slot Ext",
            "version": "1.0.0",
            "kind": "extension",
            "kind_api": "bazarr.extension.v1",
            "platforms": ["any"],
            "python_tags": ["py3"],
            "runtime": {"artifact": "python", "process": "worker"},
            "entry_module": "ext",
            "entry_class": "Ext",
            "files": base_files if files is None else files,
            "ui": ui,
        }

    # settings_panel-only, pages-only, and widgets-only do not require top-level ui.entry when own entry is given.
    sp_only = _parse(_manifest({"settings_panel": {"entry": "ui/settings.html"}}))
    assert sp_only.ui == {
        "settings_panel": {"entry": "ui/settings.html", "full_bleed": False}
    }

    no_root_entry = _parse(
        _manifest(
            {
                "pages": [
                    {"id": "overview", "label": " Overview ", "entry": "ui/page.html"},
                    {
                        "id": "second",
                        "label": "Second",
                        "entry": "ui/page.html",
                        "icon": "chart",
                        "full_bleed": True,
                    },
                ],
                "widgets": [
                    {"id": "overview", "label": "Summary", "entry": "ui/widget.html"},
                    {
                        "id": "wide",
                        "label": "Wide",
                        "entry": "ui/widget.html",
                        "size": "full",
                        "height": 480,
                    },
                ],
            }
        )
    )
    assert no_root_entry.ui is not None
    assert "entry" not in no_root_entry.ui
    assert no_root_entry.ui["pages"][0] == {
        "id": "overview",
        "label": "Overview",
        "entry": "ui/page.html",
        "icon": "puzzle",
        "full_bleed": False,
    }
    assert no_root_entry.ui["widgets"][0] == {
        "id": "overview",
        "label": "Summary",
        "entry": "ui/widget.html",
        "size": "half",
        "height": 240,
    }

    # Omitted per-slot entry inherits ui.entry; media_panel still accepts UI_ICON_RE icons like "sparkles".
    inherited = _parse(
        _manifest(
            {
                "entry": "ui/index.html",
                "media_panel": {
                    "label": "Inspector",
                    "icon": "sparkles",
                    "media_types": ["episode", "sports_event"],
                },
                "pages": [{"id": "main", "label": "Main"}],
                "widgets": [{"id": "kpi", "label": "KPI", "height": 160}],
            }
        )
    )
    assert inherited.ui is not None
    assert inherited.ui["pages"][0]["entry"] == "ui/index.html"
    assert inherited.ui["widgets"][0]["entry"] == "ui/index.html"
    assert inherited.ui["media_panel"]["icon"] == "sparkles"

    invalid_cases = [
        {},
        {"entry": None},
        {"media_panel": {"label": "P", "media_types": ["movie"]}},
        {
            "entry": "ui/index.html",
            "media_panel": {
                "label": "P",
                "media_types": ["movie"],
                "entry": "ui/page.html",
            },
        },
        {
            "entry": "ui/index.html",
            "media_panel": {"label": "P", "media_types": ["movie"], "icon": "BadIcon"},
        },
        {"settings_panel": {"label": "No entry"}},
        {"pages": []},
        {"widgets": []},
        {
            "pages": [
                {"id": f"p{i}", "label": f"P{i}", "entry": "ui/page.html"}
                for i in range(3)
            ]
        },
        {
            "widgets": [
                {"id": f"w{i}", "label": f"W{i}", "entry": "ui/widget.html"}
                for i in range(3)
            ]
        },
        {
            "pages": [
                {"id": "dup", "label": "A", "entry": "ui/page.html"},
                {"id": "dup", "label": "B", "entry": "ui/page.html"},
            ]
        },
        {
            "widgets": [
                {"id": "dup", "label": "A", "entry": "ui/widget.html"},
                {"id": "dup", "label": "B", "entry": "ui/widget.html"},
            ]
        },
        {"pages": [{"id": "Bad", "label": "A", "entry": "ui/page.html"}]},
        {"pages": [{"id": "a" * 33, "label": "A", "entry": "ui/page.html"}]},
        {"pages": [{"id": "ok\n", "label": "A", "entry": "ui/page.html"}]},
        {"pages": [{"id": "constructor", "label": "A", "entry": "ui/page.html"}]},
        {"pages": [{"id": "__proto__", "label": "A", "entry": "ui/page.html"}]},
        {"widgets": [{"id": "prototype", "label": "A", "entry": "ui/widget.html"}]},
        {"pages": [{"id": "p", "label": "   ", "entry": "ui/page.html"}]},
        {"pages": [{"id": "p", "label": "x" * 49, "entry": "ui/page.html"}]},
        {"pages": [{"id": "p", "label": "No entry"}]},
        {"widgets": [{"id": "w", "label": "No entry"}]},
        {"pages": [{"id": "p", "label": "A", "entry": "ui/missing.html"}]},
        {"widgets": [{"id": "w", "label": "A", "entry": "ui/missing.html"}]},
        {"pages": [{"id": "p", "label": "A", "entry": "ui/./page.html"}]},
        {
            "pages": [
                {"id": "p", "label": "A", "entry": "ui/page.html", "icon": "sparkles"}
            ]
        },
        {
            "pages": [
                {"id": "p", "label": "A", "entry": "ui/page.html", "full_bleed": "yes"}
            ]
        },
        {"pages": [{"id": "p", "label": "A", "entry": "ui/page.html", "extra": 1}]},
        {
            "widgets": [
                {"id": "w", "label": "A", "entry": "ui/widget.html", "size": "md"}
            ]
        },
        {
            "widgets": [
                {"id": "w", "label": "A", "entry": "ui/widget.html", "height": 159}
            ]
        },
        {
            "widgets": [
                {"id": "w", "label": "A", "entry": "ui/widget.html", "height": 481}
            ]
        },
        {
            "widgets": [
                {"id": "w", "label": "A", "entry": "ui/widget.html", "height": True}
            ]
        },
        {
            "widgets": [
                {"id": "w", "label": "A", "entry": "ui/widget.html", "height": False}
            ]
        },
        {
            "widgets": [
                {"id": "w", "label": "A", "entry": "ui/widget.html", "height": 240.0}
            ]
        },
        {"widgets": [{"id": "w", "label": "A", "entry": "ui/widget.html", "extra": 1}]},
        {"entry": "ui/index.html", "pages": [{"id": "h", "label": "A", "icon": None}]},
        {"entry": "ui/index.html", "pages": [{"id": "h", "label": "A", "entry": None}]},
        {
            "entry": "ui/index.html",
            "pages": [{"id": "h", "label": "A", "entry": "ui/a/b.HTML"}],
        },
        {
            "entry": "ui/index.html",
            "pages": [{"id": "h", "label": "A", "entry": "ui/a#b.html"}],
        },
        {
            "entry": "ui/index.html",
            "pages": [{"id": "h", "label": "A", "entry": "ui/a?b.html"}],
        },
        {
            "entry": "ui/index.html",
            "pages": [{"id": "h", "label": "A", "entry": "ui/a%20b.html"}],
        },
        {"entry": "ui/index.html", "pages": [{"id": "h", "label": "A\x00B"}]},
        {"entry": "ui/index.html", "pages": [{"id": "h", "label": " " + "a" * 48}]},
        {"entry": "ui/index.html", "media_panel": None},
        {"entry": "ui/..html"},
        {"entry": "ui/.html"},
        {"entry": "ui/...html"},
        None,
    ]
    for bad_ui in invalid_cases:
        with pytest.raises(ManifestValidationError):
            _parse(_manifest(bad_ui))


def test_optional_author_and_link_metadata_fields():
    from provider_hub.manifest import ManifestValidationError

    parsed = _parse(
        service_manifest(
            "meta_plugin",
            author="LavX",
            docs_url="https://lavx.github.io/bazarr/guides/ai-translation.html",
            repository="https://github.com/LavX/ai-subtitle-translator",
            homepage="https://lavx.github.io/bazarr/",
        )
    )
    assert parsed.author == "LavX"
    assert parsed.docs_url == "https://lavx.github.io/bazarr/guides/ai-translation.html"
    assert parsed.repository == "https://github.com/LavX/ai-subtitle-translator"
    assert parsed.homepage == "https://lavx.github.io/bazarr/"

    defaulted = _parse(service_manifest("plain_plugin"))
    assert (
        defaulted.author,
        defaulted.docs_url,
        defaulted.repository,
        defaulted.homepage,
    ) == (None, None, None, None)

    for overrides in (
        {"author": ""},
        {"author": "   "},
        {"author": "x" * 121},
        {"author": "LavX\nInjected"},
        {"author": "\nLavX"},
        {"author": "LavX\u00a0Team"},
        {"author": 42},
        {"docs_url": "javascript:alert(1)"},
        {"docs_url": "ftp://example.com/docs"},
        {"docs_url": "https://user:pass@example.com/docs"},
        {"docs_url": "https://@example.com/docs"},
        {"docs_url": "https://example.com/with space"},
        {"docs_url": "https://example.com/with\u00a0nbsp"},
        {"docs_url": "https://example.com/docs\n"},
        {"docs_url": " https://example.com/docs"},
        {"docs_url": "https://[::1"},
        {"docs_url": "https://example.com:99999/docs"},
        {"docs_url": "https://example.com:abc/docs"},
        {"docs_url": "https://"},
        {"repository": "not-a-url"},
        {"repository": "https://example.com/" + "a" * 2048},
        {"homepage": ["https://example.com"]},
    ):
        with pytest.raises(ManifestValidationError):
            _parse(service_manifest("bad_meta", **overrides))


def test_settings_field_help_url_must_be_http_or_https():
    from provider_hub.manifest import ManifestValidationError

    ok_manifest = service_manifest(
        "field_help_ok",
        settings_version=1,
        settings={
            "fields": [
                {
                    "key": "api_key",
                    "type": "secret",
                    "help_url": "https://example.test/keys",
                },
                {
                    "key": "endpoint",
                    "type": "text",
                    "help_url": "http://example.test/docs",
                },
            ],
        },
    )
    parsed = _parse(ok_manifest)
    assert [f["help_url"] for f in parsed.settings_fields] == [
        "https://example.test/keys",
        "http://example.test/docs",
    ]

    for bad_url in (
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "mailto:help@example.test",
        "https://user:pass@example.test/keys",
        "not-a-url",
        "",
        123,
    ):
        bad_manifest = service_manifest(
            "field_help_bad",
            settings_version=1,
            settings={
                "fields": [
                    {
                        "key": "api_key",
                        "type": "secret",
                        "help_url": bad_url,
                    }
                ],
            },
        )
        with pytest.raises(ManifestValidationError, match="help_url"):
            _parse(bad_manifest)
