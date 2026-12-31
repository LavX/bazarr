# coding=utf-8
"""Third-party custom plugins from community GitHub catalogs and local .zip packages."""

from __future__ import annotations

import io
import json
import zipfile

from pathlib import Path
from types import SimpleNamespace

import pytest

from plugin_platform_helpers import (
    service_manifest,
    verified_official_source,
    write_state,
)
from test_provider_hub import _AdvertisementResponse, _FakeResponse, _git_advertisement


def _translator_files():
    code = (
        "from bazarr_plugin_sdk.translator.v1 import TranslatorPlugin\n\n"
        "class CommunityTranslator(TranslatorPlugin):\n"
        "    def describe(self):\n"
        "        return {'backend_types': ['custom']}\n\n"
        "    async def translate(self, request, ctx):\n"
        "        return {'lines': request['lines']}\n"
    ).encode("utf-8")
    return {"custom_translator.py": code}


def _translator_manifest(
    plugin_id="community_translator",
    version="1.0.0",
    *,
    files=None,
    omit_source=False,
    local_source=False,
    capabilities=None,
):
    from provider_hub.kinds.translator import TRANSLATOR_KIND_API

    payloads = _translator_files() if files is None else files
    manifest = service_manifest(
        plugin_id,
        version,
        kind="translator",
        kind_api=TRANSLATOR_KIND_API,
        settings_version=1,
        settings={"fields": []},
        permissions=["network"],
        endpoints=["https://api.example.test:443"],
        entry_module="custom_translator",
        entry_class="CommunityTranslator",
        file_payloads=payloads,
        **(capabilities or {}),
    )
    if omit_source:
        manifest.pop("source", None)
    elif local_source:
        manifest["source"] = {"type": "local"}
    return manifest, payloads


def _make_zip(manifest, payloads, *, manifest_name="plugin.json", prefix=""):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{prefix}{manifest_name}", json.dumps(manifest))
        for rel_path, content in payloads.items():
            zf.writestr(f"{prefix}{rel_path}", content)
    return buf.getvalue()


@pytest.fixture
def isolated_hub(tmp_path, monkeypatch):
    from provider_hub import consent, service
    from provider_hub.kinds import translator as translator_kind
    from provider_hub.state import load_state
    from subtitles.tools.translate.runtime import worker_binding

    monkeypatch.setattr("provider_hub.signing_roots.SIGNING_ROOTS", {})
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(write_state(tmp_path / "state.json"))
    )
    translator_kind.register_translator_kind()
    monkeypatch.setattr(consent, "sandbox_status", lambda: {})
    monkeypatch.setattr(
        translator_kind,
        "_store",
        lambda: SimpleNamespace(
            plugin_disabled=lambda pid: SimpleNamespace(notices=[]),
            release_plugin=lambda pid: SimpleNamespace(notices=[]),
            delete_plugin_data=lambda pid: None,
            ensure_instance=lambda pid: None,
            move_newly_secret_values=lambda *args, **kwargs: None,
        ),
    )
    for fn in ("plugin_changed", "plugin_kept", "plugin_installed", "discard_folders"):
        monkeypatch.setattr(worker_binding, fn, lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_binding, "plugin_detached", lambda pid, grace: [])
    monkeypatch.setattr(
        worker_binding, "sweep_removed_plugins", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        worker_binding.TranslatorWorkers, "smoke", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(service, "_previous_workers_stopped", lambda: True)

    env_path = tmp_path / "envs" / "custom"
    interpreter = service.python_executable(env_path)
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        service.PluginEnvironment, "install", lambda *args, **kwargs: env_path
    )
    monkeypatch.setattr(service, "_smoke_validate_worker", lambda *args, **kwargs: None)
    return SimpleNamespace(tmp_path=tmp_path, load_state=load_state)


def test_community_catalog_installs_custom_translator_untrusted_behind_consent(
    isolated_hub, monkeypatch
):
    from provider_hub import service

    manifest, payloads = _translator_manifest()
    source_url = (
        "https://github.com/example/bazarr-community-plugins/blob/main/catalog.json"
    )

    def fake_get(url, timeout, **_kwargs):
        if url.endswith("/info/refs?service=git-upload-pack"):
            return _AdvertisementResponse(
                _git_advertisement([("d" * 40, "refs/heads/main")])
            )
        if "LavX/bazarr-provider-catalog" in url:
            return _FakeResponse({"providers": []})
        return _FakeResponse({"providers": [], "plugins": [{"manifest": manifest}]})

    monkeypatch.setattr("provider_hub.service.requests.get", fake_get)
    monkeypatch.setattr(
        service,
        "_fetch_github_bundle_file",
        lambda validated, rel_path, **kwargs: payloads[rel_path],
    )

    service.add_catalog_source("community", source_url)
    service.refresh_catalog()

    summary = service.install_consent(
        "community", "community_translator", "1.0.0", catalog_list="plugins"
    )
    assert summary["plugin"]["id"] == "community_translator"
    assert summary["members"][0]["source"]["official"] is False
    assert summary["members"][0]["source"]["trusted"] is False

    with pytest.raises(service.ProviderHubConsentError):
        service.install_catalog_entry("community", "community_translator", "1.0.0")

    installed = service.install_catalog_entry(
        "community",
        "community_translator",
        "1.0.0",
        consent_digest=summary["digest"],
    )
    assert installed["state"] == "active"
    assert installed["origin"] == "catalog"
    assert installed["source_id"] == "community"
    assert installed["trusted"] is False


@pytest.mark.parametrize("manifest_name", ["plugin.json", "provider.json"])
@pytest.mark.parametrize("source_mode", ["omitted", "local"])
def test_local_zip_translator_lifecycle_and_consent(
    isolated_hub, manifest_name, source_mode
):
    from provider_hub import service

    manifest, payloads = _translator_manifest(
        plugin_id="local_translator",
        omit_source=(source_mode == "omitted"),
        local_source=(source_mode == "local"),
    )
    package = _make_zip(
        manifest, payloads, manifest_name=manifest_name, prefix="local_translator/"
    )

    summary = service.local_install_consent(package)
    assert summary["plugin"] == {
        "id": "local_translator",
        "name": "Local_Translator",
        "version": "1.0.0",
        "kind": "translator",
    }
    assert summary["needs_consent"] is True
    assert summary["members"][0]["source"]["local"] is True
    assert summary["members"][0]["source"]["trusted"] is False

    with pytest.raises(service.ProviderHubConsentError):
        service.stage_install_local(package)
    with pytest.raises(service.ProviderHubConsentError) as mismatch:
        service.stage_install_local(package, consent_digest="sha256:" + "0" * 64)
    assert mismatch.value.changed is True

    installed = service.stage_install_local(package, consent_digest=summary["digest"])
    assert installed["origin"] == "local"
    assert installed["source_id"] is None
    assert installed["trusted"] is False
    assert installed["kind"] == "translator"
    assert installed["active_version"] == "1.0.0"

    removed = service.remove_installation("local_translator", keep_data=False)
    assert removed is True


def test_local_zip_with_tampered_file_hash_is_refused(isolated_hub):
    from provider_hub import service

    manifest, payloads = _translator_manifest(
        plugin_id="tampered_plugin", omit_source=True
    )
    bad_payloads = {"custom_translator.py": b"print('tampered')\n"}
    package = _make_zip(manifest, bad_payloads, manifest_name="plugin.json")

    with pytest.raises(service.ProviderHubInstallError, match="SHA256 mismatch"):
        service.local_install_consent(package)


def test_reserved_ids_cannot_be_shadowed_by_community_or_local(isolated_hub):
    from provider_hub import service
    from provider_hub.state import mutate_state

    mutate_state(
        lambda state: state["catalog_sources"].update(
            {
                "official": verified_official_source(),
                "community": {
                    "id": "community",
                    "name": "community",
                    "type": "github",
                    "enabled": True,
                    "trusted": False,
                    "url": "https://github.com/example/community/blob/main/catalog.json",
                },
            }
        )
    )

    for reserved_id in (
        "ai_translator",
        "google_translate",
        "flaresolverr",
        "lingarr",
        "opensubtitlescom",
    ):
        manifest, payloads = _translator_manifest(
            plugin_id=reserved_id, omit_source=True
        )
        package = _make_zip(manifest, payloads)
        with pytest.raises(service.ProviderHubInstallError):
            service.local_install_consent(package)

        cat_manifest, _ = _translator_manifest(plugin_id=reserved_id)
        mutate_state(
            lambda state, mid=reserved_id, m=cat_manifest: state[
                "catalog_entries"
            ].update(
                {
                    f"community:plugins:{mid}:1.0.0": {
                        "source": "community",
                        "source_name": "community",
                        "provider_id": mid,
                        "name": m["name"],
                        "version": "1.0.0",
                        "trusted": False,
                        "manifest": m,
                        "catalog_list": "plugins",
                    }
                }
            )
        )
        with pytest.raises(service.ProviderHubInstallError):
            service.install_consent(
                "community", reserved_id, "1.0.0", catalog_list="plugins"
            )

    lingarr_official, _ = _translator_manifest(plugin_id="lingarr")
    mutate_state(
        lambda state: state["catalog_entries"].update(
            {
                "official:plugins:lingarr:1.0.0": {
                    "source": "official",
                    "source_name": "official",
                    "provider_id": "lingarr",
                    "name": lingarr_official["name"],
                    "version": "1.0.0",
                    "trusted": True,
                    "manifest": lingarr_official,
                    "catalog_list": "plugins",
                }
            }
        )
    )
    with pytest.raises(service.ProviderHubInstallError, match="reserved"):
        service.install_consent("official", "lingarr", "1.0.0", catalog_list="plugins")


def test_community_service_enables_disables_and_boots_without_trust(
    isolated_hub, monkeypatch
):
    from provider_hub import managed_services
    from provider_hub.kinds.service import SERVICE_KIND, SERVICE_KIND_API
    from provider_hub.state import mutate_state

    files = {"service.py": b"class CustomService: pass\n"}
    manifest = service_manifest(
        "custom_svc",
        "1.0.0",
        kind="service",
        kind_api=SERVICE_KIND_API,
        provides=["custom.v1"],
        file_payloads=files,
    )
    registered = []
    monkeypatch.setattr(
        managed_services,
        "register_active_service",
        lambda pid, m, **kwargs: registered.append((pid, m.get("id"))) or True,
    )

    row = {
        "provider_id": "custom_svc",
        "kind": "service",
        "state": "active",
        "active_version": "1.0.0",
        "trusted": False,
        "enabled": True,
        "manifest": manifest,
    }
    assert SERVICE_KIND.set_enabled(row, False) is True
    assert row["enabled"] is False
    assert registered == []

    assert SERVICE_KIND.set_enabled(row, True) is True
    assert row["enabled"] is True
    assert registered == [("custom_svc", "custom_svc")]

    registered.clear()
    mutate_state(lambda state: state["installations"].update({"custom_svc": row}))
    monkeypatch.setattr(
        managed_services, "load_state", lambda: {"installations": {"custom_svc": row}}
    )
    monkeypatch.setattr(
        managed_services.oci,
        "offer_status",
        lambda **kwargs: SimpleNamespace(available=False, container_id=None),
    )
    started = managed_services.start_managed_services()
    assert started == ["custom_svc"]
    assert registered == [("custom_svc", "custom_svc")]


def test_plugins_local_routes_require_consent_and_subtitle_hub_rejects_plugins(
    tmp_path, monkeypatch
):
    from flask import Flask

    from api import api_bp, password_confirm
    from app.config import settings
    from provider_hub import consent, jobs as hub_jobs, service
    from provider_hub.kinds import translator as translator_kind

    monkeypatch.setitem(settings.auth, "type", None)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-api-key")
    monkeypatch.setitem(settings.general, "flask_secret_key", "test-secret")
    monkeypatch.setattr(password_confirm, "password_confirmation_live", lambda: True)
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(write_state(tmp_path / "state.json"))
    )
    monkeypatch.setattr(
        service, "local_package_uploads_dir", lambda: tmp_path / "uploads"
    )
    translator_kind.register_translator_kind()
    monkeypatch.setattr(consent, "sandbox_status", lambda: {})

    manifest, payloads = _translator_manifest(
        plugin_id="api_local_plugin", omit_source=True
    )
    package = _make_zip(manifest, payloads, manifest_name="plugin.json")

    queued = []
    monkeypatch.setattr(
        hub_jobs,
        "queue_install_local_plugin",
        lambda path, filename=None, consent=None: (
            queued.append((Path(path).read_bytes(), filename, consent)) or "job-plugin"
        ),
    )

    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(api_bp)
    client = app.test_client()
    headers = {"X-API-KEY": "test-api-key"}

    consent_resp = client.post(
        "/api/plugins/installations/local/consent",
        data={"file": (io.BytesIO(package), "custom.zip")},
        content_type="multipart/form-data",
        headers=headers,
    )
    assert consent_resp.status_code == 200
    digest = consent_resp.get_json()["digest"]

    missing_resp = client.post(
        "/api/plugins/installations/local",
        data={"file": (io.BytesIO(package), "custom.zip")},
        content_type="multipart/form-data",
        headers=headers,
    )
    assert missing_resp.status_code == 400

    mismatch_resp = client.post(
        "/api/plugins/installations/local",
        data={
            "file": (io.BytesIO(package), "custom.zip"),
            "consent": "sha256:" + "a" * 64,
        },
        content_type="multipart/form-data",
        headers=headers,
    )
    assert mismatch_resp.status_code == 409

    ok_resp = client.post(
        "/api/plugins/installations/local",
        data={"file": (io.BytesIO(package), "custom.zip"), "consent": digest},
        content_type="multipart/form-data",
        headers=headers,
    )
    assert ok_resp.status_code == 202
    assert ok_resp.get_json() == {"job_id": "job-plugin"}
    assert len(queued) == 1 and queued[0][2] == digest

    with pytest.raises(
        service.ProviderHubInstallError, match="only contain a subtitle provider"
    ):
        service.stage_install_local(package, allow_non_provider=False)


def test_local_subtitle_provider_registers_without_github_source(
    isolated_hub, monkeypatch
):
    from plugin_platform_helpers import provider_manifest_v2
    from provider_hub import registry, service
    from provider_hub.state import load_state

    code = (
        "from subliminal_patch.providers import Provider\n"
        "class LocalSubProvider(Provider):\n"
        "    languages = set()\n"
        "    video_types = ()\n"
        "    def initialize(self): pass\n"
        "    def terminate(self): pass\n"
        "    def query(self, *a, **k): return []\n"
        "    def list_subtitles(self, video, languages): return []\n"
        "    def download_subtitle(self, subtitle): pass\n"
    ).encode("utf-8")
    manifest = provider_manifest_v2(
        "local_custom_sub", "1.0.0", file_payloads={"provider.py": code}
    )
    manifest.pop("source", None)
    package = _make_zip(manifest, {"provider.py": code}, manifest_name="provider.json")

    monkeypatch.setattr(
        "provider_hub.kinds.subtitle_provider.set_bazarr_provider_enabled",
        lambda pid, en: True,
    )
    try:
        installed = service.stage_install_local(package)
        assert installed["origin"] == "local"
        assert installed["active_version"] == "1.0.0"
        state = load_state()
        assert state["installations"]["local_custom_sub"]["origin"] == "local"
        registered = registry.register_active_provider_classes()
        assert "local_custom_sub" in registered
    finally:
        registry.unregister_provider_class("local_custom_sub")


def test_local_zip_with_unresolved_dependencies_is_refused(isolated_hub):
    from provider_hub import service

    manifest, payloads = _translator_manifest(
        plugin_id="needy_local",
        omit_source=True,
        capabilities={"extends": {"id": "missing_parent", "capability": "custom.v1"}},
    )
    package = _make_zip(manifest, payloads)

    with pytest.raises(service.ProviderHubInstallError, match="missing_parent"):
        service.local_install_consent(package)
    with pytest.raises(service.ProviderHubInstallError, match="missing_parent"):
        service.stage_install_local(package)


def test_cross_source_translator_overwrite_wipes_prior_store_config_and_recreates_instance(
    isolated_hub, monkeypatch
):
    from provider_hub import kinds, service
    from provider_hub.kinds import TRANSLATOR
    from provider_hub.state import load_state, mutate_state

    manifest, _ = _translator_manifest(plugin_id="shared_custom_id", version="1.0.0")
    new_manifest, _ = _translator_manifest(
        plugin_id="shared_custom_id", version="2.0.0", omit_source=True
    )
    mutate_state(
        lambda state: state["installations"].update(
            {
                "shared_custom_id": {
                    "provider_id": "shared_custom_id",
                    "kind": "translator",
                    "name": "Shared Custom",
                    "state": "active",
                    "active_version": "1.0.0",
                    "trusted": False,
                    "origin": "catalog",
                    "source_id": "community_a",
                    "source_bound": True,
                    "config": {"secret": "enc:prior-owner-secret"},
                    "manifest": manifest,
                }
            }
        )
    )

    wiped = []
    ensured = []
    translator_kind = kinds.get_kind(TRANSLATOR)
    orig_after_removed = translator_kind.after_removed
    orig_on_installed = translator_kind.on_installed
    monkeypatch.setattr(
        translator_kind,
        "after_removed",
        lambda pid, keep_data=False: (
            wiped.append((pid, keep_data)),
            orig_after_removed(pid, keep_data=keep_data),
        )[1],
    )
    monkeypatch.setattr(
        translator_kind,
        "on_installed",
        lambda pid: (ensured.append(pid), orig_on_installed(pid))[1],
    )

    package = _make_zip(new_manifest, _translator_files())
    summary = service.local_install_consent(package)
    installed = service.stage_install_local(package, consent_digest=summary["digest"])
    assert installed["origin"] == "local"
    assert installed["source_id"] is None
    assert installed["active_version"] == "2.0.0"
    assert load_state()["installations"]["shared_custom_id"]["config"] == {}
    assert wiped == [("shared_custom_id", False)]
    assert ensured == ["shared_custom_id"]


def test_detached_catalog_translator_reinstall_from_another_source_wipes_prior_store_data(
    isolated_hub, monkeypatch
):
    from provider_hub import kinds, service
    from provider_hub.kinds import TRANSLATOR
    from provider_hub.state import mutate_state

    manifest, payloads = _translator_manifest(plugin_id="detached_tr", version="1.0.0")
    new_manifest, new_payloads = _translator_manifest(
        plugin_id="detached_tr", version="2.0.0"
    )
    mutate_state(
        lambda state: (
            state["installations"].update(
                {
                    "detached_tr": {
                        "provider_id": "detached_tr",
                        "kind": "translator",
                        "name": "Detached Translator",
                        "state": "active",
                        "active_version": "1.0.0",
                        "trusted": False,
                        "origin": "catalog",
                        "source_id": None,
                        "source_bound": True,
                        "config": {"secret": "enc:old"},
                        "manifest": manifest,
                    },
                }
            )
            or state["catalog_sources"].update(
                {
                    "community_b": {
                        "id": "community_b",
                        "name": "Community B",
                        "type": "github",
                        "enabled": True,
                        "trusted": False,
                        "url": "https://github.com/example/community-b/blob/main/catalog.json",
                    }
                }
            )
            or state["catalog_entries"].update(
                {
                    "community_b:plugins:detached_tr:2.0.0": {
                        "source": "community_b",
                        "source_name": "Community B",
                        "provider_id": "detached_tr",
                        "name": new_manifest["name"],
                        "version": "2.0.0",
                        "trusted": False,
                        "manifest": new_manifest,
                        "catalog_list": "plugins",
                    }
                }
            )
        )
    )

    wiped = []
    ensured = []
    translator_kind = kinds.get_kind(TRANSLATOR)
    orig_after_removed = translator_kind.after_removed
    orig_on_installed = translator_kind.on_installed
    monkeypatch.setattr(
        translator_kind,
        "after_removed",
        lambda pid, keep_data=False: (
            wiped.append((pid, keep_data)),
            orig_after_removed(pid, keep_data=keep_data),
        )[1],
    )
    monkeypatch.setattr(
        translator_kind,
        "on_installed",
        lambda pid: (ensured.append(pid), orig_on_installed(pid))[1],
    )
    monkeypatch.setattr(
        service,
        "_fetch_github_bundle_file",
        lambda validated, path, **kw: new_payloads[path],
    )

    digest = service.install_consent(
        "community_b", "detached_tr", "2.0.0", catalog_list="plugins"
    )["digest"]
    installed = service.install_catalog_entry(
        "community_b", "detached_tr", "2.0.0", consent_digest=digest
    )
    assert installed["active_version"] == "2.0.0"
    assert installed["source_id"] == "community_b"
    assert wiped == [("detached_tr", False)]
    assert ensured == ["detached_tr"]


def test_local_same_version_reinstall_and_replace_preserves_settings(
    isolated_hub, monkeypatch
):
    from provider_hub import plugin_host, service
    from provider_hub.state import load_state, mutate_state
    from subtitles.tools.translate.runtime import legacy_migration, plugin_update

    monkeypatch.setattr(
        legacy_migration, "settle_legacy_selection", lambda *a, **kw: None
    )
    monkeypatch.setattr(plugin_update, "bring_up_to_date", lambda *a, **kw: None)

    fixed_source = {"type": "local", "commit": "0" * 40}

    def build_pkg(version: str, marker: str):
        payloads = {
            "custom_translator.py": (
                "from bazarr_plugin_sdk.translator.v1 import TranslatorPlugin\n"
                f"MARKER = {marker!r}\n"
                "class CommunityTranslator(TranslatorPlugin):\n"
                "    def describe(self):\n"
                "        return {'backend_types': ['custom']}\n"
                "    async def translate(self, request, ctx):\n"
                "        return {'lines': request['lines']}\n"
            ).encode("utf-8")
        }
        manifest, _ = _translator_manifest(
            plugin_id="dev_local_tr", version=version, files=payloads
        )
        manifest["source"] = dict(fixed_source)
        return manifest, _make_zip(manifest, payloads)

    monkeypatch.setattr(plugin_host, "_config_dir", lambda: isolated_hub.tmp_path)
    m1, pkg1 = build_pkg("0.1.0", "first")
    d1 = service.local_install_consent(pkg1)["digest"]
    first = service.stage_install_local(pkg1, consent_digest=d1, replace=True)
    assert first["active_version"] == "0.1.0"
    assert m1["bundle_sha256"][:12] in first["active_path"]

    # Persist user settings in both the installation row and plugin_settings JSON.
    mutate_state(
        lambda state: state["installations"]["dev_local_tr"].update(
            {"config": {"custom_opt": "keep-me"}}
        )
    )
    plugin_host.write_stored("dev_local_tr", {"tone": "neutral"})

    # Same version and same 40-zero commit, edited file (different bundle_sha256).
    m2, pkg2 = build_pkg("0.1.0", "second")
    assert m2["bundle_sha256"] != m1["bundle_sha256"]
    d2 = service.local_install_consent(pkg2)["digest"]
    replaced = service.stage_install_local(pkg2, consent_digest=d2, replace=True)
    assert replaced["active_version"] == "0.1.0"
    assert replaced["active_path"] != first["active_path"]
    assert m2["bundle_sha256"][:12] in replaced["active_path"]
    assert "second" in (
        Path(replaced["active_path"]) / "custom_translator.py"
    ).read_text(encoding="utf-8")
    stored_row = load_state()["installations"]["dev_local_tr"]
    assert stored_row["config"] == {"custom_opt": "keep-me"}
    assert json.loads(
        plugin_host.settings_path("dev_local_tr").read_text(encoding="utf-8")
    ) == {"tone": "neutral"}

    # Uninstall then re-upload edited build at the same version succeeds.
    assert service.remove_installation("dev_local_tr", keep_data=True) is True
    m3, pkg3 = build_pkg("0.1.0", "third")
    d3 = service.local_install_consent(pkg3)["digest"]
    reinstalled = service.stage_install_local(pkg3, consent_digest=d3, replace=True)
    assert reinstalled["active_version"] == "0.1.0"
    assert m3["bundle_sha256"][:12] in reinstalled["active_path"]

    # Upgrade and downgrade with replace=True both succeed cleanly.
    _m4, pkg4 = build_pkg("0.2.0", "newer")
    up = service.stage_install_local(
        pkg4, consent_digest=service.local_install_consent(pkg4)["digest"], replace=True
    )
    assert up["active_version"] == "0.2.0"
    _m5, pkg5 = build_pkg("0.0.9", "older")
    down = service.stage_install_local(
        pkg5, consent_digest=service.local_install_consent(pkg5)["digest"], replace=True
    )
    assert down["active_version"] == "0.0.9"

    # A stale unreferenced mismatched directory at the target leaf is cleaned up.
    assert service.remove_installation("dev_local_tr", keep_data=False) is True
    stale_dir = Path(reinstalled["active_path"])
    (stale_dir / "custom_translator.py").write_text("corrupted", encoding="utf-8")
    recovered = service.stage_install_local(
        pkg3, consent_digest=service.local_install_consent(pkg3)["digest"], replace=True
    )
    assert "third" in (
        Path(recovered["active_path"]) / "custom_translator.py"
    ).read_text(encoding="utf-8")


def test_local_subtitle_provider_replace_preserves_enabled_and_config(
    isolated_hub, monkeypatch
):
    from plugin_platform_helpers import provider_manifest_v2
    from provider_hub import registry, service
    from provider_hub.kinds import subtitle_provider as sp_kind
    from provider_hub.state import load_state, mutate_state

    enabled_list: list[str] = []

    def fake_set_enabled(pid: str, enabled: bool) -> bool:
        if enabled and pid not in enabled_list:
            enabled_list.append(pid)
        elif not enabled and pid in enabled_list:
            enabled_list.remove(pid)
        return True

    monkeypatch.setattr(sp_kind, "set_bazarr_provider_enabled", fake_set_enabled)
    monkeypatch.setattr(sp_kind, "bazarr_enabled_providers", lambda: list(enabled_list))

    def build_sub(marker: str):
        code = (
            "from subliminal_patch.providers import Provider\n"
            f"MARKER = {marker!r}\n"
            "class LocalSubProvider(Provider):\n"
            "    languages = set()\n"
            "    video_types = ()\n"
            "    def initialize(self): pass\n"
            "    def terminate(self): pass\n"
            "    def query(self, *a, **k): return []\n"
            "    def list_subtitles(self, video, languages): return []\n"
            "    def download_subtitle(self, subtitle): pass\n"
        ).encode("utf-8")
        manifest = provider_manifest_v2(
            "local_rep_sub", "0.1.0", file_payloads={"provider.py": code}
        )
        manifest["source"] = {"type": "local", "commit": "0" * 40}
        return _make_zip(manifest, {"provider.py": code}, manifest_name="provider.json")

    try:
        pkg1 = build_sub("v1")
        service.stage_install_local(pkg1, replace=True)
        assert "local_rep_sub" in enabled_list
        mutate_state(
            lambda state: state["installations"]["local_rep_sub"].update(
                {"config": {"user_note": "keep"}}
            )
        )

        pkg2 = build_sub("v2")
        replaced = service.stage_install_local(pkg2, replace=True)
        assert "local_rep_sub" in enabled_list
        assert load_state()["installations"]["local_rep_sub"]["config"] == {
            "user_note": "keep"
        }
        assert "v2" in (Path(replaced["active_path"]) / "provider.py").read_text(
            encoding="utf-8"
        )

        # When disabled before replace, it stays disabled after replace.
        enabled_list.clear()
        pkg3 = build_sub("v3")
        service.stage_install_local(pkg3, replace=True)
        assert "local_rep_sub" not in enabled_list
    finally:
        registry.unregister_provider_class("local_rep_sub")


def test_plugins_local_route_parses_replace_flag(tmp_path, monkeypatch):
    from flask import Flask

    from api import api_bp, password_confirm
    from app.config import settings
    from provider_hub import consent, jobs as hub_jobs, service
    from provider_hub.kinds import translator as translator_kind

    monkeypatch.setitem(settings.auth, "type", None)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-api-key")
    monkeypatch.setitem(settings.general, "flask_secret_key", "test-secret")
    monkeypatch.setattr(password_confirm, "password_confirmation_live", lambda: True)
    monkeypatch.setenv(
        "BAZARR_PROVIDER_HUB_STATE", str(write_state(tmp_path / "state.json"))
    )
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setattr(service, "local_package_uploads_dir", lambda: uploads_dir)
    translator_kind.register_translator_kind()
    monkeypatch.setattr(consent, "sandbox_status", lambda: {})

    manifest, payloads = _translator_manifest(
        plugin_id="api_replace_plugin", omit_source=True
    )
    package = _make_zip(manifest, payloads, manifest_name="plugin.json")
    digest = service.local_install_consent(package)["digest"]

    queued: list[tuple[str | None, bool]] = []
    monkeypatch.setattr(
        hub_jobs,
        "queue_install_local_plugin",
        lambda path, filename=None, consent=None, replace=False: (
            queued.append((consent, replace)) or "job-replace"
        ),
    )

    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(api_bp)
    client = app.test_client()
    headers = {"X-API-KEY": "test-api-key"}

    for raw_value, expected in [
        ("true", True),
        ("1", True),
        ("false", False),
        ("0", False),
    ]:
        resp = client.post(
            "/api/plugins/installations/local",
            data={
                "package": (io.BytesIO(package), "custom.zip"),
                "consent": digest,
                "replace": raw_value,
            },
            content_type="multipart/form-data",
            headers=headers,
        )
        assert resp.status_code == 202
        assert queued[-1] == (digest, expected)

    before_bad = set(uploads_dir.iterdir()) if uploads_dir.exists() else set()
    bad = client.post(
        "/api/plugins/installations/local",
        data={
            "package": (io.BytesIO(package), "custom.zip"),
            "consent": digest,
            "replace": "maybe",
        },
        content_type="multipart/form-data",
        headers=headers,
    )
    assert bad.status_code == 400
    after_bad = set(uploads_dir.iterdir()) if uploads_dir.exists() else set()
    assert after_bad == before_bad
