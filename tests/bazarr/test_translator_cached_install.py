"""Cached translator migration through application boot, signed Hub state and the Translation API."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from dynaconf.utils.boxing import DynaBox
from flask import Blueprint, Flask
from flask_restx import Api

from plugin_platform_helpers import service_manifest
from signed_feed_helpers import HEAD, SignedWorld
from test_provider_hub_bundled_wheels import _deny_network, _make_wheel, _sha
from test_translator_legacy_drain import sidecar as sidecar
from test_translator_legacy_migration import (
    _schema,
    _settings,
    migration_store as migration_store,
)

from provider_hub import service, state, state_store
from subtitles.tools.translate.runtime import cached_install
from subtitles.tools.translate.runtime.gate import HOLDS
from subtitles.tools.translate.runtime.store import CONNECTION

pytestmark = pytest.mark.usefixtures("own_process_candidates")
PLUGIN = cached_install.PLUGIN
WORKER = b"""from bazarr_plugin_sdk.translator.v1 import TranslatorPlugin
import cachedfixture

class Service(TranslatorPlugin):
    async def translate(self, request, ctx):
        config = request["config"]["connection"]
        settings = config["settings"]
        text = "{model} | {parallel_batches} | {temperature}".format(**settings)
        return {"status": "complete", "lines": [
            {"position": line["position"], "text": text} for line in request["lines"]
        ]}
"""


@pytest.fixture
def world(tmp_path, monkeypatch, migration_store):
    from api.plugins.plugins import api_ns_plugins
    from api.system import settings as settings_api
    from api.translation.translation import api_ns_translation
    from app import config, database, startup
    from provider_hub import catalog_feed
    from provider_hub.kinds.translator import register_translator_kind
    from subtitles.tools.translate import runtime
    from subtitles.tools.translate.runtime import store as store_module

    store, _ = migration_store
    database.System.__table__.create(store.session.get_bind())
    register_translator_kind()
    monkeypatch.delenv("BAZARR_PROVIDER_HUB_STATE", raising=False)
    monkeypatch.setattr(
        state, "_default_state_file", lambda: tmp_path / "hub" / "state.json"
    )
    monkeypatch.setattr(
        catalog_feed,
        "counter_file",
        lambda: tmp_path / "hub" / "catalog-feed-counters.json",
    )
    monkeypatch.setattr(state_store, "_engine_override", store.session.get_bind())
    monkeypatch.setattr(state_store, "_ready", {})
    monkeypatch.setattr(database, "database", store.session)
    monkeypatch.setattr(store_module, "ConfigPointers", lambda: store._pointers)
    monkeypatch.setattr(config, "config_yaml_file", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(settings_api, "event_stream", lambda *_: None)
    monkeypatch.setattr(config.settings.general, "provider_hub_auto_install", False)
    monkeypatch.setattr(config.settings.general, "enabled_providers", [])
    monkeypatch.setattr(config.settings.general, "provider_priorities", {"fixture": 1})
    monkeypatch.setattr(config.settings.auth, "type", None)
    monkeypatch.setattr(config.settings.auth, "apikey", "cached-translation-fixture")
    for name in (
        "migrate_db",
        "upgrade_languages_profile_values",
        "fix_languages_profiles_with_duplicate_ids",
    ):
        monkeypatch.setattr(database, name, lambda *_: None)
    monkeypatch.setattr(runtime, "_runtime_tables_exist", lambda: True)
    monkeypatch.setattr(runtime, "run_startup_tasks", lambda: True)
    feed = SignedWorld(monkeypatch, repo="LavX/bazarr-plugin-catalog")
    pip_commands, network_attempts = _deny_network(tmp_path, monkeypatch)
    monkeypatch.setattr(
        service,
        "_fetch_github_bundle_file",
        lambda *a, **kw: pytest.fail("bundle download at boot"),
    )
    now = [10_000]
    monkeypatch.setattr(cached_install, "_now", lambda: now[0])
    wheel = _make_wheel(tmp_path, "cachedfixture", "1.0")

    def publish(
        *,
        version="1.0.0",
        sequence=100,
        wheels=True,
        permission="network",
        omit_batch=False,
    ):
        fields = {
            backend: [dict(field) for field in _schema(backend).fields]
            for backend in cached_install.LEGACY_ORIGINS
        }
        fields["gemini"][0]["required"] = fields["openrouter"][0]["required"] = True
        parallel = next(
            field
            for field in fields["openrouter"]
            if field["key"] == "parallel_batches"
        )
        parallel.update(min=1, max=8)
        if omit_batch:
            fields["gemini"].pop()
        backends = {
            backend: {
                "label": backend,
                "endpoints": [origin],
                "fields": fields[backend],
            }
            for backend, origin in cached_install.LEGACY_ORIGINS.items()
        }
        backends["openai_compatible"] = {
            "label": "OpenAI-compatible",
            "endpoints": [],
            "fields": [{"key": "base_url", "type": "text", "destination": True}],
        }
        payloads = {"service.py": WORKER}
        if wheels:
            payloads[f"wheels/{wheel.name}"] = wheel.read_bytes()
        manifest = service_manifest(
            PLUGIN,
            version=version,
            kind="translator",
            kind_api="bazarr.translator.v1",
            settings_version=1,
            file_payloads=payloads,
            runtime={"artifact": "python", "process": "worker"},
            entry_module="service",
            entry_class="Service",
            permissions=["network", permission]
            if permission != "network"
            else ["network"],
            endpoints=list(cached_install.LEGACY_ORIGINS.values()),
            settings={"fields": [], "backend_types": backends},
            dependencies={
                "requirements": [
                    {
                        "name": "cachedfixture",
                        "version": "1.0",
                        "hashes": ["sha256:" + _sha(wheel)],
                    }
                ]
            },
        )
        # A new signed release must come from the new resolved commit.
        commit = HEAD if sequence == 100 else format(sequence, "040x")
        manifest["source"]["commit"] = commit
        feed.ancestors.add(feed.heads["main"])
        feed.heads["main"] = commit
        feed.publish(
            commit=commit, plugins=[manifest], source_commit=commit, version=sequence
        )
        service.refresh_catalog(source_ids={"official_plugins"})
        offer = cached_install.candidate(state.load_state_strict())
        assert offer is not None
        return offer, payloads

    def cache(offer, payloads):
        validated = service._kind_for_manifest(
            offer.entry["manifest"]
        ).validate_manifest(offer.entry["manifest"], True)
        folder = service._bundle_path_for(validated)
        folder.mkdir(parents=True)
        for filename, content in payloads.items():
            path = folder / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        service._write_manifest_file(validated, folder)
        return folder

    def boot(legacy=None, *, legacy_drain_scheduler=None, **overrides):
        if legacy is not None:
            section = _settings(legacy)
            section.runtime_v2 = True
            for name, value in overrides.items():
                setattr(section, name, value)
            monkeypatch.setattr(config.settings, "translator", DynaBox(vars(section)))
        store.session.remove()
        count = len(feed.requests)
        assert startup.prepare_database_and_plugins(
            object(), legacy_drain_scheduler=legacy_drain_scheduler
        )
        assert len(feed.requests) == count
        store.session.remove()

    def rows():
        (instance,) = store.list_instances(PLUGIN)
        return instance, {
            row.backend_type: row for row in store.list_connections(instance.id)
        }

    blueprint = Blueprint("cached_install_test", __name__, url_prefix="/api")
    api = Api(blueprint)
    api.add_namespace(api_ns_translation, "/")
    api.add_namespace(settings_api.api_ns_system_settings, "/")
    api.add_namespace(api_ns_plugins, "/")
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.teardown_request(lambda _: store.session.close())
    client = app.test_client()
    client.environ_base["HTTP_X_API_KEY"] = config.settings.auth.apikey

    try:
        yield SimpleNamespace(
            boot=boot,
            publish=publish,
            cache=cache,
            store=store,
            rows=rows,
            client=client,
            now=now,
            commands=pip_commands,
            requests=network_attempts,
        )
    finally:
        HOLDS.clear()
        assert not network_attempts.exists()


def installation():
    return state.load_state_strict()["installations"].get(PLUGIN)


def record():
    return state.load_state_strict().get(cached_install.STATE_KEY, {})


def review(world, row, offer):
    return world.client.post(
        f"/api/translation/connections/{row.id}/install",
        json={"expected_revision": row.revision, "consent": offer.digest},
    )


def decline(world, row):
    return world.client.delete(
        f"/api/translation/connections/{row.id}/install?expected_revision={row.revision}"
    )


def install_view(world):
    response = world.client.get("/api/translation/state")
    assert response.status_code == 200, response.json
    return next(
        row for row in response.json["instances"] if row["plugin_id"] == PLUGIN
    )["legacy_install"]


def test_cached_candidate_requires_verified_source_and_exact_entry(world):
    world.publish()
    good = state.load_state_strict()
    for field in (
        "catalog_signed_commit",
        "catalog_key_file_version",
        "catalog_expires_at",
        "signature_verified",
    ):
        damaged = deepcopy(good)
        del damaged["catalog_sources"]["official_plugins"][field]
        assert cached_install.candidate(damaged) is None
    wrong_entry = deepcopy(good)
    next(iter(wrong_entry["catalog_entries"].values()))["resolved_commit"] = "0" * 40
    assert cached_install.candidate(wrong_entry) is None


@pytest.mark.parametrize("legacy", ["gemini", "openrouter"])
def test_selected_migration_installs_offline_and_offers_review_afterward(world, legacy):
    offer, payloads = world.publish()
    assert offer.automatic
    world.cache(offer, payloads)
    world.boot(legacy)
    instance, rows = world.rows()
    assert installation()["state"] == "active"
    assert installation()["review_pending"] is True
    assert not record().get("request")
    assert world.store.pointers() == (instance.id, None)
    assert [kind for kind, row in rows.items() if row.enabled] == [legacy]
    assert not HOLDS.awaiting_install(instance.id)
    origin = cached_install.LEGACY_ORIGINS[legacy]
    owner = CONNECTION, rows[legacy].id
    assert world.store.secrets_for_request(owner, frozenset({origin}))
    assert not world.store.secrets_for_request(
        owner, frozenset({"https://other.invalid:443"})
    )
    for backend, row in rows.items():
        assert world.store.secrets_for_request(
            (CONNECTION, row.id), frozenset({cached_install.LEGACY_ORIGINS[backend]})
        )
    assert any("--no-index" in run for run in world.commands)


def test_dormant_consent_survives_revision_bump_caused_by_its_own_activation(world):
    offer, payloads = world.publish(omit_batch=True)
    world.cache(offer, payloads)
    world.boot("google_translate")
    _, rows = world.rows()
    gemini = rows["gemini"]
    assert not gemini.enabled and installation() is None and not record()
    assert (
        world.client.post(
            f"/api/translation/connections/{gemini.id}/install",
            json={"expected_revision": gemini.revision},
        ).status_code
        >= 400
    )
    assert review(world, gemini, SimpleNamespace(digest="obsolete")).status_code >= 400
    before = gemini.revision
    assert review(world, gemini, offer).status_code == 204
    world.boot()
    assert installation()["state"] == "active"
    assert not installation().get("review_pending") and not record().get("request")
    _, rows = world.rows()
    assert rows["gemini"].enabled and rows["gemini"].revision > before
    assert "batch_size" not in world.store.settings_of(rows["gemini"])
    assert not rows["openrouter"].enabled
    assert (
        world.store.pointers()[0]
        == world.store.list_instances("google_translate")[0].id
    )


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_cleared_legacy_key_blocks_reviewed_install_but_keeps_withdrawal(
    world, monkeypatch, staged, selected
):
    from app.config import settings

    offer, payloads = world.publish()
    world.boot("openrouter" if selected else "google_translate")
    world.cache(offer, payloads)
    backend, other = ("openrouter", "gemini") if selected else ("gemini", "openrouter")
    credential = "openrouter_api_key" if selected else "gemini_keys"
    row = world.rows()[1][backend]
    assert bool(row.enabled) == selected
    assert review(world, row, offer).status_code == 204
    authorization = record()["request"]
    if staged:
        if selected:
            world.now[0] = record()["next_attempt"]
        with monkeypatch.context() as interruption:
            interruption.setattr(
                service, "_boot_data_workers_ready", lambda *a: (False, None)
            )
            world.boot()
        assert installation()["state"] == "staged"

    def actions():
        return {row["backend_type"]: row for row in install_view(world)["connections"]}

    def hub_needs_restart():
        response = world.client.get("/api/plugins/installations")
        assert response.status_code == 200, response.json
        return next(
            item for item in response.json["data"] if item["provider_id"] == PLUGIN
        )["needs_restart"]

    assert actions()[backend]["pending"]
    if staged:
        assert hub_needs_restart()
    keys = getattr(settings.translator, credential)
    response = world.client.post(
        "/api/system/settings", data={f"settings-translator-{credential}": ""}
    )
    assert response.status_code == 204, response.json
    assert not getattr(settings.translator, credential)
    blocked = actions()
    assert blocked[backend]["revision"] == row.revision
    assert record()["request"] == authorization
    assert not blocked[backend]["pending"]
    assert not blocked[backend]["can_install"]
    assert blocked[backend]["can_decline"]
    assert blocked[other]["can_install"] and not blocked[other]["pending"]
    if staged:
        assert install_view(world)["staged_eligible"] is False
        assert not hub_needs_restart()
    response = review(world, row, offer)
    assert (response.status_code, response.json["error"], response.json["message"]) == (
        409,
        "plugin_unavailable",
        "Check this back end's saved settings and credential before installing.",
    )
    world.boot()
    assert (installation()["state"] if installation() else None) == (
        "failed" if selected or staged else None
    )
    row = world.rows()[1][backend]
    assert not world.store.secret_summary((CONNECTION, row.id), frozenset())
    assert not getattr(settings.translator, credential)

    assert decline(world, row).status_code == 204
    response = world.client.post(
        "/api/system/settings", data={f"settings-translator-{credential}": keys}
    )
    assert response.status_code == 204, response.json
    ready = actions()[backend]
    assert ready["can_install"] and not ready["pending"]
    if record().get("next_attempt"):
        world.now[0] = record()["next_attempt"]
    world.boot()
    assert not installation() or installation()["state"] == "failed"
    assert review(world, row, offer).status_code == 204
    world.boot()
    assert installation()["state"] == "active"
    assert world.rows()[1][backend].enabled and not world.rows()[1][other].enabled


@pytest.mark.parametrize(
    "previous_receipt", [False, True], ids=["first-key", "previous-receipt"]
)
def test_key_saved_for_approval_then_cleared_before_boot_blocks_install(
    world, caplog, previous_receipt
):
    from app.config import settings
    from app.database import TableTranslatorLegacyMigration

    key = "fixture-key-saved-between-boots"
    offer, payloads = world.publish()
    world.boot("openrouter", openrouter_api_key=key if previous_receipt else "")
    world.cache(offer, payloads)
    row = world.rows()[1]["openrouter"]
    assert row.enabled and row.awaiting_secrets

    def actions():
        return next(
            item for item in install_view(world)["connections"] if item["id"] == row.id
        )

    field = "settings-translator-openrouter_api_key"
    if not previous_receipt:
        assert actions()["can_install"]
        assert (
            world.client.post("/api/system/settings", data={field: key}).status_code
            == 204
        )
    assert review(world, row, offer).status_code == 204
    if previous_receipt:
        # Before either presence marker existed, even a seen but unbound key left no proof.
        with world.store.transaction():
            entry = world.store.session.get(TableTranslatorLegacyMigration, 1)
            receipt = json.loads(entry.receipt)
            receipt["connections"]["openrouter"].pop("saw_legacy_key", None)
            entry.receipt = json.dumps(receipt)
        state.mutate_state(
            lambda doc: doc[cached_install.STATE_KEY].pop("approved_with_key", None)
        )
    assert actions()["pending"]
    approval = record()
    assert (
        world.client.post("/api/system/settings", data={field: ""}).status_code == 204
    )
    assert not settings.translator.openrouter_api_key
    blocked = actions()
    world.now[0] = record()["next_attempt"]
    world.boot()
    assert installation()["state"] == "failed"
    assert blocked["revision"] == row.revision
    assert (
        blocked["can_decline"] and not blocked["can_install"] and not blocked["pending"]
    )
    refusal = review(world, row, offer)
    assert (refusal.status_code, refusal.json["error"]) == (409, "plugin_unavailable")
    assert record()["request"] == approval["request"]
    if not previous_receipt:
        assert approval["approved_with_key"] == {
            "openrouter": {"id": row.id, "created_at": row.created_at.isoformat()}
        }
    assert key not in json.dumps(approval) and key not in caplog.text

    assert decline(world, row).status_code == 204
    assert not actions()["can_install"]
    assert (
        world.client.post("/api/system/settings", data={field: key}).status_code == 204
    )
    assert actions()["can_install"] and not actions()["pending"]
    world.now[0] = record()["next_attempt"]
    world.boot()
    assert installation()["state"] == "failed"
    assert review(world, row, offer).status_code == 204
    world.boot()
    assert installation()["state"] == "active"
    assert not world.rows()[1]["openrouter"].awaiting_secrets


@pytest.mark.parametrize("explicit", [False, True])
def test_selected_openrouter_without_a_retained_key_installs_and_asks_for_it(
    world, explicit
):
    from app.config import settings

    offer, payloads = world.publish()
    world.boot("openrouter", openrouter_api_key="")
    instance, rows = world.rows()
    assert world.store.pointers()[0] == instance.id
    assert rows["openrouter"].enabled
    assert next(
        row
        for row in install_view(world)["connections"]
        if row["id"] == rows["openrouter"].id
    )["can_install"]
    assert not settings.translator.openrouter_api_key
    if explicit:
        assert review(world, rows["openrouter"], offer).status_code == 204
    world.cache(offer, payloads)
    world.now[0] = record()["next_attempt"]
    world.boot()
    assert installation()["state"] == "active"
    row = world.rows()[1]["openrouter"]
    assert row.enabled and row.awaiting_secrets
    assert not world.store.secret_summary((CONNECTION, row.id), frozenset())
    response = world.client.patch(
        f"/api/translation/connections/{row.id}",
        json={
            "expected_revision": row.revision,
            "values": {"api_key": "fixture-entered-key"},
        },
    )
    assert response.status_code == 200, response.json
    assert response.json["connection"]["awaiting_secrets"] is False
    world.boot()
    row = world.rows()[1]["openrouter"]
    assert row.enabled and not row.awaiting_secrets
    assert not settings.translator.openrouter_api_key


def test_missing_bundle_and_wheels_fail_offline_with_durable_retry(
    world, sidecar, monkeypatch
):
    from app.config import settings
    from app.database import Base
    from provider_hub.runtime.pool import WorkerPool
    from subtitles.tools.translate.runtime import legacy_drain
    from subtitles.tools.translate.runtime.dispatch import Dispatcher
    from subtitles.tools.translate.runtime.worker_binding import TranslatorWorkers
    from subtitles.tools.translate.runtime.workers import PoolWorkers
    from translator_dispatch_helpers import make_spec, tables

    section = _settings("openrouter")
    section.runtime_v2 = True
    section.openrouter_url = sidecar.url
    section.openrouter_encryption_key = ""
    sidecar.available = False
    monkeypatch.setattr(settings, "translator", section)
    monkeypatch.setattr(legacy_drain, "_controller", None)
    scheduled = {}
    scheduler = SimpleNamespace(
        add_job=lambda check, *_args, **_kwargs: scheduled.update(check=check)
    )

    def boot():
        world.boot(legacy_drain_scheduler=scheduler)
        scheduled.pop("check")()

    offer, payloads = world.publish(wheels=False)
    boot()
    notice = legacy_drain.announcement()["action_token"]
    instance, rows = world.rows()
    openrouter = rows["openrouter"]
    initial_model = openrouter.model
    world.store.update_connection(
        openrouter.id,
        schema=_schema("openrouter"),
        settings={**world.store.settings_of(openrouter), "temperature": 0.8},
    )
    revision = world.rows()[1]["openrouter"].revision
    assert installation()["state"] == "failed"
    assert "not cached" in installation()["last_error"]
    assert install_view(world)["offer"]
    assert HOLDS.awaiting_install(instance.id)
    assert record()["attempts"] == 1
    settings.translator.openrouter_model = "fixture/latest-model"
    settings.translator.openrouter_parallel_batches = 8
    settings.translator.openrouter_temperature = 0.2
    assert settings.translator.gemini_keys
    settings.translator.gemini_keys = []
    world.cache(offer, payloads)
    boot()
    assert record()["attempts"] == 1
    world.now[0] = record()["next_attempt"]
    boot()
    assert installation()["state"] == "failed"
    assert "offline dependencies" in installation()["last_error"]
    assert not world.commands
    assert record()["next_attempt"] == world.now[0] + 2 * cached_install.BASE_BACKOFF
    new_offer, new_payloads = world.publish(version="1.0.1", sequence=101)
    world.cache(new_offer, new_payloads)
    boot()
    assert installation()["state"] == "failed"
    openrouter = world.rows()[1]["openrouter"]
    assert (openrouter.model, openrouter.revision) == (initial_model, revision)
    world.now[0] = record()["next_attempt"]
    boot()
    assert installation()["active_version"] == "1.0.1"
    instance, rows = world.rows()
    openrouter, gemini = rows["openrouter"], rows["gemini"]
    assert world.store.pointers() == (instance.id, None)
    assert not HOLDS.awaiting_install(instance.id)
    assert openrouter.enabled and not openrouter.awaiting_secrets
    assert (
        openrouter.model,
        world.store.settings_of(openrouter)["parallel_batches"],
    ) == ("fixture/latest-model", 8)
    assert world.store.settings_of(openrouter)["temperature"] == 0.8
    assert world.store.secrets_for_request(
        (CONNECTION, openrouter.id),
        frozenset({cached_install.LEGACY_ORIGINS["openrouter"]}),
    )
    assert not gemini.enabled
    assert not world.store.secret_summary((CONNECTION, gemini.id), frozenset())
    assert settings.translator.gemini_keys == []

    Base.metadata.create_all(world.store.session.get_bind(), tables=tables())
    assert HOLDS.paused(instance.id, instance.plugin_id)
    assert legacy_drain.announcement()["action_token"] == notice
    assert legacy_drain.confirm_stopped(notice)
    boot()
    assert legacy_drain.announcement() is None
    assert not HOLDS.paused(instance.id, instance.plugin_id)
    definitions = TranslatorWorkers()
    with WorkerPool() as pool:
        dispatcher = Dispatcher(
            world.store.session, workers=PoolWorkers(pool, definitions.definition_for)
        )
        result = dispatcher.run(make_spec(lines=["fixture subtitle line"]))
        assert result.lines == ["fixture/latest-model | 8 | 0.8"]
        result.complete()


@pytest.mark.parametrize(
    "interruption", ["resume", "decline", "revision", "manifest", "ordinary"]
)
def test_staged_recovery_requires_live_consent_and_ownership(
    world, monkeypatch, interruption
):
    from provider_hub import kinds

    monkeypatch.setattr(
        kinds.get_kind(kinds.TRANSLATOR), "attach_policy", kinds.ATTACH_ON_RESTART
    )
    offer, payloads = world.publish(omit_batch=True)
    world.cache(offer, payloads)
    world.boot("google_translate")
    gemini = world.rows()[1]["gemini"]
    assert review(world, gemini, offer).status_code == 204
    if interruption == "ordinary":
        service.install_catalog_entry(
            "official_plugins",
            PLUGIN,
            offer.entry["version"],
            entry_key=offer.key,
            consent_digest=offer.digest,
        )
    else:
        with monkeypatch.context() as staged:
            staged.setattr(
                service, "_boot_data_workers_ready", lambda *a: (False, None)
            )
            world.boot()
        actions = next(
            row for row in install_view(world)["connections"] if row["id"] == gemini.id
        )
        assert actions["pending"] and actions["can_decline"]
    assert installation()["state"] == "staged"
    if interruption == "decline":
        assert decline(world, gemini).status_code == 204
    if interruption == "revision":
        world.store.update_connection(
            gemini.id, schema=_schema("gemini"), model="changed"
        )
    if interruption in ("manifest", "ordinary"):
        world.publish(version="1.0.1", sequence=101, permission="data_dir")
    if interruption == "resume":
        world.boot()
        assert installation()["state"] == "staged"
    world.now[0] = (
        record()["next_attempt"] if interruption != "ordinary" else world.now[0]
    )
    world.boot()
    assert installation()["state"] == (
        "active" if interruption in ("resume", "ordinary") else "failed"
    )
    assert bool(world.rows()[1]["gemini"].enabled) is (interruption == "resume")


def test_decline_during_final_worker_check_leaves_settings_and_release_unmodified(
    world, monkeypatch
):
    offer, payloads = world.publish(omit_batch=True)
    world.cache(offer, payloads)
    world.boot("google_translate")
    gemini = world.rows()[1]["gemini"]
    before = world.store.settings_of(gemini), gemini.revision, world.store.pointers()
    assert review(world, gemini, offer).status_code == 204
    verified = service._verified_staged_release

    def withdraw(*args, **kwargs):
        manifest = verified(*args, **kwargs)
        assert decline(world, gemini).status_code == 204
        return manifest

    monkeypatch.setattr(service, "_verified_staged_release", withdraw)
    world.boot()
    fresh = world.rows()[1]["gemini"]
    assert (
        world.store.settings_of(fresh),
        fresh.revision,
        world.store.pointers(),
    ) == before
    assert not fresh.enabled and not world.store.secret_summary(
        (CONNECTION, fresh.id), frozenset()
    )
    assert not installation()["active_version"]


def test_failure_to_commit_promotion_rolls_back_settings(world, monkeypatch):
    from app.config import settings

    offer, payloads = world.publish(omit_batch=True)
    world.cache(offer, payloads)
    world.boot("google_translate")
    gemini = world.rows()[1]["gemini"]
    before = (
        gemini.model,
        world.store.settings_of(gemini),
        gemini.revision,
        world.store.pointers(),
    )
    assert review(world, gemini, offer).status_code == 204
    authorization = record()["request"]
    settings.translator.gemini_model = "fixture/latest-gemini"
    commit = state_store._commit_document
    refusals = []

    def fail_promotion(connection, revision, document):
        release = json.loads(document)["installations"].get(PLUGIN)
        if release and release.get("state") == "active":
            refusals.append(True)
            raise service.ProviderHubInstallError(
                "fixture failed to write the promotion"
            )
        return commit(connection, revision, document)

    monkeypatch.setattr(state_store, "_commit_document", fail_promotion)
    world.boot()
    fresh = world.rows()[1]["gemini"]
    assert refusals and installation()["state"] == "failed"
    assert not fresh.enabled and record()["request"] == authorization
    assert (
        fresh.model,
        world.store.settings_of(fresh),
        fresh.revision,
        world.store.pointers(),
    ) == before
    assert not world.store.secret_summary((CONNECTION, fresh.id), frozenset())
    view = install_view(world)
    actions = next(row for row in view["connections"] if row["id"] == gemini.id)
    assert actions["pending"] and actions["can_decline"]
    assert view["retry_at"] == record()["next_attempt"]
    assert review(world, fresh, offer).status_code == 204
    assert install_view(world)["retry_at"] == view["retry_at"]
    monkeypatch.setattr(state_store, "_commit_document", commit)
    world.boot()
    assert installation()["state"] == "failed"
    world.now[0] = record()["next_attempt"]
    world.boot()
    assert installation()["state"] == "active"
    fresh = world.rows()[1]["gemini"]
    assert fresh.enabled and fresh.model == "fixture/latest-gemini"
    assert not record().get("request")
