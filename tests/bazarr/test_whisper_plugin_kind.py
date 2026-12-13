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


def test_managed_gpu_mode_standalone_direct_lease_and_async_pull(monkeypatch):
    assert whisper_runtime._sanitize_config_patch(
        {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"}
    ) == {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"}
    with pytest.raises(ValueError):
        whisper_runtime._sanitize_config_patch({"gpu_service_id": "unknown_gpu"})

    friendly = whisper_runtime._friendly_gpu_error(
        RuntimeError(
            'could not select device driver "nvidia" with capabilities: [[gpu]]'
        ),
        "whisper_gpu_cuda",
    )
    assert "NVIDIA Container Toolkit" in friendly
    assert "Vulkan" in friendly

    cuda_row = {
        "provider_id": "whisper_gpu_cuda",
        "kind": "service",
        "state": "active",
        "active_version": "0.9.0",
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
        whisper_runtime,
        "_effective_config_and_secrets",
        lambda inst: (whisper_runtime._default_config_for_installation(inst), {}),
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
                    "image_present": False,
                    "prepare": whisper_runtime._default_prepare_entry(
                        "whisper_gpu_cuda", False
                    ),
                    "version": "0.9.0",
                }
            ],
        },
    )
    assert whisper_runtime.whisper_plugin_installed() is True
    avail = whisper_runtime.whisper_availability()
    assert avail["available"] is True
    assert avail["transcriber_plugin_installed"] is False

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

    closed: list[bool] = []

    class _FakeLease:
        service_id = "whisper_gpu_cuda"

        def url(self):
            return "http://172.30.0.2:8080/l/secret-token/v1"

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
    monkeypatch.setattr(
        whisper_runtime,
        "_direct_gpu_fetch_models",
        lambda url, timeout: [
            {
                "value": "Systran/faster-whisper-large-v3",
                "label": "Systran/faster-whisper-large-v3",
            }
        ],
    )
    monkeypatch.setattr(
        whisper_runtime, "_direct_probe_ffmpeg", lambda _p: "ffmpeg version 7.1"
    )
    ok_res = whisper_runtime.test_whisper_connection(
        {"config": {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"}}
    )
    assert ok_res["ok"] is True
    assert ok_res["pending"] is False
    assert ok_res["api_mode"] == "managed_gpu"
    assert ok_res["models_count"] == 1
    assert closed == [True]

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


def test_direct_gpu_transcribe_forwards_vad_filter(monkeypatch, tmp_path):
    """Managed GPU transcription must forward vad_filter ('true'/'false') to Speaches."""
    video = tmp_path / "sample.mkv"
    video.write_bytes(b"fake-video")
    captured_bodies: list[bytes] = []

    class _FakeLease:
        service_id = "whisper_gpu_cuda"

        def url(self):
            return "http://127.0.0.1:41234/v1"

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def read(self, n=-1):
            del n
            return b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"

    class _FakeOpener:
        def open(self, req, timeout=None):
            del timeout
            data = req.data
            captured_bodies.append(
                data if isinstance(data, (bytes, bytearray)) else b"".join(data)
            )
            return _FakeResp()

    monkeypatch.setattr(
        whisper_runtime,
        "_direct_extract_audio",
        lambda *_a, **_kw: ("audio.flac", "audio/flac", b"fLaC"),
    )
    monkeypatch.setattr(
        whisper_runtime, "_open_managed_gpu_lease", lambda _cfg: _FakeLease()
    )
    monkeypatch.setattr(whisper_runtime, "_direct_http_opener", lambda: _FakeOpener())

    whisper_runtime._direct_gpu_transcribe(
        str(video),
        "en",
        audio_languages=["en"],
        task="transcribe",
        config={"api_mode": "managed_gpu", "vad_filter": True},
        timeout=60,
    )
    whisper_runtime._direct_gpu_transcribe(
        str(video),
        "en",
        audio_languages=["en"],
        task="transcribe",
        config={"api_mode": "managed_gpu", "vad_filter": False},
        timeout=60,
    )

    assert len(captured_bodies) == 2
    assert b'name="vad_filter"\r\n\r\ntrue\r\n' in captured_bodies[0]
    assert b'name="vad_filter"\r\n\r\nfalse\r\n' in captured_bodies[1]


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

    # Availability fallback when whisper transcriber is disabled but GPU service is live+ready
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
    avail = whisper_runtime.whisper_availability()
    assert avail["available"] is True
    assert avail["plugin_id"] == "whisper_gpu_cuda"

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


def test_gpu_model_defaults_auto_install_on_404_and_vulkan_params(
    monkeypatch, tmp_path
):
    import io
    import urllib.error

    assert (
        whisper_runtime._default_gpu_model("whisper_gpu_cuda")
        == "deepdml/faster-whisper-large-v3-turbo-ct2"
    )
    assert (
        whisper_runtime._default_gpu_model("whisper_gpu_vulkan")
        == "handy-computer/whisper-large-v3-turbo-gguf"
    )

    video = tmp_path / "clip.mkv"
    video.write_bytes(b"fake")
    requests_seen: list[tuple[str, str, bytes]] = []
    progress_msgs: list[str] = []

    class _FakeLease:
        def __init__(self, sid):
            self.service_id = sid

        def url(self):
            return "http://127.0.0.1:41234/v1"

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    class _FakeResp:
        def __init__(self, payload: bytes):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def read(self, n=-1):
            return self._payload if n < 0 else self._payload[:n]

    attempt_count = {"transcribe": 0}

    class _AutoInstallOpener:
        def open(self, req, timeout=None):
            del timeout
            raw = (
                req.data
                if isinstance(req.data, (bytes, bytearray))
                else b"".join(req.data)
            )
            requests_seen.append((req.get_method(), req.full_url, bytes(raw)))
            if req.full_url.endswith("/audio/transcriptions"):
                attempt_count["transcribe"] += 1
                if attempt_count["transcribe"] == 1:
                    raise urllib.error.HTTPError(
                        req.full_url,
                        404,
                        "Not Found",
                        hdrs=None,  # type: ignore[arg-type]
                        fp=io.BytesIO(
                            b'{"detail":"Model is not installed locally. You can download the model using POST /v1/models"}'
                        ),
                    )
                return _FakeResp(b"1\n00:00:00,000 --> 00:00:02,000\nAuto installed\n")
            if "/models/" in req.full_url:
                return _FakeResp(b'{"status":"downloaded"}')
            raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(
        whisper_runtime,
        "_direct_extract_audio",
        lambda *_a, **_kw: ("audio.flac", "audio/flac", b"fLaC"),
    )
    monkeypatch.setattr(
        whisper_runtime,
        "_open_managed_gpu_lease",
        lambda _cfg: _FakeLease("whisper_gpu_cuda"),
    )
    monkeypatch.setattr(
        whisper_runtime, "_direct_http_opener", lambda: _AutoInstallOpener()
    )

    res = whisper_runtime._direct_gpu_transcribe(
        str(video),
        "eng",
        audio_languages=["English"],
        task=None,
        config={"api_mode": "managed_gpu"},
        timeout=120,
        on_progress=lambda p: progress_msgs.append(str(p.get("message") or "")),
    )
    assert res["model"] == "deepdml/faster-whisper-large-v3-turbo-ct2"
    assert res["task"] == "transcribe"
    assert res["input_language"] == "en"
    assert attempt_count["transcribe"] == 2
    assert any(
        m == "POST"
        and url.endswith("/v1/models/deepdml/faster-whisper-large-v3-turbo-ct2")
        for m, url, _ in requests_seen
    )
    assert any(
        "Downloading GPU model (deepdml/faster-whisper-large-v3-turbo-ct2)..." in msg
        for msg in progress_msgs
    )

    # Vulkan: omits vad_filter and sets without_timestamps=false for faster-whisper models
    vk_bodies: list[bytes] = []

    class _VulkanOpener:
        def open(self, req, timeout=None):
            del timeout
            raw = (
                req.data
                if isinstance(req.data, (bytes, bytearray))
                else b"".join(req.data)
            )
            vk_bodies.append(bytes(raw))
            return _FakeResp(b"1\n00:00:00,000 --> 00:00:01,000\nVulkan ok\n")

    monkeypatch.setattr(
        whisper_runtime,
        "_open_managed_gpu_lease",
        lambda _cfg: _FakeLease("whisper_gpu_vulkan"),
    )
    monkeypatch.setattr(whisper_runtime, "_direct_http_opener", lambda: _VulkanOpener())
    whisper_runtime._direct_gpu_transcribe(
        str(video),
        "hun",
        audio_languages=["Hungarian"],
        task="transcribe",
        config={
            "api_mode": "managed_gpu",
            "model": "Systran/faster-whisper-large-v3",
            "vad_filter": True,
        },
        timeout=120,
    )
    assert len(vk_bodies) == 1
    assert b'name="vad_filter"' not in vk_bodies[0]
    assert b'name="without_timestamps"\r\n\r\nfalse\r\n' in vk_bodies[0]
    assert b'name="language"\r\n\r\nhu\r\n' in vk_bodies[0]


def test_resolve_safe_ffmpeg_rejects_arbitrary_binaries(tmp_path):
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_sh:
        whisper_runtime._resolve_safe_ffmpeg("/bin/sh")
    assert exc_sh.value.code == "invalid_config"
    assert exc_sh.value.status_code == 400

    # Symlink named ffmpeg pointing to a non-ffmpeg binary must be rejected
    fake_sh = tmp_path / "sh"
    fake_sh.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_sh.chmod(0o755)
    bad_link = tmp_path / "ffmpeg"
    bad_link.symlink_to(fake_sh)
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_link:
        whisper_runtime._resolve_safe_ffmpeg(str(bad_link))
    assert exc_link.value.status_code == 400

    # Relative path rejected in both sanitizer and resolver
    with pytest.raises(ValueError):
        whisper_runtime._sanitize_config_patch({"ffmpeg_path": "./ffmpeg"})
    with pytest.raises(ValueError):
        whisper_runtime._sanitize_config_patch({"ffmpeg_path": "/bin/sh"})

    # Regular executable named ffmpeg is accepted
    real_dir = tmp_path / "bin"
    real_dir.mkdir()
    good_ff = real_dir / "ffmpeg"
    good_ff.write_text("#!/bin/sh\necho ffmpeg version 7.1\n", encoding="utf-8")
    good_ff.chmod(0o755)
    assert whisper_runtime._resolve_safe_ffmpeg(str(good_ff)) == str(good_ff)


def test_normalize_whisper_language_and_turbo_parakeet_translate_guard(tmp_path):
    expected = {
        "eng": "en",
        "hun": "hu",
        "fra": "fr",
        "deu": "de",
        "fre": "fr",
        "ger": "de",
        "dut": "nl",
        "cze": "cs",
        "chi": "zh",
        "rum": "ro",
        "slo": "sk",
        "gre": "el",
        "alb": "sq",
        "arm": "hy",
        "baq": "eu",
        "bur": "my",
        "geo": "ka",
        "ice": "is",
        "mac": "mk",
        "mao": "mi",
        "may": "ms",
        "per": "fa",
        "tib": "bo",
        "wel": "cy",
        "pob": "pt",
        "pb": "pt",
        "zht": "zh",
        "zhe": "zh",
        "zt": "zh",
        "spl": "es",
        "mx": "es",
        "ea": "es",
        "nb": "no",
        "English": "en",
        "Hungarian": "hu",
        "Brazilian Portuguese": "pt",
        "en-US": "en",
    }
    for raw, code in expected.items():
        assert whisper_runtime._normalize_whisper_language(raw) == code, raw

    video = tmp_path / "movie.mkv"
    video.write_bytes(b"video")

    # Turbo translate must be rejected with HTTP 400 invalid_config
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_turbo:
        whisper_runtime._direct_gpu_transcribe(
            str(video),
            "eng",
            audio_languages=["Japanese"],
            task=None,
            config={
                "api_mode": "managed_gpu",
                "model": "deepdml/faster-whisper-large-v3-turbo-ct2",
            },
            timeout=60,
        )
    assert exc_turbo.value.code == "invalid_config"
    assert exc_turbo.value.status_code == 400

    # Parakeet translate must also be rejected with HTTP 400 invalid_config
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_para:
        whisper_runtime._direct_gpu_transcribe(
            str(video),
            "en",
            audio_languages=["fr"],
            task="translate",
            config={
                "api_mode": "managed_gpu",
                "model": "handy-computer/parakeet-tdt-0.6b-v3-gguf",
            },
            timeout=60,
        )
    assert exc_para.value.code == "invalid_config"
    assert exc_para.value.status_code == 400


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


def test_streaming_multipart_opus_fallback_cancel_and_srt_validation(
    monkeypatch, tmp_path
):
    import http.server
    import threading
    import urllib.request

    # 1. Real localhost HTTP server streaming multipart body from disk
    audio_file = tmp_path / "audio.flac"
    audio_file.write_bytes(b"fLaC" + b"A" * (128 * 1024))
    received_bytes: list[bytes] = []
    received_length: list[int] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            received_length.append(length)
            received_bytes.append(self.rfile.read(length))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"1\n00:00:00,000 --> 00:00:01,000\nStreamed ok\n")

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        body = whisper_runtime._StreamingMultipartBody(
            {"model": "test-model", "response_format": "srt"},
            file_field="file",
            filename="audio.flac",
            mime_type="audio/flac",
            file_source=audio_file,
        )
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/audio/transcriptions",
            data=body,  # type: ignore[arg-type]
            headers={
                "Content-Type": body.content_type,
                "Content-Length": str(len(body)),
            },
            method="POST",
        )
        with whisper_runtime._direct_http_opener().open(req, timeout=10) as resp:
            out = whisper_runtime._read_bounded_response(resp)
        assert b"-->" in out
        assert received_length == [len(body)]
        assert b"fLaC" + b"A" * 1024 in received_bytes[0]
    finally:
        server.shutdown()
        server.server_close()

    # 2. SRT validation rejects JSON/HTML HTTP 200 bodies
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_json:
        whisper_runtime._validate_srt_response(b'{"error":"bad gateway"}')
    assert exc_json.value.status_code == 502

    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_html:
        whisper_runtime._validate_srt_response(b"<html><body>502</body></html>")
    assert exc_html.value.status_code == 502

    # Empty response is allowed (no speech detected)
    whisper_runtime._validate_srt_response(b"")
    whisper_runtime._validate_srt_response(b"   \n")

    # 3. _direct_select_audio_stream chooses matching language stream
    fake_probe_out = json.dumps(
        {
            "streams": [
                {
                    "index": 1,
                    "tags": {"language": "jpn"},
                    "disposition": {"default": 1},
                },
                {
                    "index": 2,
                    "tags": {"language": "fre"},
                    "disposition": {"default": 0},
                },
            ]
        }
    )
    monkeypatch.setattr(
        whisper_runtime, "_resolve_safe_ffprobe", lambda _ff: "/usr/bin/ffprobe"
    )
    monkeypatch.setattr(
        whisper_runtime.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0, stdout=fake_probe_out, stderr=""
        ),
    )
    assert (
        whisper_runtime._direct_select_audio_stream(
            "/media/demo.mkv", "/usr/bin/ffmpeg", preferred_languages=["fr"]
        )
        == 2
    )

    # 4. _direct_extract_audio re-extracts as OGG Opus when output exceeds limit
    extracted_cmds: list[list[str]] = []

    class _FakePopen:
        def __init__(self, cmd, **_kw):
            extracted_cmds.append(list(cmd))
            out_path = Path(cmd[-1])
            if out_path.suffix == ".flac":
                out_path.write_bytes(b"X" * 2048)
            else:
                out_path.write_bytes(b"OggS" + b"Y" * 128)
            self.returncode = 0

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            del timeout
            return self.returncode

    monkeypatch.setattr(whisper_runtime, "_MAX_DIRECT_AUDIO_BYTES", 1024)
    monkeypatch.setattr(
        whisper_runtime, "_resolve_safe_ffmpeg", lambda _p: "/usr/bin/ffmpeg"
    )
    monkeypatch.setattr(
        whisper_runtime, "_direct_select_audio_stream", lambda *_a, **_kw: 2
    )
    monkeypatch.setattr(whisper_runtime.subprocess, "Popen", _FakePopen)

    work_dir = tmp_path / "extract_work"
    fname, mime, out_path = whisper_runtime._direct_extract_audio(
        str(tmp_path / "v.mkv"),
        "ffmpeg",
        audio_format="flac",
        timeout_seconds=60,
        work_dir=work_dir,
    )
    assert fname == "audio.ogg"
    assert mime == "audio/ogg"
    assert out_path.is_file()
    assert len(extracted_cmds) == 2
    assert "-map" in extracted_cmds[0] and "0:2" in extracted_cmds[0]
    assert "libopus" in extracted_cmds[1]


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

    # 6. _direct_gpu_test calls _direct_probe_ffmpeg only ONCE on pending branch
    probe_calls: list[str] = []
    monkeypatch.setattr(
        whisper_runtime,
        "_direct_probe_ffmpeg",
        lambda p: probe_calls.append(p) or "ffmpeg version 7.1",
    )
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
    pending = whisper_runtime._direct_gpu_test(
        {"gpu_service_id": "whisper_gpu_cuda", "ffmpeg_path": "ffmpeg"}, 30
    )
    assert pending["pending"] is True
    assert len(probe_calls) == 1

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

    # 4. Audio stream picker ranks preferred language ahead of default disposition
    monkeypatch.setattr(whisper_runtime, "_resolve_safe_ffprobe", lambda _p: "ffprobe")
    monkeypatch.setattr(
        whisper_runtime.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "index": 0,
                            "tags": {"language": "eng"},
                            "disposition": {"default": 1},
                        },
                        {
                            "index": 1,
                            "tags": {"language": "fra"},
                            "disposition": {"default": 0},
                        },
                    ]
                }
            ),
        ),
    )
    assert (
        whisper_runtime._direct_select_audio_stream(
            str(video), "ffmpeg", preferred_languages=["fr", "en"]
        )
        == 1
    )

    # 5. Direct GPU transcribe rejects non-English target absent from audio tracks
    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_lang:
        whisper_runtime._direct_gpu_transcribe(
            str(video),
            "fra",
            audio_languages=["eng"],
            task=None,
            config={
                "api_mode": "managed_gpu",
                "model": "Systran/faster-whisper-large-v3",
            },
            timeout=60,
        )
    assert exc_lang.value.code == "unsupported_language"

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


def test_direct_gpu_cancel_tears_down_in_flight_socket_before_headers(
    monkeypatch, tmp_path
):
    """Cancelling while the GPU server is still transcribing (pre-headers) must abort the TCP socket."""
    import http.server
    import select
    import threading
    import time

    request_arrived = threading.Event()
    client_disconnected = threading.Event()
    release_server = threading.Event()

    class _SlowGpuHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            del format, args

        def do_POST(self):
            content_length = int(self.headers.get("Content-Length") or "0")
            if content_length:
                self.rfile.read(content_length)
            request_arrived.set()
            # Block before sending headers (mimics Speaches/transcribe.cpp mid-transcription),
            # watching for peer FIN/RST on the socket.
            deadline = time.monotonic() + 10.0
            while not release_server.is_set() and time.monotonic() < deadline:
                readable, _, _ = select.select([self.connection], [], [], 0.05)
                if readable:
                    try:
                        peek = self.connection.recv(1)
                    except OSError:
                        peek = b""
                    if peek == b"":
                        client_disconnected.set()
                        return
            if not client_disconnected.is_set():
                self.send_response(200)
                self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowGpuHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        video = tmp_path / "clip.mkv"
        video.write_bytes(b"00")
        cancelled = threading.Event()

        class _LoopbackLease:
            service_id = "whisper_gpu_cuda"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def url(self):
                return f"http://127.0.0.1:{port}/v1"

        monkeypatch.setattr(
            whisper_runtime,
            "_direct_extract_audio",
            lambda *_a, **_kw: ("audio.flac", "audio/flac", b"fLaC"),
        )
        monkeypatch.setattr(
            whisper_runtime, "_open_managed_gpu_lease", lambda _cfg: _LoopbackLease()
        )

        def _trigger_cancel() -> None:
            if request_arrived.wait(5.0):
                cancelled.set()

        canceller = threading.Thread(target=_trigger_cancel, daemon=True)
        canceller.start()

        started = time.monotonic()
        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_info:
            whisper_runtime._direct_gpu_transcribe(
                str(video),
                "eng",
                audio_languages=["eng"],
                task="transcribe",
                config={
                    "api_mode": "managed_gpu",
                    "model": "Systran/faster-whisper-large-v3",
                },
                timeout=30,
                cancel_check=cancelled.is_set,
            )
        elapsed = time.monotonic() - started
        assert exc_info.value.code == "cancelled"
        assert exc_info.value.status_code == 499
        assert elapsed < 5.0
        assert client_disconnected.wait(2.0), (
            "Server did not observe socket teardown after cancellation"
        )
    finally:
        release_server.set()
        server.shutdown()
        server.server_close()


def test_direct_gpu_auto_model_download_is_cancellable(tmp_path, monkeypatch):
    import io
    import urllib.error

    from subtitles import whisper_runtime

    video = tmp_path / "movie.mkv"
    video.write_bytes(b"vid")
    cancellable_urls: list[str] = []

    class _FakeLease:
        service_id = "whisper_gpu_cuda"

        def url(self):
            return "http://127.0.0.1:9999/v1"

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def _fake_cancellable(req, **_kw):
        cancellable_urls.append(req.full_url)
        if req.full_url.endswith("/audio/transcriptions"):
            raise urllib.error.HTTPError(
                req.full_url,
                404,
                "Not Found",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(
                    b'{"detail":"Model is not installed locally. You can download the model using POST /v1/models"}'
                ),
            )
        if "/models/" in req.full_url:
            raise whisper_runtime.WhisperRuntimeError(
                "WhisperAI transcription cancelled.",
                code="cancelled",
                status_code=499,
            )
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(
        whisper_runtime,
        "_direct_extract_audio",
        lambda *_a, **_kw: ("audio.flac", "audio/flac", b"fLaC"),
    )
    monkeypatch.setattr(
        whisper_runtime,
        "_open_managed_gpu_lease",
        lambda _cfg: _FakeLease(),
    )
    monkeypatch.setattr(
        whisper_runtime,
        "_open_cancellable_request",
        _fake_cancellable,
    )
    monkeypatch.setattr(
        whisper_runtime,
        "_direct_http_opener",
        lambda: (_ for _ in ()).throw(
            AssertionError("model download bypassed _open_cancellable_request")
        ),
    )

    with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_info:
        whisper_runtime._direct_gpu_transcribe(
            str(video),
            "eng",
            audio_languages=["eng"],
            task="transcribe",
            config={"api_mode": "managed_gpu"},
            timeout=60,
            cancel_check=lambda: False,
        )

    assert exc_info.value.code == "cancelled"
    assert exc_info.value.status_code == 499
    assert any("/models/" in url for url in cancellable_urls)


def test_open_cancellable_request_cancels_promptly_when_body_stalls():
    import http.server
    import threading
    import time
    import urllib.request

    from subtitles import whisper_runtime

    headers_sent = threading.Event()
    release_server = threading.Event()

    class _StalledBodyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "1024")
            self.end_headers()
            self.wfile.write(b"partial")
            self.wfile.flush()
            headers_sent.set()
            release_server.wait(5.0)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StalledBodyHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cancel_flag = threading.Event()

    def _trigger_cancel():
        headers_sent.wait(2.0)
        time.sleep(0.05)
        cancel_flag.set()

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()
    started = time.monotonic()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/audio/transcriptions",
            data=b"hello",
            method="POST",
        )
        with pytest.raises(whisper_runtime.WhisperRuntimeError) as exc_info:
            whisper_runtime._open_cancellable_request(
                req,
                req_timeout=5.0,
                service_id="whisper_gpu_cuda",
                cancel_check=cancel_flag.is_set,
                remaining_seconds=lambda: 5.0,
            )
        elapsed = time.monotonic() - started
        assert exc_info.value.code == "cancelled"
        assert elapsed < 1.5, (
            f"stalled body cancellation waited for socket timeout ({elapsed:.2f}s)"
        )
    finally:
        release_server.set()
        server.shutdown()
        server.server_close()
