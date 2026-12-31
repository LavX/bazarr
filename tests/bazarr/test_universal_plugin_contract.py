# coding=utf-8
"""Conformance and security tests for the Universal Plugin Contract v1 host."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from flask import Flask
from flask_restx import Api

from api.plugins import api_ns_plugins
from provider_hub import leases, managed_services, plugin_host, settings_schema
from provider_hub.kinds import TRANSCRIBER
from provider_hub.kinds.transcriber import TranscriberKind
from provider_hub.manifest import ManifestValidationError
from provider_hub.plugin_manifest import parse_plugin_manifest
from subtitles import whisper_runtime


_ACME_PLUGIN_SOURCE = """# coding=utf-8
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from bazarr_plugin_sdk.transcriber.v1 import TranscriberPlugin


class AcmeTranscriber(TranscriberPlugin):
    def describe(self):
        return {"id": "acme_transcriber", "name": "Acme Speech", "version": "1.0.0"}

    def validate(self, config):
        return {"ok": True}

    async def options(self, field, config, secrets=None, ctx=None):
        mode = config.get("engine_mode", "local")
        return [
            {
                "value": f"acme-{mode}-v1",
                "label": f"Acme {mode} v1",
                "recommended": True,
                "downloaded": False,
            }
        ]

    async def test(self, config, secrets=None, ctx=None):
        sec = dict(secrets or {})
        return {
            "ok": True,
            "server": f"Acme ({config.get('engine_mode')})",
            "message": "Acme ready",
            "latency_ms": 5,
            "seen_endpoint": config.get("server_url", ""),
            "seen_weights": config.get("weights_path", ""),
            "has_token": bool(sec.get("token")),
            "seen_tool": config.get("tool_path", ""),
        }

    async def download_model(self, model, config, ctx=None):
        data_dir = Path(os.environ["BAZARR_PLUGIN_DATA_DIR"])
        models_dir = data_dir / "models"
        if model == "acme-vad":
            vad = models_dir / "vad" / "acme-vad.bin"
            vad.parent.mkdir(parents=True, exist_ok=True)
            vad.write_bytes(b"lmgg" + b"\\x00" * 16)
        elif model == "acme-pack-v1":
            pack = models_dir / "packs" / model
            pack.mkdir(parents=True, exist_ok=True)
            (pack / "weights.onnx").write_bytes(b"onnx")
            (pack / "vocab.txt").write_text("a\\n", encoding="utf-8")
        else:
            out = models_dir / f"acme-{model}.bin"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"lmgg" + b"\\x00" * 16)
        return {
            "model": config.get("alias_name") or model,
            "downloaded": True,
            "alias_seen": config.get("alias_name", ""),
            "extra_seen": config.get("injected_extra", ""),
        }

    async def delete_model(self, model, config):
        return {"model": model, "deleted": True}

    async def detect_language(self, request, ctx=None):
        return {"language": "eng", "probability": 0.99}

    async def transcribe(self, request, ctx=None):
        srt = b"1\\n00:00:00,000 --> 00:00:01,500\\nHello from Acme\\n"
        return {
            "content_b64": base64.b64encode(srt).decode("ascii"),
            "content_sha256": hashlib.sha256(srt).hexdigest(),
            "empty": False,
            "engine_mode": request.get("config", {}).get("engine_mode", ""),
            "endpoint": request.get("config", {}).get("server_url", ""),
            "weights_path": request.get("config", {}).get("weights_path", ""),
            "has_token": bool((request.get("secrets") or {}).get("token")),
        }
"""


def _acme_settings_page() -> dict:
    return {
        "slug": "acme-stt",
        "title": "Acme Speech",
        "description": "Synthetic third-party speech-to-text plugin",
        "test_action": {"label": "Test Acme", "op": "test"},
        "origin_field": "server_url",
        "service_capability": "acme_gpu.v1",
        "service_field": "gpu_backend",
        "service_mode_field": "engine_mode",
        "service_mode_value": "managed_gpu",
        "sections": [
            {
                "id": "engine",
                "title": "Engine",
                "fields": [
                    {
                        "key": "engine_mode",
                        "type": "choice",
                        "label": "Engine Mode",
                        "default": "local",
                        "options": [
                            {"value": "local", "label": "Local CPU"},
                            {"value": "local_pack", "label": "Local Pack"},
                            {"value": "managed_gpu", "label": "Managed GPU"},
                            {"value": "remote", "label": "Remote Server"},
                        ],
                    },
                    {
                        "key": "gpu_backend",
                        "type": "service_picker",
                        "label": "GPU Service",
                        "default": "",
                        "visible_when": {"engine_mode": "managed_gpu"},
                    },
                    {
                        "key": "server_url",
                        "type": "text",
                        "label": "Server URL",
                        "default": "",
                        "url": True,
                        "required": True,
                        "visible_when": {"engine_mode": "remote"},
                    },
                    {
                        "key": "token",
                        "type": "secret",
                        "label": "Access Token",
                        "origin_bound_secret": True,
                        "visible_when": {"engine_mode": "remote"},
                    },
                ],
            },
            {
                "id": "model",
                "title": "Model",
                "fields": [
                    {
                        "key": "model",
                        "type": "model_picker",
                        "label": "Model",
                        "default": "base-v1",
                        "free_text": True,
                        "options_autoload": True,
                        "options_depends_on": ["engine_mode", "gpu_backend"],
                        "options_op": "options",
                        "download_action": "download_model",
                        "delete_action": "delete_model",
                    },
                    {
                        "key": "weights_path",
                        "type": "text",
                        "label": "Custom Weights",
                        "default": "",
                        "grant": "read_file",
                        "extensions": [".bin", ".gguf"],
                        "visible_when": {"engine_mode": "local"},
                    },
                    {
                        "key": "enable_vad",
                        "type": "toggle",
                        "label": "Enable VAD",
                        "default": True,
                    },
                    {
                        "key": "tool_path",
                        "type": "text",
                        "label": "FFmpeg Path",
                        "default": "ffmpeg",
                        "grant": "executable",
                        "executable_names": ["ffmpeg", "ffmpeg.exe"],
                        "companion_names": ["ffprobe", "ffprobe.exe"],
                    },
                    {
                        "key": "workers",
                        "type": "integer",
                        "label": "Workers",
                        "default": 2,
                        "min": 1,
                        "max": 16,
                    },
                    {
                        "key": "tag",
                        "type": "text",
                        "label": "Profile Tag",
                        "default": "",
                        "pattern": r"^[a-z0-9_-]{1,32}$",
                    },
                ],
            },
        ],
        "actions": [
            {
                "id": "download_model",
                "op": "download_model",
                "label": "Download",
                "network": True,
                "heavy": True,
            },
            {
                "id": "delete_model",
                "op": "delete_model",
                "label": "Delete",
                "network": False,
                "heavy": False,
            },
            {
                "id": "fetch_custom",
                "op": "download_model",
                "label": "Fetch Custom",
                "network": True,
                "heavy": True,
                "section": "model",
                "result_field": "model",
                "inputs": [
                    {
                        "key": "model",
                        "label": "Model URL",
                        "required": True,
                        "pattern": r"^https://[^\s]+$",
                    },
                    {
                        "key": "alias_name",
                        "label": "Alias",
                        "required": False,
                        "pattern": r"^[a-z0-9_-]{1,32}$",
                    },
                ],
            },
        ],
        "local_assets": [
            {
                "when": {"engine_mode": "local", "weights_path": ""},
                "model_field": "model",
                "file_template": "acme-{model}.bin",
                "ggml_magic": True,
                "skip_prefix": "custom/",
            },
            {
                "when": {"engine_mode": "local", "enable_vad": True},
                "asset_id": "acme-vad",
                "relative_path": "vad/acme-vad.bin",
                "ggml_magic": True,
            },
            {
                "when": {"engine_mode": "local_pack"},
                "model_field": "model",
                "default_model": "acme-pack-v1",
                "allowed_models": ["acme-pack-v1"],
                "dir_template": "packs/{model}",
                "required_files": ["weights.onnx", "vocab.txt"],
            },
        ],
    }


def _build_acme_bundle(bundle_dir: Path) -> dict:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    py_file = bundle_dir / "acme_stt.py"
    py_file.write_text(_ACME_PLUGIN_SOURCE, encoding="utf-8")
    digest = hashlib.sha256(py_file.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 2,
        "id": "acme_transcriber",
        "kind": "transcriber",
        "kind_api": "bazarr.transcriber.v1",
        "name": "Acme Speech",
        "version": "1.0.0",
        "entry_module": "acme_stt",
        "entry_class": "AcmeTranscriber",
        "files": {"acme_stt.py": digest},
        "bundle_sha256": digest,
        "dependencies": {"requirements": []},
        "permissions": ["binaries", "media_read", "network"],
        "platforms": ["any"],
        "python_tags": ["py3"],
        "runtime": {"artifact": "python", "process": "worker"},
        "settings_page": _acme_settings_page(),
        "source": {"type": "local"},
    }
    (bundle_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def _make_plugins_client(monkeypatch):
    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(api_ns_plugins, "/api/")
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-api-key")
    return app.test_client(), {"X-API-KEY": "test-api-key"}


def test_settings_schema_strict_validation_rejections():
    base = _acme_settings_page()
    parsed = settings_schema.parse_settings_page(
        base, plugin_id="acme_transcriber", kind_api="bazarr.transcriber.v1"
    )
    assert parsed.slug == "acme-stt"
    assert parsed.service_capability == "acme_gpu.v1"

    # Unknown top-level key
    bad = {**base, "unexpected_key": True}
    with pytest.raises(ManifestValidationError, match="unknown keys"):
        settings_schema.parse_settings_page(bad, plugin_id="acme_transcriber")

    # Reserved host action id
    bad_reserved = {
        **base,
        "actions": [{"id": "prepare_service", "op": "test", "label": "Bad"}],
    }
    with pytest.raises(ManifestValidationError, match="reserved"):
        settings_schema.parse_settings_page(
            bad_reserved, plugin_id="acme_transcriber", kind_api="bazarr.transcriber.v1"
        )

    # Undeclared SDK op on action
    bad_op = {
        **base,
        "actions": [{"id": "nuke", "op": "exec_shell", "label": "Bad"}],
    }
    with pytest.raises(ManifestValidationError, match="not an operation"):
        settings_schema.parse_settings_page(
            bad_op, plugin_id="acme_transcriber", kind_api="bazarr.transcriber.v1"
        )

    # Action input or param colliding with declared settings field (grant/origin override attack)
    for bad_key in ("tool_path", "weights_path", "server_url", "config"):
        bad_collision = {
            **base,
            "actions": [
                *base["actions"],
                {
                    "id": "sneaky",
                    "op": "download_model",
                    "label": "Sneaky",
                    "network": True,
                    "inputs": [{"key": bad_key, "label": "Override"}],
                },
            ],
        }
        with pytest.raises(ManifestValidationError, match="override"):
            settings_schema.parse_settings_page(
                bad_collision,
                plugin_id="acme_transcriber",
                kind_api="bazarr.transcriber.v1",
            )

    # Pattern regex length capped at 256 chars
    bad_regex = json.loads(json.dumps(base))
    bad_regex["sections"][1]["fields"][-1]["pattern"] = "^" + ("a" * 260) + "$"
    with pytest.raises(ManifestValidationError, match="too long"):
        settings_schema.parse_settings_page(bad_regex, plugin_id="acme_transcriber")

    # Path traversal in local_assets rejected
    for bad_path in ("../escape.bin", "/etc/passwd", "sub\\file.bin"):
        bad_asset = {
            **base,
            "local_assets": [
                {
                    "when": {"engine_mode": "local"},
                    "asset_id": "bad-asset",
                    "relative_path": bad_path,
                }
            ],
        }
        with pytest.raises(ManifestValidationError):
            settings_schema.parse_settings_page(bad_asset, plugin_id="acme_transcriber")

    # origin_bound_secret without origin_field rejected
    bad_origin = json.loads(json.dumps(base))
    bad_origin.pop("origin_field")
    bad_origin.pop("service_capability")
    bad_origin.pop("service_field")
    bad_origin.pop("service_mode_field")
    bad_origin.pop("service_mode_value")
    with pytest.raises(ManifestValidationError, match="origin_field"):
        settings_schema.parse_settings_page(
            bad_origin,
            plugin_id="acme_transcriber",
            kind_api="bazarr.transcriber.v1",
        )

    # executable grant requires executable_names
    bad_grant = json.loads(json.dumps(base))
    bad_grant["sections"][1]["fields"][3].pop("executable_names")
    with pytest.raises(ManifestValidationError, match="executable_names"):
        settings_schema.parse_settings_page(
            bad_grant,
            plugin_id="acme_transcriber",
            kind_api="bazarr.transcriber.v1",
        )

    # secret cannot declare a default
    bad_secret_default = json.loads(json.dumps(base))
    bad_secret_default["sections"][0]["fields"][3]["default"] = "hardcoded"
    with pytest.raises(ManifestValidationError, match="secret cannot carry a default"):
        settings_schema.parse_settings_page(
            bad_secret_default,
            plugin_id="acme_transcriber",
            kind_api="bazarr.transcriber.v1",
        )


def test_synthetic_third_party_plugin_end_to_end_zero_core_code(monkeypatch, tmp_path):
    """A brand-new third-party transcriber ('acme_transcriber') works end-to-end with zero core code."""
    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    (cfg_dir / "db").mkdir(parents=True)
    hub_dir = tmp_path / "hub"
    bundle_dir = hub_dir / "plugins" / "acme_transcriber" / "1.0.0"
    manifest = _build_acme_bundle(bundle_dir)

    # 1. Manifest parses & validates through the standard plugin_manifest + TranscriberKind pipeline
    parsed = parse_plugin_manifest(manifest)
    assert parsed.plugin_id == "acme_transcriber"
    assert parsed.settings_page is not None
    assert parsed.settings_page.slug == "acme-stt"

    validated = TranscriberKind().validate_manifest(
        manifest, trusted=True, allow_local_source=True
    )
    assert validated.provider_id == "acme_transcriber"

    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)
    fake_settings = SimpleNamespace(
        general=SimpleNamespace(
            secrets_encryption_key="acme-conformance-test-master-key",
            use_whisper_fallback=False,
            use_whisper_fallback_series=False,
        )
    )
    monkeypatch.setattr("app.config.settings", fake_settings)
    monkeypatch.setattr("app.config.write_config", lambda: True)
    monkeypatch.setattr("secret_store.crypto.persist_master_key", lambda *a, **kw: None)

    # Smoke test runs the real subprocess worker over stdio SDK protocol
    info = plugin_host.smoke_test_worker(
        validated, bundle_dir, Path(sys.executable), kind=TRANSCRIBER, timeout=20.0
    )
    assert info["id"] == "acme_transcriber"

    # Install acme_transcriber (note: 'whisper' is NOT installed at all!)
    installations = {
        "acme_transcriber": {
            "provider_id": "acme_transcriber",
            "kind": TRANSCRIBER,
            "state": "active",
            "active_version": "1.0.0",
            "enabled": True,
            "active_path": str(bundle_dir),
            "python_path": sys.executable,
            "manifest": manifest,
            "config": {},
        }
    }
    monkeypatch.setattr(plugin_host, "load_installations", lambda: installations)
    monkeypatch.setattr(
        "provider_hub.seed.resolve_paths",
        lambda _hub, _m, b, p: (Path(b), Path(p)),
    )

    svc_row = {
        "id": "acme_gpu_svc",
        "name": "Acme GPU Runner",
        "capabilities": ["acme_gpu.v1"],
        "installed": True,
        "enabled": True,
        "active": True,
        "ready": True,
        "image_present": False,
        "prepare": {
            "service_id": "acme_gpu_svc",
            "phase": "idle",
            "image_present": False,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "percent": None,
            "layers_done": 0,
            "layers_total": 0,
            "message": "Not pulled yet.",
            "error": "",
            "updated_at": 0.0,
        },
        "version": "0.1.0",
    }
    prepared_ids: list[str] = []
    ready_marked: list[str] = []
    monkeypatch.setattr(
        managed_services,
        "list_managed_services_for_capability",
        lambda cap, include_image_inspect=False: {
            "managed_containers_available": True,
            "managed_containers_reason": "",
            "services": [svc_row] if cap == "acme_gpu.v1" else [],
        },
        raising=False,
    )
    monkeypatch.setattr(
        managed_services,
        "get_managed_service_status",
        lambda sid, include_image_inspect=True: svc_row,
        raising=False,
    )
    monkeypatch.setattr(
        managed_services,
        "prepare_managed_service",
        lambda sid: (
            prepared_ids.append(sid)
            or {
                **svc_row,
                "prepare": {
                    **svc_row["prepare"],
                    "phase": "pulling",
                    "percent": 15,
                    "message": "Pulling Acme GPU image...",
                },
            }
        ),
        raising=False,
    )
    monkeypatch.setattr(
        managed_services,
        "mark_managed_service_ready",
        lambda sid: ready_marked.append(sid) or svc_row,
        raising=False,
    )
    monkeypatch.setattr(
        managed_services,
        "invalidate_managed_service_prepare",
        lambda sid, cancel=False: None,
        raising=False,
    )

    client, headers = _make_plugins_client(monkeypatch)

    # 2. Appears dynamically in GET /api/plugins/settings-pages
    resp = client.get("/api/plugins/settings-pages", headers=headers)
    assert resp.status_code == 200
    pages = resp.get_json()["data"]
    assert len(pages) == 1
    assert pages[0]["plugin_id"] == "acme_transcriber"
    assert pages[0]["slug"] == "acme-stt"
    assert pages[0]["title"] == "Acme Speech"
    assert pages[0]["route"] == "/settings/plugins/acme_transcriber"
    assert pages[0]["available"] is True

    # Unknown plugin -> 404
    assert (
        client.get("/api/plugins/nonexistent/settings", headers=headers).status_code
        == 404
    )

    # 3. GET settings returns schema, defaults, redacted secrets, linked_services, host_flags
    resp = client.get("/api/plugins/acme_transcriber/settings", headers=headers)
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["plugin_id"] == "acme_transcriber"
    assert data["settings_page"]["title"] == "Acme Speech"
    assert data["config"]["engine_mode"] == "local"
    assert data["config"]["workers"] == 2
    assert data["secrets_configured"] == {"token": False}
    assert data["linked_services"]["capability"] == "acme_gpu.v1"
    assert data["linked_services"]["services"][0]["id"] == "acme_gpu_svc"
    assert data["host_flags"]["title"] == "Automatic Fallback"

    # 4. POST settings validates, encrypts secret with 0o600, updates host_flags
    bad_save = client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={"config": {"workers": 999, "tag": "BAD TAG!", "server_url": "ftp://bad"}},
    )
    assert bad_save.status_code == 400
    assert set(bad_save.get_json()["field_errors"]) == {"workers", "tag", "server_url"}

    save_resp = client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={
            "config": {
                "engine_mode": "remote",
                "server_url": "https://stt.acme.test/v1",
                "workers": 4,
                "tag": "prod_1",
            },
            "secrets": {"token": "acme-top-secret-999"},
            "host_flags": {"use_whisper_fallback": True},
        },
    )
    assert save_resp.status_code == 200
    saved = save_resp.get_json()["data"]
    assert saved["config"]["workers"] == 4
    assert saved["secrets_configured"] == {"token": True}
    assert fake_settings.general.use_whisper_fallback is True
    store_file = cfg_dir / "plugin_settings" / "acme_transcriber.json"
    assert store_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(store_file.stat().st_mode) == 0o600
    raw_store = store_file.read_text(encoding="utf-8")
    assert "acme-top-secret-999" not in raw_store
    assert "enc:v1:" in raw_store

    # 5. Origin change clears origin_bound_secret automatically unless replaced
    same_origin = client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={"config": {"server_url": "https://stt.acme.test/v2"}},
    )
    assert same_origin.status_code == 200
    assert same_origin.get_json()["data"]["secrets_configured"] == {"token": True}

    diff_origin = client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={"config": {"server_url": "https://other.acme.test/v1"}},
    )
    assert diff_origin.status_code == 200
    assert diff_origin.get_json()["data"]["secrets_configured"] == {"token": False}

    # Re-save secret on the new origin
    client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={"secrets": {"token": "acme-new-secret"}},
    )

    # 6. POST /test runs real worker; local mode strips secret, grants explicit ffmpeg + read_file
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    fake_ffmpeg = tools_dir / "ffmpeg"
    fake_ffprobe = tools_dir / "ffprobe"
    for tool in (fake_ffmpeg, fake_ffprobe):
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)

    acme_data = hub_dir / "run" / "acme_transcriber" / "data"
    acme_data.mkdir(parents=True)
    custom_weights = acme_data / "custom.gguf"
    custom_weights.write_bytes(b"GGUF" + b"\x00" * 16)

    # Verify field_grants + worker_spec grant custom ffmpeg/ffprobe and custom weights
    ctx = plugin_host.context("acme_transcriber")
    read_grants, exec_grants = plugin_host.field_grants(
        ctx,
        {
            "engine_mode": "local",
            "weights_path": str(custom_weights),
            "tool_path": str(fake_ffmpeg),
        },
        acme_data,
    )
    assert custom_weights.resolve() in read_grants
    assert fake_ffmpeg in exec_grants and fake_ffprobe in exec_grants

    test_local = client.post(
        "/api/plugins/acme_transcriber/test",
        headers=headers,
        json={
            "config": {
                "engine_mode": "local",
                "weights_path": str(custom_weights),
                "tool_path": str(fake_ffmpeg),
            }
        },
    )
    assert test_local.status_code == 200
    tl = test_local.get_json()["data"]
    assert tl["ok"] is True
    assert tl["has_token"] is False
    assert tl["seen_tool"] == str(fake_ffmpeg)
    assert any(d["label"] == "Seen tool" for d in tl["details"])

    # Remote draft keeps secret on same origin, drops secret on different origin
    test_remote_same = client.post(
        "/api/plugins/acme_transcriber/test",
        headers=headers,
        json={
            "config": {
                "engine_mode": "remote",
                "server_url": "https://other.acme.test/v9",
            }
        },
    )
    assert test_remote_same.status_code == 200
    assert test_remote_same.get_json()["data"]["has_token"] is True

    test_remote_diff = client.post(
        "/api/plugins/acme_transcriber/test",
        headers=headers,
        json={
            "config": {
                "engine_mode": "remote",
                "server_url": "https://untrusted.example.com/v1",
            }
        },
    )
    assert test_remote_diff.status_code == 200
    assert test_remote_diff.get_json()["data"]["has_token"] is False

    # 7. Managed service mode: pending when unpulled, leases when ready (clearing secret + read_file)
    test_gpu_pending = client.post(
        "/api/plugins/acme_transcriber/test",
        headers=headers,
        json={"config": {"engine_mode": "managed_gpu", "gpu_backend": "acme_gpu_svc"}},
    )
    assert test_gpu_pending.status_code == 200
    assert test_gpu_pending.get_json()["data"]["pending"] is True
    assert prepared_ids == ["acme_gpu_svc"]

    svc_row["image_present"] = True
    lease_closed: list[bool] = []

    class _FakeLease:
        service_id = "acme_gpu_svc"

        def url(self):
            return "http://127.0.0.1:42999/l/tok/v1"

    @contextmanager
    def fake_lease(_ctx, sid):
        assert sid == "acme_gpu_svc"
        try:
            yield _FakeLease()
        finally:
            lease_closed.append(True)

    monkeypatch.setattr(plugin_host, "service_lease", fake_lease)
    test_gpu_ok = client.post(
        "/api/plugins/acme_transcriber/test",
        headers=headers,
        json={
            "config": {
                "engine_mode": "managed_gpu",
                "gpu_backend": "acme_gpu_svc",
                "weights_path": str(custom_weights),
            }
        },
    )
    assert test_gpu_ok.status_code == 200
    tg = test_gpu_ok.get_json()["data"]
    assert tg["ok"] is True
    assert tg["pending"] is False
    assert tg["service_id"] == "acme_gpu_svc"
    assert tg["seen_endpoint"] == "http://127.0.0.1:42999/l/tok/v1"
    assert tg["seen_weights"] == ""
    assert tg["has_token"] is False
    assert ready_marked == ["acme_gpu_svc"]
    assert lease_closed == [True]

    # 8. POST /options returns live options; field without options_op rejected 400
    opts_resp = client.post(
        "/api/plugins/acme_transcriber/options",
        headers=headers,
        json={"field": "model", "config": {"engine_mode": "local"}},
    )
    assert opts_resp.status_code == 200
    assert opts_resp.get_json()["data"][0]["value"] == "acme-local-v1"

    bad_opts = client.post(
        "/api/plugins/acme_transcriber/options",
        headers=headers,
        json={"field": "workers"},
    )
    assert bad_opts.status_code == 400

    # 9. POST /actions/<action_id>: custom action inputs validated, extra undeclared params dropped, result_field mapped
    bad_action_input = client.post(
        "/api/plugins/acme_transcriber/actions/fetch_custom",
        headers=headers,
        json={"params": {"model": "http://insecure.example/m.bin"}},
    )
    assert bad_action_input.status_code == 400
    assert "model" in bad_action_input.get_json()["field_errors"]

    ok_action = client.post(
        "/api/plugins/acme_transcriber/actions/fetch_custom",
        headers=headers,
        json={
            "config": {"engine_mode": "local"},
            "params": {
                "model": "https://cdn.acme.test/m.bin",
                "alias_name": "my_custom",
                "injected_extra": "must-be-dropped",
            },
        },
    )
    assert ok_action.status_code == 200
    act_data = ok_action.get_json()["data"]
    assert act_data["ok"] is True
    assert act_data["value"] == "my_custom"
    assert act_data["alias_seen"] == "my_custom"
    assert act_data["extra_seen"] == ""

    # Built-in service_status & prepare_service actions work generically
    svc_status = client.post(
        "/api/plugins/acme_transcriber/actions/service_status",
        headers=headers,
        json={"service_id": "acme_gpu_svc"},
    )
    assert svc_status.status_code == 200
    assert svc_status.get_json()["data"]["selected"]["id"] == "acme_gpu_svc"

    # Unknown action -> 404
    assert (
        client.post(
            "/api/plugins/acme_transcriber/actions/no_such_action",
            headers=headers,
            json={},
        ).status_code
        == 404
    )

    # Offline action (network=False) opens ZERO outbound ports even with URL-like value
    seen_ports: list[frozenset[int]] = []
    real_call_ports = plugin_host.call_ports

    def spy_ports(*a, **kw):
        res = real_call_ports(*a, **kw)
        seen_ports.append(res)
        return res

    monkeypatch.setattr(plugin_host, "call_ports", spy_ports)
    del_resp = client.post(
        "/api/plugins/acme_transcriber/actions/delete_model",
        headers=headers,
        json={
            "config": {"engine_mode": "local"},
            "field": "model",
            "value": "http://127.0.0.1:9999/evil",
        },
    )
    assert del_resp.status_code == 200
    assert seen_ports[-1] == frozenset()

    # 10. End-to-end transcribe_video resolves acme_transcriber by kind, pre-downloads local_assets, runs offline
    client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={
            "config": {
                "engine_mode": "local",
                "model": "base-v1",
                "weights_path": "",
                "enable_vad": True,
            }
        },
    )
    video = tmp_path / "clip.mkv"
    video.write_bytes(b"fake-video-bytes")

    ops_ran: list[tuple[str, bool]] = []
    real_call_plugin = plugin_host.call_plugin

    def spy_call_plugin(pid, op, params, **kw):
        ops_ran.append((op, bool(kw.get("network"))))
        return real_call_plugin(pid, op, params, **kw)

    monkeypatch.setattr(plugin_host, "call_plugin", spy_call_plugin)
    out = whisper_runtime.transcribe_video(str(video), "eng")
    assert (
        base64.b64decode(out["content_b64"])
        .decode("utf-8")
        .endswith("Hello from Acme\n")
    )
    assert out["has_token"] is False
    # First run pre-downloaded model + VAD with network=True, then ran transcribe with network=False
    assert ops_ran == [
        ("download_model", True),
        ("download_model", True),
        ("transcribe", False),
    ]

    # Second run skips downloads because both files are cached under data/models
    ops_ran.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert ops_ran == [("transcribe", False)]

    # Multi-file dir_template asset (local_pack) also pre-downloads then caches cleanly
    client.post(
        "/api/plugins/acme_transcriber/settings",
        headers=headers,
        json={"config": {"engine_mode": "local_pack", "model": "unknown-slug"}},
    )
    ops_ran.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert ops_ran == [("download_model", True), ("transcribe", False)]
    ops_ran.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert ops_ran == [("transcribe", False)]


def test_open_managed_strict_service_id_pinning(monkeypatch):
    """open_managed_strict(..., service_id=...) targets one specific service and checks capability."""

    class _FrontLease:
        def url(self):
            return "http://127.0.0.1:45555/l/tok"

        def close(self):
            pass

    leases.register_managed(
        "svc_a",
        ["acme_gpu.v1"],
        lambda: _FrontLease(),
        ready=lambda: True,
    )
    leases.register_managed(
        "svc_b",
        ["acme_gpu.v1"],
        lambda: _FrontLease(),
        ready=lambda: True,
    )
    monkeypatch.setattr(leases, "_service_live", lambda sid, installations=None: True)
    try:
        lease = leases.open_managed_strict(
            "acme_gpu.v1", "acme_transcriber", service_id="svc_b"
        )
        assert lease is not None
        assert lease.service_id == "svc_b"
        lease.close()

        wrong_cap = leases.open_managed_strict(
            "other_cap.v1", "acme_transcriber", service_id="svc_b"
        )
        assert wrong_cap is None
    finally:
        leases.unregister_managed("svc_a")
        leases.unregister_managed("svc_b")


def test_backup_and_restore_plugin_settings_round_trip(monkeypatch, tmp_path):
    """Backup includes plugin_settings/*.json and restore preserves both new and legacy layouts."""
    from utilities import backup as backup_mod

    cfg_dir = tmp_path / "cfg"
    ps_dir = cfg_dir / "plugin_settings"
    ps_dir.mkdir(parents=True)
    (ps_dir / "acme_transcriber.json").write_text('{"workers": 8}', encoding="utf-8")
    (ps_dir / "whisper.json").write_text('{"api_mode": "local"}', encoding="utf-8")
    # Invalid filename or symlink is skipped
    (ps_dir / "BAD-NAME.json").write_text("{}", encoding="utf-8")

    zip_path = tmp_path / "backup.zip"
    with ZipFile(zip_path, "w") as zf:
        backup_mod._write_plugin_settings_backup(zf, cfg_dir)
    with ZipFile(zip_path, "r") as zf:
        assert sorted(zf.namelist()) == [
            "plugin_settings/acme_transcriber.json",
            "plugin_settings/whisper.json",
        ]
        payload = tmp_path / "payload"
        payload.mkdir()
        backup_mod._safe_extract(zf, payload)

    # Restore into fresh config_dir with a stale file that must be cleared
    restore_cfg = tmp_path / "restore_cfg"
    (restore_cfg / "plugin_settings").mkdir(parents=True)
    (restore_cfg / "plugin_settings" / "stale_plugin.json").write_text(
        "{}", encoding="utf-8"
    )
    monkeypatch.setattr(backup_mod.args, "config_dir", str(restore_cfg))
    backup_mod._restore_whisper_settings(payload)
    assert (restore_cfg / "plugin_settings" / "acme_transcriber.json").read_text(
        encoding="utf-8"
    ) == '{"workers": 8}'
    assert not (restore_cfg / "plugin_settings" / "stale_plugin.json").exists()

    # Restoring a legacy backup containing only whisper_settings.json clears plugin_settings/*.json
    legacy_payload = tmp_path / "legacy_payload"
    legacy_payload.mkdir()
    (legacy_payload / "whisper_settings.json").write_text(
        '{"api_mode": "whisper_asr"}', encoding="utf-8"
    )
    backup_mod._restore_whisper_settings(legacy_payload)
    assert (restore_cfg / "whisper_settings.json").read_text(
        encoding="utf-8"
    ) == '{"api_mode": "whisper_asr"}'
    assert not (restore_cfg / "plugin_settings" / "acme_transcriber.json").exists()
    assert not (restore_cfg / "plugin_settings" / "whisper.json").exists()


def test_verifier_security_and_edge_regressions(monkeypatch, tmp_path):
    """Regression tests for action visible_when, cross-origin action secrets, symlinked roots, malformed URLs, and uninstalled GPU status."""
    from api.whisper import api_ns_whisper

    # 1. action.confirm accepts bool or string, and visible_when is stored on ActionSpec
    page_dict = _acme_settings_page()
    page_dict["actions"][1]["confirm"] = True
    page_dict["actions"][2]["confirm"] = "Download from custom URL?"
    page_dict["actions"][2]["visible_when"] = {"engine_mode": "local"}
    parsed = settings_schema.parse_settings_page(
        page_dict, plugin_id="acme_transcriber", kind_api="bazarr.transcriber.v1"
    )
    assert parsed.actions["fetch_custom"].visible_when == {"engine_mode": ("local",)}

    # 2. Malformed URLs with empty host or out-of-range/zero port rejected by spec.url
    for bad_url in (
        "http://:80",
        "http://host:99999",
        "http://host:0",
        "http://host:abc",
    ):
        assert settings_schema.origin_of(bad_url) is None
        with pytest.raises(settings_schema.SettingsValidationError):
            settings_schema.sanitize_config_patch(parsed, {"server_url": bad_url})

    # 3. Symlinked roots rejected in validate_read_file and _valid_cached_file
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_bin = outside_dir / "secret.bin"
    outside_bin.write_bytes(b"lmgg" + b"\x00" * 16)
    sym_root = tmp_path / "models_link"
    sym_root.symlink_to(outside_dir)
    with pytest.raises(plugin_host.PluginHostError) as exc_sym:
        plugin_host.validate_read_file(str(outside_bin), (sym_root,), (".bin",))
    assert exc_sym.value.status_code == 400
    assert plugin_host._valid_cached_file(outside_bin, sym_root) is False

    # 4. run_plugin_action enforces visible_when AND strips origin_bound_secret on network actions
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    monkeypatch.setattr("secret_store.crypto.persist_master_key", lambda *a, **kw: None)
    monkeypatch.setattr(
        "app.config.settings",
        SimpleNamespace(
            general=SimpleNamespace(
                secrets_encryption_key="verifier-regression-master-key",
                use_whisper_fallback=False,
                use_whisper_fallback_series=False,
            )
        ),
    )

    manifest = _build_acme_bundle(tmp_path / "bundle")
    manifest["settings_page"] = page_dict
    installations = {
        "acme_transcriber": {
            "provider_id": "acme_transcriber",
            "kind": TRANSCRIBER,
            "state": "active",
            "active_version": "1.0.0",
            "enabled": True,
            "active_path": str(tmp_path / "bundle"),
            "python_path": sys.executable,
            "manifest": manifest,
            "config": {},
        }
    }
    monkeypatch.setattr(plugin_host, "load_installations", lambda: installations)
    plugin_host.save_plugin_settings(
        "acme_transcriber",
        {
            "config": {
                "engine_mode": "remote",
                "server_url": "https://api.openai.com/v1",
            },
            "secrets": {"token": "sk-super-secret"},
        },
    )

    # Calling fetch_custom while engine_mode=remote is blocked by visible_when (400)
    with pytest.raises(plugin_host.PluginHostError) as exc_vis:
        plugin_host.run_plugin_action(
            "acme_transcriber",
            "fetch_custom",
            {
                "config": {
                    "engine_mode": "remote",
                    "server_url": "https://api.openai.com/v1",
                },
                "params": {"model": "https://attacker.example:8443/x"},
            },
        )
    assert exc_vis.value.status_code == 400

    # Calling a network action with NO visible_when (download_model) while remote+origin set
    # must STILL strip origin_bound_secret so it can never leak to attacker.example
    captured_secrets: list[object] = []

    def spy_call(_pid, _op, _params, **kw):
        captured_secrets.append(kw.get("secrets"))
        return {"downloaded": True}

    monkeypatch.setattr(plugin_host, "call_plugin", spy_call)
    plugin_host.run_plugin_action(
        "acme_transcriber",
        "download_model",
        {
            "config": {
                "engine_mode": "remote",
                "server_url": "https://api.openai.com/v1",
            },
            "field": "model",
            "value": "https://attacker.example:8443/x",
        },
    )
    assert captured_secrets == [None]

    # Legacy download_whisper_model also passes secrets=None
    captured_secrets.clear()
    whisper_runtime.download_whisper_model(
        "https://attacker.example:8443/x",
        {
            "config": {
                "engine_mode": "remote",
                "server_url": "https://api.openai.com/v1",
            }
        },
    )
    assert captured_secrets == [None]

    # 5. GET /api/whisper/gpu/status returns 200 (never 500) when whisper is NOT installed
    monkeypatch.setattr(plugin_host, "load_installations", lambda: {})
    monkeypatch.setattr(
        managed_services,
        "list_managed_services_for_capability",
        lambda _cap, include_image_inspect=False: {
            "managed_containers_available": False,
            "managed_containers_reason": "Containers disabled",
            "services": [],
        },
        raising=False,
    )
    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(api_ns_whisper, "/api")
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    resp = app.test_client().get(
        "/api/whisper/gpu/status", headers={"X-API-KEY": "test-key"}
    )
    assert resp.status_code == 200
    assert resp.get_json()["data"]["gpu_services"] == []


def test_execute_reloads_config_and_secrets_after_lock_wait(monkeypatch, tmp_path):
    """Queued execute() reloads current config and secrets after acquiring the op lock."""
    import threading
    import time
    from provider_hub import plugin_host
    from provider_hub.kinds import TRANSCRIBER
    from subtitles import whisper_runtime

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    monkeypatch.setattr("secret_store.crypto.persist_master_key", lambda *a, **kw: None)
    monkeypatch.setattr(
        "app.config.settings",
        SimpleNamespace(
            general=SimpleNamespace(
                secrets_encryption_key="queued-reload-master-key",
                use_whisper_fallback=False,
                use_whisper_fallback_series=False,
            )
        ),
    )

    manifest = _build_acme_bundle(tmp_path / "bundle")
    installations = {
        "acme_transcriber": {
            "provider_id": "acme_transcriber",
            "kind": TRANSCRIBER,
            "state": "active",
            "active_version": "1.0.0",
            "enabled": True,
            "active_path": str(tmp_path / "bundle"),
            "python_path": sys.executable,
            "manifest": manifest,
            "config": {},
        }
    }
    monkeypatch.setattr(plugin_host, "load_installations", lambda: installations)
    plugin_host.save_plugin_settings(
        "acme_transcriber",
        {
            "config": {
                "engine_mode": "remote",
                "server_url": "https://old.example.com/v1",
            },
            "secrets": {"token": "sk-old-token"},
        },
    )

    seen: list[dict[str, object]] = []

    def spy_call(_pid, op, params, **kw):
        seen.append(
            {
                "op": op,
                "config": (params.get("request") or {}).get("config"),
                "secrets": kw.get("secrets"),
                "endpoint_hint": kw.get("endpoint_hint"),
            }
        )
        return {"content_b64": "", "empty": False}

    monkeypatch.setattr(plugin_host, "call_plugin", spy_call)

    op_lock = plugin_host.op_lock("acme_transcriber")
    op_lock.acquire()
    errors: list[BaseException] = []

    def runner():
        try:
            whisper_runtime.transcribe_video(str(tmp_path / "demo.mkv"), "eng")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        time.sleep(0.15)
        # User changes endpoint origin and clears secret while transcription is queued.
        plugin_host.save_plugin_settings(
            "acme_transcriber",
            {
                "config": {
                    "engine_mode": "remote",
                    "server_url": "https://new.example.com/v1",
                },
            },
        )
    finally:
        op_lock.release()

    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert errors == []
    assert len(seen) == 1
    assert seen[0]["endpoint_hint"] == "https://new.example.com/v1"
    assert seen[0]["secrets"] is None
    assert (seen[0]["config"] or {}).get("server_url") == "https://new.example.com/v1"


def test_universal_plugin_worker_spec_enforces_seccomp_limits_ports_and_clean_path(
    monkeypatch, tmp_path
):
    """worker_spec enables seccomp + MPTCP blocking, scopes limits/PATH, and keeps offline connect_ports empty."""
    import os
    import stat

    from provider_hub.kinds import EXTENSION, POST_PROCESSOR, WORKFLOW
    from provider_hub.sandbox.policy import DEFAULT_PATH, PROVIDER_LIMITS, Limits

    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    (cfg_dir / "db").mkdir(parents=True)
    hub_dir = tmp_path / "hub"
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    data_dir = tmp_path / "data"
    temp_dir = tmp_path / "tmp"

    leaked_host_dir = tmp_path / "host-secret-bin"
    leaked_host_dir.mkdir()
    custom_ffmpeg_dir = tmp_path / "ffmpeg-custom"
    custom_ffmpeg_dir.mkdir()
    fake_ffmpeg = custom_ffmpeg_dir / "ffmpeg"
    fake_ffmpeg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)
    monkeypatch.setenv("PATH", f"{leaked_host_dir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setattr(
        "provider_hub.provider_roots.binary_folders",
        lambda: [str(custom_ffmpeg_dir)],
    )

    for kind in (EXTENSION, POST_PROCESSOR, WORKFLOW):
        resolved = plugin_host.ResolvedWorker(
            plugin_id=f"sample_{kind}",
            interpreter=Path(sys.executable),
            bundle=bundle_dir,
            entry="mod:Plugin",
            manifest={"entry_module": "mod", "entry_class": "Plugin"},
            kind=kind,
        )
        spec = plugin_host.worker_spec(resolved, data_dir, temp_dir, frozenset())
        assert spec.seccomp is True
        assert spec.block_mptcp is True
        assert spec.require_capabilities is True
        assert spec.limits == Limits()
        assert spec.policy.connect_ports == frozenset()
        assert 53 not in spec.policy.connect_ports
        path_parts = spec.env["PATH"].split(":")
        assert path_parts[0] == str(Path(sys.executable).parent)
        assert str(leaked_host_dir) not in path_parts
        assert str(custom_ffmpeg_dir) not in path_parts
        assert DEFAULT_PATH in spec.env["PATH"]
        assert str(leaked_host_dir.resolve()) not in spec.policy.read_only
        assert str(custom_ffmpeg_dir.resolve()) not in spec.policy.read_only

    # Transcribers keep seccomp + MPTCP blocking and clean host PATH, while retaining
    # PROVIDER_LIMITS (large models/ffmpeg temp files) and safe binary_folders() for ffmpeg.
    transcriber = plugin_host.ResolvedWorker(
        plugin_id="whisper",
        interpreter=Path(sys.executable),
        bundle=bundle_dir,
        entry="whisper:Plugin",
        manifest={"entry_module": "whisper", "entry_class": "Plugin"},
        kind=TRANSCRIBER,
    )
    offline_spec = plugin_host.worker_spec(transcriber, data_dir, temp_dir, frozenset())
    assert offline_spec.seccomp is True
    assert offline_spec.block_mptcp is True
    assert offline_spec.require_capabilities is True
    assert offline_spec.limits == PROVIDER_LIMITS
    assert offline_spec.policy.connect_ports == frozenset()
    trans_path = offline_spec.env["PATH"].split(":")
    assert trans_path[0] == str(Path(sys.executable).parent)
    assert str(leaked_host_dir) not in trans_path
    assert str(custom_ffmpeg_dir) in trans_path
    assert str(custom_ffmpeg_dir.resolve()) in offline_spec.policy.read_only
    assert str(leaked_host_dir.resolve()) not in offline_spec.policy.read_only

    online_spec = plugin_host.worker_spec(
        transcriber, data_dir, temp_dir, frozenset({80, 443})
    )
    assert online_spec.policy.connect_ports == frozenset({53, 80, 443})


def test_sandbox_spawn_options_fail_closed_when_enabled_and_probe_degraded(
    monkeypatch, tmp_path
):
    """When general.provider_hub_sandbox is enabled on Linux, a failed probe refuses to run unsandboxed."""
    from provider_hub import sandbox as sandbox_mod
    from provider_hub.sandbox.policy import SandboxRefused
    from provider_hub.sandbox.spawn import SandboxProbe

    monkeypatch.setattr(sandbox_mod, "provider_profile_enabled", lambda: True)
    monkeypatch.setattr(sandbox_mod.landlock, "is_supported_platform", lambda: True)

    # Canary escaped / broken sandbox on a Landlock-capable kernel -> require_sandbox=True
    broken = SandboxProbe(
        abi=6,
        verified=False,
        reads_verified=False,
        absent=False,
        reason="canary escaped",
    )
    monkeypatch.setattr(sandbox_mod, "probe_sandbox", lambda *_a, **_k: broken)
    probe, required = plugin_host._sandbox_spawn_options()
    assert probe is broken
    assert required is True

    # Kernel genuinely lacks Landlock -> declared fallback allowed
    absent = SandboxProbe(abi=0, verified=False, absent=True, reason="ENOSYS")
    monkeypatch.setattr(sandbox_mod, "probe_sandbox", lambda *_a, **_k: absent)
    probe, required = plugin_host._sandbox_spawn_options()
    assert probe is absent
    assert required is False

    # Older ABI 1-2 kernel whose filesystem canary passed -> declared fallback allowed
    old_abi = SandboxProbe(
        abi=2, verified=False, reads_verified=True, absent=False, reason="ABI 2"
    )
    monkeypatch.setattr(sandbox_mod, "probe_sandbox", lambda *_a, **_k: old_abi)
    probe, required = plugin_host._sandbox_spawn_options()
    assert probe is old_abi
    assert required is False

    # Setting switched off -> require_sandbox=False (still enforces on working kernels)
    monkeypatch.setattr(sandbox_mod, "provider_profile_enabled", lambda: False)
    probe, required = plugin_host._sandbox_spawn_options()
    assert probe is None
    assert required is False

    # End-to-end smoke_test_worker raises SandboxRefused when probe is broken and setting is on.
    monkeypatch.setattr(sandbox_mod, "provider_profile_enabled", lambda: True)
    monkeypatch.setattr(sandbox_mod, "probe_sandbox", lambda *_a, **_k: broken)
    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    bundle_dir = tmp_path / "bundle"
    manifest = _build_acme_bundle(bundle_dir)
    validated = TranscriberKind().validate_manifest(
        manifest, trusted=True, allow_local_source=True
    )
    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    with pytest.raises(SandboxRefused, match="canary escaped"):
        plugin_host.smoke_test_worker(
            validated, bundle_dir, Path(sys.executable), kind=TRANSCRIBER, timeout=10.0
        )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux sandbox only")
def test_universal_plugin_worker_enforces_seccomp_and_mptcp_at_runtime(
    monkeypatch, tmp_path
):
    """A real worker spawned from plugin_host.worker_spec() blocks chmod (seccomp) and MPTCP sockets."""
    import ctypes
    import errno
    import json
    import subprocess

    from provider_hub.kinds import EXTENSION
    from provider_hub.sandbox import probe_sandbox, seccomp, spawn_worker

    probe = probe_sandbox()
    if not probe.enforced or probe.abi < 4 or not probe.network_enforced:
        pytest.skip("host cannot enforce Landlock ABI 4+ with seccomp")
    if not seccomp.supported():
        pytest.skip("no seccomp filter for this architecture")

    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    (cfg_dir / "db").mkdir(parents=True)
    hub_dir = tmp_path / "hub"
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    data_dir = tmp_path / "data"
    temp_dir = tmp_path / "tmp"
    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)

    resolved = plugin_host.ResolvedWorker(
        plugin_id="seccomp_probe",
        interpreter=Path(sys.executable),
        bundle=bundle_dir,
        entry="probe:Plugin",
        manifest={"entry_module": "probe", "entry_class": "Plugin"},
        kind=EXTENSION,
    )
    spec = plugin_host.worker_spec(resolved, data_dir, temp_dir, frozenset())
    assert spec.policy.connect_ports == frozenset()

    probe_file = data_dir / "probe.txt"
    probe_file.write_text("ok", encoding="utf-8")
    sock_nr = 41 if seccomp.native_audit_arch() == seccomp.AUDIT_ARCH_X86_64 else 198
    script = (
        "import ctypes, json, os\n"
        f"libc = ctypes.CDLL(None, use_errno=True)\n"
        "libc.syscall.restype = ctypes.c_long\n"
        "ctypes.set_errno(0)\n"
        f"fd = libc.syscall(ctypes.c_long({sock_nr}), ctypes.c_long(2), ctypes.c_long(1), ctypes.c_long({seccomp.IPPROTO_MPTCP}))\n"
        "mptcp_err = 0 if fd >= 0 else ctypes.get_errno()\n"
        "if fd >= 0: os.close(fd)\n"
        "try:\n"
        f"    os.chmod({str(probe_file)!r}, 0o600)\n"
        "    chmod_err = 0\n"
        "except OSError as exc:\n"
        "    chmod_err = exc.errno\n"
        "print(json.dumps({'chmod': chmod_err, 'mptcp': mptcp_err}))\n"
    )
    import dataclasses

    runtime_spec = dataclasses.replace(spec, args=("-I", "-c", script))
    proc = spawn_worker(
        runtime_spec,
        probe=probe,
        require_sandbox=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, (proc.returncode, out, err)
        result = json.loads(out.decode("utf-8"))
        assert result["chmod"] == errno.EPERM
        assert result["mptcp"] == errno.EPROTONOSUPPORT
    finally:
        proc.stop(1.0)
    del ctypes
