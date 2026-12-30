# coding=utf-8
"""Integration tests for AI Harness managed service, encrypted store, lease wiring, and REST API."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import stat
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from flask import Flask

from provider_hub import capabilities, endpoints
from provider_hub.runtime import front as front_server
from provider_hub.runtime import oci as oci_module
from provider_hub.runtime.pool import PoolLimits, WorkerPool
from provider_hub.runtime.testing.fake_docker import (
    FakeDocker,
    digest_of,
    forbid_real_sockets,
)
from subtitles.tools.translate.runtime import ai_harness, worker_binding
from subtitles.tools.translate.runtime.settings_service import ProbeRequest
from subtitles.tools.translate.runtime.store import TranslatorStore

TOKEN = "H" * 43
ADMIN_SECRET = "admin-secret-" + "h" * 40


def _load_server_module():
    path = Path(__file__).resolve().parents[2] / "docker" / "ai-harness" / "server.py"
    spec = importlib.util.spec_from_file_location("ai_harness_server_int", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SERVER_MOD = _load_server_module()


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _start_front_with_harness(tmp_path: Path):
    harness_state = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "harness-state",
        bearer_token="",
        runner=lambda argv, *, env, cwd, stdin_text, timeout: (
            0,
            json.dumps(
                {"result": "hola", "usage": {"input_tokens": 5, "output_tokens": 3}}
            ),
            "",
        ),
    )
    upstream = SERVER_MOD.HarnessServer(("127.0.0.1", 0), harness_state)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    up_port = upstream.server_address[1]

    cfg = front_server.FrontConfig(
        admin_sha256=_sha256_hex(ADMIN_SECRET),
        upstream_host="127.0.0.1",
        upstream_port=up_port,
        port=0,
        admin_port=0,
        route_profile=front_server.ROUTE_PROFILE_AI_HARNESS,
        max_body=4 * 1024 * 1024,
        upstream_timeout=30.0,
    )
    lease_set = front_server.LeaseSet()
    proxy = front_server.FrontServer(
        ("127.0.0.1", 0), cfg, lease_set, role=front_server.ROLE_PROXY
    )
    admin = front_server.FrontServer(
        ("127.0.0.1", 0), cfg, lease_set, role=front_server.ROLE_ADMIN
    )
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    threading.Thread(target=admin.serve_forever, daemon=True).start()

    # Push caller lease token digest via the admin listener.
    conn = http.client.HTTPConnection("127.0.0.1", admin.server_port, timeout=5)
    try:
        body = json.dumps({"tokens": [_sha256_hex(TOKEN)]}).encode()
        conn.request(
            "PUT",
            front_server.ADMIN_PATH,
            body=body,
            headers={
                "Authorization": f"Bearer {ADMIN_SECRET}",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            },
        )
        assert conn.getresponse().status == 200
    finally:
        conn.close()

    return harness_state, upstream, proxy, admin


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        req_headers = {"Connection": "close"}
        if headers:
            req_headers.update(headers)
        raw = None
        if body is not None:
            raw = json.dumps(body).encode()
            req_headers["Content-Type"] = "application/json"
            req_headers["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, json.loads(data.decode())
    finally:
        conn.close()


def test_front_ai_harness_profile_allowlists_routes_and_rejects_others(tmp_path):
    _, upstream, proxy, admin = _start_front_with_harness(tmp_path)
    try:
        prefix = f"/l/{TOKEN}"

        # Missing or wrong lease tokens fail closed.
        status, _ = _http_req(proxy.server_port, "GET", "/v1/models")
        assert status == 401
        status, _ = _http_req(
            proxy.server_port,
            "GET",
            "/l/wrong-token-value-12345678901234567890/v1/models",
        )
        assert status == 401

        # Allowlisted paths proxy cleanly under a valid lease token.
        status, payload = _http_req(proxy.server_port, "GET", f"{prefix}/health")
        assert status == 200 and payload["status"] == "ok"

        status, payload = _http_req(proxy.server_port, "GET", f"{prefix}/v1/models")
        assert status == 200 and payload["object"] == "list"

        status, payload = _http_req(
            proxy.server_port,
            "POST",
            f"{prefix}/auth/claude/token",
            body={"token": "sk-ant-oat01-proxy-test"},
        )
        assert status == 200 and payload["authenticated"] is True

        status, payload = _http_req(
            proxy.server_port,
            "POST",
            f"{prefix}/v1/chat/completions",
            body={
                "model": "claude/sonnet",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert status == 200 and payload["choices"][0]["message"]["content"] == "hola"

        status, _ = _http_req(proxy.server_port, "DELETE", f"{prefix}/auth/claude")
        assert status == 200

        # Non-allowlisted routes/methods never reach upstream.
        status, _ = _http_req(proxy.server_port, "GET", f"{prefix}/admin")
        assert status == 404
        status, _ = _http_req(
            proxy.server_port, "GET", f"{prefix}/auth/codex/status/../etc"
        )
        assert status == 404
        status, _ = _http_req(proxy.server_port, "GET", f"{prefix}/auth/claude/sync")
        assert status == 405
    finally:
        proxy.shutdown()
        proxy.server_close()
        admin.shutdown()
        admin.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_oci_ai_harness_spec_and_managed_service_front_profile(tmp_path, monkeypatch):
    digest = digest_of("ai-harness-img")
    spec = oci_module.ai_harness_spec(
        "ai_harness", "ghcr.io/lavx/bazarr-ai-harness", digest
    )
    assert spec.port == 8195
    assert spec.read_only_rootfs is True
    assert spec.tmpfs == (("/tmp", 512 * oci_module.MIB),)
    assert spec.memory_bytes == 1536 * oci_module.MIB
    assert spec.pids_limit == 256
    assert spec.env["HARNESS_HOST"] == "0.0.0.0"
    assert "HARNESS_BEARER_TOKEN" not in spec.env

    from provider_hub import managed_services

    with FakeDocker() as fake:
        fake.add_registry_image("ghcr.io/lavx/bazarr-ai-harness", digest)
        fake.add_self("ab" * 32, networks=("bridge",))
        fake.add_image_by_id(digest_of("bazarr-img"))

        front_calls = []

        class StubFrontRuntime:
            def __init__(self, front_spec, **_kw):
                front_calls.append(front_spec)

            def url(self):
                return "http://127.0.0.1:18080"

            def close(self, grace=0):
                return None

        manifest = {
            "schema_version": 2,
            "id": "ai_harness",
            "kind": "service",
            "kind_api": "bazarr.service.v1",
            "name": "AI Harness",
            "version": "1.0.0",
            "min_host_version": "2.8.0",
            "platforms": ["linux-x86_64"],
            "runtime": {
                "artifact": "oci",
                "process": "daemon",
                "image": "ghcr.io/lavx/bazarr-ai-harness",
                "index_digest": digest,
            },
            "provides": [capabilities.AI_HARNESS],
            "requires": [],
            "permissions": ["docker", "network"],
            "endpoints": [],
            "dependencies": {"requirements": []},
            "files": {"README.md": "a" * 64},
            "bundle_sha256": "b" * 64,
            "source": {
                "type": "github",
                "repo": "LavX/bazarr-provider-catalog",
                "ref": "main",
                "commit": "0" * 40,
                "path": "plugins/ai_harness",
                "trusted": True,
            },
        }
        from provider_hub.plugin_manifest import parse_plugin_manifest

        monkeypatch.setenv("BAZARR_MANAGED_CONTAINERS", "true")
        monkeypatch.setattr(managed_services, "FrontRuntime", StubFrontRuntime)
        pool = WorkerPool(PoolLimits(tick=0.05), autostart=False, config_dir=tmp_path)
        try:
            spec_built = managed_services.build_service_spec(
                parse_plugin_manifest(manifest)
            )
            assert spec_built.port == 8195

            service = managed_services.ManagedOciService(
                "ai_harness",
                frozenset({capabilities.AI_HARNESS}),
                spec_built,
                owner_id="0123456789abcdef",
                client_factory=fake.client,
                pool=pool,
            )
            service._default_front_factory()
            assert front_calls
            assert front_calls[0].route_profile == front_server.ROUTE_PROFILE_AI_HARNESS
            assert front_calls[0].max_body_bytes == 4 * 1024 * 1024
            assert front_calls[0].upstream_timeout == 300.0
            service.stop()
        finally:
            pool.close()

    forbid_real_sockets(monkeypatch)
    monkeypatch.setenv(endpoints.AI_HARNESS_ENV, "http://127.0.0.1:8195")
    resolved = capabilities.resolve(
        capabilities.AI_HARNESS,
        {
            "trusted": True,
            "manifest": {"kind": "translator", "requires": [capabilities.AI_HARNESS]},
        },
    )
    assert resolved.capability == capabilities.AI_HARNESS
    assert resolved.source == "env" and resolved.ready is True


_orig_open = ai_harness.open_translation_lease


def test_encrypted_store_and_lease_credential_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    secret = "sk-ant-oat01-ultra-secret-value-999999"
    ai_harness.save_harness_token("claude", {"token": secret}, config_dir=tmp_path)

    store_file = ai_harness.auth_store_path(tmp_path)
    assert store_file.is_file()
    assert stat.S_IMODE(store_file.stat().st_mode) == 0o600
    raw_disk = store_file.read_text(encoding="utf-8")
    assert secret not in raw_disk
    assert "enc:v1:" in raw_disk

    loaded = ai_harness.load_harness_credentials("claude", config_dir=tmp_path)
    assert loaded == {"method": "oauth", "token": secret}

    harness_state = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "srv", bearer_token="ext-bearer-tok"
    )
    srv = SERVER_MOD.HarnessServer(("127.0.0.1", 0), harness_state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        settings_stub = {
            endpoints.ENDPOINTS_SECTION: {
                endpoints.AI_HARNESS_SETTING_KEY: f"http://127.0.0.1:{srv.server_address[1]}",
                endpoints.AI_HARNESS_TOKEN_SETTING_KEY: "ext-bearer-tok",
            }
        }
        # Legacy openai_compatible sentinel row continues to lease.
        conn_cfg = {
            "id": "c1",
            "type": "openai_compatible",
            "settings": {
                "base_url": ai_harness.MANAGED_HARNESS_URL,
                "model": "claude/sonnet",
            },
        }
        secrets_out = {}
        monkeypatch.setattr(
            ai_harness,
            "open_translation_lease",
            lambda *a, **kw: _orig_open(
                *a, settings=settings_stub, config_dir=tmp_path
            ),
        )
        with ai_harness.leased_connection(conn_cfg, secrets_out):
            assert (
                conn_cfg["settings"]["base_url"]
                == f"http://127.0.0.1:{srv.server_address[1]}/v1"
            )
            assert secrets_out["api_key"] == "ext-bearer-tok"
            assert (
                harness_state.auth_status()["harnesses"]["claude"]["authenticated"]
                is True
            )

        # First-class harness backend types lease with sentinel base_url or omitted base_url.
        for backend_type, model_id in (
            ("claude_code", "claude/haiku"),
            ("codex_cli", "codex/gpt-5.4"),
            ("opencode", "opencode/big-pickle"),
        ):
            cfg_sentinel = {
                "id": f"s-{backend_type}",
                "type": backend_type,
                "settings": {
                    "base_url": ai_harness.MANAGED_HARNESS_URL,
                    "model": model_id,
                },
            }
            sec_s: dict[str, str] = {}
            with ai_harness.leased_connection(cfg_sentinel, sec_s):
                assert (
                    cfg_sentinel["settings"]["base_url"]
                    == f"http://127.0.0.1:{srv.server_address[1]}/v1"
                )
                assert sec_s["api_key"] == "ext-bearer-tok"

            cfg_omitted = {
                "id": f"o-{backend_type}",
                "type": backend_type,
                "settings": {"model": model_id},
            }
            sec_o: dict[str, str] = {}
            with ai_harness.leased_connection(cfg_omitted, sec_o):
                assert (
                    cfg_omitted["settings"]["base_url"]
                    == f"http://127.0.0.1:{srv.server_address[1]}/v1"
                )
                assert sec_o["api_key"] == "ext-bearer-tok"

        # Custom non-sentinel base_url on a harness backend is left untouched.
        cfg_custom = {
            "id": "custom-oc",
            "type": "opencode",
            "settings": {
                "base_url": "http://127.0.0.1:9999/v1",
                "model": "opencode/big-pickle",
            },
        }
        sec_c = {"api_key": "user-custom-key"}
        with ai_harness.leased_connection(cfg_custom, sec_c):
            assert cfg_custom["settings"]["base_url"] == "http://127.0.0.1:9999/v1"
            assert sec_c["api_key"] == "user-custom-key"
    finally:
        srv.shutdown()
        srv.server_close()


def test_harness_ports_and_dispatcher_probe_rewriting(tmp_path, monkeypatch):
    settings_stub = {
        endpoints.ENDPOINTS_SECTION: {
            endpoints.AI_HARNESS_SETTING_KEY: "http://127.0.0.1:8195/v1",
        }
    }
    monkeypatch.delenv(endpoints.AI_HARNESS_ENV, raising=False)
    ports = ai_harness.harness_ports(settings_stub)
    assert ports == frozenset({front_server.FRONT_PORT, 8195})

    from subtitles.tools.translate.runtime import probe, workers

    captured = {}

    class FakePort:
        def call(self, plugin_id, op, params, secrets, *, timeout, context=None):
            captured["op"] = op
            captured["base_url"] = params["config"]["connection"]["settings"][
                "base_url"
            ]
            captured["api_key"] = secrets.get("api_key")
            return SimpleNamespace(result={"ok": True, "message": "ok"}, data=b"")

    fake_target = ai_harness.HarnessLeaseTarget(
        root_url="http://127.0.0.1:19090",
        v1_url="http://127.0.0.1:19090/v1",
        api_key="lease-key",
        external=False,
        source="managed",
    )

    @contextmanager
    def fake_lease(*_a, **_kw):
        yield fake_target

    req = ProbeRequest(
        instance_id=1,
        connection_id=2,
        backend_type="openai_compatible",
        model="claude/sonnet",
        values={"base_url": ai_harness.MANAGED_HARNESS_URL},
        destinations=frozenset({ai_harness.MANAGED_HARNESS_URL}),
        input_token_limit=500,
        output_token_limit=200,
        plugin_id="ai_translator",
    )
    workers.bind(FakePort())
    try:
        monkeypatch.setattr(ai_harness, "open_translation_lease", fake_lease)
        res = probe.worker_probe(req)
        assert res["ok"] is True
        assert captured == {
            "op": "test",
            "base_url": "http://127.0.0.1:19090/v1",
            "api_key": "lease-key",
        }

        @contextmanager
        def failing_lease(*_a, **_kw):
            raise ai_harness.HarnessNotReadyError("not installed")
            yield

        monkeypatch.setattr(ai_harness, "open_translation_lease", failing_lease)
        refused = probe.worker_probe(req)
        assert (
            refused["ok"] is False
            and refused["sent"] is False
            and "not installed" in refused["message"]
        )
    finally:
        workers.unbind()

    assert worker_binding._is_harness_url(ai_harness.MANAGED_HARNESS_URL) is True

    # worker_binding admits ai_harness.harness_ports() for first-class harness backend types.
    monkeypatch.setenv(endpoints.AI_HARNESS_ENV, "http://127.0.0.1:8195")
    sample_manifest = {
        "schema_version": 2,
        "id": "ai_translator",
        "kind": "translator",
        "kind_api": "bazarr.translator.v1",
        "name": "AI Subtitle Translator",
        "version": "2.3.0",
        "min_host_version": "2.8.0-rc1",
        "platforms": ["linux-x86_64"],
        "entry_module": "ai_translator",
        "entry_class": "Plugin",
        "endpoints": ["https://models.dev:443"],
        "settings_version": 2,
        "settings": {
            "fields": [],
            "backend_types": {
                "claude_code": {
                    "label": "Claude Code",
                    "fields": [{"key": "model", "type": "options"}],
                },
                "codex_cli": {
                    "label": "Codex CLI",
                    "fields": [{"key": "model", "type": "options"}],
                },
                "opencode": {
                    "label": "OpenCode",
                    "fields": [{"key": "model", "type": "options"}],
                },
            },
        },
        "dependencies": {"requirements": []},
        "files": {"ai_translator.py": "a" * 64},
        "bundle_sha256": "b" * 64,
        "source": {
            "type": "github",
            "repo": "LavX/bazarr-provider-catalog",
            "ref": "main",
            "commit": "0" * 40,
            "path": "plugins/ai_translator",
            "trusted": True,
        },
    }
    fake_inst = SimpleNamespace(manifest=sample_manifest)
    fake_store = SimpleNamespace(
        list_instances=lambda: [
            SimpleNamespace(id=1, plugin_id="ai_translator", enabled=True)
        ],
        settings_of=lambda _obj: {},
        list_connections=lambda _iid: [
            SimpleNamespace(
                id=10, enabled=True, plugin_id="ai_translator", backend_type="opencode"
            ),
        ],
    )
    tw = worker_binding.TranslatorWorkers(
        installation_for=lambda _pid: fake_inst,
        store_factory=lambda: fake_store,
        reserved_ports=lambda: set(),
    )
    assert ai_harness.harness_ports() <= tw.ports_for("ai_translator")
    for btype in ("claude_code", "codex_cli", "opencode"):
        assert ai_harness.harness_ports() <= tw.draft_ports(
            "ai_translator",
            {"config": {"connection": {"type": btype, "settings": {}}}},
        )

    # worker_options passes leased options_secrets through leased_connection with a 35s timeout.
    import app.database as app_database
    import sqlalchemy as sa
    from sqlalchemy.orm import scoped_session, sessionmaker

    opt_engine = sa.create_engine(
        f"sqlite:///{tmp_path / 'opts.db'}", connect_args={"timeout": 30}
    )
    app_database.Base.metadata.create_all(opt_engine)
    opt_session = scoped_session(sessionmaker(bind=opt_engine))
    monkeypatch.setattr(app_database, "database", opt_session)
    opt_captured = {}

    class OptionsFakePort:
        def call(self, plugin_id, op, params, secrets, *, timeout, context=None):
            opt_captured["op"] = op
            opt_captured["base_url"] = params["config"]["connection"]["settings"][
                "base_url"
            ]
            opt_captured["api_key"] = secrets.get("api_key")
            opt_captured["timeout"] = timeout
            return SimpleNamespace(
                result=[
                    {
                        "value": "opencode/big-pickle",
                        "label": "Big Pickle",
                        "context_length": 200000,
                    }
                ],
                data=b"",
            )

    try:
        opt_store = TranslatorStore(opt_session, plugin_active=lambda _pid: True)
        opt_inst = opt_store.create_instance(
            "ai_translator",
            name="AI Subtitle Translator",
            settings_version=2,
            plugin_version="2.3.0",
        )
        workers.bind(OptionsFakePort())
        monkeypatch.setattr(ai_harness, "open_translation_lease", fake_lease)
        opts = probe.worker_options(
            opt_inst.id,
            "opencode",
            "model",
            {"base_url": ai_harness.MANAGED_HARNESS_URL},
        )
        assert opt_captured == {
            "op": "options",
            "base_url": "http://127.0.0.1:19090/v1",
            "api_key": "lease-key",
            "timeout": 35.0,
        }
        assert opts == {
            "items": [
                {
                    "value": "opencode/big-pickle",
                    "label": "Big Pickle",
                    "context_length": 200000,
                }
            ]
        }
    finally:
        workers.unbind()
        opt_session.remove()
        opt_engine.dispose()

    # OpenRouter options carry prompt_price/completion_price; worker_options normalizes them for the form.
    normalized = probe._normalize_option_item(
        {
            "id": "deepseek/deepseek-v4.1-flash-1017",
            "name": "DeepSeek V4.1 Flash",
            "prompt_price": 0.02,
            "completion_price": 0.19999999999999998,
            "context_length": 1048576,
        }
    )
    assert normalized["price_input_per_million"] == 0.02
    assert normalized["price_output_per_million"] == 0.2
    assert normalized["sets"] == {
        "price_input_per_million": 0.02,
        "price_output_per_million": 0.2,
    }


def test_harness_api_routes_status_auth_and_clear(tmp_path, monkeypatch):
    import app.config as app_config
    from api import api_bp
    from app.config import settings
    from app.get_args import args as app_args
    from secret_store import registry as secret_registry
    from secret_store.scrub import scrub_text
    from subtitles.tools.translate import runtime as trans_runtime

    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(app_args, "config_dir", str(tmp_path))
    monkeypatch.setattr(trans_runtime, "runtime_v2_enabled", lambda: True)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="harness-api-test-key")
    for key, value in {
        "enabled": False,
        "token": "",
        "jwt_secret": "",
        "file_id_secret": "",
    }.items():
        monkeypatch.setattr(settings.compat_endpoint, key, value)

    monkeypatch.setattr("provider_hub.state.load_state", lambda: {"installations": {}})

    app = Flask(__name__)
    app.register_blueprint(api_bp)
    client = app.test_client()
    hdrs = {"X-API-KEY": "harness-api-test-key"}

    # 1. Status initially shows unauthenticated harnesses with only {authenticated, method}.
    resp = client.get("/api/translation/harness/status", headers=hdrs)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["sentinel_url"] == ai_harness.MANAGED_HARNESS_URL
    assert data["harnesses"] == {
        "claude": {"authenticated": False, "method": None},
        "codex": {"authenticated": False, "method": None},
        "opencode": {"authenticated": False, "method": None},
    }

    # 2. Save Claude setup-token -> encrypted persistence + reflected in status.
    resp = client.post(
        "/api/translation/harness/claude/auth/token",
        json={"token": "sk-ant-oat01-api-test-token"},
        headers=hdrs,
    )
    assert resp.status_code == 200
    assert resp.get_json() == {
        "harness": "claude",
        "authenticated": True,
        "method": "oauth",
    }
    status_after = client.get(
        "/api/translation/harness/status", headers=hdrs
    ).get_json()
    assert status_after["harnesses"]["claude"] == {
        "authenticated": True,
        "method": "oauth",
    }

    # 3. Removed /models and /connect routes are no longer registered.
    assert (
        client.get("/api/translation/harness/claude/models", headers=hdrs).status_code
        == 404
    )
    assert (
        client.post(
            "/api/translation/harness/claude/connect",
            json={"model": "claude/haiku"},
            headers=hdrs,
        ).status_code
        == 404
    )

    # 4. Device auth without installed/external harness returns 503 with clean refusal.
    monkeypatch.setattr(ai_harness.leases, "open_managed", lambda *a, **kw: None)
    resp = client.post("/api/translation/harness/codex/auth/start", headers=hdrs)
    assert resp.status_code == 503

    # 5. Corrupt auth store degrades cleanly instead of HTTP 500 on /status.
    raw_store = ai_harness.auth_store_path(tmp_path)
    doc = json.loads(raw_store.read_text(encoding="utf-8"))
    doc["harnesses"]["corrupt"] = doc["harnesses"].pop("claude")
    doc["harnesses"]["claude"] = {
        "method": "oauth",
        "payload": "enc:v1:invalid-corrupted-ciphertext",
    }
    raw_store.write_text(json.dumps(doc), encoding="utf-8")
    resp = client.get("/api/translation/harness/status", headers=hdrs)
    assert resp.status_code == 200
    assert resp.get_json()["harnesses"]["claude"]["authenticated"] is False

    # 6. Clear auth removes encrypted credential.
    resp = client.delete("/api/translation/harness/claude/auth", headers=hdrs)
    assert resp.status_code == 200 and resp.get_json() == {"cleared": "claude"}
    resp = client.get("/api/translation/harness/status", headers=hdrs)
    assert resp.get_json()["harnesses"]["claude"]["authenticated"] is False

    # 7. Validation checks: non-string external_token.
    assert (
        client.put(
            "/api/translation/harness/config",
            json={"external_url": "http://127.0.0.1:8195", "external_token": 42},
            headers=hdrs,
        ).status_code
        == 400
    )

    # 8. Config persistence uses write_config() and write-only secret registry covers endpoints.ai_harness_v1_token.
    assert "endpoints.ai_harness_v1_token" in secret_registry.WRITE_ONLY_SECRETS
    monkeypatch.setattr(app_config, "write_config", lambda **_kw: True)
    ai_harness.save_harness_token(
        "codex",
        {"auth_json": {"OPENAI_API_KEY": "sk-codex-uppercase-123456"}},
        config_dir=tmp_path,
    )
    scrubbed = scrub_text("leak sk-codex-uppercase-123456 end")
    assert "sk-codex-uppercase-123456" not in scrubbed and "***" in scrubbed

    resp = client.put(
        "/api/translation/harness/config",
        json={
            "external_url": "http://127.0.0.1:8195",
            "external_token": "ext-secret-value-1234",
        },
        headers=hdrs,
    )
    assert resp.status_code == 200 and resp.get_json() == {
        "external_url": "http://127.0.0.1:8195",
        "has_token": True,
    }
    assert endpoints.ai_harness_token(settings) == "ext-secret-value-1234"
    assert "ai_harness_v1_token" not in (
        app_config.get_settings().get("endpoints") or {}
    )
    assert (
        client.put(
            "/api/translation/harness/config",
            json={"external_url": "", "clear_token": True},
            headers=hdrs,
        ).get_json()["has_token"]
        is False
    )


def test_migrate_legacy_harness_connections(tmp_path):
    import app.database as app_database
    import sqlalchemy as sa
    from app.database import TableTranslatorConnection
    from sqlalchemy.orm import scoped_session, sessionmaker

    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'mig.db'}", connect_args={"timeout": 30}
    )
    app_database.Base.metadata.create_all(eng)
    session = scoped_session(sessionmaker(bind=eng))
    try:
        store = TranslatorStore(session, plugin_active=lambda _pid: True)
        inst = store.create_instance(
            "ai_translator",
            name="AI Subtitle Translator",
            settings_version=2,
            plugin_version="2.3.0",
        )

        rows = [
            TableTranslatorConnection(
                instance_id=inst.id,
                position=0,
                backend_type="openai_compatible",
                model="claude/haiku",
                settings_json=json.dumps(
                    {
                        "preset": "custom",
                        "base_url": ai_harness.MANAGED_HARNESS_URL,
                        "model": "claude/haiku",
                        "parallel_batches": 1,
                        "max_tokens": 8192,
                    }
                ),
                enabled=1,
                revision=1,
            ),
            TableTranslatorConnection(
                instance_id=inst.id,
                position=1,
                backend_type="openai_compatible",
                model="codex/gpt-6-luna",
                settings_json=json.dumps(
                    {
                        "preset": "custom",
                        "base_url": ai_harness.MANAGED_HARNESS_URL,
                        "parallel_batches": 1,
                    }
                ),
                enabled=1,
                revision=2,
            ),
            TableTranslatorConnection(
                instance_id=inst.id,
                position=2,
                backend_type="openai_compatible",
                model="opencode/big-pickle",
                settings_json=json.dumps(
                    {
                        "preset": "custom",
                        "base_url": ai_harness.MANAGED_HARNESS_URL,
                        "parallel_batches": 1,
                    }
                ),
                enabled=1,
                revision=1,
            ),
            TableTranslatorConnection(
                instance_id=inst.id,
                position=3,
                backend_type="openai_compatible",
                model="qwen2.5",
                settings_json=json.dumps(
                    {
                        "preset": "lmstudio",
                        "base_url": "http://127.0.0.1:1234/v1",
                        "parallel_batches": 1,
                    }
                ),
                enabled=1,
                revision=1,
            ),
        ]
        session.add_all(rows)
        session.commit()

        count = ai_harness.migrate_legacy_harness_connections(
            store,
            inst.id,
            ("claude_code", "codex_cli", "opencode", "openai_compatible"),
        )
        assert count == 3

        updated = store.list_connections(inst.id)
        by_model = {r.model: r for r in updated}
        assert by_model["claude/haiku"].backend_type == "claude_code"
        assert "preset" not in store.settings_of(by_model["claude/haiku"])
        assert "max_tokens" not in store.settings_of(by_model["claude/haiku"])
        assert by_model["claude/haiku"].revision == 2

        assert by_model["codex/gpt-6-luna"].backend_type == "codex_cli"
        assert "preset" not in store.settings_of(by_model["codex/gpt-6-luna"])
        assert by_model["opencode/big-pickle"].backend_type == "opencode"
        assert by_model["qwen2.5"].backend_type == "openai_compatible"
        assert store.settings_of(by_model["qwen2.5"])["preset"] == "lmstudio"

        # Idempotent on repeated calls.
        assert (
            ai_harness.migrate_legacy_harness_connections(
                store,
                inst.id,
                ("claude_code", "codex_cli", "opencode", "openai_compatible"),
            )
            == 0
        )
    finally:
        session.remove()
        eng.dispose()
