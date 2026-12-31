# coding=utf-8
"""Dual-catalog split coverage: separate official provider and plugin catalogs, scoping, counters, revocations, migration, and floor seeding."""

import json

import pytest
from flask import Flask

from plugin_platform_helpers import (
    SERVICE_KIND,
    provider_manifest_v1,
    service_manifest,
    verified_official_source,
    write_state,
)
from provider_hub_state_engines import hub_engine, hub_store  # noqa: F401
from signed_feed_helpers import HEAD, OLDER, SignedWorld
from test_provider_hub import (
    _AdvertisementResponse,
    _FakeResponse,
    _git_advertisement,
    _manifest,
)
from test_provider_hub_floor import _builder as _floor_builder
from test_provider_hub_signing import Keys

API_KEY = "split-catalog-test-key"  # pragma: allowlist secret


@pytest.fixture
def split_client(monkeypatch, tmp_path, service_kind):
    import requests

    def no_network(session, method, url, **kwargs):
        if method.lower() == "get" and url.endswith("announcements.json"):
            response = requests.Response()
            response.status_code = 200
            response._content = b"[]"
            return response
        raise AssertionError(
            f"Unexpected network access during split catalog tests: {url}"
        )

    monkeypatch.setattr(requests.Session, "request", no_network)
    monkeypatch.setattr(
        "app.check_update._fetch_repo_releases", lambda *args, **kwargs: []
    )
    from api import api_bp

    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=API_KEY)
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE",
        str(
            write_state(
                tmp_path / "state.json",
                catalog_sources={
                    "official": verified_official_source(
                        last_checked_at="2026-01-01T00:00:00Z"
                    ),
                    "official_plugins": verified_official_source(
                        id="official_plugins",
                        name="Official Bazarr Plugin Catalog",
                        scope="plugins",
                        url="https://github.com/LavX/bazarr-plugin-catalog/blob/main/catalog.json",
                        last_checked_at="2026-01-01T00:00:00Z",
                    ),
                },
                catalog_entries={
                    "official:providerhub:1.0.0": {
                        "source": "official",
                        "source_name": "Official Bazarr Provider Catalog",
                        "provider_id": "providerhub",
                        "name": "Provider Hub",
                        "version": "1.0.0",
                        "trusted": True,
                        "manifest": provider_manifest_v1("providerhub"),
                    },
                    "official_plugins:plugins:exampleservice:1.0.0": {
                        "source": "official_plugins",
                        "source_name": "Official Bazarr Plugin Catalog",
                        "provider_id": "exampleservice",
                        "plugin_id": "exampleservice",
                        "kind": SERVICE_KIND,
                        "name": "Exampleservice",
                        "version": "1.0.0",
                        "trusted": True,
                        "manifest": service_manifest("exampleservice"),
                        "catalog_list": "plugins",
                    },
                },
            )
        ),
    )
    app = Flask("test_plugin_catalog_split")
    app.config["SECRET_KEY"] = "split-secret"
    app.register_blueprint(api_bp, url_prefix="/api")
    return app.test_client()


def test_default_and_normalized_state_seed_both_official_sources_and_backfill_custom_scope():
    from provider_hub.state import (
        CATALOG_SCOPE_PLUGINS,
        CATALOG_SCOPE_PROVIDERS,
        OFFICIAL_CATALOG_SOURCE_ID,
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
        _normalized_state,
        default_state,
    )

    defaults = default_state()
    sources = defaults["catalog_sources"]
    assert set(sources) == {
        OFFICIAL_CATALOG_SOURCE_ID,
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
    }
    assert sources[OFFICIAL_CATALOG_SOURCE_ID]["scope"] == CATALOG_SCOPE_PROVIDERS
    assert sources[OFFICIAL_PLUGIN_CATALOG_SOURCE_ID]["scope"] == CATALOG_SCOPE_PLUGINS

    legacy = {
        "catalog_sources": {
            "official": {
                "id": "official",
                "name": "Official",
                "type": "github",
                "url": "https://example.invalid",
            },
            "community_custom": {
                "id": "community_custom",
                "name": "Community",
                "type": "github",
                "url": "https://github.com/example/providers/blob/main/catalog.json",
            },
        },
        "catalog_entries": {},
        "installations": {},
    }
    normalized = _normalized_state(legacy)
    assert (
        normalized["catalog_sources"][OFFICIAL_CATALOG_SOURCE_ID]["scope"]
        == CATALOG_SCOPE_PROVIDERS
    )
    assert (
        normalized["catalog_sources"][OFFICIAL_PLUGIN_CATALOG_SOURCE_ID]["scope"]
        == CATALOG_SCOPE_PLUGINS
    )
    assert (
        normalized["catalog_sources"]["community_custom"]["scope"]
        == CATALOG_SCOPE_PROVIDERS
    )


def test_catalog_routes_and_source_mutations_are_scoped_and_official_delete_is_refused(
    split_client,
):
    headers = {"X-API-KEY": API_KEY}

    provider_catalog = split_client.get(
        "/api/provider-hub/catalog", headers=headers
    ).get_json()
    plugin_catalog = split_client.get(
        "/api/plugins/catalog", headers=headers
    ).get_json()
    assert [src["id"] for src in provider_catalog["sources"]] == ["official"]
    assert [entry["provider_id"] for entry in provider_catalog["entries"]] == [
        "providerhub"
    ]
    assert [src["id"] for src in plugin_catalog["sources"]] == ["official_plugins"]
    assert [entry["provider_id"] for entry in plugin_catalog["entries"]] == [
        "exampleservice"
    ]

    add_provider = split_client.post(
        "/api/provider-hub/catalog/sources",
        headers=headers,
        json={
            "name": "custom_providers",
            "url": "https://github.com/example/p-cat/blob/main/catalog.json",
        },
    )
    add_plugin = split_client.post(
        "/api/plugins/catalog/sources",
        headers=headers,
        json={
            "name": "custom_plugins",
            "url": "https://github.com/example/g-cat/blob/main/catalog.json",
        },
    )
    assert (
        add_provider.status_code == 200
        and add_provider.get_json()["scope"] == "providers"
    )
    assert add_plugin.status_code == 200 and add_plugin.get_json()["scope"] == "plugins"

    assert {
        src["id"]
        for src in split_client.get(
            "/api/provider-hub/catalog", headers=headers
        ).get_json()["sources"]
    } == {
        "official",
        "custom_providers",
    }
    assert {
        src["id"]
        for src in split_client.get("/api/plugins/catalog", headers=headers).get_json()[
            "sources"
        ]
    } == {
        "official_plugins",
        "custom_plugins",
    }

    assert (
        split_client.delete(
            "/api/provider-hub/catalog/sources/official", headers=headers
        ).status_code
        == 404
    )
    assert (
        split_client.delete(
            "/api/plugins/catalog/sources/official_plugins", headers=headers
        ).status_code
        == 404
    )
    assert (
        split_client.delete(
            "/api/plugins/catalog/sources/official", headers=headers
        ).status_code
        == 404
    )
    assert (
        split_client.delete(
            "/api/plugins/catalog/sources/custom_plugins", headers=headers
        ).status_code
        == 204
    )
    assert [
        src["id"]
        for src in split_client.get("/api/plugins/catalog", headers=headers).get_json()[
            "sources"
        ]
    ] == [
        "official_plugins",
    ]


def test_list_catalog_auto_refresh_only_refreshes_in_scope_sources(
    tmp_path, monkeypatch
):
    from provider_hub.service import list_catalog

    requested = []

    def fake_get(url, timeout, **_kwargs):
        requested.append(url)
        if url.endswith("/info/refs?service=git-upload-pack"):
            return _AdvertisementResponse(
                _git_advertisement([("c" * 40, "refs/heads/main")])
            )
        return _FakeResponse(
            {"providers": [{"manifest": _manifest(provider_id="scopedhub")}]}
        )

    monkeypatch.setattr("provider_hub.service.requests.get", fake_get)
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "state.json"))

    result = list_catalog(auto_refresh=True, scope="providers")
    assert any("LavX/bazarr-provider-catalog" in url for url in requested)
    assert not any("LavX/bazarr-plugin-catalog" in url for url in requested)
    assert [src["id"] for src in result["sources"]] == ["official"]


def test_plugin_hub_catalog_url_env_overrides_only_official_plugins():
    from provider_hub.state import (
        DEFAULT_OFFICIAL_CATALOG_URL,
        DEFAULT_OFFICIAL_PLUGIN_CATALOG_URL,
        OFFICIAL_CATALOG_URL_ENV,
        OFFICIAL_PLUGIN_CATALOG_URL_ENV,
        _official_catalog_url,
    )

    fork_url = "https://github.com/someone/bazarr-plugin-catalog/blob/beta/catalog.json"
    env = {
        OFFICIAL_PLUGIN_CATALOG_URL_ENV: fork_url,
    }
    assert (
        _official_catalog_url(
            env,
            env_var=OFFICIAL_PLUGIN_CATALOG_URL_ENV,
            default_url=DEFAULT_OFFICIAL_PLUGIN_CATALOG_URL,
        )
        == fork_url
    )
    assert (
        _official_catalog_url(
            env,
            env_var=OFFICIAL_CATALOG_URL_ENV,
            default_url=DEFAULT_OFFICIAL_CATALOG_URL,
        )
        == DEFAULT_OFFICIAL_CATALOG_URL
    )


def test_per_source_feed_counters_and_revocations_preserve_legacy_and_enforce_union(
    tmp_path, monkeypatch
):
    from provider_hub import catalog_feed, revocation
    from provider_hub.catalog_feed import ChannelRecord
    from provider_hub.service import _revocation_refusal
    from provider_hub.state import (
        OFFICIAL_CATALOG_SOURCE_ID,
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
        default_state,
    )

    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "state.json"))

    # Legacy single-source files remain readable under OFFICIAL_CATALOG_SOURCE_ID.
    counter_path = catalog_feed.counter_file()
    counter_path.parent.mkdir(parents=True, exist_ok=True)
    counter_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "channels": {"main": {"signed_version": 7, "key_file_version": 1}},
            }
        ),
        encoding="utf-8",
    )
    catalog_feed.write_counter_file(
        {"main": ChannelRecord(12, 2)},
        source_id=OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
    )
    assert catalog_feed.read_counter_file(OFFICIAL_CATALOG_SOURCE_ID) == {
        "main": ChannelRecord(7, 1)
    }
    assert catalog_feed.read_counter_file(OFFICIAL_PLUGIN_CATALOG_SOURCE_ID) == {
        "main": ChannelRecord(12, 2)
    }

    # Per-source revocation mirrors combine across both official catalogs for runtime enforcement.
    mirror_path = revocation.mirror_path()
    mirror_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "channels": {
                    "main": {
                        "signed_version": 4,
                        "entries": [
                            {
                                "id": "badprovider",
                                "version": "1.0.0",
                                "reason": "Provider leak",
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    revocation.write_mirror(
        {
            "main": revocation.ChannelList(
                signed_version=9,
                entries=revocation.parse(
                    [{"id": "badplugin", "version": "2.0.0", "reason": "Plugin bug"}]
                ),
            )
        },
        source_id=OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
    )
    state = default_state()
    enforced = {
        (item.plugin_id, item.version) for item in revocation.runtime_entries(state)
    }
    assert enforced == {("badprovider", "1.0.0"), ("badplugin", "2.0.0")}
    assert "Provider leak" in (_revocation_refusal(state, "badprovider", "1.0.0") or "")
    assert "Plugin bug" in (_revocation_refusal(state, "badplugin", "2.0.0") or "")


def test_rc_migration_rebinds_non_provider_history_for_rollback_and_allows_legacy_ancestry_until_update(
    hub_store,  # noqa: F811
    hub_engine,  # noqa: F811
    tmp_path,
    monkeypatch,
    service_kind,
):
    from provider_hub import catalog_feed, releases, service, state, state_store

    root = tmp_path / "provider_hub"
    monkeypatch.setattr(state, "state_file", lambda: root / "state.json")
    monkeypatch.setattr(
        catalog_feed,
        "counter_file",
        lambda: root / "plugins" / catalog_feed.COUNTER_FILE_NAME,
    )
    monkeypatch.setattr("provider_hub.consent.sandbox_status", lambda: {})

    prev = service_manifest("rcservice", "1.0.0")
    prev["source"] = {
        "type": "github",
        "repo": "LavX/bazarr-provider-catalog",
        "ref": "main",
        "commit": OLDER,
    }
    curr = service_manifest("rcservice", "2.0.0")
    curr["source"] = {
        "type": "github",
        "repo": "LavX/bazarr-provider-catalog",
        "ref": "main",
        "commit": OLDER,
    }
    bundles = {}
    interps = {}
    for manifest in (prev, curr):
        bundle = root / "bundles" / "rcservice" / manifest["version"]
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "service.py").write_bytes(b"class Service: pass\n")
        interp = root / "envs" / "rcservice" / manifest["version"] / "bin" / "python"
        interp.parent.mkdir(parents=True, exist_ok=True)
        interp.write_text("", encoding="utf-8")
        bundles[manifest["version"]] = str(bundle)
        interps[manifest["version"]] = str(interp)

    # Seed pre-split RC database state: active v2.0.0 + retired v1.0.0 both recorded on "official".
    doc = {
        "catalog_sources": {"official": verified_official_source()},
        "catalog_entries": {},
        "installations": {
            "rcservice": {
                "provider_id": "rcservice",
                "name": "Rcservice",
                "kind": SERVICE_KIND,
                "state": "active",
                "pending_restart": False,
                "trusted": True,
                "origin": "catalog",
                "source_id": "official",
                "source_bound": True,
                "enabled": True,
                "active_version": "1.0.0",
                "active_path": bundles["1.0.0"],
                "python_path": interps["1.0.0"],
                "manifest": prev,
                "previous_source": {
                    "source_id": "official",
                    "origin": "catalog",
                    "source_bound": True,
                },
            }
        },
        "kept_data": {
            "rcservice": {
                "kind": SERVICE_KIND,
                "source_id": "official",
                "origin": "catalog",
            }
        },
        "jobs": [],
    }
    state.save_state(doc)
    # Upgrade installation to v2.0.0 still on "official" before the split runs.
    doc["installations"]["rcservice"].update(
        active_version="2.0.0",
        active_path=bundles["2.0.0"],
        python_path=interps["2.0.0"],
        manifest=curr,
    )
    state.save_state(doc)

    loaded = state.load_state()
    row = loaded["installations"]["rcservice"]
    assert row["source_id"] == "official_plugins"
    assert row["previous_source"]["source_id"] == "official_plugins"
    assert loaded["kept_data"]["rcservice"]["source_id"] == "official_plugins"
    assert (
        state_store.list_releases("rcservice", states=(releases.RETIRED,))[0].source_id
        == "official"
    )

    # Legacy OFFICIAL_CATALOG_REPO ancestry grace keeps trusted=True across an offline/split refresh
    # as long as OLDER is an ancestor on LavX/bazarr-provider-catalog.
    prov_world = SignedWorld(monkeypatch, repo="LavX/bazarr-provider-catalog")
    prov_world.ancestors.add(OLDER)
    prov_world.publish(providers=[provider_manifest_v1("examplehub", version="1.0.0")])
    service.refresh_catalog(source_ids={"official"})
    assert state.load_state()["installations"]["rcservice"]["trusted"] is True

    # Pre-split retired release rollback succeeds seamlessly under official_plugins.
    preview = service.rollback_preview("rcservice")
    assert preview["previous_version"] == "1.0.0" and preview["blocked_reason"] is None
    result = service.rollback_release(
        "rcservice",
        expected_version="1.0.0",
        confirmation_identity=preview["confirmation_identity"],
    )
    assert result.outcome == service.ACTIVATED and result.version == "1.0.0"
    assert (
        state.load_state()["installations"]["rcservice"]["source_id"]
        == "official_plugins"
    )


def test_plugin_catalog_floor_is_separate_from_provider_floor_and_seeds_signed_plugins(
    tmp_path, monkeypatch, service_kind
):
    from provider_hub import floor, signing_roots
    from provider_hub.service import refresh_catalog
    from provider_hub.state import (
        OFFICIAL_PLUGIN_CATALOG_REPO,
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
        load_state,
    )

    keys = Keys()
    monkeypatch.setattr(signing_roots, "SIGNING_ROOTS", dict(keys.roots))
    monkeypatch.setattr(signing_roots, "PLUGIN_SIGNING_ROOTS", dict(keys.roots))

    builder = _floor_builder()
    commit = HEAD
    payload = b"class Plugin: pass\n"
    manifest = service_manifest(
        "sampleplug", "1.0.0", file_payloads={"service.py": payload}
    )
    from test_provider_hub_floor import _signed_files

    signed_map = _signed_files(
        keys,
        source_commit=commit,
        plugins=[{"manifest": manifest}],
        providers=[],
    )
    data = {
        "catalog.json": json.dumps(
            {"schema_version": 2, "providers": [], "plugins": [{"manifest": manifest}]},
            indent=1,
        ).encode(),
        "plugins/sampleplug/service.py": payload,
        **signed_map,
    }
    lock = {
        "lock_version": 1,
        "repo": OFFICIAL_PLUGIN_CATALOG_REPO,
        "branch": "main",
        "commit": commit,
    }
    plugin_floor_dir = tmp_path / "plugin_catalog_floor"
    builder.write_floor(lock, data, plugin_floor_dir)

    monkeypatch.setenv("BAZARR_CATALOG_FLOOR", str(tmp_path / "missing_provider_floor"))
    monkeypatch.setenv("BAZARR_PLUGIN_CATALOG_FLOOR", str(plugin_floor_dir))
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(tmp_path / "state.json"))

    assert floor.floor_root(OFFICIAL_PLUGIN_CATALOG_SOURCE_ID) == plugin_floor_dir
    monkeypatch.setattr(
        "provider_hub.service.requests.get",
        lambda *_a, **_kw: (_ for _ in ()).throw(ConnectionError("offline")),
    )

    refresh_catalog(source_ids={OFFICIAL_PLUGIN_CATALOG_SOURCE_ID})
    after = load_state()
    src = after["catalog_sources"][OFFICIAL_PLUGIN_CATALOG_SOURCE_ID]
    assert src["catalog_status"] == floor.CATALOG_STATUS_BUNDLED
    assert src["trusted"] is True
    entries = [
        e
        for e in after["catalog_entries"].values()
        if e["source"] == OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
    ]
    assert [e["provider_id"] for e in entries] == ["sampleplug"]


def test_pre_split_staged_rollback_and_abandoned_community_stage_preserve_official_plugins_ownership(
    hub_store,  # noqa: F811
    hub_engine,  # noqa: F811
    tmp_path,
    monkeypatch,
    service_kind,
):
    from provider_hub import catalog_feed, releases, service, state, state_store
    from provider_hub.kinds import ATTACH_ON_RESTART

    monkeypatch.setattr(service_kind, "attach_policy", ATTACH_ON_RESTART)
    root = tmp_path / "provider_hub"
    monkeypatch.setattr(state, "state_file", lambda: root / "state.json")
    monkeypatch.setattr(
        catalog_feed,
        "counter_file",
        lambda: root / "plugins" / catalog_feed.COUNTER_FILE_NAME,
    )
    monkeypatch.setattr("provider_hub.consent.sandbox_status", lambda: {})

    prev = service_manifest("migratedsvc", "1.0.0")
    curr = service_manifest("migratedsvc", "2.0.0")
    bundles = {}
    interps = {}
    for manifest in (prev, curr):
        bundle = root / "bundles" / "migratedsvc" / manifest["version"]
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "service.py").write_bytes(b"class Service: pass\n")
        interp = root / "envs" / "migratedsvc" / manifest["version"] / "bin" / "python"
        interp.parent.mkdir(parents=True, exist_ok=True)
        interp.write_text("", encoding="utf-8")
        bundles[manifest["version"]] = str(bundle)
        interps[manifest["version"]] = str(interp)

    # Seed pre-split active v2.0.0 + retired v1.0.0 under "official", then stage rollback as pre-split.
    base_doc = {
        "catalog_sources": {"official": verified_official_source()},
        "catalog_entries": {},
        "installations": {
            "migratedsvc": {
                "provider_id": "migratedsvc",
                "name": "Migratedsvc",
                "kind": SERVICE_KIND,
                "state": "active",
                "pending_restart": False,
                "trusted": True,
                "origin": "catalog",
                "source_id": "official",
                "source_bound": True,
                "enabled": True,
                "active_version": "1.0.0",
                "active_path": bundles["1.0.0"],
                "python_path": interps["1.0.0"],
                "manifest": prev,
            }
        },
        "jobs": [],
    }
    state.save_state(base_doc)
    base_doc["installations"]["migratedsvc"].update(
        active_version="2.0.0",
        active_path=bundles["2.0.0"],
        python_path=interps["2.0.0"],
        manifest=curr,
    )
    state.save_state(base_doc)

    # Simulate a pre-split rollback binding hashed under "official" and written straight into DB + release row.
    pre_row = {**base_doc["installations"]["migratedsvc"], "source_id": "official"}
    pre_state = {
        "catalog_sources": {"official": verified_official_source()},
        **base_doc,
    }
    retired = state_store.list_releases("migratedsvc", states=(releases.RETIRED,))[0]
    active_slot = state_store.list_releases("migratedsvc", states=(releases.ACTIVE,))[0]
    active_identity = service._rollback_hash(
        (
            [pre_row.get(k) for k in service._ROLLBACK_ACTIVE_FIELDS],
            (
                active_slot.id,
                active_slot.created_at,
                "official",
                active_slot.origin,
                active_slot.catalog_registration,
            ),
        )
    )
    binding = {
        "release_id": retired.id,
        "confirmation_identity": service._rollback_confirmation(
            pre_state, pre_row, retired, legacy_source="official"
        ),
        "source_binding": service._rollback_source_binding(pre_state, pre_row),
        "active_identity": active_identity,
    }
    loaded = state.load_state()
    loaded["installations"]["migratedsvc"].update(
        {
            releases.STAGED_ROLLBACK: binding,
            "state": "staged",
            "pending_restart": True,
            "staged_version": "1.0.0",
            "staged_path": bundles["1.0.0"],
            "staged_python_path": interps["1.0.0"],
            "staged_manifest": prev,
        }
    )
    state.save_state(loaded)
    result = service.activate_release("migratedsvc", at_boot=True)
    assert result.outcome == service.ACTIVATED and result.version == "1.0.0"

    # Now cover Finding 2: abandoned staged community stage on top of pre-split official release keeps trusted=True.
    comm_doc = state.load_state()
    comm_doc["catalog_sources"]["community"] = {
        "id": "community",
        "name": "Community",
        "type": "github",
        "scope": "plugins",
        "url": "https://github.com/example/comm/blob/main/catalog.json",
        "enabled": True,
        "trusted": False,
        "registration": "reg-comm",
    }
    comm_doc["installations"]["migratedsvc"].update(
        {
            "state": "staged",
            "pending_restart": True,
            "source_id": "community",
            "trusted": False,
            "staged_version": "2.0.0",
            "staged_path": bundles["2.0.0"],
            "staged_python_path": interps["2.0.0"],
            "staged_manifest": curr,
            "previous_source": {
                "source_id": "official_plugins",
                "origin": "catalog",
                "source_bound": True,
                "trusted": True,
            },
        }
    )
    state.save_state(comm_doc)
    after_abandon = state.load_state()
    service._restore_active_source(
        after_abandon, "migratedsvc", after_abandon["installations"]["migratedsvc"]
    )
    restored_row = after_abandon["installations"]["migratedsvc"]
    assert restored_row["source_id"] == "official_plugins"
    assert restored_row["trusted"] is True
