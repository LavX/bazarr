# coding=utf-8
"""Tests for multi-account provider credential pools, rotation, failover, scrubbing, and migration."""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for p in (os.path.join(ROOT, "bazarr"), os.path.join(ROOT, "custom_libs")):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture
def pool_session(tmp_path):
    from app.database import Base

    db_file = tmp_path / "cred_pool.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_credential_pool_crud_encryption_redaction_and_duplicate_409(
    pool_session, caplog
):
    from flask import Flask
    from flask_restx import Api
    from api.providers import credentials as cred_api
    from app.database import TableProviderCredentialPools
    from provider_hub import credential_pool
    from secret_store.crypto import SECRET_MARKER_PREFIX
    from secret_store.scrub import scrub_text

    app = Flask(__name__)
    api = Api(app, prefix="/api")
    api.add_namespace(cred_api.api_ns_providers_credentials, path="/")

    secret_val = "sk-top-secret-provider-key-987654321"

    with (
        patch.object(credential_pool, "database", pool_session),
        patch.object(credential_pool, "persist_master_key"),
        patch.object(credential_pool, "_notify_provider_unthrottled"),
        patch.object(cred_api, "_provider_schema_fields", return_value=(None, None)),
        patch(
            "api.utils._resolve_principal_from_key",
            side_effect=lambda k: (
                SimpleNamespace(user_id=1) if k == "test-key" else None
            ),
        ),
        patch("api.utils._bind_principal"),
    ):
        client = app.test_client()
        headers = {"X-API-KEY": "test-key"}

        # Create entry
        resp_create = client.post(
            "/api/providers/subdl/credentials",
            json={
                "label": "Primary Key",
                "priority": 0,
                "secrets": {"api_key": secret_val},
                "non_secret_overrides": {"username": "alice"},
            },
            headers=headers,
        )
        assert resp_create.status_code == 201
        created = resp_create.get_json()["data"]
        assert created["label"] == "Primary Key"
        assert created["secrets_configured"] == {"api_key": True}
        assert created["non_secret_overrides"] == {"username": "alice"}
        assert secret_val not in json.dumps(created)

        # Duplicate label -> 409 Conflict
        resp_dup = client.post(
            "/api/providers/subdl/credentials",
            json={
                "label": "Primary Key",
                "secrets": {"api_key": "another-secret-value"},
            },
            headers=headers,
        )
        assert resp_dup.status_code == 409

        # Database stores ciphertext only (enc:v1:...), never plaintext.
        db_row = pool_session.execute(
            select(TableProviderCredentialPools).where(
                TableProviderCredentialPools.id == created["id"]
            )
        ).scalar_one()
        assert secret_val not in db_row.encrypted_secrets_json
        stored_map = json.loads(db_row.encrypted_secrets_json)
        assert stored_map["api_key"].startswith(SECRET_MARKER_PREFIX)

        # Registered in secret_store.scrub so logs/errors redact it.
        assert secret_val not in scrub_text(f"Error with key {secret_val} on subdl")
        assert secret_val not in caplog.text

        # GET list never leaks plaintext.
        resp_list = client.get("/api/providers/subdl/credentials", headers=headers)
        assert resp_list.status_code == 200
        assert secret_val not in resp_list.get_data(as_text=True)

        # PATCH updates priority and resets cooldown.
        credential_pool.record_call_failure(
            "subdl", created["id"], error_kind="throttled", session=pool_session
        )
        resp_patch = client.patch(
            f"/api/providers/subdl/credentials/{created['id']}",
            json={"priority": 2, "reset_cooldown": True},
            headers=headers,
        )
        assert resp_patch.status_code == 200
        patched = resp_patch.get_json()["data"]
        assert patched["priority"] == 2
        assert patched["state"] == "active"

        # POST /test runs isolated check against SDK 'test' op and returns 200.
        fake_ctx = SimpleNamespace(page=None)
        with (
            patch(
                "provider_hub.plugin_host.optional_context_config",
                return_value=(fake_ctx, {}, {}),
            ),
            patch(
                "provider_hub.plugin_host.call_plugin",
                return_value={"ok": True},
            ) as mock_call,
        ):
            resp_test = client.post(
                f"/api/providers/subdl/credentials/{created['id']}/test",
                headers=headers,
            )
        assert resp_test.status_code == 200
        assert resp_test.get_json()["ok"] is True
        assert mock_call.call_args.args[1] == "test"

        # DELETE removes entry -> 204; second delete -> 404.
        resp_del = client.delete(
            f"/api/providers/subdl/credentials/{created['id']}", headers=headers
        )
        assert resp_del.status_code == 204
        resp_del2 = client.delete(
            f"/api/providers/subdl/credentials/{created['id']}", headers=headers
        )
        assert resp_del2.status_code == 404


def test_selection_priority_round_robin_quota_learning_and_recovery(pool_session):
    from provider_hub import credential_pool

    base_now = datetime(2027, 1, 1, 10, 0, 0)
    with (
        patch.object(credential_pool, "persist_master_key"),
        patch.object(credential_pool, "_notify_provider_unthrottled"),
    ):
        e1 = credential_pool.create_entry(
            "opensubtitlescom",
            label="VIP 1",
            priority=0,
            secrets={"api_key": "vip-key-1"},
            now=base_now,
            session=pool_session,
        )
        e2 = credential_pool.create_entry(
            "opensubtitlescom",
            label="VIP 2",
            priority=0,
            secrets={"api_key": "vip-key-2"},
            now=base_now,
            session=pool_session,
        )
        e3 = credential_pool.create_entry(
            "opensubtitlescom",
            label="Free Fallback",
            priority=5,
            secrets={"api_key": "free-key-3"},
            now=base_now,
            session=pool_session,
        )

    # Priority 0 peers round-robin ahead of priority 5.
    c1 = credential_pool.select_credential(
        "opensubtitlescom", now=base_now + timedelta(seconds=1), session=pool_session
    )
    c2 = credential_pool.select_credential(
        "opensubtitlescom", now=base_now + timedelta(seconds=2), session=pool_session
    )
    c3 = credential_pool.select_credential(
        "opensubtitlescom", now=base_now + timedelta(seconds=3), session=pool_session
    )
    assert c1 is not None and c2 is not None and c3 is not None
    assert c1.entry_id == e1["id"]
    assert c2.entry_id == e2["id"]
    assert c3.entry_id == e1["id"]
    # Distinct deterministic opaque slot IDs never containing secrets.
    assert c1.slot_id != c2.slot_id
    assert "vip-key-1" not in c1.slot_id
    assert "vip-key-2" not in c2.slot_id

    # Learned quota updates on download.
    credential_pool.record_call_success(
        e1["id"],
        is_download=True,
        quota_headers={
            "X-RateLimit-Limit": "100",
            "X-RateLimit-Remaining": "99",
            "X-RateLimit-Reset": "60",
        },
        now=base_now + timedelta(seconds=4),
        session=pool_session,
    )
    listed = {
        row["id"]: row
        for row in credential_pool.list_entries(
            "opensubtitlescom",
            now=base_now + timedelta(seconds=5),
            session=pool_session,
        )
    }
    assert listed[e1["id"]]["daily_used"] == 1
    assert listed[e1["id"]]["daily_limit_observed"] == 100
    assert listed[e1["id"]]["rate_limit_remaining"] == 99

    # Throttle both VIP keys -> falls back to priority-5 Free Fallback.
    assert (
        credential_pool.record_call_failure(
            "opensubtitlescom",
            e1["id"],
            error_kind="throttled",
            retry_after=120,
            now=base_now + timedelta(seconds=10),
            session=pool_session,
        )
        is True
    )
    assert (
        credential_pool.record_call_failure(
            "opensubtitlescom",
            e2["id"],
            error_kind="exhausted",
            now=base_now + timedelta(seconds=10),
            session=pool_session,
        )
        is True
    )
    fallback_pick = credential_pool.select_credential(
        "opensubtitlescom", now=base_now + timedelta(seconds=15), session=pool_session
    )
    assert fallback_pick is not None and fallback_pick.entry_id == e3["id"]

    # After 120s cooldown passes, VIP 1 auto-recovers and wins again over priority-5 fallback.
    recovered_pick = credential_pool.select_credential(
        "opensubtitlescom", now=base_now + timedelta(seconds=140), session=pool_session
    )
    assert recovered_pick is not None and recovered_pick.entry_id == e1["id"]


def test_hub_provider_transparent_failover_and_slot_isolation(pool_session):
    from provider_hub import credential_pool, plugin_host
    from provider_hub.registry import SdkHubProxyProvider
    from subliminal.exceptions import AuthenticationError, DownloadLimitExceeded
    from subliminal_patch.exceptions import TooManyRequests

    with (
        patch.object(credential_pool, "persist_master_key"),
        patch.object(credential_pool, "_notify_provider_unthrottled"),
    ):
        e1 = credential_pool.create_entry(
            "jimaku",
            label="Key A",
            priority=0,
            secrets={"api_key": "secret-a"},
            non_secret_overrides={"account": "acct_a"},
            session=pool_session,
        )
        e2 = credential_pool.create_entry(
            "jimaku",
            label="Key B",
            priority=1,
            secrets={"api_key": "secret-b"},
            non_secret_overrides={"account": "acct_b"},
            session=pool_session,
        )

    class _TestProvider(SdkHubProxyProvider):
        provider_name = "jimaku"
        manifest = SimpleNamespace(
            raw={"permissions": ["network"]}, secret_fields=("api_key",)
        )

    prov = _TestProvider()
    seen_calls: list[tuple[str | None, dict | None]] = []

    def fake_call_plugin(pid, op, params, **kwargs):
        slot = params["config"].get("credential_slot_id")
        seen_calls.append((slot, kwargs.get("secrets")))
        if len(seen_calls) == 1:
            raise plugin_host.PluginHostError(
                "429 Too Many Requests", code="rate_limited"
            )
        return {"ok": True, "subtitles": [], "quota": {"x-ratelimit-remaining": 49}}

    with (
        patch.object(credential_pool, "database", pool_session),
        patch.object(
            plugin_host, "optional_context_config", return_value=(None, {}, {})
        ),
        patch.object(plugin_host, "call_plugin", side_effect=fake_call_plugin),
    ):
        res = prov._call_sdk("search", {"video": {}, "languages": []})
        assert res["ok"] is True
        assert len(seen_calls) == 2
        assert seen_calls[0][0] != seen_calls[1][0]
        assert seen_calls[0][1] == {"api_key": "secret-a"}
        assert seen_calls[1][1] == {"api_key": "secret-b"}

        # Now fail Key B with download_limit -> all keys cooling down -> raises DownloadLimitExceeded.
        with patch.object(
            plugin_host,
            "call_plugin",
            side_effect=plugin_host.PluginHostError(
                "Daily cap hit", code="download_limit"
            ),
        ):
            with pytest.raises(DownloadLimitExceeded):
                prov._call_sdk("download", {"subtitle": {}})

        # Reset Key A and fail with auth_required -> marks auth_failed and raises AuthenticationError (since Key B exhausted).
        credential_pool.update_entry(
            "jimaku", e1["id"], reset_cooldown=True, session=pool_session
        )
        with patch.object(
            plugin_host,
            "call_plugin",
            side_effect=plugin_host.PluginHostError("Bad key", code="auth_required"),
        ):
            with pytest.raises(AuthenticationError):
                prov._call_sdk("search", {"video": {}, "languages": []})

        # With both entries unavailable, next call raises TooManyRequests immediately.
        with pytest.raises(TooManyRequests):
            prov._call_sdk("search", {"video": {}, "languages": []})

    assert e2["id"] != e1["id"]


def test_provider_credential_pool_alembic_migration_roundtrip(tmp_path):
    """Verify e7b2d4c9a183 upgrades cleanly, downgrades cleanly, and re-upgrades on SQLite/PG."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from migrations.versions import e7b2d4c9a183_provider_credential_pools as mig

    pg_url = os.environ.get("BAZARR_PG_TEST_URL")
    db_url = pg_url or f"sqlite:///{tmp_path / 'pool_mig.db'}"
    engine = create_engine(db_url)
    pg_schema = f"test_pool_{uuid.uuid4().hex[:8]}" if pg_url else None
    try:
        with engine.begin() as conn:
            if pg_schema:
                conn.execute(sa.text(f'CREATE SCHEMA "{pg_schema}"'))
                conn.execute(sa.text(f'SET search_path TO "{pg_schema}"'))
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()
                insp = sa.inspect(conn)
                assert "table_provider_credential_pools" in insp.get_table_names(
                    schema=pg_schema
                )
                idxs = {
                    i["name"]
                    for i in insp.get_indexes(
                        "table_provider_credential_pools", schema=pg_schema
                    )
                }
                assert "ux_provider_credential_pools_provider_label" in idxs
                assert "ix_provider_credential_pools_provider_id" in idxs

                # Idempotent second upgrade
                mig.upgrade()

                # Downgrade
                mig.downgrade()
                insp2 = sa.inspect(conn)
                assert "table_provider_credential_pools" not in insp2.get_table_names(
                    schema=pg_schema
                )

                # Re-upgrade
                mig.upgrade()
                insp3 = sa.inspect(conn)
                assert "table_provider_credential_pools" in insp3.get_table_names(
                    schema=pg_schema
                )
    finally:
        if pg_schema:
            with engine.begin() as conn:
                conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE'))
        engine.dispose()


def test_v1_hub_proxy_provider_search_and_download_failover(pool_session):
    """Verify v1 catalog HubProxyProvider overlays pooled credentials and fails over on search/download."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from provider_hub import credential_pool
    from provider_hub.registry import HubProxyProvider
    from subliminal.exceptions import DownloadLimitExceeded
    from subliminal_patch.exceptions import TooManyRequests

    with patch.object(credential_pool, "database", pool_session):
        e1 = credential_pool.create_entry(
            "opensubtitlescom",
            label="Primary Account",
            priority=0,
            secrets={"password": "pw-1", "apikey": "ak-1"},
            non_secret_overrides={"username": "user_one"},
            session=pool_session,
        )
        e2 = credential_pool.create_entry(
            "opensubtitlescom",
            label="Backup Account",
            priority=1,
            secrets={"password": "pw-2", "apikey": "ak-2"},
            non_secret_overrides={"username": "user_two"},
            session=pool_session,
        )

    class _FakeV1Provider(HubProxyProvider):
        provider_name = "opensubtitlescom"
        manifest = SimpleNamespace(
            raw={"permissions": ["network"]},
            secret_fields=("username", "password", "apikey"),
        )

        def __init__(self):
            self.config = {"use_hash": True}
            self.timeout = 30
            self.seen_search_configs: list[dict] = []
            self.seen_download_configs: list[dict] = []
            self.fail_first_search = True
            self.fail_first_download = True

        @contextmanager
        def _operation(self):
            yield SimpleNamespace(config=lambda cfg: dict(cfg))

        def _worker(self):
            return SimpleNamespace(outcome_recorded=lambda: None)

        def _allows_alt_title_fallback(self):
            return False

        def _search_once(
            self, config, video_payload, lang_payloads, timeout, source_context
        ):
            self.seen_search_configs.append(dict(config))
            if self.fail_first_search:
                self.fail_first_search = False
                exc = TooManyRequests("429")
                setattr(exc, "retry_after", 60)
                raise exc
            return SimpleNamespace(payload={"candidates": []}, events=[]), 0, 0

        def _gated_request(self, op, request, timeout, **_kwargs):
            self.seen_download_configs.append(dict(request["config"]))
            if self.fail_first_download:
                self.fail_first_download = False
                raise DownloadLimitExceeded("Daily cap")
            return SimpleNamespace(payload={"content_b64": ""}, events=[])

    prov = _FakeV1Provider()
    fake_video = SimpleNamespace(
        name="/media/Example.2026.mkv",
        original_path="/media/Example.2026.mkv",
        title="Example",
        year=2026,
        size=1024,
        hashes={},
    )
    fake_sub = SimpleNamespace(
        provider_payload={"id": "sub-1"},
        language=SimpleNamespace(alpha3="eng", country=None, hi=False, forced=False),
        source_context=None,
    )

    with (
        patch.object(credential_pool, "database", pool_session),
        patch(
            "provider_hub.registry.video_to_payload",
            return_value={
                "title": "Example",
                "season": None,
                "episode": None,
                "absolute_episode": None,
            },
        ),
        patch(
            "provider_hub.registry.language_to_payload",
            return_value={"alpha3": "eng", "hi": False, "forced": False},
        ),
        patch("provider_hub.registry._consume_runtime_events"),
        patch("provider_hub.registry.worker_download_to_content"),
    ):
        # Search fails over from Primary (429) to Backup.
        prov.list_subtitles(fake_video, [fake_sub.language])
        assert len(prov.seen_search_configs) == 2
        assert prov.seen_search_configs[0]["username"] == "user_one"
        assert prov.seen_search_configs[0]["apikey"] == "ak-1"
        assert prov.seen_search_configs[0]["use_hash"] is True
        assert prov.seen_search_configs[1]["username"] == "user_two"
        assert prov.seen_search_configs[1]["apikey"] == "ak-2"
        assert (
            prov.seen_search_configs[0]["credential_slot_id"]
            != prov.seen_search_configs[1]["credential_slot_id"]
        )

        # Reset Primary, then download fails over from Primary (DownloadLimitExceeded) to Backup and increments Backup daily_used.
        credential_pool.update_entry(
            "opensubtitlescom", e1["id"], reset_cooldown=True, session=pool_session
        )
        assert prov._download_subtitle(fake_sub) is True
        assert len(prov.seen_download_configs) == 2
        assert prov.seen_download_configs[0]["username"] == "user_one"
        assert prov.seen_download_configs[1]["username"] == "user_two"

        by_id = {
            row["id"]: row
            for row in credential_pool.list_entries(
                "opensubtitlescom", session=pool_session
            )
        }
        assert by_id[e1["id"]]["state"] == "exhausted"
        assert by_id[e2["id"]]["state"] == "active"
        assert by_id[e2["id"]]["daily_used"] == 1


def test_provider_schema_fields_sdk_and_v1_manifest():
    """Verify _provider_schema_fields resolves both SDK PluginContext dict fields and v1 catalog manifests."""
    from types import SimpleNamespace

    from api.providers import credentials as creds_api
    from provider_hub import plugin_host

    # 1. SDK PluginContext with dict[str, FieldSpec] page.fields (including host_only and secret).
    sdk_ctx = SimpleNamespace(
        page=SimpleNamespace(
            fields={
                "api_key": SimpleNamespace(secret=True, host_only=False),
                "username": SimpleNamespace(secret=False, host_only=False),
                "internal_flag": SimpleNamespace(secret=False, host_only=True),
                "token": SimpleNamespace(secret=False, host_only=False),
            }
        )
    )
    with patch.object(
        plugin_host, "optional_context_config", return_value=(sdk_ctx, {}, {})
    ):
        sdk_secrets, sdk_overrides = creds_api._provider_schema_fields("custom_sdk")
    assert sdk_secrets == {"api_key", "token"}
    assert sdk_overrides == {"username"}

    # 2. v1 catalog provider (e.g. opensubtitlescom: username listed in secret_fields + config_schema).
    v1_cls = SimpleNamespace(
        manifest=SimpleNamespace(
            secret_fields=("username", "password", "apikey"),
            config_schema={
                "properties": {
                    "username": {"type": "string"},
                    "password": {"type": "string"},
                    "apikey": {"type": "string"},
                    "use_hash": {"type": "boolean"},
                }
            },
        )
    )
    with (
        patch.object(
            plugin_host, "optional_context_config", return_value=(None, {}, {})
        ),
        patch(
            "subliminal_patch.extensions.provider_registry",
            {"opensubtitlescom": v1_cls},
        ),
    ):
        v1_secrets, v1_overrides = creds_api._provider_schema_fields("opensubtitlescom")
    assert v1_secrets == {"username", "password", "apikey"}
    assert v1_overrides == {"username", "use_hash"}
    assert "password" not in (v1_overrides or set())
    assert "apikey" not in (v1_overrides or set())


def test_credential_pool_security_and_edge_case_guards(pool_session):
    """Verify sensitive-override rejection, clear_secrets validation, empty-update guard, stale daily reset, and non-mutating /test."""
    from api.providers import credentials as creds_api
    from app.database import TableProviderCredentialPools
    from provider_hub import credential_pool, plugin_host

    base_now = datetime(2027, 1, 2, 10, 0, 0)

    # Sensitive keys in non_secret_overrides must be rejected on create.
    with pytest.raises(credential_pool.CredentialPoolError):
        credential_pool.create_entry(
            "subdl",
            label="Bad Plaintext",
            non_secret_overrides={"api_key": "plaintext-leak"},
            session=pool_session,
        )

    entry = credential_pool.create_entry(
        "subdl",
        label="Valid Key",
        secrets={"api_key": "secret-1"},
        now=base_now,
        session=pool_session,
    )

    # Bare string clear_secrets must be rejected.
    with pytest.raises(credential_pool.CredentialPoolError):
        credential_pool.update_entry(
            "subdl",
            entry["id"],
            clear_secrets="api_key",  # type: ignore[arg-type]
            session=pool_session,
        )

    # Clearing the last remaining secret with no overrides must be rejected.
    with pytest.raises(credential_pool.CredentialPoolError):
        credential_pool.update_entry(
            "subdl",
            entry["id"],
            clear_secrets=["api_key"],
            session=pool_session,
        )

    # Record a download then a non-download success after daily_reset_at -> DB daily_used resets to 0.
    credential_pool.record_call_success(
        entry["id"], is_download=True, now=base_now, session=pool_session
    )
    credential_pool.record_call_success(
        entry["id"],
        is_download=False,
        now=base_now + timedelta(days=2),
        session=pool_session,
    )
    row = pool_session.execute(
        select(TableProviderCredentialPools).where(
            TableProviderCredentialPools.id == entry["id"]
        )
    ).scalar_one()
    assert row.daily_used == 0
    assert row.daily_reset_at is None

    # Mark entry auth_failed, then run _run_entry_test when no live test is supported -> must stay auth_failed!
    credential_pool.record_call_failure(
        "subdl",
        entry["id"],
        error_kind="auth_failed",
        error_code="auth_required",
        now=base_now + timedelta(days=2),
        session=pool_session,
    )
    with (
        patch.object(credential_pool, "database", pool_session),
        patch.object(
            plugin_host, "optional_context_config", return_value=(None, {}, {})
        ),
    ):
        ok, msg = creds_api._run_entry_test("subdl", entry["id"])
    assert ok is False
    assert "not supported" in msg.lower()
    entries_after = credential_pool.list_entries(
        "subdl", now=base_now + timedelta(days=2, seconds=5), session=pool_session
    )
    assert entries_after[0]["state"] == "auth_failed"

    # translate_worker_error preserves retry_after on RequestFailed.
    from provider_hub.runtime.errors import RequestFailed

    translated = plugin_host.translate_worker_error(
        RequestFailed("429", code="rate_limited", retry_after=45.0)
    )
    assert translated.code == "rate_limited"
    assert translated.retry_after == 45.0

    # SDK page with 0 secret fields preserves empty set() (not unrestricted None).
    no_secret_ctx = SimpleNamespace(
        page=SimpleNamespace(
            fields={"username": SimpleNamespace(secret=False, host_only=False)}
        )
    )
    with patch.object(
        plugin_host, "optional_context_config", return_value=(no_secret_ctx, {}, {})
    ):
        s_fields, o_fields = creds_api._provider_schema_fields("no_secret_sdk")
    assert s_fields == set()
    assert o_fields == {"username"}
