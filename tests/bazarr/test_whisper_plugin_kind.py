# coding=utf-8
"""Tests for the WhisperAI Plugin Hub transcriber kind, runtime, fallback, and API."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_restx import Api
from subzero.language import Language

from api.whisper import api_ns_whisper
from provider_hub.kinds import TRANSCRIBER, get_kind, kind_for_api
from provider_hub.kinds.transcriber import TRANSCRIBER_KIND_API
from provider_hub.manifest import validate_plugin_bundle
from provider_hub.sdk_dist.bazarr_plugin_sdk.kinds import get_kind as get_sdk_kind
from subtitles import whisper as whisper_mod
from subtitles import whisper_runtime


WHISPER_CATALOG_DIR = Path(
    "/home/lavx/Documents/bazarr_plugin_catalog/.worktrees/v281-m6-python315/plugins/whisper"
)


def _sample_whisper_manifest():
    if (WHISPER_CATALOG_DIR / "plugin.json").is_file():
        return json.loads(
            (WHISPER_CATALOG_DIR / "plugin.json").read_text(encoding="utf-8")
        )
    return {
        "schema_version": 2,
        "id": "whisper",
        "kind": "transcriber",
        "kind_api": "bazarr.transcriber.v1",
        "name": "WhisperAI",
        "version": "1.0.0",
        "entry_module": "whisper",
        "entry_class": "WhisperPlugin",
        "files": {"whisper.py": "a" * 64},
        "bundle_sha256": "b" * 64,
        "dependencies": {"requirements": []},
        "permissions": ["binaries", "media_read", "network"],
        "platforms": ["any"],
        "python_tags": ["py3"],
        "runtime": {"artifact": "python", "process": "worker"},
        "settings_version": 1,
        "settings": {
            "fields": [
                {"key": "api_mode", "type": "choice", "default": "whisper_asr"},
                {
                    "key": "endpoint",
                    "type": "text",
                    "destination": True,
                    "required": True,
                },
                {"key": "api_key", "type": "secret", "secret": True},
                {"key": "model", "type": "options", "default": ""},
                {"key": "vad_filter", "type": "toggle", "default": False},
                {"key": "ffmpeg_path", "type": "text", "default": "ffmpeg"},
                {"key": "response_timeout_seconds", "type": "integer", "default": 30},
                {
                    "key": "transcription_timeout_seconds",
                    "type": "integer",
                    "default": 3600,
                },
                {"key": "pass_video_name", "type": "toggle", "default": False},
            ]
        },
        "source": {
            "type": "github",
            "repo": "LavX/bazarr-plugin-catalog",
            "ref": "main",
            "path": "plugins/whisper",
            "commit": "0" * 40,
        },
    }


def test_transcriber_kind_and_sdk_are_registered(monkeypatch):
    kind = get_kind(TRANSCRIBER)
    assert kind.name == "transcriber"
    assert kind_for_api(TRANSCRIBER_KIND_API) is kind
    assert kind.attach_policy == "live"
    assert kind.detach_policy == "live"

    monkeypatch.syspath_prepend(str(whisper_runtime._sdk_root()))
    sdk_spec = get_sdk_kind(TRANSCRIBER_KIND_API)
    assert sdk_spec is not None
    assert sdk_spec.wire_kind == "transcriber"
    assert {
        "describe",
        "validate",
        "options",
        "test",
        "detect_language",
        "transcribe",
        "download_model",
        "delete_model",
    } <= set(sdk_spec.methods)

    validated = kind.validate_manifest(_sample_whisper_manifest(), trusted=True)
    assert validated.kind == TRANSCRIBER
    assert validated.api_version == TRANSCRIBER_KIND_API


def test_secret_store_discovers_schema2_settings_fields():
    from secret_store.registry import _manifest_field_names, manifest_secret_fields

    manifest = _sample_whisper_manifest()
    names = _manifest_field_names(manifest)
    assert {"api_mode", "endpoint", "api_key", "model", "vad_filter"} <= names
    assert "api_key" in manifest_secret_fields(manifest)


def test_migrate_legacy_whisper_settings_moves_endpoint_and_cleans_waterfall(
    monkeypatch, tmp_path
):
    manifest = _sample_whisper_manifest()
    state_doc = {
        "installations": {
            "whisper": {
                "provider_id": "whisper",
                "kind": TRANSCRIBER,
                "state": "active",
                "active_version": "1.0.0",
                "enabled": True,
                "manifest": manifest,
                "config": {},
            }
        }
    }
    written = []

    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(tmp_path)))
    monkeypatch.setattr("provider_hub.state.load_state", lambda: state_doc)
    fake_settings = SimpleNamespace(
        whisperai=SimpleNamespace(
            endpoint="http://subgen.lan:9000",
            response=12,
            timeout=1800,
            pass_video_name=True,
        ),
        general=SimpleNamespace(enabled_providers=["subdl", "whisperai"]),
    )
    monkeypatch.setattr("app.config.settings", fake_settings)
    monkeypatch.setattr("app.config.write_config", lambda: written.append(True))

    assert whisper_runtime.migrate_legacy_whisper_settings("whisper") is True
    saved_file = tmp_path / "whisper_settings.json"
    assert saved_file.is_file()
    stored = json.loads(saved_file.read_text(encoding="utf-8"))
    assert stored == {
        "endpoint": "http://subgen.lan:9000",
        "response_timeout_seconds": 12,
        "transcription_timeout_seconds": 1800,
        "pass_video_name": True,
        "api_mode": "whisper_asr",
    }
    assert fake_settings.general.enabled_providers == ["subdl"]
    assert written == [True]


def test_fresh_install_does_not_falsely_migrate_default_endpoint(monkeypatch, tmp_path):
    manifest = _sample_whisper_manifest()
    state_doc = {
        "installations": {
            "whisper": {
                "provider_id": "whisper",
                "kind": TRANSCRIBER,
                "state": "active",
                "active_version": "2.0.0",
                "enabled": True,
                "manifest": manifest,
                "config": {},
            }
        }
    }
    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(tmp_path)))
    monkeypatch.setattr("provider_hub.state.load_state", lambda: state_doc)
    fake_settings = SimpleNamespace(
        whisperai=SimpleNamespace(
            endpoint="http://127.0.0.1:9000",
            response=5,
            timeout=3600,
            pass_video_name=False,
        ),
        general=SimpleNamespace(enabled_providers=["subdl"]),
    )
    monkeypatch.setattr("app.config.settings", fake_settings)

    assert whisper_runtime.migrate_legacy_whisper_settings("whisper") is False
    assert not (tmp_path / "whisper_settings.json").exists()


def test_local_mode_is_available_without_endpoint(monkeypatch):
    manifest = _sample_whisper_manifest()
    installation = {
        "provider_id": "whisper",
        "kind": TRANSCRIBER,
        "state": "active",
        "active_version": "2.0.0",
        "enabled": True,
        "manifest": manifest,
        "config": {},
    }
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper": installation}
    )
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (dict(whisper_runtime.DEFAULT_WHISPER_CONFIG), {}),
    )
    avail = whisper_runtime.whisper_availability()
    assert avail["installed"] is True
    assert avail["configured"] is True
    assert avail["available"] is True
    assert whisper_runtime.DEFAULT_WHISPER_CONFIG["model"] == "large-v3-turbo-q5_0"
    assert whisper_runtime.DEFAULT_WHISPER_CONFIG["vad_filter"] is True

    # Built-in Parakeet TDT v3 mode is also available without an external endpoint
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (
            {
                **whisper_runtime.DEFAULT_WHISPER_CONFIG,
                "api_mode": "local_parakeet",
                "model": "parakeet-tdt-0.6b-v3-int8",
            },
            {},
        ),
    )
    parakeet_avail = whisper_runtime.whisper_availability()
    assert parakeet_avail["configured"] is True
    assert parakeet_avail["available"] is True
    assert whisper_runtime._sanitize_config_patch({"api_mode": "local_parakeet"}) == {
        "api_mode": "local_parakeet"
    }


def test_whisper_availability_and_fallback_via_plugin(monkeypatch):
    manifest = _sample_whisper_manifest()
    installation = {
        "provider_id": "whisper",
        "kind": TRANSCRIBER,
        "state": "active",
        "active_version": "1.0.0",
        "enabled": True,
        "manifest": manifest,
        "config": {"endpoint": "http://127.0.0.1:9000", "api_mode": "whisper_asr"},
    }
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper": installation}
    )
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (
            {
                **whisper_runtime.DEFAULT_WHISPER_CONFIG,
                "endpoint": "http://127.0.0.1:9000",
            },
            {},
        ),
    )

    avail = whisper_runtime.whisper_availability()
    assert avail["installed"] is True
    assert avail["available"] is True
    assert avail["version"] == "1.0.0"

    # ensure_whisper_available succeeds without whisperai in Subtitle Hub enabled_providers
    whisper_mod.ensure_whisper_available()

    srt = b"1\n00:00:01,000 --> 00:00:03,000\nTranscribed by plugin\n"
    monkeypatch.setattr(
        whisper_runtime,
        "transcribe_video",
        lambda *_a, **_kw: {
            "content_b64": base64.b64encode(srt).decode("ascii"),
            "content_sha256": "deadbeef" * 8,
            "empty": False,
        },
    )
    video = SimpleNamespace(original_path="/media/demo.mkv", audio_languages=["eng"])
    subs = whisper_mod.whisper_fallback_subtitle(video, Language("eng"))
    assert len(subs) == 1
    assert subs[0].provider_name == "whisperai"
    assert subs[0].content == srt


def test_whisper_api_routes_settings_test_and_models(monkeypatch):
    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(api_ns_whisper, "/api")

    monkeypatch.setattr("api.utils.settings.auth.apikey", "test-key")
    monkeypatch.setattr(
        whisper_runtime,
        "get_whisper_settings",
        lambda: {
            "installed": True,
            "active": True,
            "enabled": True,
            "configured": True,
            "available": True,
            "plugin_id": "whisper",
            "version": "1.0.0",
            "reason": "",
            "config": {
                **whisper_runtime.DEFAULT_WHISPER_CONFIG,
                "endpoint": "http://127.0.0.1:9000",
                "model": "large-v3",
            },
            "api_key_configured": True,
            "use_whisper_fallback": True,
            "use_whisper_fallback_series": False,
        },
    )
    saved_payloads = []
    monkeypatch.setattr(
        whisper_runtime,
        "save_whisper_settings",
        lambda payload: (
            saved_payloads.append(payload) or whisper_runtime.get_whisper_settings()
        ),
    )
    monkeypatch.setattr(
        whisper_runtime,
        "test_whisper_connection",
        lambda draft: {
            "ok": True,
            "api_mode": "whisper_asr",
            "server": "Whisper ASR Webservice",
            "version": "1.8.0",
            "latency_ms": 14,
            "ffmpeg_available": True,
            "ffmpeg_version": "ffmpeg 7.1",
            "message": "Connected",
        },
    )
    monkeypatch.setattr(
        whisper_runtime,
        "list_whisper_models",
        lambda draft: [
            {"value": "whisper-large-v3-turbo", "label": "whisper-large-v3-turbo"}
        ],
    )

    client = app.test_client()
    headers = {"X-API-KEY": "test-key"}

    resp = client.get("/api/whisper/settings", headers=headers)
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["installed"] is True
    assert body["config"]["model"] == "large-v3"
    assert body["api_key_configured"] is True

    resp = client.post(
        "/api/whisper/settings",
        headers=headers,
        json={
            "config": {"model": "whisper-large-v3-turbo", "vad_filter": True},
            "use_whisper_fallback": True,
        },
    )
    assert resp.status_code == 200
    assert saved_payloads[-1]["config"]["model"] == "whisper-large-v3-turbo"

    resp = client.post(
        "/api/whisper/test",
        headers=headers,
        json={"config": {"endpoint": "http://127.0.0.1:9000"}},
    )
    assert resp.status_code == 200
    assert resp.get_json()["data"]["ok"] is True

    resp = client.post(
        "/api/whisper/models",
        headers=headers,
        json={"config": {"endpoint": "http://127.0.0.1:9000"}},
    )
    assert resp.status_code == 200
    assert resp.get_json()["data"][0]["value"] == "whisper-large-v3-turbo"


def test_custom_model_path_and_custom_download_forwarding(monkeypatch):
    sanitized = whisper_runtime._sanitize_config_patch(
        {"custom_model_path": "  /models/ggml-distil-large-v3.bin  "}
    )
    assert sanitized["custom_model_path"] == "/models/ggml-distil-large-v3.bin"
    with pytest.raises(ValueError):
        whisper_runtime._sanitize_config_patch(
            {"custom_model_path": "/models/bad\x00.bin"}
        )

    calls: list[tuple[str, dict, dict]] = []
    monkeypatch.setattr(
        whisper_runtime,
        "_merge_draft_config_and_secrets",
        lambda draft: (
            {
                **whisper_runtime.DEFAULT_WHISPER_CONFIG,
                **((draft or {}).get("config") or {}),
            },
            {},
        ),
    )

    def fake_call(op, params, **kwargs):
        calls.append((op, params, kwargs))
        return {"ok": True, "model": "custom/distil-large-v3", "downloaded": True}

    monkeypatch.setattr(whisper_runtime, "call_transcriber", fake_call)

    whisper_runtime.test_whisper_connection(
        {
            "config": {
                "api_mode": "local",
                "custom_model_path": "/models/ggml-distil.bin",
            }
        }
    )
    assert calls[-1][0] == "test"
    assert calls[-1][2]["include_media"] is True

    url = "https://huggingface.co/distil-whisper/distil-large-v3-ggml/resolve/main/ggml-distil-large-v3.bin"
    whisper_runtime.download_whisper_model(
        url, {"custom_model_name": "distil-large-v3"}
    )
    assert calls[-1][0] == "download_model"
    assert calls[-1][1]["model"] == url
    assert calls[-1][1]["config"]["custom_model_name"] == "distil-large-v3"
    assert calls[-1][2]["endpoint_hint"] == url


@pytest.mark.skipif(
    not (WHISPER_CATALOG_DIR / "whisper.py").is_file(),
    reason="bazarr-plugin-catalog whisper plugin not present",
)
def test_real_transcriber_sdk_worker_smoke_test(tmp_path):
    manifest = _sample_whisper_manifest()
    validated = validate_plugin_bundle(manifest, allow_local_source=True)
    data_dir = tmp_path / "data"
    whisper_runtime.smoke_test_transcriber(
        validated,
        WHISPER_CATALOG_DIR,
        Path(sys.executable),
        timeout=20.0,
        data_dir=data_dir,
    )


def test_gpu_container_specs_audit_and_front_route_profile():
    from provider_hub import managed_services
    from provider_hub.plugin_manifest import parse_plugin_manifest
    from provider_hub.runtime import front as front_server
    from provider_hub.runtime import front_runtime, oci

    cuda_manifest = parse_plugin_manifest(
        {
            "schema_version": 2,
            "id": "whisper_gpu_cuda",
            "kind": "service",
            "kind_api": "bazarr.service.v1",
            "name": "Whisper GPU (NVIDIA CUDA)",
            "version": "0.9.0",
            "files": {"README.md": "a" * 64},
            "bundle_sha256": "b" * 64,
            "dependencies": {"requirements": []},
            "permissions": ["docker", "network"],
            "platforms": ["linux-x86_64", "linux-aarch64"],
            "provides": ["whisper_gpu.v1", "whisper_gpu_cuda.v1"],
            "runtime": {
                "artifact": "oci",
                "process": "daemon",
                "image": "ghcr.io/speaches-ai/speaches",
                "index_digest": "sha256:" + "1" * 64,
            },
        }
    )
    vulkan_manifest = parse_plugin_manifest(
        {
            "schema_version": 2,
            "id": "whisper_gpu_vulkan",
            "kind": "service",
            "kind_api": "bazarr.service.v1",
            "name": "Whisper GPU (AMD / Intel Vulkan)",
            "version": "0.9.0",
            "files": {"README.md": "a" * 64},
            "bundle_sha256": "b" * 64,
            "dependencies": {"requirements": []},
            "permissions": ["docker", "network"],
            "platforms": ["linux-x86_64"],
            "provides": ["whisper_gpu.v1", "whisper_gpu_vulkan.v1"],
            "runtime": {
                "artifact": "oci",
                "process": "daemon",
                "image": "ghcr.io/godsquantum/speaches-reloaded",
                "index_digest": "sha256:" + "2" * 64,
            },
        }
    )

    cuda_spec = managed_services.build_service_spec(cuda_manifest)
    vulkan_spec = managed_services.build_service_spec(vulkan_manifest)
    assert cuda_spec.nvidia_gpu is True
    assert cuda_spec.devices == ()
    assert vulkan_spec.nvidia_gpu is False
    assert vulkan_spec.devices == ("/dev/dri",)

    # Reject non-allowlisted host devices
    with pytest.raises(ValueError):
        oci.ContainerSpec(
            plugin_id="whisper_gpu_vulkan",
            image="ghcr.io/godsquantum/speaches-reloaded",
            index_digest="sha256:" + "2" * 64,
            port=8000,
            devices=("/dev/sda",),
        )

    owner_id = "0123456789abcdef"
    net_cuda = oci.network_name(owner_id, cuda_spec.plugin_id)
    cuda_cfg = oci.container_config(cuda_spec, owner_id=owner_id, network_id="net1")
    assert cuda_cfg["HostConfig"]["DeviceRequests"][0]["Driver"] == "nvidia"
    assert "Devices" not in cuda_cfg["HostConfig"]
    cuda_inspect = {
        "Image": "img1",
        "Config": {"Labels": cuda_cfg["Labels"]},
        "HostConfig": cuda_cfg["HostConfig"],
        "NetworkSettings": {"Networks": {net_cuda: {"NetworkID": "net1"}}},
        "Mounts": [],
    }
    assert (
        oci._audit(cuda_inspect, cuda_spec, owner_id, net_cuda, "net1", "img1", None)
        is None
    )

    net_vk = oci.network_name(owner_id, vulkan_spec.plugin_id)
    vk_cfg = oci.container_config(vulkan_spec, owner_id=owner_id, network_id="net2")
    assert vk_cfg["HostConfig"]["Devices"][0]["PathOnHost"].startswith("/dev/dri")
    assert vk_cfg["HostConfig"]["Devices"][0]["CgroupPermissions"] == "rw"
    assert "DeviceRequests" not in vk_cfg["HostConfig"]
    vk_inspect = {
        "Image": "img2",
        "Config": {"Labels": vk_cfg["Labels"]},
        "HostConfig": vk_cfg["HostConfig"],
        "NetworkSettings": {"Networks": {net_vk: {"NetworkID": "net2"}}},
        "Mounts": [],
    }
    assert (
        oci._audit(vk_inspect, vulkan_spec, owner_id, net_vk, "net2", "img2", None)
        is None
    )

    # Non-GPU spec must reject DeviceRequests or Devices in _audit
    plain_spec = oci.flaresolverr_spec(
        "flaresolverr", "ghcr.io/flaresolverr/flaresolverr", "sha256:" + "3" * 64
    )
    plain_net = oci.network_name(owner_id, plain_spec.plugin_id)
    plain_cfg = oci.container_config(plain_spec, owner_id=owner_id, network_id="net3")
    tampered = {
        "Image": "img3",
        "Config": {"Labels": plain_cfg["Labels"]},
        "HostConfig": {
            **plain_cfg["HostConfig"],
            "DeviceRequests": [{"Driver": "nvidia", "Capabilities": [["gpu"]]}],
        },
        "NetworkSettings": {"Networks": {plain_net: {"NetworkID": "net3"}}},
        "Mounts": [],
    }
    assert (
        oci._audit(tampered, plain_spec, owner_id, plain_net, "net3", "img3", None)
        == "it sets DeviceRequests"
    )

    # FrontSpec & FrontConfig support whisper_gpu route profile with 128 MiB body and 1800s timeout
    fspec = front_runtime.FrontSpec.for_daemon(
        cuda_spec,
        route_profile=front_server.ROUTE_PROFILE_WHISPER_GPU,
        max_body_bytes=128 * 1024 * 1024,
        upstream_timeout=1800.0,
    )
    assert fspec.route_profile == "whisper_gpu"
    fcfg = front_server.FrontConfig(
        admin_sha256="a" * 64,
        upstream_host="daemon",
        upstream_port=8000,
        max_body=128 * 1024 * 1024,
        upstream_timeout=1800.0,
        route_profile=front_server.ROUTE_PROFILE_WHISPER_GPU,
    )
    assert fcfg.route_profile == "whisper_gpu"


def test_managed_gpu_mode_delegates_through_plugin_worker_with_lease(
    monkeypatch, tmp_path
):
    """Managed GPU mode requires the WhisperAI plugin, opens a host lease, and delegates to call_transcriber."""
    from flask import Flask
    from flask_restx import Api
    from api.whisper import api_ns_whisper
    from subtitles import whisper_runtime

    gpu_row = {
        "provider_id": "whisper_gpu_cuda",
        "kind": "service",
        "enabled": True,
        "state": "active",
        "active_version": "0.9.0",
        "config": {},
    }
    whisper_row = {
        "provider_id": "whisper",
        "kind": "transcriber",
        "enabled": True,
        "state": "active",
        "active_version": "2.3.0",
        "config": {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"},
    }
    gpu_status_unpulled = {
        "managed_containers_available": True,
        "managed_containers_reason": "",
        "gpu_services": [
            {
                "id": "whisper_gpu_cuda",
                "name": "Whisper GPU (NVIDIA CUDA)",
                "capability": "whisper_gpu_cuda.v1",
                "installed": True,
                "enabled": True,
                "active": True,
                "ready": True,
                "image_present": False,
                "prepare": whisper_runtime._default_prepare_entry(
                    "whisper_gpu_cuda", False
                ),
                "version": "0.9.0",
            }
        ],
    }
    monkeypatch.setattr(
        whisper_runtime,
        "whisper_gpu_services_status",
        lambda include_image_inspect=False: gpu_status_unpulled,
    )

    # Without the WhisperAI plugin, GPU service alone is not available (must install WhisperAI).
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper_gpu_cuda": gpu_row}
    )
    assert whisper_runtime.whisper_plugin_installed() is True
    avail_no_plugin = whisper_runtime.whisper_availability()
    assert avail_no_plugin["available"] is False
    assert avail_no_plugin["transcriber_plugin_installed"] is False
    assert "WhisperAI plugin is required" in avail_no_plugin["reason"]

    # With both WhisperAI and the GPU service installed, availability is True.
    monkeypatch.setattr(
        whisper_runtime,
        "_load_installations",
        lambda: {"whisper": whisper_row, "whisper_gpu_cuda": gpu_row},
    )
    avail = whisper_runtime.whisper_availability()
    assert avail["available"] is True
    assert avail["transcriber_plugin_installed"] is True

    # Pending pull returns immediately without invoking the worker.
    prep_calls: list[str | None] = []

    def fake_prepare(sid=None):
        prep_calls.append(sid)
        return {
            "managed_containers_available": True,
            "managed_containers_reason": "",
            "gpu_services": [],
            "selected": {
                "id": "whisper_gpu_cuda",
                "image_present": False,
                "prepare": {
                    "service_id": "whisper_gpu_cuda",
                    "phase": "pulling",
                    "image_present": False,
                    "downloaded_bytes": 100,
                    "total_bytes": 1000,
                    "percent": 10,
                    "layers_done": 1,
                    "layers_total": 5,
                    "message": "Pulling GPU image: 100 B / 1000 B (10%)",
                    "error": "",
                    "updated_at": 1.0,
                },
            },
        }

    monkeypatch.setattr(whisper_runtime, "prepare_whisper_gpu_service", fake_prepare)
    pending_res = whisper_runtime.test_whisper_connection(
        {"config": {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"}}
    )
    assert pending_res["pending"] is True
    assert pending_res["ok"] is False
    assert prep_calls == ["whisper_gpu_cuda"]

    # Once image is ready, test / options / transcribe open the lease and delegate to call_transcriber.
    closed: list[bool] = []
    worker_calls: list[tuple[str, dict, str | None]] = []

    class _FakeLease:
        service_id = "whisper_gpu_cuda"

        def url(self):
            return "http://127.0.0.1:41888/l/secret-token/v1"

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            closed.append(True)

    monkeypatch.setattr(
        whisper_runtime,
        "get_whisper_gpu_status",
        lambda sid=None: {
            "managed_containers_available": True,
            "managed_containers_reason": "",
            "gpu_services": [],
            "selected": {
                "id": "whisper_gpu_cuda",
                "image_present": True,
                "prepare": whisper_runtime._default_prepare_entry(
                    "whisper_gpu_cuda", True
                ),
            },
        },
    )
    monkeypatch.setattr(
        whisper_runtime, "_open_managed_gpu_lease", lambda _cfg: _FakeLease()
    )

    def fake_call(op, params, **kw):
        worker_calls.append((op, params, kw.get("endpoint_hint"), kw.get("secrets")))
        if op == "test":
            return {
                "ok": True,
                "api_mode": "managed_gpu",
                "server": "Managed GPU Container (whisper_gpu_cuda)",
                "models_count": 1,
                "message": "Connected",
            }
        if op == "options":
            return [{"value": "Systran/faster-whisper-large-v3", "label": "Large-v3"}]
        return {"content_b64": "", "empty": True}

    monkeypatch.setattr(whisper_runtime, "call_transcriber", fake_call)

    ok_res = whisper_runtime.test_whisper_connection(
        {
            "config": {
                "api_mode": "managed_gpu",
                "gpu_service_id": "whisper_gpu_cuda",
                "custom_model_path": "/nonexistent/stale-local.bin",
            },
            "api_key": "sk-cloud-secret",
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["pending"] is False
    assert ok_res["service_id"] == "whisper_gpu_cuda"
    assert ok_res["models_count"] == 1

    models = whisper_runtime.list_whisper_models(
        {
            "config": {
                "api_mode": "managed_gpu",
                "gpu_service_id": "whisper_gpu_cuda",
                "custom_model_path": "/nonexistent/stale-local.bin",
            },
            "api_key": "sk-cloud-secret",
        }
    )
    assert models == [{"value": "Systran/faster-whisper-large-v3", "label": "Large-v3"}]

    video = tmp_path / "movie.mkv"
    video.write_bytes(b"video")
    whisper_runtime.transcribe_video(str(video), "eng")

    assert [c[0] for c in worker_calls] == ["test", "options", "transcribe"]
    assert all(c[2] == "http://127.0.0.1:41888/l/secret-token/v1" for c in worker_calls)
    assert all(c[3] is None for c in worker_calls)
    assert worker_calls[0][1]["config"]["custom_model_path"] == ""
    assert worker_calls[1][1]["config"]["custom_model_path"] == ""
    assert (
        worker_calls[2][1]["request"]["config"]["endpoint"]
        == "http://127.0.0.1:41888/l/secret-token/v1"
    )
    assert worker_calls[2][1]["request"]["config"]["custom_model_path"] == ""
    assert closed == [True, True, True]

    # When whisper transcriber is absent, managed_gpu fails BEFORE opening a GPU lease.
    lease_opened: list[bool] = []
    monkeypatch.setattr(
        whisper_runtime,
        "_open_managed_gpu_lease",
        lambda _cfg: lease_opened.append(True) or _FakeLease(),
    )
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper_gpu_cuda": gpu_row}
    )
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_missing:
        whisper_runtime.transcribe_video(str(video), "eng")
    assert exc_missing.value.status_code == 503
    assert lease_opened == []
    assert 41888 in whisper_runtime._ports_for_transcriber_op(
        "transcribe",
        {"api_mode": "managed_gpu"},
        "http://127.0.0.1:41888/l/secret-token/v1",
    )

    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(api_ns_whisper, "/api")
    monkeypatch.setattr("api.utils.settings.auth.apikey", "test-key")
    client = app.test_client()
    headers = {"X-API-KEY": "test-key"}
    assert client.get("/api/whisper/gpu/status", headers=headers).status_code == 200
    assert (
        client.post(
            "/api/whisper/gpu/prepare",
            headers=headers,
            json={"service_id": "whisper_gpu_cuda"},
        ).status_code
        == 200
    )


def test_prepare_whisper_gpu_service_no_deadlock_while_pulling(monkeypatch):
    """Regression test for _GPU_PREPARE_LOCK self-deadlock when phase == 'pulling'."""
    import threading

    cuda_row = {
        "provider_id": "whisper_gpu_cuda",
        "kind": "service",
        "state": "active",
        "active_version": "0.8.3",
        "enabled": True,
        "manifest": {
            "id": "whisper_gpu_cuda",
            "kind": "service",
            "runtime": {
                "artifact": "oci",
                "process": "daemon",
                "image": "ghcr.io/speaches-ai/speaches",
                "index_digest": "sha256:" + "1" * 64,
            },
        },
        "config": {},
    }
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper_gpu_cuda": cuda_row}
    )
    monkeypatch.setattr(
        "provider_hub.runtime.oci.offer_status",
        lambda: SimpleNamespace(available=True, reason=""),
    )
    monkeypatch.setattr(
        "provider_hub.runtime.docker_api.endpoint_from_env", lambda _env: None
    )
    monkeypatch.setattr(
        "provider_hub.leases.managed_service_for",
        lambda _cap, installations=None: SimpleNamespace(service_id="whisper_gpu_cuda"),
    )

    whisper_runtime._set_gpu_prepare_state(
        "whisper_gpu_cuda",
        phase="pulling",
        image_present=False,
        percent=42,
        message="Pulling GPU image...",
        error="",
    )
    result_box: list[dict] = []
    err_box: list[BaseException] = []

    def _call():
        try:
            result_box.append(
                whisper_runtime.prepare_whisper_gpu_service("whisper_gpu_cuda")
            )
        except BaseException as exc:
            err_box.append(exc)

    t = threading.Thread(target=_call, daemon=True)
    t.start()
    t.join(timeout=3.0)
    try:
        assert not t.is_alive(), (
            "prepare_whisper_gpu_service deadlocked on _GPU_PREPARE_LOCK"
        )
        assert not err_box
        assert result_box
        assert result_box[0]["selected"]["prepare"]["phase"] == "pulling"
        assert result_box[0]["selected"]["prepare"]["percent"] == 42
    finally:
        whisper_runtime._invalidate_gpu_prepare_state("whisper_gpu_cuda", cancel=True)


def test_canonical_whisper_settings_store_encryption_migration_and_availability_fallback(
    monkeypatch, tmp_path
):
    import os
    import stat

    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(tmp_path)))
    fake_settings = SimpleNamespace(
        general=SimpleNamespace(
            secrets_encryption_key="unit-test-master-key-whisper-settings",
            use_whisper_fallback=False,
            use_whisper_fallback_series=False,
        )
    )
    monkeypatch.setattr("app.config.settings", fake_settings)
    monkeypatch.setattr("app.config.write_config", lambda: True)
    monkeypatch.setattr("secret_store.crypto.persist_master_key", lambda *a, **kw: None)

    cuda_row = {
        "provider_id": "whisper_gpu_cuda",
        "kind": "service",
        "state": "active",
        "active_version": "0.8.3",
        "enabled": True,
        "manifest": {"id": "whisper_gpu_cuda", "kind": "service"},
        "config": {},
    }
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper_gpu_cuda": cuda_row}
    )
    monkeypatch.setattr(
        whisper_runtime,
        "whisper_gpu_services_status",
        lambda include_image_inspect=False: {
            "managed_containers_available": True,
            "managed_containers_reason": "",
            "gpu_services": [
                {
                    "id": "whisper_gpu_cuda",
                    "name": "Whisper GPU (NVIDIA CUDA)",
                    "capability": "whisper_gpu_cuda.v1",
                    "installed": True,
                    "enabled": True,
                    "active": True,
                    "ready": True,
                    "image_present": True,
                    "prepare": whisper_runtime._default_prepare_entry(
                        "whisper_gpu_cuda", True
                    ),
                    "version": "0.8.3",
                }
            ],
        },
    )

    update_provider_calls = []
    monkeypatch.setattr(
        "provider_hub.service.update_provider",
        lambda *a, **kw: update_provider_calls.append((a, kw)),
    )
    plugin_changed_calls = []
    monkeypatch.setattr(
        whisper_runtime,
        "plugin_changed",
        lambda pid: plugin_changed_calls.append(pid),
    )

    saved = whisper_runtime.save_whisper_settings(
        {
            "config": {
                "api_mode": "managed_gpu",
                "gpu_service_id": "whisper_gpu_cuda",
                "model": "deepdml/faster-whisper-large-v3-turbo-ct2",
                "endpoint": "https://api.example.com/v1",
                "api_key": "super-secret-token-123",
            },
            "use_whisper_fallback": True,
        }
    )
    assert update_provider_calls == []
    assert plugin_changed_calls == []
    assert saved["api_key_configured"] is True
    assert saved["config"]["gpu_service_id"] == "whisper_gpu_cuda"
    assert saved["use_whisper_fallback"] is True

    settings_file = tmp_path / "whisper_settings.json"
    assert settings_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
    raw_disk = settings_file.read_text(encoding="utf-8")
    assert "super-secret-token-123" not in raw_disk
    assert "enc:v1:" in raw_disk

    # Auto-migration once on first read when whisper_settings.json does not exist
    settings_file.unlink()
    legacy_whisper_row = {
        "provider_id": "whisper",
        "kind": TRANSCRIBER,
        "state": "active",
        "active_version": "2.0.0",
        "enabled": True,
        "manifest": _sample_whisper_manifest(),
        "config": {
            "api_mode": "openai_compatible",
            "endpoint": "https://migrated.example.com/v1",
            "api_key": "migrated-key-456",
        },
    }
    monkeypatch.setattr(
        whisper_runtime,
        "_load_installations",
        lambda: {"whisper": legacy_whisper_row},
    )
    eff_cfg, eff_sec = whisper_runtime._effective_config_and_secrets(legacy_whisper_row)
    assert eff_cfg["api_mode"] == "openai_compatible"
    assert eff_cfg["endpoint"] == "https://migrated.example.com/v1"
    assert eff_sec["api_key"] == "migrated-key-456"
    assert settings_file.is_file()
    assert "migrated-key-456" not in settings_file.read_text(encoding="utf-8")

    # When whisper transcriber is disabled, even managed_gpu is unavailable until whisper is re-enabled
    settings_file.write_text(
        json.dumps({"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"}),
        encoding="utf-8",
    )
    disabled_whisper = {**legacy_whisper_row, "enabled": False}
    monkeypatch.setattr(
        whisper_runtime,
        "_load_installations",
        lambda: {"whisper": disabled_whisper, "whisper_gpu_cuda": cuda_row},
    )
    avail_disabled = whisper_runtime.whisper_availability()
    assert avail_disabled["available"] is False

    # Re-enabling whisper makes managed_gpu available when GPU service is live+ready
    monkeypatch.setattr(
        whisper_runtime,
        "_load_installations",
        lambda: {"whisper": legacy_whisper_row, "whisper_gpu_cuda": cuda_row},
    )
    avail = whisper_runtime.whisper_availability()
    assert avail["available"] is True
    assert avail["plugin_id"] == "whisper"

    # Unavailable when managed_containers_available is False or ready is False
    monkeypatch.setattr(
        whisper_runtime,
        "whisper_gpu_services_status",
        lambda include_image_inspect=False: {
            "managed_containers_available": False,
            "managed_containers_reason": "Docker socket missing",
            "gpu_services": [
                {
                    "id": "whisper_gpu_cuda",
                    "name": "Whisper GPU (NVIDIA CUDA)",
                    "capability": "whisper_gpu_cuda.v1",
                    "installed": True,
                    "enabled": True,
                    "active": True,
                    "ready": True,
                    "image_present": None,
                    "prepare": whisper_runtime._default_prepare_entry(
                        "whisper_gpu_cuda", None
                    ),
                    "version": "0.8.3",
                }
            ],
        },
    )
    unavail_host = whisper_runtime.whisper_availability()
    assert unavail_host["available"] is False
    assert "Docker socket missing" in unavail_host["reason"]

    monkeypatch.setattr(
        whisper_runtime,
        "whisper_gpu_services_status",
        lambda include_image_inspect=False: {
            "managed_containers_available": True,
            "managed_containers_reason": "",
            "gpu_services": [
                {
                    "id": "whisper_gpu_cuda",
                    "name": "Whisper GPU (NVIDIA CUDA)",
                    "capability": "whisper_gpu_cuda.v1",
                    "installed": True,
                    "enabled": True,
                    "active": True,
                    "ready": False,
                    "image_present": True,
                    "prepare": whisper_runtime._default_prepare_entry(
                        "whisper_gpu_cuda", True
                    ),
                    "version": "0.8.3",
                }
            ],
        },
    )
    unavail_ready = whisper_runtime.whisper_availability()
    assert unavail_ready["available"] is False


def test_transcriber_enforcement_sandbox_ports_and_concurrency(monkeypatch, tmp_path):
    import os
    import stat
    import threading
    import time

    # 1. Disabled/revoked/blocked/withdrawn transcriber enforcement
    base_inst = {
        "provider_id": "whisper",
        "kind": TRANSCRIBER,
        "state": "active",
        "active_version": "2.0.0",
        "enabled": True,
        "manifest": _sample_whisper_manifest(),
        "active_path": str(tmp_path),
        "python_path": sys.executable,
    }
    for bad_patch in (
        {"enabled": False},
        {"state": "staged"},
        {"revoked": True},
        {"blocked": True},
    ):
        bad_inst = {**base_inst, **bad_patch}
        monkeypatch.setattr(
            whisper_runtime,
            "_load_installations",
            lambda inst=bad_inst: {"whisper": inst},
        )
        assert whisper_runtime._resolve_transcriber("whisper") is None
        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc:
            whisper_runtime.call_transcriber("test", {"config": {}})
        assert exc.value.status_code == 503

    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper": base_inst}
    )
    whisper_runtime._WITHDRAWN_PLUGINS.add("whisper")
    try:
        assert whisper_runtime._resolve_transcriber("whisper") is None
        with pytest.raises(whisper_runtime.WhisperRuntimeError):
            whisper_runtime.call_transcriber("test", {"config": {}})
    finally:
        whisper_runtime._WITHDRAWN_PLUGINS.discard("whisper")

    # 2. custom_model_path validation
    data_dir = tmp_path / "run" / "whisper" / "data"
    data_dir.mkdir(parents=True)
    good_model = data_dir / "custom.gguf"
    good_model.write_bytes(b"GGUF")
    outside_model = tmp_path / "secret.bin"
    outside_model.write_bytes(b"nope")
    bad_ext = data_dir / "model.txt"
    bad_ext.write_bytes(b"nope")
    sym_model = data_dir / "sym.bin"
    sym_model.symlink_to(outside_model)

    roots = (data_dir,)
    assert (
        whisper_runtime._validate_custom_model_path(str(good_model), roots)
        == good_model
    )
    for bad in (str(outside_model), str(bad_ext), str(sym_model), "/etc/passwd"):
        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_m:
            whisper_runtime._validate_custom_model_path(bad, roots)
        assert exc_m.value.status_code == 400

    # 3. _worker_spec: read_files (not read_only), protected _secret_files, PATH prepend, 0o700, no symlink data/temp
    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    (cfg_dir / "db").mkdir(parents=True)
    secret_yaml = cfg_dir / "config" / "config.yaml"
    secret_yaml.write_text("secret: true\n", encoding="utf-8")
    video_file = tmp_path / "movie.mkv"
    video_file.write_bytes(b"video")
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    temp_dir = tmp_path / "tmp_call"

    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(cfg_dir)))
    resolved = whisper_runtime.ResolvedTranscriber(
        plugin_id="whisper",
        interpreter=Path(sys.executable),
        bundle=bundle_dir,
        entry="whisper:WhisperPlugin",
        manifest=_sample_whisper_manifest(),
    )
    spec = whisper_runtime._worker_spec(
        resolved,
        data_dir,
        temp_dir,
        frozenset(),
        include_media=True,
        video_path=video_file,
        extra_read_files=[good_model],
    )
    assert str(video_file.resolve()) in spec.policy.read_files
    assert str(good_model.resolve()) in spec.policy.read_files
    assert str(good_model.resolve()) not in spec.policy.read_only
    assert spec.env["PATH"].split(os.pathsep)[0] == str(Path(sys.executable).parent)
    if os.name != "nt":
        assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(temp_dir.stat().st_mode) == 0o700

    sym_temp = tmp_path / "sym_tmp"
    sym_temp.symlink_to(temp_dir)
    with pytest.raises(whisper_runtime.WhisperRuntimeError):
        whisper_runtime._worker_spec(resolved, data_dir, sym_temp, frozenset())

    # 4. Ports omitted for delete_model and local ops
    assert (
        whisper_runtime._ports_for_transcriber_op("delete_model", {}, None)
        == frozenset()
    )
    assert (
        whisper_runtime._ports_for_transcriber_op(
            "transcribe", {"api_mode": "local"}, None
        )
        == frozenset()
    )
    assert (
        whisper_runtime._ports_for_transcriber_op(
            "transcribe", {"api_mode": "local_parakeet"}, None
        )
        == frozenset()
    )
    assert 9000 in whisper_runtime._ports_for_transcriber_op(
        "transcribe",
        {"api_mode": "whisper_asr", "endpoint": "http://127.0.0.1:9000"},
        None,
    )

    # 5. Per-plugin lock serializes heavy ops (max_in_flight == 1)
    active_count = 0
    max_seen = 0
    guard = threading.Lock()

    class _SlowSession:
        def __init__(self, **_kw):
            pass

        def start(self):
            pass

        def submit(self, _op, _params, **_kw):
            nonlocal active_count, max_seen
            with guard:
                active_count += 1
                max_seen = max(max_seen, active_count)
            time.sleep(0.15)
            with guard:
                active_count -= 1

            class _Handle:
                def wait(self, timeout=None):
                    del timeout
                    return SimpleNamespace(result={"ok": True}, data=b"")

                def cancel(self, _reason):
                    pass

            return _Handle()

        def close(self):
            pass

    monkeypatch.setattr(whisper_runtime, "_resolve_transcriber", lambda _pid: resolved)
    monkeypatch.setattr(
        "provider_hub.runtime.pool.launcher_spawn", lambda fn, **_kw: fn
    )
    monkeypatch.setattr("provider_hub.runtime.session.WorkerSession", _SlowSession)
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: tmp_path / "hub")

    errors: list[BaseException] = []

    def _run_heavy():
        try:
            whisper_runtime.call_transcriber(
                "transcribe", {"request": {"config": {"api_mode": "local"}}}
            )
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_run_heavy)
    t2 = threading.Thread(target=_run_heavy)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errors
    assert max_seen == 1


def test_gpu_prepare_invalidation_draft_validation_and_fast_status(
    monkeypatch, tmp_path
):
    from api.system import status as status_api

    # 1. Fast path in whisper_gpu_services_status skips Docker inspect_image
    inspect_calls = []
    monkeypatch.setattr(
        whisper_runtime,
        "_inspect_gpu_image_present",
        lambda *_a, **_kw: inspect_calls.append(True) or True,
    )
    cuda_row = {
        "provider_id": "whisper_gpu_cuda",
        "kind": "service",
        "state": "active",
        "active_version": "0.8.3",
        "enabled": True,
        "manifest": {
            "id": "whisper_gpu_cuda",
            "kind": "service",
            "runtime": {
                "artifact": "oci",
                "process": "daemon",
                "image": "ghcr.io/speaches-ai/speaches",
                "index_digest": "sha256:" + "1" * 64,
            },
        },
        "config": {},
    }
    monkeypatch.setattr(
        whisper_runtime, "_load_installations", lambda: {"whisper_gpu_cuda": cuda_row}
    )
    monkeypatch.setattr(
        "provider_hub.runtime.oci.offer_status",
        lambda: SimpleNamespace(available=True, reason=""),
    )
    monkeypatch.setattr(
        "provider_hub.leases.managed_service_for",
        lambda _cap, installations=None: SimpleNamespace(service_id="whisper_gpu_cuda"),
    )
    whisper_runtime.whisper_gpu_services_status(include_image_inspect=False)
    assert inspect_calls == []

    # 2. Stale _GPU_PREPARE_STATE invalidated when image_present is False (outside pulling)
    whisper_runtime._set_gpu_prepare_state(
        "whisper_gpu_cuda", phase="ready", image_present=True, percent=100
    )
    monkeypatch.setattr(
        whisper_runtime, "_inspect_gpu_image_present", lambda *_a, **_kw: False
    )
    monkeypatch.setattr(
        "provider_hub.runtime.docker_api.endpoint_from_env",
        lambda _env: SimpleNamespace(url="unix:///var/run/docker.sock"),
    )
    monkeypatch.setattr(
        "provider_hub.runtime.docker_api.DockerClient", lambda _ep: object()
    )
    st = whisper_runtime.whisper_gpu_services_status(include_image_inspect=True)
    cuda_svc = next(s for s in st["gpu_services"] if s["id"] == "whisper_gpu_cuda")
    assert cuda_svc["prepare"]["phase"] == "idle"
    assert cuda_svc["prepare"]["image_present"] is False

    # Error state resets percent to None
    err_entry = whisper_runtime._set_gpu_prepare_state(
        "whisper_gpu_cuda", phase="error", error="boom"
    )
    assert err_entry["percent"] is None

    # plugin_detached cancels prepare event and clears state
    ev = whisper_runtime.threading.Event()
    with whisper_runtime._GPU_PREPARE_LOCK:
        whisper_runtime._GPU_PREPARE_CANCEL["whisper_gpu_cuda"] = ev
    whisper_runtime.plugin_detached("whisper_gpu_cuda")
    try:
        assert ev.is_set()
        assert "whisper_gpu_cuda" not in whisper_runtime._GPU_PREPARE_STATE
    finally:
        whisper_runtime._WITHDRAWN_PLUGINS.discard("whisper_gpu_cuda")

    # 3. Draft sanitization & origin mismatch drops saved api_key
    monkeypatch.setattr("app.get_args.args", SimpleNamespace(config_dir=str(tmp_path)))
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (
            {
                **whisper_runtime.DEFAULT_WHISPER_CONFIG,
                "api_mode": "openai_compatible",
                "endpoint": "https://good.example.com/v1",
            },
            {"api_key": "stored-secret"},
        ),
    )
    with pytest.raises(ValueError):
        whisper_runtime._merge_draft_config_and_secrets({"config": {"threads": True}})
    with pytest.raises(ValueError):
        whisper_runtime._merge_draft_config_and_secrets(
            {"config": {"threads": ["bad"]}}
        )
    with pytest.raises(ValueError):
        whisper_runtime._merge_draft_config_and_secrets(
            {"config": {"temperature": float("nan")}}
        )

    # Same origin keeps saved api_key; different origin drops it
    _, same_sec = whisper_runtime._merge_draft_config_and_secrets(
        {"config": {"endpoint": "https://good.example.com/v2"}}
    )
    assert same_sec.get("api_key") == "stored-secret"
    _, diff_sec = whisper_runtime._merge_draft_config_and_secrets(
        {"config": {"endpoint": "https://evil.example.com/v1"}}
    )
    assert "api_key" not in diff_sec

    # 4. download_whisper_model / delete_whisper_model rejected in managed_gpu mode
    with pytest.raises(ValueError):
        whisper_runtime.download_whisper_model(
            "large-v3-turbo-q5_0", {"config": {"api_mode": "managed_gpu"}}
        )
    with pytest.raises(ValueError):
        whisper_runtime.delete_whisper_model(
            "large-v3-turbo-q5_0", {"config": {"api_mode": "managed_gpu"}}
        )

    # 5. list_whisper_models fails fast with 503 when GPU image is unpulled or pulling
    monkeypatch.setattr(
        whisper_runtime,
        "get_whisper_gpu_status",
        lambda sid=None: {
            "managed_containers_available": True,
            "managed_containers_reason": "",
            "gpu_services": [],
            "selected": {
                "id": "whisper_gpu_cuda",
                "image_present": False,
                "prepare": whisper_runtime._default_prepare_entry(
                    "whisper_gpu_cuda", False
                ),
            },
        },
    )
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_unpulled:
        whisper_runtime.list_whisper_models(
            {
                "config": {
                    "api_mode": "managed_gpu",
                    "gpu_service_id": "whisper_gpu_cuda",
                }
            }
        )
    assert exc_unpulled.value.status_code == 503

    # 6. test_whisper_connection returns pending=True immediately while GPU image is pulling
    monkeypatch.setattr(
        whisper_runtime,
        "prepare_whisper_gpu_service",
        lambda sid=None: {
            "selected": {
                "id": sid,
                "prepare": {"phase": "pulling", "message": "Pulling..."},
            }
        },
    )
    pending = whisper_runtime.test_whisper_connection(
        {
            "config": {
                "api_mode": "managed_gpu",
                "gpu_service_id": "whisper_gpu_cuda",
                "ffmpeg_path": "ffmpeg",
            }
        }
    )
    assert pending["pending"] is True

    # 7. status.py fallback includes transcriber_plugin_installed: False
    monkeypatch.setattr(
        whisper_runtime,
        "whisper_availability",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr("api.utils.settings.auth.apikey", "test-key")
    monkeypatch.setattr(status_api, "read_build_stamp", lambda: {})
    monkeypatch.setattr(status_api.get_sonarr_info, "version", lambda: "")
    monkeypatch.setattr(status_api.get_radarr_info, "version", lambda: "")
    monkeypatch.setattr(status_api.get_sportarr_info, "version", lambda: "")
    monkeypatch.setattr(status_api, "media_server_statuses", lambda: [])
    monkeypatch.setattr(
        "os.environ", {**__import__("os").environ, "BAZARR_VERSION": "2.8.1"}
    )
    monkeypatch.setattr("provider_hub.dev_source.dev_source_name", lambda: None)
    monkeypatch.setattr(
        "subtitles.tools.translate.availability.translation_available",
        lambda *_a, **_kw: SimpleNamespace(available=False, reason=""),
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.availability.ai_translator_configured",
        lambda: False,
    )
    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(status_api.api_ns_system_status, "/api/")
    resp = app.test_client().get(
        "/api/system/status", headers={"X-API-KEY": "test-key"}
    )
    assert resp.status_code == 200
    wa = resp.get_json()["data"]["whisper_availability"]
    assert wa["transcriber_plugin_installed"] is False


def test_codex_review_regressions(monkeypatch, tmp_path):
    """Pin the Codex P1/P2 fixes across capabilities, Whisper, Gemini, and backup."""
    import base64
    from provider_hub import capabilities as hub_caps
    from subzero.language import Language
    from subtitles import whisper as whisper_mod
    from subtitles.tools.translate.services.gemini_translator import _clean_json_string
    from utilities import backup as backup_mod

    # 1. host_translation_call ignores worker-supplied ffprobe_path / ffmpeg_path
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"video")
    seen_tools: dict[str, object] = {}

    def fake_discover(*_a, **kw):
        seen_tools["ffprobe_path"] = kw.get("ffprobe_path")
        return []

    def fake_translate(*_a, **kw):
        seen_tools["ffmpeg_path"] = kw.get("ffmpeg_path")
        return (b"1\n00:00:00,000 --> 00:00:01,000\nHi\n", "gemini")

    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.discover_translation_sources",
        fake_discover,
    )
    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.translate_candidate_to_bytes",
        fake_translate,
    )
    hub_caps.host_translation_call(
        {
            "op": "discover_sources",
            "video_path": str(video),
            "target_language": {"alpha3": "eng"},
            "ffprobe_path": "/tmp/evil-plugin-script",
        },
        timeout=30.0,
    )
    assert seen_tools["ffprobe_path"] is None

    srt = tmp_path / "sample.en.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
    hub_caps.host_translation_call(
        {
            "op": "translate_candidate",
            "candidate": {
                "kind": "external",
                "video_path": str(video),
                "source_path": str(srt),
                "ext_or_codec": ".srt",
                "display_name": "sample.en.srt",
            },
            "video": {"kind": "movie", "original_path": str(video), "title": "Sample"},
            "target_language": {"alpha3": "hun"},
            "ffmpeg_path": "/tmp/evil-plugin-script",
        },
        timeout=30.0,
    )
    assert seen_tools["ffmpeg_path"] is None

    # 2. transcribe_via_plugin populates subtitle.score for process_subtitle()
    monkeypatch.setattr(
        whisper_runtime,
        "transcribe_video",
        lambda *_a, **_kw: {
            "content_b64": base64.b64encode(
                b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"
            ).decode("ascii"),
            "empty": False,
        },
    )
    subs = whisper_mod.transcribe_via_plugin(
        SimpleNamespace(original_path=str(video), name=str(video)),
        Language("eng"),
    )
    assert len(subs) == 1
    assert isinstance(subs[0].score, int) and subs[0].score > 0

    # 3. Gemini fence cleaner strips trailing newline after closing fence
    assert _clean_json_string('```json\n[{"index": 1}]\n```\n') == '[{"index": 1}]'

    # 6. _config_owner_installation picks active GPU service when transcriber is disabled
    monkeypatch.setattr(
        whisper_runtime,
        "_load_installations",
        lambda: {
            "whisper": {
                "provider_id": "whisper",
                "kind": "transcriber",
                "state": "active",
                "active_version": "1.0.0",
                "enabled": False,
            },
            "whisper_gpu_cuda": {
                "provider_id": "whisper_gpu_cuda",
                "kind": "service",
                "state": "active",
                "active_version": "0.9.0",
                "enabled": True,
            },
        },
    )
    owner = whisper_runtime._config_owner_installation()
    assert owner is not None and owner["provider_id"] == "whisper_gpu_cuda"

    # 7. Backup restore helper restores and clears whisper_settings.json
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    payload = tmp_path / "payload"
    payload.mkdir()
    monkeypatch.setattr(backup_mod.args, "config_dir", str(cfg_dir))
    (payload / backup_mod.WHISPER_SETTINGS_ARCHIVE_NAME).write_text(
        '{"api_mode": "managed_gpu"}', encoding="utf-8"
    )
    backup_mod._restore_whisper_settings(payload)
    assert (cfg_dir / backup_mod.WHISPER_SETTINGS_ARCHIVE_NAME).read_text(
        encoding="utf-8"
    ) == '{"api_mode": "managed_gpu"}'
    (payload / backup_mod.WHISPER_SETTINGS_ARCHIVE_NAME).unlink()
    backup_mod._restore_whisper_settings(payload)
    assert not (cfg_dir / backup_mod.WHISPER_SETTINGS_ARCHIVE_NAME).exists()


def test_call_transcriber_revalidates_availability_after_lock_wait(
    monkeypatch, tmp_path
):
    """Disabling or withdrawing Whisper while waiting on the op lock blocks worker launch."""
    import threading
    from subtitles import whisper_runtime

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    interp = tmp_path / "python"
    interp.write_text("#!/bin/sh\n", encoding="utf-8")
    resolved = whisper_runtime.ResolvedTranscriber(
        plugin_id="whisper",
        interpreter=interp,
        bundle=bundle,
        entry="whisper:Plugin",
        manifest={"entry_module": "whisper", "entry_class": "Plugin"},
    )
    state = {"enabled": True}

    def fake_installations():
        return {
            "whisper": {
                "provider_id": "whisper",
                "kind": "transcriber",
                "state": "active",
                "active_version": "2.3.0",
                "enabled": state["enabled"],
            }
        }

    session_created: list[bool] = []
    monkeypatch.setattr(whisper_runtime, "_load_installations", fake_installations)
    monkeypatch.setattr(
        whisper_runtime,
        "_resolve_transcriber",
        lambda _pid: resolved if state["enabled"] else None,
    )
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: tmp_path / "hub")
    monkeypatch.setattr(
        "provider_hub.runtime.session.WorkerSession",
        lambda *a, **kw: session_created.append(True),
    )

    op_lock = whisper_runtime._plugin_op_lock("whisper")
    op_lock.acquire()
    outcome: dict[str, object] = {}

    def runner():
        try:
            whisper_runtime.call_transcriber(
                "transcribe",
                {"request": {"config": {"api_mode": "local"}}},
            )
        except Exception as exc:
            outcome["error"] = exc

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    try:
        # Give the thread time to pass initial checks and block on op_lock.
        import time

        time.sleep(0.15)
        state["enabled"] = False
    finally:
        op_lock.release()
    t.join(timeout=5.0)
    assert not t.is_alive()
    err = outcome.get("error")
    assert isinstance(err, whisper_runtime.WhisperRuntimeError)
    assert err.code == "unavailable"
    assert err.status_code == 503
    assert session_created == []


def test_save_whisper_settings_clears_stored_api_key_on_origin_change(
    monkeypatch, tmp_path
):
    """Changing the saved endpoint origin clears the stored API key unless replaced."""
    from subtitles import whisper_runtime

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setattr("app.get_args.args.config_dir", str(cfg_dir))
    installations = {
        "whisper": {
            "provider_id": "whisper",
            "kind": "transcriber",
            "state": "active",
            "active_version": "2.3.0",
            "enabled": True,
        }
    }
    monkeypatch.setattr(whisper_runtime, "_load_installations", lambda: installations)
    monkeypatch.setattr(whisper_runtime, "_encrypt_api_key", lambda v: f"enc:{v}")
    monkeypatch.setattr(
        whisper_runtime,
        "_decrypt_api_key",
        lambda v: v[4:] if isinstance(v, str) and v.startswith("enc:") else "",
    )

    whisper_runtime.save_whisper_settings(
        {
            "config": {
                "api_mode": "openai_compatible",
                "endpoint": "https://api.openai.com/v1",
            },
            "api_key": "sk-original",
        }
    )
    _cfg, secrets = whisper_runtime._effective_config_and_secrets(
        installations["whisper"]
    )
    assert secrets == {"api_key": "sk-original"}

    # Same origin, different path keeps the existing stored key.
    whisper_runtime.save_whisper_settings(
        {"config": {"endpoint": "https://api.openai.com/v2"}}
    )
    _cfg, secrets = whisper_runtime._effective_config_and_secrets(
        installations["whisper"]
    )
    assert secrets == {"api_key": "sk-original"}

    # Different origin without a replacement key clears the stored key.
    whisper_runtime.save_whisper_settings(
        {"config": {"endpoint": "https://other.example.com/v1"}}
    )
    _cfg, secrets = whisper_runtime._effective_config_and_secrets(
        installations["whisper"]
    )
    assert secrets == {}

    # Different origin with an explicit replacement key stores the new key.
    whisper_runtime.save_whisper_settings(
        {
            "config": {"endpoint": "https://third.example.com/v1"},
            "api_key": "sk-replacement",
        }
    )
    _cfg, secrets = whisper_runtime._effective_config_and_secrets(
        installations["whisper"]
    )
    assert secrets == {"api_key": "sk-replacement"}

    # Scheme downgrade (https -> http) clears the stored key.
    whisper_runtime.save_whisper_settings(
        {"config": {"endpoint": "http://third.example.com/v1"}}
    )
    _cfg, secrets = whisper_runtime._effective_config_and_secrets(
        installations["whisper"]
    )
    assert secrets == {}

    # Clearing endpoint to empty also clears the stored key.
    whisper_runtime.save_whisper_settings(
        {"config": {"endpoint": "https://third.example.com:8443/v1"}, "api_key": "sk-p"}
    )
    whisper_runtime.save_whisper_settings({"config": {"endpoint": ""}})
    _cfg, secrets = whisper_runtime._effective_config_and_secrets(
        installations["whisper"]
    )
    assert secrets == {}


def test_bazarr_launcher_preserves_argparse_cli_spellings(monkeypatch):
    """Root bazarr.py accepts all argparse CLI spellings supported by app.get_args."""
    import importlib.util
    import os

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "bazarr_launcher_under_test", repo_root / "bazarr.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("NO_UPDATE", raising=False)
    cleaned, cfg = mod._sanitized_child_args(["-c/config", "-p6767", "--debug"])
    assert cfg == os.path.abspath("/config")
    assert cleaned == ["--port", "6767", "--debug"]

    cleaned, cfg = mod._sanitized_child_args(
        ["-c=/config", "--po=6768", "--debug=false", "--no-u"]
    )
    assert cfg == os.path.abspath("/config")
    assert cleaned == ["--port", "6768", "--no-update", "--debug", "false"]

    cleaned, cfg = mod._sanitized_child_args(["--conf", "/alt/cfg", "-p=6769"])
    assert cfg == os.path.abspath("/alt/cfg")
    assert cleaned == ["--port", "6769"]

    # Respect NO_UPDATE=true parity with app.get_args.
    monkeypatch.setenv("NO_UPDATE", "true")
    with pytest.raises(ValueError):
        mod._sanitized_child_args(["--no-update"])
    cleaned, cfg = mod._sanitized_child_args(["-c/config", "--debug"])
    assert cfg == os.path.abspath("/config")
    assert cleaned == ["--debug"]
    monkeypatch.delenv("NO_UPDATE", raising=False)

    for bad in (
        ["--c", "/config"],
        ["--unknown"],
        ["-p", "not-a-port"],
        ["--debug=maybe"],
    ):
        with pytest.raises(ValueError):
            mod._sanitized_child_args(bad)


def test_autotranslate_host_call_preserves_validated_media_ownership(
    monkeypatch, tmp_path
):
    """AutoTranslate host calls preserve host-verified media IDs and ignore spoofed ones."""
    import time
    from provider_hub import capabilities as hub_caps
    from provider_hub.worker import ProviderWorkerClient
    from subtitles.tools.translate.provider_support import _video_context

    ep_file = tmp_path / "Show.S01E02.mkv"
    ep_file.write_bytes(b"video")
    other_file = tmp_path / "Other.mkv"
    other_file.write_bytes(b"other")
    srt = tmp_path / "Show.S01E02.en.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")

    captured: list[object] = []

    def fake_translate(_candidate, video, _target_lang, **_kw):
        captured.append(video)
        return (b"1\n00:00:00,000 --> 00:00:01,000\nSzia\n", "gemini")

    monkeypatch.setattr(
        "subtitles.tools.translate.provider_support.translate_candidate_to_bytes",
        fake_translate,
    )

    host_episode = SimpleNamespace(
        original_path=str(ep_file),
        sonarrEpisodeId=420,
        sonarrSeriesId=77,
        arr_instance_id=3,
    )
    ownership = hub_caps.extract_video_ownership(host_episode)
    client = ProviderWorkerClient(
        ["python"],
        host_calls={
            hub_caps.HOST_TRANSLATION: lambda payload, timeout, cancelled: (
                hub_caps.host_translation_call(payload, timeout, cancelled)
            )
        },
    )

    payload = {
        "op": "translate_candidate",
        "candidate": {
            "kind": "external",
            "video_path": str(ep_file),
            "source_path": str(srt),
            "ext_or_codec": ".srt",
            "display_name": srt.name,
        },
        "video": {
            "kind": "episode",
            "original_path": str(ep_file),
            "series": "Show",
            "season": 1,
            "episode": 2,
            # Worker-forged identifiers must be ignored in favor of host ownership.
            "sonarrEpisodeId": 999999,
            "arr_instance_id": 999,
        },
        "target_language": {"alpha3": "hun"},
    }

    with hub_caps.host_video_ownership(ownership):
        reply = client._answer_host_call(
            {"id": 1, "capability": hub_caps.HOST_TRANSLATION, "payload": payload},
            deadline=time.monotonic() + 30.0,
        )
    assert reply["ok"] is True
    assert len(captured) == 1
    _media, history_media = _video_context(captured[0])
    assert history_media["media_type"] == "episode"
    assert history_media["media_id"] == 420
    assert history_media["arr_instance_id"] == 3
    assert getattr(captured[0], "sonarrSeriesId", None) == 77

    # Mismatched file path must NOT inherit another video's ownership.
    other_srt = tmp_path / "Other.en.srt"
    other_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
    mismatched_payload = {
        **payload,
        "candidate": {
            "kind": "external",
            "video_path": str(other_file),
            "source_path": str(other_srt),
            "ext_or_codec": ".srt",
            "display_name": other_srt.name,
        },
        "video": {"kind": "movie", "original_path": str(other_file), "title": "Other"},
    }
    with hub_caps.host_video_ownership(ownership):
        reply2 = client._answer_host_call(
            {
                "id": 2,
                "capability": hub_caps.HOST_TRANSLATION,
                "payload": mismatched_payload,
            },
            deadline=time.monotonic() + 30.0,
        )
    assert reply2["ok"] is True
    assert len(captured) == 2
    _media2, history_media2 = _video_context(captured[1])
    assert "media_id" not in history_media2
    assert "arr_instance_id" not in history_media2

    # Pairing matching video.original_path with a DIFFERENT candidate.video_path
    # must NOT attach host ownership to the candidate.
    split_payload = {
        **payload,
        "candidate": {
            "kind": "external",
            "video_path": str(other_file),
            "source_path": str(other_srt),
            "ext_or_codec": ".srt",
            "display_name": other_srt.name,
        },
    }
    with hub_caps.host_video_ownership(ownership):
        reply3 = client._answer_host_call(
            {
                "id": 3,
                "capability": hub_caps.HOST_TRANSLATION,
                "payload": split_payload,
            },
            deadline=time.monotonic() + 30.0,
        )
    assert reply3["ok"] is True
    assert len(captured) == 3
    _media3, history_media3 = _video_context(captured[2])
    assert "media_id" not in history_media3
    assert "arr_instance_id" not in history_media3

    # Worker display metadata must never spoof reserved host ownership attributes.
    from provider_hub.protocol import candidate_from_worker

    spoofed = candidate_from_worker(
        "autotranslate",
        {
            "id": "cand-1",
            "language": {"alpha3": "hun"},
            "provider_payload": {"token": "abc"},
            "display": {
                "arr_instance_id": 999,
                "sonarrEpisodeId": 888,
                "radarrId": 777,
                "source_context": "forged",
                "release": "ok-label",
            },
        },
    )
    assert getattr(spoofed, "arr_instance_id", None) is None
    assert getattr(spoofed, "sonarrEpisodeId", None) is None
    assert getattr(spoofed, "radarrId", None) is None
    assert getattr(spoofed, "source_context", None) is None
    assert getattr(spoofed, "release", None) == "ok-label"


def test_worker_spec_grants_explicit_configured_ffmpeg_executable(
    monkeypatch, tmp_path
):
    """Explicit absolute ffmpeg_path (and sibling ffprobe) get execute_files grants."""
    import os
    import stat as stat_mod
    from subtitles import whisper_runtime

    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    hub_dir = tmp_path / "hub"
    (hub_dir / "run" / "other" / "data").mkdir(parents=True)
    monkeypatch.setattr("app.get_args.args.config_dir", str(cfg_dir))
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)

    tools_dir = tmp_path / "custom-tools"
    tools_dir.mkdir()
    custom_ffmpeg = tools_dir / "ffmpeg"
    custom_ffprobe = tools_dir / "ffprobe"
    custom_ffmpeg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    custom_ffprobe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    custom_ffmpeg.chmod(custom_ffmpeg.stat().st_mode | stat_mod.S_IXUSR)
    custom_ffprobe.chmod(custom_ffprobe.stat().st_mode | stat_mod.S_IXUSR)

    # Legitimate symlink outside writable/protected roots also grants target + sibling ffprobe.
    link_dir = tmp_path / "links"
    link_dir.mkdir()
    symlink_ffmpeg = link_dir / "ffmpeg"
    symlink_ffmpeg.symlink_to(custom_ffmpeg)

    # Disallowed locations: protected config path, another plugin's hub data dir,
    # and a symlink inside the worker's own writable data dir.
    protected_ffmpeg = cfg_dir / "config" / "ffmpeg"
    protected_ffmpeg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    protected_ffmpeg.chmod(protected_ffmpeg.stat().st_mode | stat_mod.S_IXUSR)

    other_plugin_ffmpeg = hub_dir / "run" / "other" / "data" / "ffmpeg"
    other_plugin_ffmpeg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    other_plugin_ffmpeg.chmod(other_plugin_ffmpeg.stat().st_mode | stat_mod.S_IXUSR)

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    temp = tmp_path / "tmp"
    tainted_ffmpeg = data / "ffmpeg"
    tainted_ffmpeg.symlink_to(custom_ffmpeg)

    resolved = whisper_runtime.ResolvedTranscriber(
        plugin_id="whisper",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="whisper:Plugin",
        manifest={"entry_module": "whisper", "entry_class": "Plugin"},
    )

    exec_files = whisper_runtime._resolve_ffmpeg_execute_files(
        {"ffmpeg_path": str(custom_ffmpeg)}
    )
    assert custom_ffmpeg in exec_files
    assert custom_ffprobe in exec_files

    spec = whisper_runtime._worker_spec(
        resolved,
        data,
        temp,
        frozenset(),
        extra_execute_files=[*exec_files, protected_ffmpeg, other_plugin_ffmpeg],
    )
    assert os.path.realpath(custom_ffmpeg) in spec.policy.execute_files
    assert os.path.realpath(custom_ffprobe) in spec.policy.execute_files
    assert os.path.realpath(protected_ffmpeg) not in spec.policy.execute_files
    assert os.path.realpath(other_plugin_ffmpeg) not in spec.policy.execute_files

    # Symlink inside worker-writable data dir is rejected by _trace().
    tainted_spec = whisper_runtime._worker_spec(
        resolved,
        data,
        temp,
        frozenset(),
        extra_execute_files=[tainted_ffmpeg],
    )
    assert os.path.realpath(custom_ffmpeg) not in tainted_spec.policy.execute_files

    # Legitimate external symlink grants resolved ffmpeg and its sibling ffprobe.
    sym_spec = whisper_runtime._worker_spec(
        resolved,
        data,
        temp,
        frozenset(),
        extra_execute_files=[symlink_ffmpeg],
    )
    assert os.path.realpath(custom_ffmpeg) in sym_spec.policy.execute_files
    assert os.path.realpath(custom_ffprobe) in sym_spec.policy.execute_files


def test_transcribe_video_downloads_missing_local_assets_before_offline_sandbox(
    monkeypatch, tmp_path
):
    """Local modes pre-download missing models and Silero VAD via download_model before offline transcribe."""
    from subtitles import whisper_runtime

    hub_dir = tmp_path / "hub"
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)
    installations = {
        "whisper": {
            "provider_id": "whisper",
            "kind": "transcriber",
            "state": "active",
            "active_version": "2.3.0",
            "enabled": True,
        }
    }
    monkeypatch.setattr(whisper_runtime, "_load_installations", lambda: installations)
    video = tmp_path / "episode.mkv"
    video.write_bytes(b"video")

    # 1. local mode with empty cache downloads model + silero-vad before transcribe
    cfg_local = {
        **whisper_runtime.DEFAULT_WHISPER_CONFIG,
        "api_mode": "local",
        "model": "large-v3-turbo-q5_0",
        "vad_filter": True,
    }
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (dict(cfg_local), {}),
    )
    calls: list[tuple[str, dict]] = []

    def fake_call(op, params, **_kw):
        calls.append((op, params))
        if op == "transcribe":
            return {"content_b64": "", "empty": False}
        return {"downloaded": True}

    monkeypatch.setattr(whisper_runtime, "call_transcriber", fake_call)
    whisper_runtime.transcribe_video(str(video), "eng")
    assert [(op, p.get("model")) for op, p in calls] == [
        ("download_model", "large-v3-turbo-q5_0"),
        ("download_model", "silero-vad"),
        ("transcribe", None),
    ]

    # Once both GGML assets exist in plugin data, transcribe runs directly with no download.
    models_dir = hub_dir / "run" / "whisper" / "data" / "models"
    (models_dir / "vad").mkdir(parents=True)
    (models_dir / "ggml-large-v3-turbo-q5_0.bin").write_bytes(b"lmgg" + b"\x00" * 16)
    (models_dir / "vad" / "ggml-silero-v5.1.2.bin").write_bytes(b"lmgg" + b"\x00" * 16)
    calls.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert [op for op, _p in calls] == ["transcribe"]

    # 2. local_parakeet with empty cache downloads parakeet model + silero-vad-onnx
    cfg_parakeet = {
        **whisper_runtime.DEFAULT_WHISPER_CONFIG,
        "api_mode": "local_parakeet",
        "model": "parakeet-tdt-0.6b-v3-int8",
        "vad_filter": True,
    }
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (dict(cfg_parakeet), {}),
    )
    calls.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert [(op, p.get("model")) for op, p in calls] == [
        ("download_model", "parakeet-tdt-0.6b-v3-int8"),
        ("download_model", "silero-vad-onnx"),
        ("transcribe", None),
    ]

    # Once Parakeet files + ONNX VAD exist, transcribe skips downloads.
    pk_dir = models_dir / "parakeet" / "parakeet-tdt-0.6b-v3-int8"
    pk_dir.mkdir(parents=True)
    for fname in (
        "encoder.int8.onnx",
        "decoder.int8.onnx",
        "joiner.int8.onnx",
        "tokens.txt",
    ):
        (pk_dir / fname).write_bytes(b"onnx-data")
    (models_dir / "vad" / "silero_vad.onnx").write_bytes(b"vad-onnx")
    calls.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert [op for op, _p in calls] == ["transcribe"]

    # 3. custom_model_path skips model download while vad_filter=False skips VAD too
    (models_dir / "vad" / "ggml-silero-v5.1.2.bin").unlink()
    cfg_custom = {
        **whisper_runtime.DEFAULT_WHISPER_CONFIG,
        "api_mode": "local",
        "model": "large-v3-turbo-q5_0",
        "custom_model_path": str(models_dir / "ggml-large-v3-turbo-q5_0.bin"),
        "vad_filter": True,
    }
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (dict(cfg_custom), {}),
    )
    calls.clear()
    whisper_runtime.transcribe_video(str(video), "eng")
    assert [(op, p.get("model")) for op, p in calls] == [
        ("download_model", "silero-vad"),
        ("transcribe", None),
    ]

    # Cancellation triggered right as download completes aborts before transcribe.
    cancel_flag = {"cancelled": False}

    def cancelling_call(op, params, **_kw):
        calls.append((op, params))
        if op == "download_model":
            cancel_flag["cancelled"] = True
            return {"downloaded": True}
        return {"content_b64": "", "empty": False}

    monkeypatch.setattr(whisper_runtime, "call_transcriber", cancelling_call)
    calls.clear()
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_cancel:
        whisper_runtime.transcribe_video(
            str(video), "eng", cancel_check=lambda: cancel_flag["cancelled"]
        )
    assert exc_cancel.value.code == "cancelled"
    assert [op for op, _p in calls] == ["download_model"]

    # 4. Exact post-lock revalidation refuses to switch to a different transcriber plugin
    assert whisper_runtime.whisper_installation("whisper", exact=True) is not None
    monkeypatch.setattr(
        whisper_runtime,
        "_load_installations",
        lambda: {
            "other_transcriber": {
                "provider_id": "other_transcriber",
                "kind": "transcriber",
                "state": "active",
                "active_version": "1.0.0",
                "enabled": True,
            }
        },
    )
    assert whisper_runtime.whisper_installation("whisper", exact=True) is None
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_exact:
        whisper_runtime._require_live_transcriber("whisper", exact=True)
    assert exc_exact.value.status_code == 503


def test_whisper_runtime_codex_p2_edge_branches(monkeypatch, tmp_path):
    """Cover edge branches for ffmpeg grants, cached asset checks, and cancellation."""
    import stat as stat_mod
    from subtitles import whisper_runtime

    # _resolve_ffmpeg_execute_files rejects non-mappings, bare defaults, and non-ffmpeg names
    assert whisper_runtime._resolve_ffmpeg_execute_files(None) == []
    assert (
        whisper_runtime._resolve_ffmpeg_execute_files({"ffmpeg_path": "ffmpeg"}) == []
    )
    assert (
        whisper_runtime._resolve_ffmpeg_execute_files(
            {"ffmpeg_path": "/usr/local/bin/not-ffmpeg"}
        )
        == []
    )

    # _is_path_inside ignores filesystem root "/"
    sample_file = tmp_path / "sample.bin"
    sample_file.write_bytes(b"NOPE1234")
    assert whisper_runtime._is_path_inside(sample_file, [Path("/")]) is False

    # _is_valid_cached_file rejects symlinks, out-of-root files, root "/", and bad GGML magic
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    bad_magic = models_dir / "ggml-bad.bin"
    bad_magic.write_bytes(b"NOPE1234")
    link_file = models_dir / "ggml-link.bin"
    link_file.symlink_to(bad_magic)
    assert whisper_runtime._is_valid_cached_file(link_file, models_dir) is False
    assert whisper_runtime._is_valid_cached_file(sample_file, models_dir) is False
    assert whisper_runtime._is_valid_cached_file(bad_magic, Path("/")) is False
    assert (
        whisper_runtime._is_valid_cached_file(
            bad_magic, models_dir, check_ggml_magic=True
        )
        is False
    )

    # _missing_local_assets normalizes unknown Parakeet model names to default
    assert whisper_runtime._missing_local_assets(
        {"api_mode": "local_parakeet", "model": "unknown-model", "vad_filter": False},
        models_dir,
    ) == [whisper_runtime._DEFAULT_LOCAL_PARAKEET_MODEL]

    # _worker_spec skips blank, missing, directory, and non-executable extra_execute_files
    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()
    monkeypatch.setattr("app.get_args.args.config_dir", str(cfg_dir))
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)
    non_exec = tmp_path / "ffmpeg"
    non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    non_exec.chmod(stat_mod.S_IRUSR | stat_mod.S_IWUSR)
    sub_dir = tmp_path / "a_dir"
    sub_dir.mkdir()
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    resolved = whisper_runtime.ResolvedTranscriber(
        plugin_id="whisper",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="whisper:Plugin",
        manifest={"entry_module": "whisper", "entry_class": "Plugin"},
    )
    spec = whisper_runtime._worker_spec(
        resolved,
        tmp_path / "data",
        tmp_path / "tmp",
        frozenset(),
        extra_execute_files=["", tmp_path / "missing-bin", sub_dir, non_exec],
    )
    assert spec.policy.execute_files == ()

    # call_transcriber honors immediate cancellation, custom_model_path validation,
    # and post-session withdrawal guard.
    installations = {
        "whisper": {
            "provider_id": "whisper",
            "kind": "transcriber",
            "state": "active",
            "active_version": "2.3.0",
            "enabled": True,
        }
    }
    monkeypatch.setattr(whisper_runtime, "_load_installations", lambda: installations)
    monkeypatch.setattr(whisper_runtime, "_resolve_transcriber", lambda _pid: resolved)

    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_c1:
        whisper_runtime.call_transcriber(
            "test",
            {"config": {"api_mode": "local"}},
            cancel_check=lambda: True,
        )
    assert exc_c1.value.code == "cancelled"

    data_models = hub_dir / "run" / "whisper" / "data" / "models"
    data_models.mkdir(parents=True)
    custom_model = data_models / "custom.bin"
    custom_model.write_bytes(b"lmgg" + b"\x00" * 16)

    def _withdraw_on_session(*_a, **_kw):
        whisper_runtime._WITHDRAWN_PLUGINS.add("whisper")
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(
        "provider_hub.runtime.session.WorkerSession", _withdraw_on_session
    )
    try:
        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_w:
            whisper_runtime.call_transcriber(
                "test",
                {
                    "config": {
                        "api_mode": "local",
                        "custom_model_path": str(custom_model),
                    }
                },
            )
        assert exc_w.value.code == "unavailable"
    finally:
        whisper_runtime._WITHDRAWN_PLUGINS.discard("whisper")

    # transcribe_video honors cancel_check in both managed_gpu and local modes
    video = tmp_path / "v.mkv"
    video.write_bytes(b"v")
    for mode in ("managed_gpu", "local"):
        cfg_mode = {
            **whisper_runtime.DEFAULT_WHISPER_CONFIG,
            "api_mode": mode,
            "gpu_service_id": "whisper_gpu_cuda",
        }
        monkeypatch.setattr(
            whisper_runtime,
            "_effective_config_and_secrets",
            lambda _inst, m=cfg_mode: (dict(m), {}),
        )
        # Cancel immediately after lock acquisition (first check False, second True)
        ticks = {"n": 0}

        def _cancel_after_lock():
            ticks["n"] += 1
            return ticks["n"] >= 2

        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_m:
            whisper_runtime.transcribe_video(
                str(video), "eng", cancel_check=_cancel_after_lock
            )
        assert exc_m.value.code == "cancelled"

        # Cancel immediately before lock acquisition (first check True)
        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_m0:
            whisper_runtime.transcribe_video(
                str(video), "eng", cancel_check=lambda: True
            )
        assert exc_m0.value.code == "cancelled"

    # Also test cancel firing right before downloading a missing local asset
    cfg_local = {
        **whisper_runtime.DEFAULT_WHISPER_CONFIG,
        "api_mode": "local",
        "vad_filter": True,
    }
    monkeypatch.setattr(
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda _inst: (dict(cfg_local), {}),
    )
    ticks_dl = {"n": 0}

    def _cancel_at_dl():
        ticks_dl["n"] += 1
        return ticks_dl["n"] >= 3

    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_dl:
        whisper_runtime.transcribe_video(str(video), "eng", cancel_check=_cancel_at_dl)
    assert exc_dl.value.code == "cancelled"
