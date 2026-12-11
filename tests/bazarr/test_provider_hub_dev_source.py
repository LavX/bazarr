# coding=utf-8
"""The development install path: one named community source may carry plugins of a new kind, untrusted."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from plugin_platform_helpers import service_manifest, write_state
from test_provider_hub import _AdvertisementResponse, _FakeResponse, _git_advertisement

PLUGIN = "devtranslator"
SOURCE = "branch-catalog"
SOURCE_URL = "https://github.com/example/providers/blob/main/catalog.json"


@pytest.fixture(autouse=True)
def _legacy_catalog_host(monkeypatch):
    # These tests stub the legacy catalog only. They model a host that trusts no root, so the refresh
    # never asks for the signed files; the signed feed and the shipped root are covered in
    # test_provider_hub_signed_feed.py and test_provider_hub_signing.py.
    from provider_hub import signing_roots

    monkeypatch.setattr(signing_roots, "SIGNING_ROOTS", {})


def _plugin(version="1.0.0"):
    return service_manifest(PLUGIN, version)


@pytest.fixture
def served(monkeypatch):
    """A community catalog on a branch that lists a plugin of a new kind, and an official one that lists nothing."""

    def fake_get(url, timeout, **_kwargs):
        if url.endswith("/info/refs?service=git-upload-pack"):
            return _AdvertisementResponse(
                _git_advertisement([("d" * 40, "refs/heads/main")])
            )
        if "LavX/bazarr-provider-catalog" in url:
            return _FakeResponse({"providers": []})
        return _FakeResponse({"providers": [], "plugins": [{"manifest": _plugin()}]})

    monkeypatch.setattr("provider_hub.service.requests.get", fake_get)


@pytest.fixture
def hub(tmp_path, monkeypatch, service_kind, served):
    from provider_hub.service import add_catalog_source

    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(write_state(tmp_path / "state.json"))
    )
    monkeypatch.delenv("BAZARR_DEV_PLUGIN_SOURCE", raising=False)
    add_catalog_source(SOURCE, SOURCE_URL)
    add_catalog_source(
        "another", "https://github.com/example/other/blob/main/catalog.json"
    )
    return SimpleNamespace(tmp_path=tmp_path)


def _refresh():
    from provider_hub.service import refresh_catalog

    refresh_catalog()


def _stored():
    from provider_hub.state import load_state

    return {
        entry["source"]: entry for entry in load_state()["catalog_entries"].values()
    }


def test_with_the_variable_unset_community_sources_still_carry_new_kinds_untrusted(hub):
    _refresh()

    entries = _stored()
    assert set(entries) == {SOURCE, "another"}
    assert all(
        entry["trusted"] is False and entry["provider_id"] == PLUGIN
        for entry in entries.values()
    )


def test_with_the_variable_set_only_the_named_source_is_marked_development(
    hub, monkeypatch
):
    from provider_hub.service import list_catalog

    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    _refresh()

    entries = _stored()
    assert set(entries) == {SOURCE, "another"}
    assert (
        entries[SOURCE]["trusted"] is False and entries[SOURCE]["provider_id"] == PLUGIN
    )
    catalog = list_catalog()
    dev_flags = {
        entry["source"]: entry["development_source"] for entry in catalog["entries"]
    }
    assert dev_flags == {SOURCE: True, "another": False}


def test_the_entry_and_the_source_are_marked_as_development(hub, monkeypatch):
    from provider_hub.service import list_catalog

    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    _refresh()

    catalog = list_catalog()
    flags = {
        source["id"]: source["development_source"] for source in catalog["sources"]
    }
    assert flags == {
        "official": False,
        "official_plugins": False,
        SOURCE: True,
        "another": False,
    }
    assert all(not e.get("blocked_reason") for e in catalog["entries"])


def test_the_official_source_is_untouched_whether_or_not_the_variable_is_set(
    hub, monkeypatch
):
    from provider_hub.state import load_state

    _refresh()
    unset = {
        key: value
        for key, value in load_state()["catalog_sources"]["official"].items()
        if key not in ("last_attempted_at", "last_checked_at")
    }
    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    _refresh()
    state = load_state()
    official = {
        key: value
        for key, value in state["catalog_sources"]["official"].items()
        if key not in ("last_attempted_at", "last_checked_at")
    }

    assert official == unset
    # No latch and no counter, which only the official source has.
    assert not state.get("catalog_feeds")
    assert not (hub.tmp_path / "plugins" / "feed-counter.json").exists()


def test_the_official_source_cannot_be_named_as_the_development_source(
    hub, monkeypatch
):
    from provider_hub import dev_source
    from provider_hub.service import list_catalog

    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", "official")

    assert dev_source.is_dev_source("official", {"official": True}) is False
    assert dev_source.is_dev_source("official_plugins", {"official": True}) is False
    assert (
        dev_source.is_dev_source("lookalike", {"name": "lookalike", "official": True})
        is False
    )
    _refresh()
    flags = {
        source["id"]: source["development_source"]
        for source in list_catalog()["sources"]
    }
    assert flags == {
        "official": False,
        "official_plugins": False,
        SOURCE: False,
        "another": False,
    }
    assert "official" not in {entry["source"] for entry in _stored_all()}
    assert "official_plugins" not in {entry["source"] for entry in _stored_all()}


def _digest():
    from provider_hub.service import install_consent

    return install_consent(SOURCE, PLUGIN, "1.0.0", catalog_list="plugins")["digest"]


@pytest.fixture
def staging(hub, monkeypatch):
    monkeypatch.setattr("provider_hub.consent.sandbox_status", lambda: {})
    from provider_hub import kinds, service

    class FakeEnvironment:
        def __init__(self, root):
            self.root = root

        def install(self, validated, timeout=None):
            env_dir = self.root / "envs" / validated.provider_id / validated.version
            (env_dir / "bin").mkdir(parents=True, exist_ok=True)
            (env_dir / "bin" / "python").write_text("", encoding="utf-8")
            return env_dir

    def fake_fetch(manifest, deadline=None):
        bundle_dir = (
            service.provider_hub_dir()
            / "bundles"
            / manifest.provider_id
            / manifest.version
            / ("b" * 40)
        )
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "service.py").write_bytes(b"class Service: pass\n")
        return bundle_dir

    monkeypatch.setattr(service, "_fetch_bundle", fake_fetch)
    monkeypatch.setattr(service, "PluginEnvironment", FakeEnvironment)
    monkeypatch.setattr(
        service, "python_executable", lambda env_path: Path(env_path) / "bin" / "python"
    )
    monkeypatch.setattr(
        kinds.get_kind("test_service"), "attach_policy", kinds.ATTACH_ON_RESTART
    )


def test_an_install_from_the_development_source_is_untrusted_and_badged(
    staging, monkeypatch
):
    from provider_hub.service import install_catalog_entry, list_installations

    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    _refresh()

    row = install_catalog_entry(SOURCE, PLUGIN, "1.0.0", consent_digest=_digest())

    assert row["state"] == "staged" and row["trusted"] is False
    [listed] = list_installations()
    assert listed["trusted"] is False and listed["source_id"] == SOURCE
    assert listed["development_source"] is True and listed["source_name"] == SOURCE


def test_after_the_variable_is_unset_the_install_stays_and_keeps_receiving_updates(
    staging, monkeypatch
):
    from provider_hub.service import (
        _latest_catalog_manifest,
        install_catalog_entry,
        list_installations,
    )
    from provider_hub.state import load_state

    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    _refresh()
    install_catalog_entry(SOURCE, PLUGIN, "1.0.0", consent_digest=_digest())
    monkeypatch.delenv("BAZARR_DEV_PLUGIN_SOURCE")

    [listed] = list_installations()
    assert listed["development_source"] is False and listed["trusted"] is False
    latest = _latest_catalog_manifest(
        load_state(), PLUGIN, "0.9.0", SOURCE, "plugins", installed_kind="test_service"
    )
    assert latest is not None and latest["version"] == "1.0.0"


def test_the_consent_summary_names_the_development_source(hub, monkeypatch):
    from provider_hub.service import install_consent

    monkeypatch.setattr("provider_hub.consent.sandbox_status", lambda: {})
    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    _refresh()

    [member] = install_consent(SOURCE, PLUGIN, "1.0.0", catalog_list="plugins")[
        "members"
    ]

    assert member["source"]["development"] is True
    assert (
        member["source"]["official"] is False and member["source"]["trusted"] is False
    )


def test_the_status_page_reports_the_source_while_it_is_set(monkeypatch):
    from api.system import status

    monkeypatch.setenv("BAZARR_VERSION", "2.8.0")
    monkeypatch.setattr(status, "get_sonarr_info", SimpleNamespace(version=lambda: ""))
    monkeypatch.setattr(status, "get_radarr_info", SimpleNamespace(version=lambda: ""))
    monkeypatch.setattr(
        status, "get_sportarr_info", SimpleNamespace(version=lambda: "")
    )
    monkeypatch.setattr(status, "media_server_statuses", lambda: [])
    handler = status.SystemStatus.get
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__

    monkeypatch.delenv("BAZARR_DEV_PLUGIN_SOURCE", raising=False)
    assert handler(status.SystemStatus())["data"]["dev_plugin_source"] is None
    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    assert handler(status.SystemStatus())["data"]["dev_plugin_source"] == SOURCE


def test_the_development_source_is_read_again_when_its_commit_did_not_move(
    tmp_path, monkeypatch, service_kind
):
    from provider_hub.service import add_catalog_source, refresh_catalog
    from test_provider_hub import _manifest

    def fake_get(url, timeout, **_kwargs):
        if url.endswith("/info/refs?service=git-upload-pack"):
            return _AdvertisementResponse(
                _git_advertisement([("d" * 40, "refs/heads/main")])
            )
        if "LavX/bazarr-provider-catalog" in url:
            return _FakeResponse({"providers": []})
        return _FakeResponse(
            {
                "providers": [{"manifest": _manifest(provider_id="devsubs")}],
                "plugins": [{"manifest": _plugin()}],
            }
        )

    monkeypatch.setattr("provider_hub.service.requests.get", fake_get)
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(write_state(tmp_path / "state.json"))
    )
    monkeypatch.delenv("BAZARR_DEV_PLUGIN_SOURCE", raising=False)
    add_catalog_source(SOURCE, SOURCE_URL)
    refresh_catalog()
    # Its subtitle provider is stored, its plugin is not, and the commit stays the same.
    assert {entry["provider_id"] for entry in _stored_all()} == {"devsubs", PLUGIN}

    monkeypatch.setenv("BAZARR_DEV_PLUGIN_SOURCE", SOURCE)
    refresh_catalog()

    assert {entry["provider_id"] for entry in _stored_all()} == {"devsubs", PLUGIN}


def _stored_all():
    from provider_hub.state import load_state

    return [
        entry
        for entry in load_state()["catalog_entries"].values()
        if entry["source"] == SOURCE
    ]
