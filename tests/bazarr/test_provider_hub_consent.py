# coding=utf-8
"""The consent summary an install or update shows, its digest, and the refusal of a request that no longer matches."""

import pytest
from flask import Flask

from plugin_platform_helpers import (
    provider_manifest_v1,
    provider_manifest_v2,
    service_manifest,
    verified_official_source,
    write_state,
)

API_KEY = "plugin-consent-test-key"  # pragma: allowlist secret
KEYED = {"X-API-KEY": API_KEY}
PARENT_CAPABILITY = "demo_parent.backend.v1"
SANDBOX = {"workers_sandboxed": True, "network": "enforced", "filesystem": "declared"}


def _plugin(plugin_id, version="1.0.0", **fields):
    return service_manifest(plugin_id, version, **fields)


def _entry(manifest, source="official"):
    return {
        "source": source,
        "source_name": source,
        "provider_id": manifest.get("id") or manifest["provider_id"],
        "name": manifest["name"],
        "version": manifest["version"],
        "trusted": source in ("official", "official_plugins"),
        "manifest": manifest,
        "catalog_list": "plugins" if manifest["schema_version"] == 2 else "providers",
    }


def _installed(manifest, **fields):
    provider_id = manifest.get("id") or manifest["provider_id"]
    row = {
        "provider_id": provider_id,
        "kind": manifest.get("kind", "subtitle_provider"),
        "name": manifest["name"],
        "active_version": manifest["version"],
        "state": "active",
        "pending_restart": False,
        "source_id": "official",
        "source_bound": True,
        "manifest": manifest,
    }
    row.update(fields)
    return {provider_id: row}


@pytest.fixture(autouse=True)
def sandbox(monkeypatch):
    monkeypatch.setattr("provider_hub.consent.sandbox_status", lambda: dict(SANDBOX))


@pytest.fixture
def world(tmp_path, monkeypatch, service_kind):
    def build(manifests, installations=None, sources=None, source="official"):
        entries = {}
        for manifest in manifests:
            entry = _entry(manifest, source=source)
            entries[
                f"{source}:{entry['catalog_list']}:{entry['provider_id']}:{entry['version']}"
            ] = entry
        default_source = (
            verified_official_source(
                id="official_plugins",
                name="Official Bazarr Plugin Catalog",
                url="https://github.com/LavX/bazarr-plugin-catalog/blob/main/catalog.json",
                last_checked_at="2026-01-01T00:00:00Z",
            )
            if source == "official_plugins"
            else verified_official_source(last_checked_at="2026-01-01T00:00:00Z")
        )
        monkeypatch.setenv(
            "BAZARR_PROVIDER_HUB_STATE",
            str(
                write_state(
                    tmp_path / "state.json",
                    catalog_sources=sources or {source: default_source},
                    catalog_entries=entries,
                    installations=installations or {},
                )
            ),
        )

    return build


def _summary(plugin_id="addon", version="1.0.0"):
    from provider_hub.service import install_consent

    return install_consent("official", plugin_id, version, catalog_list="plugins")


def _pair():
    parent = _plugin(
        "parent",
        provides=[PARENT_CAPABILITY],
        permissions=["network"],
        endpoints=["https://api.example.org:443"],
    )
    addon = _plugin(
        "addon",
        extends={"id": "parent", "capability": PARENT_CAPABILITY},
        permissions=["media_read", "network"],
        endpoints=["https://other.example.org:443"],
    )
    return parent, addon


# --- the summary -------------------------------------------------------------------------------


def test_the_summary_names_the_plugin_its_closure_and_what_each_asks_for(world):
    parent, addon = _pair()
    world([parent, addon])

    summary = _summary()

    assert summary["plugin"] == {
        "id": "addon",
        "name": "Addon",
        "version": "1.0.0",
        "kind": "test_service",
    }
    assert [(m["id"], m["reason"]) for m in summary["members"]] == [
        ("parent", "extends"),
        ("addon", "root"),
    ]
    assert summary["destinations"] == [
        "https://api.example.org:443",
        "https://other.example.org:443",
    ]
    # Marks follow the host's sandbox: the network is enforced, a media read is only declared.
    assert summary["permissions"] == [
        {"name": "media_read", "mark": "declared"},
        {"name": "network", "mark": "enforced"},
    ]
    assert summary["members"][1]["source"] == {
        "id": "official",
        "name": "Official Bazarr Provider Catalog",
        "official": True,
        "trusted": True,
        "development": False,
        "signature": None,
    }
    assert summary["digest"].startswith("sha256:")
    assert summary["external_requirements"] == [] and summary["already_installed"] == []


def test_an_installed_dependency_is_listed_as_already_there_and_not_as_a_member(world):
    parent, addon = _pair()
    world([parent, addon], _installed(parent))

    summary = _summary()

    assert [m["id"] for m in summary["members"]] == ["addon"]
    assert summary["already_installed"] == [
        {"id": "parent", "version": "1.0.0", "capability": PARENT_CAPABILITY}
    ]


def test_capabilities_no_plugin_supplies_are_listed_for_the_person(world):
    world([_plugin("addon", requires=["host.ffmpeg.v1", "llm.openai.v1"])])

    assert _summary()["external_requirements"] == ["host.ffmpeg.v1", "llm.openai.v1"]


def test_without_an_enforcing_sandbox_every_permission_is_declared(world, monkeypatch):
    parent, addon = _pair()
    world([parent, addon])
    monkeypatch.setattr(
        "provider_hub.consent.sandbox_status", lambda: {"workers_sandboxed": False}
    )

    assert {item["mark"] for item in _summary()["permissions"]} == {"declared"}


def test_a_binary_a_member_runs_is_listed(monkeypatch):
    from provider_hub import consent
    from provider_hub.closure import Closure, Member
    from provider_hub.consent import install_summary
    from provider_hub.plugin_manifest import parse_plugin_manifest
    from plugin_platform_helpers import archive_runtime

    monkeypatch.setattr(consent, "host_platform", lambda: "linux-x86_64")
    manifest = _plugin("native", **archive_runtime("daemon"))
    closure = Closure(
        members=[Member(_entry(manifest), parse_plugin_manifest(manifest), "root")]
    )

    summary = install_summary(closure, lambda source_id: {"id": source_id})

    assert summary["binaries"] == [{"artifact": "archive", "process": "daemon"}]
    assert summary["download_size"] == 123456
    assert summary["memory_request"] == 1073741824
    assert summary["members"][0]["download_size"] == 123456
    assert summary["members"][0]["memory_request"] == 1073741824

    changed = _plugin("native", **archive_runtime("daemon"))
    changed["runtime"]["archives"]["linux-x86_64"]["sha256"] = "b" * 64
    changed_summary = install_summary(
        Closure(
            members=[Member(_entry(changed), parse_plugin_manifest(changed), "root")]
        ),
        lambda source_id: {"id": source_id},
    )
    assert changed_summary["digest"] != summary["digest"]


# --- the digest ----------------------------------------------------------------------------------


def test_the_digest_is_stable_and_ignores_the_sandbox_marks(world, monkeypatch):
    parent, addon = _pair()
    world([parent, addon])
    first = _summary()["digest"]
    monkeypatch.setattr(
        "provider_hub.consent.sandbox_status", lambda: {"workers_sandboxed": False}
    )

    assert _summary()["digest"] == first


@pytest.mark.parametrize(
    "change",
    [
        lambda parent, addon: addon.update(
            permissions=["media_read", "network", "data_dir"]
        ),
        lambda parent, addon: addon.update(
            endpoints=["https://elsewhere.example.org:443"]
        ),
        lambda parent, addon: parent.update(bundle_sha256="c" * 64),
        lambda parent, addon: addon.update(requires=["host.ffmpeg.v1"]),
    ],
)
def test_the_digest_changes_when_anything_shown_changes(world, change):
    parent, addon = _pair()
    world([parent, addon])
    before = _summary()["digest"]
    change(parent, addon)
    world([parent, addon])

    assert _summary()["digest"] != before


def test_the_digest_changes_when_a_dependency_gets_installed_in_between(world):
    parent, addon = _pair()
    world([parent, addon])
    before = _summary()["digest"]
    world([parent, addon], _installed(parent))

    assert _summary()["digest"] != before


# --- the install request -------------------------------------------------------------------------


def test_an_install_with_a_stale_digest_is_refused_before_anything_is_staged(
    world, monkeypatch
):
    from provider_hub import service

    parent, addon = _pair()
    world([parent, addon])
    stale = _summary()["digest"]
    addon["permissions"] = ["media_read", "network", "data_dir"]
    world([parent, addon])
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest["id"]),
    )

    with pytest.raises(service.ProviderHubConsentError) as error:
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=stale
        )

    assert error.value.changed and "changed since it was shown" in str(error.value)
    assert staged == []
    service.install_catalog_entry(
        "official", "addon", "1.0.0", consent_digest=_summary()["digest"]
    )
    assert staged == ["parent", "addon"]


def test_a_community_entry_produces_an_untrusted_consent_summary(world):
    from provider_hub.service import install_consent

    manifest = _plugin("addon")
    community = {
        "id": "community",
        "name": "community",
        "type": "github",
        "enabled": True,
        "trusted": False,
        "url": "https://github.com/example/providers/blob/main/catalog.json",
    }
    world([], sources={"community": community})
    from provider_hub.state import load_state, save_state

    state = load_state()
    state["catalog_entries"]["community:plugins:addon:1.0.0"] = _entry(
        manifest, "community"
    )
    save_state(state)

    summary = install_consent("community", "addon", "1.0.0", catalog_list="plugins")
    assert summary["plugin"]["id"] == "addon"
    assert summary["members"][0]["source"]["official"] is False
    assert summary["members"][0]["source"]["trusted"] is False


@pytest.fixture
def client(monkeypatch, tmp_path, service_kind):
    import requests

    def no_network(session, method, url, **kwargs):
        if method.lower() == "get" and url.endswith("announcements.json"):
            response = requests.Response()
            response.status_code = 200
            response._content = b"[]"
            return response
        raise AssertionError("Unexpected network access during consent API tests")

    monkeypatch.setattr(requests.Session, "request", no_network)
    monkeypatch.setattr(
        "app.check_update._fetch_repo_releases", lambda *args, **kwargs: []
    )
    from api import api_bp

    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=API_KEY)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "plugin-consent-test-secret"  # pragma: allowlist secret
    app.register_blueprint(api_bp)
    return app.test_client()


def test_the_consent_endpoint_serves_the_summary_and_the_install_checks_its_digest(
    client, world, monkeypatch
):
    from provider_hub import jobs as hub_jobs

    parent, addon = _pair()
    world([parent, addon])
    queued = []
    monkeypatch.setattr(
        hub_jobs,
        "_enqueue",
        lambda label, func, kwargs: queued.append((func, kwargs)) or "job-1",
    )
    body = {"source": "official", "id": "addon", "version": "1.0.0"}

    summary = client.get(
        "/api/plugins/catalog/consent?source=official&id=addon&version=1.0.0",
        headers=KEYED,
    )
    missing = client.post("/api/plugins/installations", json=body, headers=KEYED)
    wrong = client.post(
        "/api/plugins/installations",
        json={**body, "consent": "sha256:" + "0" * 64},
        headers=KEYED,
    )
    accepted = client.post(
        "/api/plugins/installations",
        json={**body, "consent": summary.json["digest"]},
        headers=KEYED,
    )

    assert summary.status_code == 200 and [
        m["id"] for m in summary.json["members"]
    ] == ["parent", "addon"]
    assert missing.status_code == 400 and "needs your consent" in missing.get_data(
        as_text=True
    )
    assert wrong.status_code == 409 and "changed since it was shown" in wrong.get_data(
        as_text=True
    )
    assert accepted.status_code == 202
    assert [kwargs["consent"] for _func, kwargs in queued] == [summary.json["digest"]]


def test_the_consent_endpoint_refuses_an_entry_that_cannot_be_installed(client, world):
    world([_plugin("addon", extends={"id": "gone", "capability": "gone.v1"})])

    refused = client.get(
        "/api/plugins/catalog/consent?source=official&id=addon&version=1.0.0",
        headers=KEYED,
    )

    assert refused.status_code == 400 and "extends gone" in refused.get_data(
        as_text=True
    )


def test_removing_a_plugin_another_depends_on_is_refused_by_the_route(client, world):
    parent, addon = _pair()
    world([], {**_installed(parent), **_installed(addon)})

    refused = client.delete("/api/plugins/installations/parent", headers=KEYED)

    assert refused.status_code == 400 and "addon depends on it" in refused.get_data(
        as_text=True
    )


# --- updates ask again only for what is new ---------------------------------------------------------


def _update_world(world, old, new, installed_extra=(), extra_manifests=()):
    source = (
        "official_plugins"
        if old.get("kind", "subtitle_provider") != "subtitle_provider"
        else "official"
    )
    installations = _installed(old, source_id=source)
    for manifest in installed_extra:
        m_source = (
            "official_plugins"
            if manifest.get("kind", "subtitle_provider") != "subtitle_provider"
            else "official"
        )
        installations.update(_installed(manifest, source_id=m_source))
    world([new, *extra_manifests], installations, source=source)


def _delta():
    from provider_hub.service import update_consent

    return update_consent("addon")


def test_an_update_that_adds_nothing_asks_for_nothing(world):
    old = _plugin(
        "addon",
        "1.0.0",
        permissions=["network"],
        endpoints=["https://api.example.org:443"],
    )
    new = _plugin(
        "addon",
        "1.1.0",
        permissions=["network"],
        endpoints=["https://api.example.org:443"],
        dependencies={
            "requirements": [
                {"name": "newpkg", "version": "1.0", "hashes": ["sha256:" + "a" * 64]}
            ]
        },
    )
    _update_world(world, old, new)

    assert _delta()["needs_consent"] is False


@pytest.mark.parametrize(
    "fields,section",
    [
        (
            {
                "endpoints": [
                    "https://api.example.org:443",
                    "https://new.example.org:443",
                ]
            },
            "destinations",
        ),
        (
            {
                "endpoints": ["https://api.example.org:443"],
                "permissions": ["network", "media_read"],
            },
            "permissions",
        ),
        (
            {
                "endpoints": ["https://api.example.org:443"],
                "permissions": ["network"],
                "settings_version": 1,
                "settings": {
                    "fields": [{"key": "address", "type": "text", "destination": True}]
                },
            },
            "destination_fields",
        ),
    ],
)
def test_an_update_that_adds_a_destination_or_a_permission_asks_again(
    world, fields, section
):
    old = _plugin(
        "addon",
        "1.0.0",
        permissions=["network"],
        endpoints=["https://api.example.org:443"],
    )
    world_fields = {"permissions": ["network"], **fields}
    new = _plugin("addon", "1.1.0", **world_fields)
    _update_world(world, old, new)

    delta = _delta()

    assert delta["needs_consent"] is True and delta["added"][section]


def test_an_update_that_joins_a_plugin_to_the_closure_asks_again(world):
    old = _plugin("addon", "1.0.0")
    helper = _plugin("helper", provides=["translit.v1"])
    new = _plugin("addon", "1.1.0", requires=["translit.v1"])
    _update_world(world, old, new, extra_manifests=[helper])

    delta = _delta()

    assert delta["needs_consent"] is True
    # What joins is shown in full, not as a name.
    assert [
        (
            item["id"],
            item["version"],
            item["permissions"],
            item["destinations"],
            item["binaries"],
        )
        for item in delta["added"]["plugins"]
    ] == [("helper", "1.0.0", [], [], [])]


def test_an_update_that_needs_consent_is_not_staged_without_its_digest_and_is_with_it(
    world, monkeypatch
):
    from provider_hub import service

    old = _plugin("addon", "1.0.0")
    new = _plugin(
        "addon",
        "1.1.0",
        permissions=["network"],
        endpoints=["https://new.example.org:443"],
    )
    _update_world(world, old, new)
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: (
            staged.append(manifest["version"]) or {"state": "staged"}
        ),
    )

    refused = service.apply_update("addon")
    assert staged == [] and refused["last_error"].startswith(
        "This update needs your consent first"
    )
    assert "https://new.example.org:443" in refused["last_error"]

    service.apply_update(
        "addon", consent_digest=service.update_consent("addon")["digest"]
    )
    assert staged == ["1.1.0"]


def test_the_update_check_lists_what_needs_consent_and_the_route_serves_the_delta(
    client, world, monkeypatch
):
    from provider_hub import service

    old = _plugin("addon", "1.0.0")
    new = _plugin(
        "addon",
        "1.1.0",
        permissions=["network"],
        endpoints=["https://new.example.org:443"],
    )
    _update_world(world, old, new)

    details = service.check_updates()["details"]
    delta = client.get("/api/plugins/updates/consent?id=addon", headers=KEYED)

    assert details["updates_available"] == 1 and details["needs_consent"] == ["addon"]
    assert delta.status_code == 200 and delta.json["added"]["permissions"] == [
        {"name": "network", "mark": "enforced"}
    ]
    assert (
        client.get("/api/plugins/updates/consent?id=ghost", headers=KEYED).status_code
        == 404
    )


# --- a closure with a plugin that is not a subtitle provider ----------------------------------------------


def _subtitle_with_service():
    helper = _plugin("helper", provides=["translit.v1"])
    subtitle = provider_manifest_v2("closuresub")
    subtitle["requires"] = ["translit.v1"]
    return helper, subtitle


def test_a_provider_that_pulls_in_another_kind_needs_consent_to_install(
    world, monkeypatch
):
    from provider_hub import service

    helper, subtitle = _subtitle_with_service()
    world([helper, subtitle])
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest.get("id")),
    )

    summary = _summary("closuresub")
    assert [member["kind"] for member in summary["members"]] == [
        "test_service",
        "subtitle_provider",
    ]
    assert (
        service.install_needs_consent(
            "official", "closuresub", "1.0.0", catalog_list="plugins"
        )
        is True
    )
    with pytest.raises(service.ProviderHubConsentError, match="needs your consent"):
        service.check_install_consent(
            None, "official", "closuresub", "1.0.0", catalog_list="plugins"
        )
    # The install job refuses it as well, however it was queued.
    with pytest.raises(service.ProviderHubConsentError, match="needs your consent"):
        service.install_catalog_entry("official", "closuresub", "1.0.0")
    assert staged == []
    service.install_catalog_entry(
        "official", "closuresub", "1.0.0", consent_digest=summary["digest"]
    )
    assert staged == ["helper", "closuresub"]


def test_the_subtitle_hub_route_refuses_a_provider_whose_closure_has_another_kind(
    client, world, monkeypatch
):
    from provider_hub import jobs as hub_jobs

    helper, subtitle = _subtitle_with_service()
    world([helper, subtitle])
    queued = []
    monkeypatch.setattr(
        hub_jobs, "_enqueue", lambda label, func, kwargs: queued.append(func) or "job-1"
    )

    refused = client.post(
        "/api/provider-hub/installations",
        json={"source": "official", "provider_id": "closuresub", "version": "1.0.0"},
        headers=KEYED,
    )
    over_plugins = client.post(
        "/api/plugins/installations",
        json={"source": "official", "id": "closuresub", "version": "1.0.0"},
        headers=KEYED,
    )

    assert refused.status_code == 400 and "subtitle providers only" in refused.get_data(
        as_text=True
    )
    assert (
        over_plugins.status_code == 400
        and "needs your consent" in over_plugins.get_data(as_text=True)
    )
    assert queued == []


def test_a_plain_subtitle_provider_still_installs_without_consent(world, monkeypatch):
    from provider_hub import service

    plain = provider_manifest_v2("plainsub")
    world([plain])
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest.get("id")),
    )

    assert (
        service.install_needs_consent(
            "official", "plainsub", "1.0.0", catalog_list="plugins"
        )
        is False
    )
    service.install_catalog_entry("official", "plainsub", "1.0.0")
    assert staged == ["plainsub"]


def test_an_empty_closure_is_refused_with_its_reason_and_never_summarised(
    world, monkeypatch
):
    from provider_hub import service
    from provider_hub.closure import Closure
    from provider_hub.consent import install_summary

    world([_plugin("addon")])
    monkeypatch.setattr(
        service,
        "_closure_of",
        lambda *args, **kwargs: Closure(unresolved=["nothing resolves"]),
    )

    with pytest.raises(service.ProviderHubInstallError, match="nothing resolves"):
        _summary()
    with pytest.raises(ValueError):
        install_summary(Closure(), lambda source_id: {})


# --- updates stage what the new release needs, and say why a block is a block --------------------------------


def test_an_update_stages_the_plugins_the_new_release_needs_before_the_plugin(
    world, monkeypatch
):
    from provider_hub import service

    old = _plugin("addon", "1.0.0")
    helper = _plugin("helper", provides=["translit.v1"])
    new = _plugin("addon", "1.1.0", requires=["translit.v1"])
    _update_world(world, old, new, extra_manifests=[helper])
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest["id"]) or {"state": "staged"},
    )

    refused = service.apply_update("addon")
    assert staged == [] and "needs your consent" in refused["last_error"]
    service.apply_update(
        "addon", consent_digest=service.update_consent("addon")["digest"]
    )

    assert staged == ["helper", "addon"]


def test_an_update_of_a_provider_that_would_pull_in_another_kind_asks_for_consent(
    world, monkeypatch
):
    from provider_hub import service

    helper = _plugin("helper", provides=["translit.v1"])
    old = provider_manifest_v2("closuresub")
    new = provider_manifest_v2("closuresub", "1.1.0")
    new["requires"] = ["translit.v1"]
    world([new, helper], {**_installed(old, kind="subtitle_provider")})
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest["id"]) or {"state": "staged"},
    )

    refused = service.apply_update("closuresub")

    assert staged == [] and "needs your consent" in refused["last_error"]


@pytest.mark.parametrize(
    "profile,media_mark",
    [
        ({"enabled": True, "state": "enforced"}, "enforced"),
        ({"enabled": True, "state": "partial"}, "declared"),
        ({"enabled": True, "state": "pending"}, "declared"),
        ({"enabled": False, "state": "off"}, "declared"),
        (None, "declared"),
    ],
)
def test_the_consent_marks_each_kind_against_its_own_sandbox(
    world, monkeypatch, profile, media_mark
):
    from provider_hub import service

    helper, subtitle = _subtitle_with_service()
    helper["permissions"] = ["network"]
    subtitle["permissions"] = ["media_read", "network"]
    old = provider_manifest_v2("closuresub", "0.9.0")
    world([helper, subtitle], _installed(old))
    monkeypatch.setattr(
        "provider_hub.consent.sandbox_status", lambda: {**SANDBOX, "providers": profile}
    )
    expected = [
        {"name": "media_read", "mark": media_mark},
        {"name": "network", "mark": "declared"},
    ]

    summary = _summary("closuresub")
    delta = service.update_consent("closuresub")

    assert summary["members"][0]["permissions"] == [
        {"name": "network", "mark": "enforced"}
    ]
    assert summary["members"][1]["permissions"] == expected
    assert summary["permissions"] == expected
    assert delta["added"]["permissions"] == expected
    assert delta["added"]["plugins"][0]["permissions"] == [
        {"name": "network", "mark": "enforced"}
    ]


@pytest.mark.parametrize(
    "fields,section",
    [
        ({"endpoints": ["https://subtitles.example.org:443"]}, "destinations"),
        ({"permissions": ["media_read"]}, "permissions"),
        (
            {
                "runtime": {"artifact": "archive", "process": "worker"},
                "platforms": ["linux-x86_64"],
            },
            "binaries",
        ),
    ],
)
def test_a_schema_two_provider_update_asks_again_before_staging(
    client, world, monkeypatch, fields, section
):
    from provider_hub import jobs, service
    from provider_hub.compatibility import AVAILABLE_RUNTIMES, HostFacts

    monkeypatch.setattr(
        service,
        "current_host",
        lambda: HostFacts(
            None, "linux-x86_64", AVAILABLE_RUNTIMES | {("archive", "worker")}
        ),
    )
    old = provider_manifest_v2("offersub")
    new = provider_manifest_v2("offersub", "1.1.0", **fields)
    _update_world(world, old, new)
    staged = []
    queued = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: (
            staged.append(manifest["version"]) or {"state": "staged"}
        ),
    )
    monkeypatch.setattr(
        jobs, "_enqueue", lambda label, func, kwargs: queued.append(kwargs) or "job-1"
    )

    details = service.check_updates(kind="subtitle_provider")["details"]
    preview = client.get("/api/plugins/updates/consent?id=offersub", headers=KEYED)

    assert details["needs_consent"] == ["offersub"]
    assert preview.status_code == 200 and preview.json["needs_consent"] is True
    assert preview.json["added"][section]
    assert "needs your consent" in service.apply_update("offersub")["last_error"]
    assert (
        "needs your consent"
        in service.apply_update("offersub", consent_digest="sha256:" + "0" * 64)[
            "last_error"
        ]
    )
    assert staged == []

    accepted = client.post(
        "/api/plugins/updates/apply",
        json={"id": "offersub", "consent": preview.json["digest"]},
        headers=KEYED,
    )
    assert accepted.status_code == 202
    assert queued[0]["consent"] == preview.json["digest"]
    service.apply_update("offersub", consent_digest=queued[0]["consent"])
    assert staged == ["1.1.0"]


@pytest.mark.parametrize(
    "manifest,expected_preview",
    [(provider_manifest_v1, 200), (provider_manifest_v2, 200)],
)
def test_a_provider_update_with_no_new_access_still_stages_without_consent(
    client,
    world,
    monkeypatch,
    manifest,
    expected_preview,
):
    from provider_hub import service

    _update_world(world, manifest("offersub"), manifest("offersub", "1.1.0"))
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: (
            staged.append(manifest["version"]) or {"state": "staged"}
        ),
    )

    preview = client.get("/api/plugins/updates/consent?id=offersub", headers=KEYED)
    assert preview.status_code == expected_preview
    if expected_preview == 200:
        assert preview.json["needs_consent"] is False
    assert (
        service.check_updates(kind="subtitle_provider")["details"]["needs_consent"]
        == []
    )
    service.apply_update("offersub")

    assert staged == ["1.1.0"]


def test_a_provider_moving_to_schema_two_asks_for_its_new_permissions(
    world, monkeypatch
):
    from provider_hub import service

    old = provider_manifest_v1("offersub")
    new = provider_manifest_v2("offersub", "1.1.0", permissions=["network"])
    _update_world(world, old, new)
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest["version"]),
    )

    delta = service.update_consent("offersub")
    assert delta["needs_consent"] is True
    assert delta["added"]["permissions"] == [{"name": "network", "mark": "declared"}]
    assert "needs your consent" in service.apply_update("offersub")["last_error"]
    assert staged == []


def test_an_explicit_provider_replacement_needs_current_consent(
    client, world, monkeypatch
):
    from provider_hub import jobs, service

    old = provider_manifest_v2("offersub")
    new = provider_manifest_v2("offersub", "1.1.0", permissions=["network"])
    _update_world(world, old, new)
    staged = []
    queued = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: (
            staged.append(manifest["version"]) or {"state": "staged"}
        ),
    )
    monkeypatch.setattr(
        jobs, "_enqueue", lambda label, func, kwargs: queued.append(kwargs) or "job-1"
    )
    body = {"source": "official", "id": "offersub", "version": "1.1.0"}
    url = "/api/plugins/catalog/consent?source=official&id=offersub&version=1.1.0"

    preview = client.get(url, headers=KEYED)
    assert preview.status_code == 200 and preview.json["needs_consent"] is True
    assert preview.json["permissions"] == [{"name": "network", "mark": "declared"}]
    assert (
        client.post("/api/plugins/installations", json=body, headers=KEYED).status_code
        == 400
    )
    legacy = client.post(
        "/api/provider-hub/installations",
        json={**body, "provider_id": "offersub"},
        headers=KEYED,
    )
    assert legacy.status_code == 400 and "consent is required" in legacy.get_data(
        as_text=True
    )
    assert queued == []
    with pytest.raises(service.ProviderHubConsentError, match="needs your consent"):
        service.install_catalog_entry("official", "offersub", "1.1.0")
    assert staged == []

    approved = client.post(
        "/api/plugins/installations",
        json={**body, "consent": preview.json["digest"]},
        headers=KEYED,
    )
    assert (
        approved.status_code == 202 and queued[0]["consent"] == preview.json["digest"]
    )

    changed = {**new, "endpoints": ["https://subtitles.example.org:443"]}
    _update_world(world, old, changed)
    with pytest.raises(
        service.ProviderHubConsentError, match="changed since it was shown"
    ):
        service.install_catalog_entry(
            "official", "offersub", "1.1.0", consent_digest=queued[0]["consent"]
        )
    assert staged == []

    current = client.get(url, headers=KEYED)
    assert current.json["digest"] != preview.json["digest"]
    service.install_catalog_entry(
        "official", "offersub", "1.1.0", consent_digest=current.json["digest"]
    )
    assert staged == ["1.1.0"]


def test_reinstalling_the_same_provider_release_needs_no_new_consent(
    world, monkeypatch
):
    from provider_hub import service

    manifest = provider_manifest_v2("offersub", permissions=["network"])
    world([manifest], _installed(manifest))
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda release, **kwargs: staged.append(release["version"]),
    )

    assert service.install_needs_consent("official", "offersub", "1.0.0") is False
    service.install_catalog_entry("official", "offersub", "1.0.0")

    assert staged == ["1.0.0"]


def test_an_update_blocked_by_an_expired_catalog_says_so(world, monkeypatch):
    from provider_hub import service

    old = _plugin("addon", "1.0.0")
    expired = verified_official_source(
        id="official_plugins",
        name="Official Bazarr Plugin Catalog",
        url="https://github.com/LavX/bazarr-plugin-catalog/blob/main/catalog.json",
        last_checked_at="2026-01-01T00:00:00Z",
        catalog_signature="verified",
        catalog_channel="main",
        catalog_signed_version=1,
        catalog_expires_at="2020-01-01T00:00:00Z",
    )
    world(
        [_plugin("addon", "1.1.0")],
        _installed(old, source_id="official_plugins"),
        sources={"official_plugins": expired},
        source="official_plugins",
    )

    refused = service.apply_update("addon")

    assert "signed main catalog expired" in refused["last_error"]


# --- a dependency changed between the consent and the update --------------------------------------------


def _helper_update_world(world):
    old = _plugin("addon", "1.0.0")
    helper = _plugin(
        "helper",
        provides=["translit.v1"],
        permissions=["network"],
        endpoints=["https://helper.example.org:443"],
    )
    new = _plugin("addon", "1.1.0", requires=["translit.v1"])
    _update_world(world, old, new, extra_manifests=[helper])
    return helper


def test_the_update_consent_shows_each_joining_plugin_in_full(world):
    _helper_update_world(world)

    [joining] = _delta()["added"]["plugins"]

    assert (joining["id"], joining["version"], joining["kind"]) == (
        "helper",
        "1.0.0",
        "test_service",
    )
    assert joining["permissions"] == [{"name": "network", "mark": "enforced"}]
    assert joining["destinations"] == ["https://helper.example.org:443"]


@pytest.mark.parametrize(
    "change",
    [
        lambda helper: helper.update(permissions=["network", "media_read"]),
        lambda helper: helper.update(endpoints=["https://other.example.org:443"]),
        lambda helper: helper.update(bundle_sha256="c" * 64),
        lambda helper: helper.update(version="1.0.1"),
    ],
)
def test_an_update_whose_dependency_changed_after_the_consent_is_not_staged(
    world, monkeypatch, change
):
    from provider_hub import service

    helper = _helper_update_world(world)
    digest = service.update_consent("addon")["digest"]
    change(helper)
    _update_world(
        world,
        _plugin("addon", "1.0.0"),
        _plugin("addon", "1.1.0", requires=["translit.v1"]),
        extra_manifests=[helper],
    )
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: staged.append(manifest["id"]) or {"state": "staged"},
    )

    refused = service.apply_update("addon", consent_digest=digest)

    assert staged == [] and "needs your consent" in refused["last_error"]


# --- a root that fails to stage takes its freshly staged dependencies with it -------------------------------


@pytest.fixture
def staging(tmp_path, monkeypatch):
    from provider_hub import service

    class FakeEnvironment:
        def __init__(self, root):
            pass

        def install(self, validated, timeout=None):
            (tmp_path / "env" / "bin").mkdir(parents=True, exist_ok=True)
            (tmp_path / "env" / "bin" / "python").write_text("", encoding="utf-8")
            return tmp_path / "env"

    def fetch(manifest, deadline=None):
        if manifest.provider_id == "addon":
            raise service.ProviderHubInstallError("the download failed")
        return tmp_path / "bundle"

    monkeypatch.setattr(service, "_fetch_bundle", fetch)
    monkeypatch.setattr(service, "PluginEnvironment", FakeEnvironment)
    monkeypatch.setattr(
        service, "python_executable", lambda env_path: tmp_path / "python"
    )


def test_a_failed_install_discards_the_dependencies_it_staged_in_the_same_call(
    world, staging
):
    from provider_hub import service
    from provider_hub.state import load_state

    parent, addon = _pair()
    world([parent, addon])
    digest = _summary()["digest"]

    with pytest.raises(service.ProviderHubInstallError, match="download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    installations = load_state()["installations"]
    assert "parent" not in installations
    assert installations["addon"]["state"] == "failed"


def test_a_failed_update_discards_the_dependencies_it_staged_in_the_same_call(
    world, staging
):
    from provider_hub import service
    from provider_hub.state import load_state

    old = _plugin("addon", "1.0.0")
    helper = _plugin("helper", provides=["translit.v1"])
    new = _plugin("addon", "1.1.0", requires=["translit.v1"])
    _update_world(world, old, new, extra_manifests=[helper])

    service.apply_update(
        "addon", consent_digest=service.update_consent("addon")["digest"]
    )

    installations = load_state()["installations"]
    assert "helper" not in installations
    assert (
        installations["addon"]["active_version"] == "1.0.0"
        and installations["addon"]["staged_version"] is None
    )


def test_a_second_member_that_fails_takes_the_first_with_it_and_leaves_no_row_of_its_own(
    world, staging, monkeypatch
):
    from provider_hub import service
    from provider_hub.state import load_state

    helper = _plugin("helper", provides=["translit.v1"])
    parent = _plugin("parent", provides=[PARENT_CAPABILITY], requires=["translit.v1"])
    addon = _plugin("addon", extends={"id": "parent", "capability": PARENT_CAPABILITY})
    world([helper, parent, addon])
    digest = _summary()["digest"]
    real_fetch = service._fetch_bundle

    def fetch(manifest, deadline=None):
        if manifest.provider_id == "parent":
            raise service.ProviderHubInstallError("the parent download failed")
        return real_fetch(manifest, deadline)

    monkeypatch.setattr(service, "_fetch_bundle", fetch)

    with pytest.raises(service.ProviderHubInstallError, match="parent download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    assert set(load_state()["installations"]) == set()


def test_a_failed_update_discards_a_dependency_even_when_the_active_release_already_needed_it(
    world, staging
):
    from provider_hub import service
    from provider_hub.state import load_state

    old = _plugin("addon", "1.0.0", requires=["translit.v1"])
    helper = _plugin("helper", provides=["translit.v1"])
    new = _plugin("addon", "1.1.0", requires=["translit.v1"])
    _update_world(world, old, new, extra_manifests=[helper])

    service.apply_update(
        "addon", consent_digest=service.update_consent("addon")["digest"]
    )

    installations = load_state()["installations"]
    assert "helper" not in installations
    assert installations["addon"]["staged_version"] is None


def test_a_failed_install_keeps_a_dependency_another_plugin_adopted_in_the_meantime(
    world, staging, monkeypatch
):
    from provider_hub import service
    from provider_hub.state import load_state, mutate_state

    helper = _plugin("helper", provides=["translit.v1"])
    parent = _plugin("parent", provides=[PARENT_CAPABILITY], requires=["translit.v1"])
    addon = _plugin("addon", extends={"id": "parent", "capability": PARENT_CAPABILITY})
    world([helper, parent, addon])
    digest = _summary()["digest"]
    other = _plugin("other", requires=["translit.v1"])
    real_fetch = service._fetch_bundle

    def fetch(manifest, deadline=None):
        if manifest.provider_id == "addon":
            # While the root is being staged, another install lands and relies on the helper.
            mutate_state(lambda state: state["installations"].update(_installed(other)))
        return real_fetch(manifest, deadline)

    monkeypatch.setattr(service, "_fetch_bundle", fetch)

    with pytest.raises(service.ProviderHubInstallError, match="download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    # The parent had no outside dependent and went; the helper had one and stays. The failed root keeps its
    # failed row, as it always did.
    installations = load_state()["installations"]
    assert (
        set(installations) == {"helper", "other", "addon"}
        and installations["addon"]["state"] == "failed"
    )


def test_a_root_that_stays_staged_keeps_its_dependencies(
    tmp_path, monkeypatch, service_kind
):
    from provider_hub import service
    from provider_hub.state import load_state

    class FakeEnvironment:
        def __init__(self, root):
            pass

        def install(self, validated, timeout=None):
            (tmp_path / "env" / "bin").mkdir(parents=True, exist_ok=True)
            (tmp_path / "env" / "bin" / "python").write_text("", encoding="utf-8")
            return tmp_path / "env"

    monkeypatch.setattr(
        service, "_fetch_bundle", lambda manifest, deadline=None: tmp_path / "bundle"
    )
    monkeypatch.setattr(service, "PluginEnvironment", FakeEnvironment)
    monkeypatch.setattr(
        service, "python_executable", lambda env_path: tmp_path / "python"
    )
    parent, addon = _pair()
    entries = {
        f"official:plugins:{m['id']}:{m['version']}": _entry(m) for m in (parent, addon)
    }
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE",
        str(
            write_state(
                tmp_path / "state.json",
                catalog_sources={
                    "official": verified_official_source(
                        last_checked_at="2026-01-01T00:00:00Z"
                    )
                },
                catalog_entries=entries,
            )
        ),
    )
    digest = _summary()["digest"]
    real = service_kind.on_installed

    def on_installed(plugin_id, missing_required=()):
        # The root is staged, and only its switch cannot be saved.
        return False if plugin_id == "addon" else real(plugin_id, missing_required)

    monkeypatch.setattr(service_kind, "on_installed", on_installed)

    with pytest.raises(service.ProviderHubSettingsError):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    installations = load_state()["installations"]
    assert (
        set(installations) == {"parent", "addon"}
        and installations["addon"]["state"] == "staged"
    )


def test_a_failed_install_keeps_an_adopted_intermediate_member_and_what_it_depends_on(
    world, staging, monkeypatch
):
    from provider_hub import service
    from provider_hub.state import load_state, mutate_state

    helper = _plugin("helper", provides=["translit.v1"])
    parent = _plugin("parent", provides=[PARENT_CAPABILITY], requires=["translit.v1"])
    addon = _plugin("addon", extends={"id": "parent", "capability": PARENT_CAPABILITY})
    world([helper, parent, addon])
    digest = _summary()["digest"]
    other = _plugin("other", requires=[PARENT_CAPABILITY])
    real_fetch = service._fetch_bundle

    def fetch(manifest, deadline=None):
        if manifest.provider_id == "addon":
            # Another install lands and relies on the parent while the root is being staged.
            mutate_state(lambda state: state["installations"].update(_installed(other)))
        return real_fetch(manifest, deadline)

    monkeypatch.setattr(service, "_fetch_bundle", fetch)

    with pytest.raises(service.ProviderHubInstallError, match="download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    # The parent was adopted, so it stays, and the helper it needs stays with it.
    assert set(load_state()["installations"]) == {"helper", "parent", "other", "addon"}


def test_a_member_that_cannot_be_enabled_is_discarded_and_named(
    world, staging, monkeypatch, service_kind
):
    from provider_hub import service
    from provider_hub.state import load_state

    helper = _plugin("helper", provides=["translit.v1"])
    parent = _plugin("parent", provides=[PARENT_CAPABILITY], requires=["translit.v1"])
    addon = _plugin("addon", extends={"id": "parent", "capability": PARENT_CAPABILITY})
    world([helper, parent, addon])
    digest = _summary()["digest"]
    real = service_kind.on_installed
    monkeypatch.setattr(
        service_kind,
        "on_installed",
        lambda plugin_id, missing_required=(): (
            False if plugin_id == "parent" else real(plugin_id, missing_required)
        ),
    )

    with pytest.raises(
        service.ProviderHubInstallError,
        match="Parent, which this install needs, could not be enabled, so nothing was installed",
    ):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    # Neither the member that could not be enabled nor the one staged before it is left behind.
    assert load_state()["installations"] == {}


def test_a_helper_that_was_only_a_failed_row_is_discarded_with_a_root_that_fails(
    world, staging, monkeypatch
):
    from provider_hub import service
    from provider_hub.state import load_state, mutate_state

    parent, addon = _pair()
    world([parent, addon])
    digest = _summary()["digest"]
    # An earlier attempt to install the parent failed and left a row that records only that.
    mutate_state(
        lambda state: state["installations"].update(
            {
                "parent": {
                    "provider_id": "parent",
                    "kind": "test_service",
                    "name": "Parent",
                    "state": "failed",
                    "active_version": None,
                    "staged_version": None,
                    "last_error": "an earlier download failed",
                    "manifest": parent,
                }
            }
        )
    )

    with pytest.raises(service.ProviderHubInstallError, match="download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    installations = load_state()["installations"]
    assert "parent" not in installations and installations["addon"]["state"] == "failed"


def test_a_later_member_that_was_never_reached_keeps_its_old_failed_row(
    world, staging, monkeypatch
):
    from provider_hub import service
    from provider_hub.state import load_state, mutate_state

    helper = _plugin("helper", provides=["translit.v1"])
    parent = _plugin("parent", provides=[PARENT_CAPABILITY], requires=["translit.v1"])
    addon = _plugin("addon", extends={"id": "parent", "capability": PARENT_CAPABILITY})
    world([helper, parent, addon])
    digest = _summary()["digest"]
    old_row = {
        "provider_id": "parent",
        "kind": "test_service",
        "name": "Parent",
        "state": "failed",
        "active_version": None,
        "staged_version": None,
        "last_error": "an earlier download failed",
        "manifest": parent,
    }
    mutate_state(lambda state: state["installations"].update({"parent": dict(old_row)}))
    real_fetch = service._fetch_bundle

    def fetch(manifest, deadline=None):
        if manifest.provider_id == "helper":
            raise service.ProviderHubInstallError("the helper download failed")
        return real_fetch(manifest, deadline)

    monkeypatch.setattr(service, "_fetch_bundle", fetch)

    with pytest.raises(service.ProviderHubInstallError, match="helper download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    # The helper failed first, so the parent was never reached and its old record stays as it was.
    installations = load_state()["installations"]
    assert installations["parent"] == old_row and "helper" not in installations


def test_a_failed_install_leaves_a_provider_the_person_had_on_switched_on(
    world, staging, monkeypatch
):
    from plugin_platform_helpers import provider_manifest_v2
    from provider_hub.kinds import subtitle_provider
    from provider_hub import service

    parent = provider_manifest_v2("subparent")
    parent["provides"] = [PARENT_CAPABILITY]
    addon = _plugin(
        "addon", extends={"id": "subparent", "capability": PARENT_CAPABILITY}
    )
    world([parent, addon])
    digest = _summary()["digest"]
    enabled = ["subparent"]
    calls = []

    def set_enabled(provider_id, value):
        calls.append((provider_id, value))
        if value and provider_id not in enabled:
            enabled.append(provider_id)
        if not value and provider_id in enabled:
            enabled.remove(provider_id)
        return True

    monkeypatch.setattr(
        subtitle_provider, "bazarr_enabled_providers", lambda: list(enabled)
    )
    monkeypatch.setattr(subtitle_provider, "set_bazarr_provider_enabled", set_enabled)
    # The provider's worker check has no bundle to run in this test.
    monkeypatch.setattr(service, "_smoke_validate_worker", lambda *args, **kwargs: None)

    with pytest.raises(service.ProviderHubInstallError, match="download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    # Discarding the provider switched it off, and it was put back: it was on before this install.
    assert ("subparent", False) in calls and calls[-1] == ("subparent", True)
    assert enabled == ["subparent"]


def test_a_provider_that_was_off_stays_off_after_a_failed_install(
    world, staging, monkeypatch
):
    from plugin_platform_helpers import provider_manifest_v2
    from provider_hub.kinds import subtitle_provider
    from provider_hub import service

    parent = provider_manifest_v2("subparent")
    parent["provides"] = [PARENT_CAPABILITY]
    addon = _plugin(
        "addon", extends={"id": "subparent", "capability": PARENT_CAPABILITY}
    )
    world([parent, addon])
    digest = _summary()["digest"]
    enabled = []

    def set_enabled(provider_id, value):
        if value and provider_id not in enabled:
            enabled.append(provider_id)
        if not value and provider_id in enabled:
            enabled.remove(provider_id)
        return True

    monkeypatch.setattr(
        subtitle_provider, "bazarr_enabled_providers", lambda: list(enabled)
    )
    monkeypatch.setattr(subtitle_provider, "set_bazarr_provider_enabled", set_enabled)
    # The provider's worker check has no bundle to run in this test.
    monkeypatch.setattr(service, "_smoke_validate_worker", lambda *args, **kwargs: None)

    with pytest.raises(service.ProviderHubInstallError, match="download failed"):
        service.install_catalog_entry(
            "official", "addon", "1.0.0", consent_digest=digest
        )

    assert enabled == []


def test_gpu_service_consent_discloses_hardware_passthrough_in_summary_and_delta():
    from plugin_platform_helpers import oci_runtime
    from provider_hub.closure import Closure, Member
    from provider_hub.consent import delta_text, install_summary, update_delta
    from provider_hub.plugin_manifest import parse_plugin_manifest

    cuda = _plugin(
        "whisper_gpu_cuda",
        provides=["whisper_gpu.v1", "whisper_gpu_cuda.v1"],
        **oci_runtime("ghcr.io/speaches-ai/speaches", "sha256:" + "1" * 64),
    )
    vulkan = _plugin(
        "whisper_gpu_vulkan",
        provides=["whisper_gpu.v1", "whisper_gpu_vulkan.v1"],
        **oci_runtime("ghcr.io/godsquantum/speaches-reloaded", "sha256:" + "2" * 64),
    )
    plain = _plugin(
        "flaresolverr",
        provides=["flaresolverr.v1"],
        **oci_runtime("ghcr.io/flaresolverr/flaresolverr", "sha256:" + "3" * 64),
    )

    cuda_summary = install_summary(
        Closure(members=[Member(_entry(cuda), parse_plugin_manifest(cuda), "root")]),
        lambda source_id: {"id": source_id},
    )
    vulkan_summary = install_summary(
        Closure(
            members=[Member(_entry(vulkan), parse_plugin_manifest(vulkan), "root")]
        ),
        lambda source_id: {"id": source_id},
    )
    plain_summary = install_summary(
        Closure(members=[Member(_entry(plain), parse_plugin_manifest(plain), "root")]),
        lambda source_id: {"id": source_id},
    )

    assert cuda_summary["hardware_access"] == ["NVIDIA GPU (CUDA)"]
    assert cuda_summary["members"][0]["hardware_access"] == ["NVIDIA GPU (CUDA)"]
    assert vulkan_summary["hardware_access"] == ["AMD or Intel GPU (/dev/dri Vulkan)"]
    assert plain_summary["hardware_access"] == []

    # Updating a plain OCI plugin to claim GPU passthrough requires fresh consent.
    upgraded = _plugin(
        "flaresolverr",
        "1.1.0",
        provides=["flaresolverr.v1", "whisper_gpu_vulkan.v1"],
        **oci_runtime("ghcr.io/flaresolverr/flaresolverr", "sha256:" + "3" * 64),
    )
    delta = update_delta(
        {"installations": _installed(plain)},
        plain,
        _entry(upgraded),
        Closure(
            members=[Member(_entry(upgraded), parse_plugin_manifest(upgraded), "root")]
        ),
    )
    assert delta["needs_consent"] is True
    assert delta["added"]["hardware_access"] == ["AMD or Intel GPU (/dev/dri Vulkan)"]
    assert "AMD or Intel GPU (/dev/dri Vulkan)" in delta_text(delta)


def test_oci_container_service_permissions_stay_declared_under_worker_sandbox():
    from provider_hub.closure import Closure, Member
    from provider_hub.consent import install_summary
    from provider_hub.plugin_manifest import parse_plugin_manifest
    from plugin_platform_helpers import oci_runtime

    enforced_sandbox = {
        "workers_sandboxed": True,
        "filesystem": "enforced",
        "network": "enforced",
    }
    oci_runtime_fields = oci_runtime(
        "ghcr.io/flaresolverr/flaresolverr", "sha256:" + "3" * 64
    )
    oci_runtime_fields["permissions"] = ["docker", "network"]
    oci_service = _plugin(
        "flaresolverr",
        provides=["flaresolverr.v1"],
        **oci_runtime_fields,
    )
    summary = install_summary(
        Closure(
            members=[
                Member(_entry(oci_service), parse_plugin_manifest(oci_service), "root")
            ]
        ),
        lambda source_id: {"id": source_id},
        sandbox=enforced_sandbox,
    )
    assert summary["permissions"] == [
        {"name": "docker", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]
    assert summary["members"][0]["permissions"] == [
        {"name": "docker", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]


def test_oci_and_archive_permissions_stay_declared_in_summary_and_update_delta(
    monkeypatch,
):
    from provider_hub import consent
    from provider_hub.closure import Closure, Member
    from provider_hub.consent import install_summary, update_delta
    from provider_hub.plugin_manifest import parse_plugin_manifest
    from plugin_platform_helpers import archive_runtime, oci_runtime

    monkeypatch.setattr(consent, "host_platform", lambda: "linux-x86_64")
    enforced_sandbox = {
        "workers_sandboxed": True,
        "filesystem": "enforced",
        "network": "enforced",
    }

    # Control: a Python worker under the same enforced sandbox gets enforced marks.
    py_worker = _plugin("py_worker", permissions=["network", "data_dir"])
    py_summary = install_summary(
        Closure(
            members=[
                Member(_entry(py_worker), parse_plugin_manifest(py_worker), "root")
            ]
        ),
        lambda source_id: {"id": source_id},
        sandbox=enforced_sandbox,
    )
    assert py_summary["permissions"] == [
        {"name": "data_dir", "mark": "enforced"},
        {"name": "network", "mark": "enforced"},
    ]

    # Archive daemon install_summary keeps permissions declared even when Python workers are sandboxed.
    archive_fields = archive_runtime("daemon")
    archive_fields["permissions"] = ["binaries", "network", "data_dir"]
    archive_plugin = _plugin("native_daemon", **archive_fields)
    archive_summary = install_summary(
        Closure(
            members=[
                Member(
                    _entry(archive_plugin),
                    parse_plugin_manifest(archive_plugin),
                    "root",
                )
            ]
        ),
        lambda source_id: {"id": source_id},
        sandbox=enforced_sandbox,
    )
    assert archive_summary["permissions"] == [
        {"name": "binaries", "mark": "declared"},
        {"name": "data_dir", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]
    assert archive_summary["members"][0]["permissions"] == [
        {"name": "binaries", "mark": "declared"},
        {"name": "data_dir", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]

    # Updating to an OCI plugin that adds permissions and a joining archive member marks both as declared.
    plain_python = _plugin("flaresolverr", "1.0.0", provides=["flaresolverr.v1"])
    oci_fields = oci_runtime("ghcr.io/flaresolverr/flaresolverr", "sha256:" + "3" * 64)
    oci_fields["permissions"] = ["docker", "network"]
    upgraded_oci = _plugin(
        "flaresolverr", "1.1.0", provides=["flaresolverr.v1"], **oci_fields
    )
    oci_delta = update_delta(
        {"installations": _installed(plain_python)},
        plain_python,
        _entry(upgraded_oci),
        Closure(
            members=[
                Member(
                    _entry(upgraded_oci),
                    parse_plugin_manifest(upgraded_oci),
                    "root",
                ),
                Member(
                    _entry(archive_plugin),
                    parse_plugin_manifest(archive_plugin),
                    "requires",
                ),
            ]
        ),
        sandbox=enforced_sandbox,
    )
    assert oci_delta["needs_consent"] is True
    assert oci_delta["added"]["permissions"] == [
        {"name": "docker", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]
    assert oci_delta["added"]["plugins"][0]["permissions"] == [
        {"name": "binaries", "mark": "declared"},
        {"name": "data_dir", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]

    # Updating to an archive daemon that adds permissions also marks them as declared.
    upgraded_archive = _plugin("native_daemon", "1.1.0", **archive_fields)
    plain_native = _plugin("native_daemon", "1.0.0")
    archive_delta = update_delta(
        {"installations": _installed(plain_native)},
        plain_native,
        _entry(upgraded_archive),
        Closure(
            members=[
                Member(
                    _entry(upgraded_archive),
                    parse_plugin_manifest(upgraded_archive),
                    "root",
                )
            ]
        ),
        sandbox=enforced_sandbox,
    )
    assert archive_delta["needs_consent"] is True
    assert archive_delta["added"]["permissions"] == [
        {"name": "binaries", "mark": "declared"},
        {"name": "data_dir", "mark": "declared"},
        {"name": "network", "mark": "declared"},
    ]


def test_update_delta_requires_consent_for_added_external_requirements(
    world, monkeypatch
):
    from provider_hub import service
    from provider_hub.consent import delta_text

    old = _plugin("addon", "1.0.0", requires=["host.media.v1"])
    same = _plugin("addon", "1.1.0", requires=["host.media.v1"])
    _update_world(world, old, same)
    unchanged = _delta()
    assert unchanged["needs_consent"] is False
    assert unchanged["added"]["external_requirements"] == []

    # Self-provided capabilities do not count as new external requirements.
    self_provided = _plugin(
        "addon",
        "1.1.0",
        requires=["host.media.v1", "addon.self.v1"],
        provides=["addon.self.v1"],
    )
    _update_world(world, old, self_provided)
    assert _delta()["needs_consent"] is False
    assert _delta()["added"]["external_requirements"] == []

    # Adding a host capability or non-host requirement triggers consent and updates digest.
    added_manifest = _plugin(
        "addon",
        "1.1.0",
        requires=["host.media.v1", "llm.openai.v1", "host.events.v1"],
    )
    _update_world(world, old, added_manifest)
    delta = _delta()
    assert delta["needs_consent"] is True
    assert delta["added"]["external_requirements"] == [
        "host.events.v1",
        "llm.openai.v1",
    ]
    assert delta["digest"] != unchanged["digest"]
    text = delta_text(delta)
    assert "host.events.v1" in text and "llm.openai.v1" in text

    different_manifest = _plugin(
        "addon",
        "1.1.0",
        requires=["host.media.v1", "host.jobs.v1"],
    )
    _update_world(world, old, different_manifest)
    assert _delta()["digest"] != delta["digest"]

    _update_world(world, old, added_manifest)
    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: (
            staged.append(manifest["version"]) or {"state": "staged"}
        ),
    )
    refused = service.apply_update("addon")
    assert staged == []
    assert "host.events.v1" in refused["last_error"]
    service.apply_update("addon", consent_digest=delta["digest"])
    assert staged == ["1.1.0"]


def test_update_delta_and_summary_cover_schema1_legacy_capability_flags(
    world, monkeypatch
):
    from provider_hub import service
    from provider_hub.closure import Closure, Member
    from provider_hub.consent import delta_text, install_summary
    from provider_hub.plugin_manifest import parse_plugin_manifest

    v1_plain = provider_manifest_v1("legacysub", "1.0.0")
    v1_same = provider_manifest_v1("legacysub", "1.1.0")
    _update_world(world, v1_plain, v1_same)
    unchanged = service.update_consent("legacysub")
    assert unchanged is not None
    assert unchanged["needs_consent"] is False
    assert unchanged["added"]["external_requirements"] == []

    v1_flagged = provider_manifest_v1(
        "legacysub",
        "1.2.0",
        host_workflow=True,
        host_translation=True,
        anti_captcha=True,
    )
    _update_world(world, v1_plain, v1_flagged)
    delta = service.update_consent("legacysub")
    assert delta is not None
    assert delta["needs_consent"] is True
    assert delta["added"]["external_requirements"] == [
        "host.captcha.v1",
        "host.plugins.v1",
        "host.translation.v1",
    ]
    assert delta["digest"] != unchanged["digest"]
    text = delta_text(delta)
    assert "host.plugins.v1" in text and "host.captcha.v1" in text

    staged = []
    monkeypatch.setattr(
        service,
        "stage_install",
        lambda manifest, **kwargs: (
            staged.append(manifest["version"]) or {"state": "staged"}
        ),
    )
    refused = service.apply_update("legacysub")
    assert staged == []
    assert "host.plugins.v1" in refused["last_error"]
    service.apply_update("legacysub", consent_digest=delta["digest"])
    assert staged == ["1.2.0"]

    # Migrating a legacy flag to an equivalent schema-2 requires entry asks nothing new.
    v1_wf = provider_manifest_v1("legacysub", "1.2.0", host_workflow=True)
    v2_wf = provider_manifest_v2("legacysub", "2.0.0", requires=["host.plugins.v1"])
    _update_world(world, v1_wf, v2_wf)
    migrated = service.update_consent("legacysub")
    assert migrated is not None
    assert migrated["needs_consent"] is False
    assert migrated["added"]["external_requirements"] == []

    # install_summary reflects legacy flags in external_requirements and digest.
    summary_plain = install_summary(
        Closure(
            members=[Member(_entry(v1_plain), parse_plugin_manifest(v1_plain), "root")]
        ),
        lambda src: {"id": src},
    )
    summary_wf = install_summary(
        Closure(members=[Member(_entry(v1_wf), parse_plugin_manifest(v1_wf), "root")]),
        lambda src: {"id": src},
    )
    assert summary_plain["external_requirements"] == []
    assert summary_wf["external_requirements"] == ["host.plugins.v1"]
    assert summary_wf["digest"] != summary_plain["digest"]


def test_update_delta_requires_consent_for_added_ui_panels(world):
    from provider_hub.consent import delta_text

    ui_files = {"ui/index.html": "b" * 64}
    base = _plugin("addon", "1.0.0", files=ui_files)
    with_settings = _plugin(
        "addon",
        "1.1.0",
        files=ui_files,
        ui={
            "entry": "ui/index.html",
            "settings_panel": {"label": "Settings"},
        },
    )
    _update_world(world, base, with_settings)
    delta_settings = _delta()
    assert delta_settings["needs_consent"] is True
    assert delta_settings["added"]["ui_panels"] == ["settings_panel"]
    assert "settings_panel" in delta_text(delta_settings)

    # Keeping the same panel asks nothing new.
    _update_world(world, with_settings, with_settings | {"version": "1.1.1"})
    unchanged = _delta()
    assert unchanged["needs_consent"] is False
    assert unchanged["added"]["ui_panels"] == []

    # Adding a media_panel triggers consent and changes the digest.
    with_both = _plugin(
        "addon",
        "1.2.0",
        files=ui_files,
        ui={
            "entry": "ui/index.html",
            "settings_panel": {"label": "Settings"},
            "media_panel": {"label": "Inspector", "media_types": ["movie"]},
        },
    )
    _update_world(world, with_settings, with_both)
    delta_media = _delta()
    assert delta_media["needs_consent"] is True
    assert delta_media["added"]["ui_panels"] == ["media_panel"]
    assert delta_media["digest"] != unchanged["digest"]
    assert "media_panel" in delta_text(delta_media)


def test_update_delta_ui_panel_tokens_and_digest_compat(world):
    from provider_hub.consent import delta_text

    ui_files = {
        "ui/index.html": "b" * 64,
        "ui/page.html": "c" * 64,
        "ui/widget.html": "d" * 64,
    }
    base = _plugin("addon", "1.0.0", files=ui_files)
    legacy_one = _plugin(
        "addon",
        "1.1.0",
        files=ui_files,
        ui={
            "entry": "ui/index.html",
            "settings_panel": {"label": "Settings"},
            "media_panel": {"label": "Inspector", "media_types": ["movie"]},
        },
    )
    legacy_four = _plugin(
        "addon",
        "1.1.0",
        files=ui_files,
        ui={
            "entry": "ui/index.html",
            "settings_panel": {"label": "Settings"},
            "media_panel": {
                "label": "Inspector",
                "media_types": ["movie", "series", "source", "sports"],
            },
        },
    )
    _update_world(world, base, legacy_one)
    delta_one = _delta()
    _update_world(world, base, legacy_four)
    delta_four = _delta()
    assert delta_one["added"]["ui_panels"] == ["media_panel", "settings_panel"]
    assert delta_four["added"]["ui_panels"] == ["media_panel", "settings_panel"]
    assert delta_four["digest"] == delta_one["digest"]

    _update_world(world, legacy_one, legacy_four | {"version": "1.1.1"})
    assert _delta()["needs_consent"] is False

    with_extra_media = _plugin(
        "addon",
        "1.2.0",
        files=ui_files,
        ui={
            "entry": "ui/index.html",
            "settings_panel": {"label": "Settings"},
            "media_panel": {
                "label": "Inspector",
                "media_types": [
                    "movie",
                    "series",
                    "source",
                    "sports",
                    "episode",
                    "sports_event",
                ],
            },
        },
    )
    _update_world(world, legacy_four, with_extra_media)
    delta_extra = _delta()
    assert delta_extra["needs_consent"] is True
    assert delta_extra["added"]["ui_panels"] == [
        "media_panel:episode",
        "media_panel:sports_event",
    ]
    extra_text = delta_text(delta_extra)
    assert "episode detail panel" in extra_text
    assert "sports event detail panel" in extra_text

    with_slots = _plugin(
        "addon",
        "1.3.0",
        files=ui_files,
        ui={
            "entry": "ui/index.html",
            "settings_panel": {"label": "Settings"},
            "media_panel": with_extra_media["ui"]["media_panel"],
            "pages": [{"id": "board", "label": "Board", "entry": "ui/page.html"}],
            "widgets": [{"id": "stats", "label": "Stats", "entry": "ui/widget.html"}],
        },
    )
    _update_world(world, with_extra_media, with_slots)
    delta_slots = _delta()
    assert delta_slots["needs_consent"] is True
    assert delta_slots["added"]["ui_panels"] == [
        "dashboard_widget:stats",
        "page:board",
    ]
    slots_text = delta_text(delta_slots)
    assert "dashboard widget (stats)" in slots_text
    assert "sidebar page (board)" in slots_text

    _update_world(world, with_slots, with_slots | {"version": "1.3.1"})
    still_same = _delta()
    assert still_same["needs_consent"] is False
    assert still_same["added"]["ui_panels"] == []
