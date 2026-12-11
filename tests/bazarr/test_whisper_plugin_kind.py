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
    monkeypatch,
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
    updates = []
    written = []

    monkeypatch.setattr("provider_hub.state.load_state", lambda: state_doc)
    monkeypatch.setattr(
        "provider_hub.service.update_provider",
        lambda pid, enabled=None, config=None: updates.append((pid, config)),
    )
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
    assert updates == [
        (
            "whisper",
            {
                "endpoint": "http://subgen.lan:9000",
                "response_timeout_seconds": 12,
                "transcription_timeout_seconds": 1800,
                "pass_video_name": True,
                "api_mode": "whisper_asr",
            },
        )
    ]
    assert fake_settings.general.enabled_providers == ["subdl"]
    assert written == [True]


def test_fresh_install_does_not_falsely_migrate_default_endpoint(monkeypatch):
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
    updates = []
    monkeypatch.setattr("provider_hub.state.load_state", lambda: state_doc)
    monkeypatch.setattr(
        "provider_hub.service.update_provider",
        lambda pid, enabled=None, config=None: updates.append((pid, config)),
    )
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
    assert updates == []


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
