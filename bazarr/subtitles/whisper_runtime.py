# coding=utf-8
"""The transcriber kind adapter over the universal plugin host.

The active transcriber is whichever installed plugin of the ``transcriber`` kind
is live (WhisperAI today, any other transcriber tomorrow). Its settings page,
encrypted settings, sandboxed worker calls, local assets and managed-service
lease all run in provider_hub.plugin_host from its manifest. What stays here is
the transcriber contract (transcribe a video), the automatic-fallback host
flags, and the compatibility layer the ``/api/whisper/*`` routes and older
WhisperAI installs rely on.
"""

from __future__ import annotations

import copy
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from provider_hub import plugin_host
from provider_hub import settings_schema as schema
from provider_hub.kinds import TRANSCRIBER, kind_of

logger = logging.getLogger(__name__)

WHISPER_PLUGIN_ID = "whisper"
LEGACY_WHISPER_PROVIDER_ID = "whisperai"
LEGACY_SETTINGS_FILENAME = "whisper_settings.json"
_LEGACY_DEFAULT_ENDPOINT = "http://127.0.0.1:9000"
_MEDIA_OPS = frozenset({"transcribe", "test", "detect_language"})
_HEAVY_OPS = frozenset({"transcribe", "download_model"})

WhisperRuntimeError = plugin_host.PluginHostError
ResolvedTranscriber = plugin_host.ResolvedWorker
_WITHDRAWN_PLUGINS = plugin_host._WITHDRAWN_PLUGINS

_MODE_OPTIONS = [
    {"value": "local", "label": "Built-in Local Whisper"},
    {"value": "local_parakeet", "label": "Built-in Parakeet TDT v3"},
    {"value": "managed_gpu", "label": "Managed GPU Container"},
    {"value": "whisper_asr", "label": "Whisper ASR Webservice"},
    {"value": "openai_compatible", "label": "OpenAI-compatible API"},
]
_LOCAL = ["local", "local_parakeet"]
_REMOTE = ["whisper_asr", "openai_compatible"]

# The settings page of a WhisperAI release older than the one that ships its own ``settings_page``.
# Used only when the installed manifest declares none; any manifest that declares one runs from it.
_LEGACY_SETTINGS_PAGE: dict[str, Any] = {
    "slug": "whisperai",
    "title": "WhisperAI",
    "description": "Automatic speech-to-text subtitle generation",
    "test_action": {"label": "Test Connection", "op": "test"},
    "service_capability": "whisper_gpu.v1",
    "service_field": "gpu_service_id",
    "service_mode_field": "api_mode",
    "service_mode_value": "managed_gpu",
    "origin_field": "endpoint",
    "sections": [
        {
            "id": "engine",
            "title": "Engine",
            "fields": [
                {
                    "key": "api_mode",
                    "type": "choice",
                    "label": "Engine Mode",
                    "default": "local",
                    "options": _MODE_OPTIONS,
                },
                {
                    "key": "gpu_service_id",
                    "type": "service_picker",
                    "label": "GPU Service",
                    "default": "",
                    "visible_when": {"api_mode": "managed_gpu"},
                },
                {
                    "key": "endpoint",
                    "type": "text",
                    "label": "Endpoint",
                    "default": "",
                    "url": True,
                    "required": True,
                    "visible_when": {"api_mode": _REMOTE},
                },
                {
                    "key": "api_key",
                    "type": "secret",
                    "label": "API Key",
                    "origin_bound_secret": True,
                    "visible_when": {"api_mode": _REMOTE},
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
                    "default": "large-v3-turbo-q5_0",
                    "free_text": True,
                    "options_op": "options",
                    "download_action": "download_model",
                    "delete_action": "delete_model",
                },
                {
                    "key": "custom_model_path",
                    "type": "text",
                    "label": "Custom Model Path",
                    "default": "",
                    "grant": "read_file",
                    "extensions": [".bin", ".gguf"],
                    "visible_when": {"api_mode": "local"},
                },
                {
                    "key": "threads",
                    "type": "integer",
                    "label": "Threads",
                    "default": 0,
                    "min": 0,
                    "max": 64,
                    "visible_when": {"api_mode": _LOCAL},
                },
                {
                    "key": "beam_size",
                    "type": "integer",
                    "label": "Beam Size",
                    "default": 5,
                    "min": 1,
                    "max": 10,
                },
                {
                    "key": "temperature",
                    "type": "number",
                    "label": "Temperature",
                    "default": 0.0,
                    "min": 0.0,
                    "max": 1.0,
                },
                {
                    "key": "initial_prompt",
                    "type": "textarea",
                    "label": "Initial Prompt",
                    "default": "",
                },
            ],
        },
        {
            "id": "audio",
            "title": "Audio",
            "fields": [
                {
                    "key": "audio_format",
                    "type": "choice",
                    "label": "Audio Format",
                    "default": "flac",
                    "options": [
                        {"value": v, "label": v.upper()}
                        for v in ("flac", "wav", "mp3", "ogg")
                    ],
                },
                {
                    "key": "vad_filter",
                    "type": "toggle",
                    "label": "VAD Filter (Silero)",
                    "default": True,
                },
                {
                    "key": "word_timestamps",
                    "type": "toggle",
                    "label": "Word Timestamps",
                    "default": False,
                },
                {
                    "key": "ffmpeg_path",
                    "type": "text",
                    "label": "FFmpeg Path",
                    "default": "ffmpeg",
                    "grant": "executable",
                    "executable_names": ["ffmpeg", "ffmpeg.exe"],
                    "companion_names": ["ffprobe", "ffprobe.exe"],
                },
            ],
        },
        {
            "id": "advanced",
            "title": "Advanced",
            "fields": [
                {
                    "key": "response_timeout_seconds",
                    "type": "integer",
                    "label": "Response Timeout (seconds)",
                    "default": 30,
                    "min": 1,
                    "max": 3600,
                },
                {
                    "key": "transcription_timeout_seconds",
                    "type": "integer",
                    "label": "Transcription Timeout (seconds)",
                    "default": 3600,
                    "min": 1,
                    "max": 86400,
                },
                {
                    "key": "pass_video_name",
                    "type": "toggle",
                    "label": "Pass Video Name",
                    "default": False,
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
        {"id": "delete_model", "op": "delete_model", "label": "Delete"},
    ],
    "local_assets": [
        {
            "when": {"api_mode": "local", "custom_model_path": ""},
            "model_field": "model",
            "file_template": "ggml-{model}.bin",
            "ggml_magic": True,
            "skip_prefix": "custom/",
        },
        {
            "when": {"api_mode": "local", "vad_filter": True},
            "asset_id": "silero-vad",
            "relative_path": "vad/ggml-silero-v5.1.2.bin",
            "ggml_magic": True,
        },
        {
            "when": {"api_mode": "local_parakeet"},
            "model_field": "model",
            "default_model": "parakeet-tdt-0.6b-v3-int8",
            "allowed_models": ["parakeet-tdt-0.6b-v3-int8"],
            "dir_template": "parakeet/{model}",
            "required_files": [
                "encoder.int8.onnx",
                "decoder.int8.onnx",
                "joiner.int8.onnx",
                "tokens.txt",
            ],
        },
        {
            "when": {"api_mode": "local_parakeet", "vad_filter": True},
            "asset_id": "silero-vad-onnx",
            "relative_path": "vad/silero_vad.onnx",
        },
    ],
}
_LEGACY_PAGE = schema.parse_settings_page(
    _LEGACY_SETTINGS_PAGE, plugin_id=WHISPER_PLUGIN_ID
)
DEFAULT_WHISPER_CONFIG: dict[str, Any] = _LEGACY_PAGE.defaults()

_HOST_FLAGS = (
    (
        "use_whisper_fallback",
        "Use WhisperAI as Fallback for Automated Searches",
        "When enabled, Bazarr+ falls back to transcription during automated missing-subtitle searches when no "
        "subtitle provider meets your minimum score. You can override this per series, episode, movie, or sports "
        "event, or trigger transcription on demand from any item page.",
        None,
    ),
    (
        "use_whisper_fallback_series",
        "Use WhisperAI as Fallback for Single Series Searches",
        "Also allow transcription fallback when running a search for a single series.",
        {"use_whisper_fallback": [True]},
    ),
)


# --------------------------------------------------------------------------- kind hooks


def legacy_settings_page(plugin_id: str) -> dict[str, Any] | None:
    """The settings page of a pre-``settings_page`` WhisperAI manifest; None for every other plugin."""
    return (
        copy.deepcopy(_LEGACY_SETTINGS_PAGE) if plugin_id == WHISPER_PLUGIN_ID else None
    )


def legacy_settings_filename(plugin_id: str) -> str | None:
    """The store WhisperAI used before per-plugin settings files, read once and migrated."""
    return LEGACY_SETTINGS_FILENAME if plugin_id == WHISPER_PLUGIN_ID else None


def host_flags() -> dict[str, Any]:
    from app.config import settings

    general = getattr(settings, "general", None)
    flags = []
    for key, label, description, visible_when in _HOST_FLAGS:
        flag: dict[str, Any] = {
            "key": key,
            "label": label,
            "description": description,
            "value": bool(getattr(general, key, False)),
        }
        if visible_when:
            flag["visible_when"] = visible_when
        flags.append(flag)
    return {"title": "Automatic Fallback", "flags": flags}


def save_host_flags(values: Mapping[str, bool]) -> None:
    from app.config import settings, write_config

    changed = False
    for key, _label, _description, _visible in _HOST_FLAGS:
        if key in values:
            setattr(settings.general, key, bool(values[key]))
            changed = True
    if changed:
        write_config()


# --------------------------------------------------------------------------- active transcriber


def _transcriber_rows() -> list[dict[str, Any]]:
    rows = plugin_host.load_installations()
    return [
        rows[pid]
        for pid in sorted(rows)
        if isinstance(rows[pid], dict)
        and kind_of(rows[pid]) == TRANSCRIBER
        and rows[pid].get("state") != "removed"
    ]


def whisper_installation(
    plugin_id: str | None = None, *, exact: bool = False
) -> dict[str, Any] | None:
    """The installed transcriber row: ``plugin_id`` when given, else the live one, else any installed one."""
    rows = _transcriber_rows()
    if plugin_id:
        for row in rows:
            if row.get("provider_id") == plugin_id:
                return row
        if exact:
            return None
    live = [row for row in rows if plugin_host.is_live(row)]
    return (live or rows or [None])[0]


def active_transcriber_id() -> str | None:
    row = whisper_installation()
    return str(row.get("provider_id")) if row else None


def _settings_plugin_id() -> str:
    return active_transcriber_id() or WHISPER_PLUGIN_ID


def _context() -> plugin_host.PluginContext:
    return plugin_host.context(
        _settings_plugin_id(), kind=TRANSCRIBER, require_installed=False
    )


def _service_only_rows() -> list[dict[str, Any]]:
    """Installed service plugins that serve the active page's managed capability (a GPU container alone)."""
    try:
        capability = _context().page.service_capability
    except plugin_host.PluginHostError:
        capability = None
    if not capability:
        return []
    rows = plugin_host.load_installations()
    found = []
    for pid in sorted(rows):
        row = rows[pid]
        manifest = row.get("manifest") if isinstance(row, dict) else None
        provides = manifest.get("provides") if isinstance(manifest, dict) else None
        if (
            row.get("state") != "removed"
            and isinstance(provides, list)
            and capability in provides
        ):
            found.append(row)
    return found


def whisper_plugin_installed() -> bool:
    """True when a transcriber, or a managed service the transcriber page can lease, is installed."""
    return active_transcriber_id() is not None or bool(_service_only_rows())


def whisper_availability() -> dict[str, Any]:
    """Structured availability of the active transcriber (legacy ``/api/whisper`` shape)."""
    pid = active_transcriber_id()
    if pid is None:
        services = _service_only_rows()
        return {
            "installed": bool(services),
            "transcriber_plugin_installed": False,
            "active": False,
            "enabled": bool(services),
            "configured": False,
            "available": False,
            "plugin_id": WHISPER_PLUGIN_ID,
            "version": None,
            "reason": (
                "A transcriber plugin is required to run transcription (including managed GPU mode). "
                "Install WhisperAI from Plugin Hub."
                if services
                else "WhisperAI plugin is not installed. Install it from Plugin Hub."
            ),
        }
    try:
        result = plugin_host.plugin_availability(_context())
    except plugin_host.PluginHostError:
        row = whisper_installation(pid, exact=True) or {}
        live = plugin_host.is_live(row)
        result = {
            "plugin_id": pid,
            "version": row.get("active_version") or row.get("staged_version"),
            "installed": True,
            "enabled": bool(row.get("enabled", True)),
            "active": live,
            "configured": live,
            "available": live,
            "reason": "" if live else "The transcriber plugin is not active.",
        }
    keys = (
        "installed",
        "active",
        "enabled",
        "configured",
        "available",
        "plugin_id",
        "version",
        "reason",
    )
    return {
        **{key: result.get(key) for key in keys},
        "transcriber_plugin_installed": True,
    }


# --------------------------------------------------------------------------- legacy /api/whisper surface


def _legacy_draft(
    ctx: plugin_host.PluginContext, payload: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Translate a ``/api/whisper`` body (flat or under ``config``, ``api_key``, ``clear_api_key``) to a draft."""
    payload = payload if isinstance(payload, Mapping) else {}
    raw_config = payload.get("config")
    config = raw_config if isinstance(raw_config, Mapping) else payload
    secrets: dict[str, Any] = {}
    clear: list[str] = []
    for key in ctx.page.secret_keys:
        if payload.get(f"clear_{key}") is True or config.get(f"clear_{key}") is True:
            clear.append(key)
            continue
        value = payload.get(key, config.get(key))
        if isinstance(value, str) and value.strip():
            secrets[key] = value
    flags = {key: payload[key] for key, *_ in _HOST_FLAGS if key in payload}
    return {
        "config": {k: v for k, v in config.items() if k not in ctx.page.secret_keys},
        "secrets": secrets,
        "clear_secrets": clear,
        "host_flags": flags,
    }


def _legacy_services(status: Mapping[str, Any] | None) -> dict[str, Any]:
    status = status or {}
    result = {
        "managed_containers_available": bool(
            status.get("managed_containers_available")
        ),
        "managed_containers_reason": str(status.get("managed_containers_reason") or ""),
        "gpu_services": list(status.get("services") or []),
    }
    if status.get("selected") is not None:
        result["selected"] = status["selected"]
    return result


def get_whisper_settings() -> dict[str, Any]:
    """Redacted settings, fallback switches and plugin status, in the legacy shape."""
    data = plugin_host.get_plugin_settings(
        _settings_plugin_id(), kind=TRANSCRIBER, require_installed=False
    )
    flags = {flag["key"]: flag["value"] for flag in (host_flags().get("flags") or [])}
    secrets_configured = data.get("secrets_configured") or {}
    return {
        **whisper_availability(),
        **_legacy_services(data.get("linked_services")),
        "config": data["config"],
        "api_key_configured": bool(
            secrets_configured.get("api_key") or any(secrets_configured.values())
        ),
        "use_whisper_fallback": bool(flags.get("use_whisper_fallback")),
        "use_whisper_fallback_series": bool(flags.get("use_whisper_fallback_series")),
    }


def save_whisper_settings(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not whisper_plugin_installed():
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=404
        )
    ctx = _context()
    plugin_host.save_plugin_settings(
        ctx.plugin_id,
        _legacy_draft(ctx, payload),
        kind=TRANSCRIBER,
        require_installed=False,
    )
    return get_whisper_settings()


def test_whisper_connection(draft: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ctx = _context()
    return plugin_host.test_plugin(ctx.plugin_id, _legacy_draft(ctx, draft))


def list_whisper_models(draft: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    ctx = _context()
    field = next(
        (
            key
            for key, spec in ctx.page.fields.items()
            if spec.type == "model_picker" and spec.options_op
        ),
        "model",
    )
    return plugin_host.list_plugin_options(
        ctx.plugin_id, field, _legacy_draft(ctx, draft)
    )


def _model_action(
    op: str, model: str, draft: Mapping[str, Any] | None
) -> dict[str, Any]:
    model_name = str(model or "").strip()
    if not model_name:
        raise ValueError("model is required")
    ctx = _context()
    config, _ = plugin_host.merge_draft(ctx, _legacy_draft(ctx, draft))
    if ctx.page.service_selected(config):
        raise ValueError(
            "Local model management is not available in managed service mode."
        )
    if isinstance(draft, Mapping) and str(draft.get("custom_model_name") or "").strip():
        config["custom_model_name"] = str(draft["custom_model_name"]).strip()
    network = op == "download_model"
    timeout = (
        max(600, int(config.get("transcription_timeout_seconds") or 3600))
        if network
        else 30.0
    )
    result = call_transcriber(
        op,
        plugin_host.method_params(ctx, op, {"model": model_name}, config),
        secrets=None,
        endpoint_hint=(
            model_name if network and model_name.startswith("https://") else None
        ),
        timeout=timeout,
        plugin_id=ctx.plugin_id,
    )
    if isinstance(result, dict):
        return result
    done = "downloaded" if network else "deleted"
    return {"model": model_name, done: True}


def download_whisper_model(
    model: str, draft: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    return _model_action("download_model", model, draft)


def delete_whisper_model(
    model: str, draft: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    return _model_action("delete_model", model, draft)


def whisper_gpu_services_status(include_image_inspect: bool = False) -> dict[str, Any]:
    try:
        ctx = _context()
        config, _ = plugin_host.effective_config(ctx)
        status = plugin_host.linked_services(
            ctx, config, include_image_inspect=include_image_inspect
        )
    except plugin_host.PluginHostError:
        status = None
    return _legacy_services(status)


def get_whisper_gpu_status(service_id: str | None = None) -> dict[str, Any]:
    try:
        ctx = _context()
        config, _ = plugin_host.effective_config(ctx)
        status = plugin_host.linked_services(
            ctx,
            config,
            include_image_inspect=True,
            selected_id=str(service_id or "").strip().lower() or None,
        )
    except plugin_host.PluginHostError:
        status = None
    return _legacy_services(status)


def prepare_whisper_gpu_service(service_id: str | None = None) -> dict[str, Any]:
    ctx = _context()
    config, _ = plugin_host.effective_config(ctx)
    status = plugin_host._service_action(
        ctx,
        "prepare_service",
        {"service_id": service_id or "", "config": config},
    )
    return _legacy_services(status)


def migrate_legacy_whisper_settings(plugin_id: str = WHISPER_PLUGIN_ID) -> bool:
    """Move WhisperAI settings from the old Subtitle Hub provider or config.yaml, once."""
    from app.config import settings, write_config
    from provider_hub import state as hub_state

    if plugin_id != WHISPER_PLUGIN_ID:
        return False
    installations = hub_state.load_state().get("installations") or {}
    target = installations.get(plugin_id)
    if not isinstance(target, dict) or kind_of(target) != TRANSCRIBER:
        return False
    try:
        ctx = plugin_host.context(plugin_id, installations=installations)
    except plugin_host.PluginHostError:
        return False
    if not ctx.page.origin_field:
        return False
    existing = plugin_host.load_stored(ctx)
    if (
        existing.get("api_mode")
        or str(existing.get(ctx.page.origin_field) or "").strip()
    ):
        return False

    migrated: dict[str, Any] = {}
    legacy_row = installations.get(LEGACY_WHISPER_PROVIDER_ID)
    legacy_cfg = legacy_row.get("config") if isinstance(legacy_row, dict) else None
    if isinstance(legacy_cfg, dict):
        for key in ("endpoint", "ffmpeg_path"):
            if str(legacy_cfg.get(key) or "").strip():
                migrated[key] = str(legacy_cfg[key]).strip()
        for key in ("response_timeout_seconds", "transcription_timeout_seconds"):
            if legacy_cfg.get(key):
                migrated[key] = legacy_cfg[key]
        if "pass_video_name" in legacy_cfg:
            migrated["pass_video_name"] = legacy_cfg["pass_video_name"]

    enabled = list(getattr(settings.general, "enabled_providers", None) or [])
    section = getattr(settings, "whisperai", None)
    if not migrated.get("endpoint") and section is not None:
        endpoint = str(getattr(section, "endpoint", "") or "").strip()
        # Only migrate config.yaml when whisperai was enabled or its endpoint was customized.
        customized = bool(endpoint and endpoint.rstrip("/") != _LEGACY_DEFAULT_ENDPOINT)
        if endpoint and (LEGACY_WHISPER_PROVIDER_ID in enabled or customized):
            migrated["endpoint"] = endpoint
            if getattr(section, "response", None):
                migrated["response_timeout_seconds"] = max(
                    1, min(int(section.response), 3600)
                )
            if getattr(section, "timeout", None):
                migrated["transcription_timeout_seconds"] = max(
                    1, min(int(section.timeout), 86400)
                )
            migrated["pass_video_name"] = schema.coerce_bool(
                getattr(section, "pass_video_name", False)
            )
    if not migrated.get("endpoint"):
        return False
    migrated.setdefault("api_mode", "whisper_asr")
    sanitized = schema.sanitize_config_patch(ctx.page, migrated)
    with plugin_host._SETTINGS_LOCK:
        plugin_host.write_stored(plugin_id, {**existing, **sanitized})

    if LEGACY_WHISPER_PROVIDER_ID in enabled:
        settings.general.enabled_providers = [
            p for p in enabled if p != LEGACY_WHISPER_PROVIDER_ID
        ]
        try:
            write_config()
        except Exception:
            logger.debug(
                "Could not persist enabled_providers cleanup during whisper migration"
            )
    logger.info(
        "Migrated legacy WhisperAI settings into the store of plugin %s", plugin_id
    )
    return True


# --------------------------------------------------------------------------- transcriber contract


def call_transcriber(
    op: str,
    params: dict[str, Any],
    *,
    secrets: Mapping[str, str] | None = None,
    endpoint_hint: str | None = None,
    timeout: float = 60.0,
    include_media: bool = False,
    video_path: str | os.PathLike[str] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    plugin_id: str | None = None,
    _skip_op_lock: bool = False,
) -> Any:
    """Run one operation against the active (or named) transcriber worker."""
    del include_media
    pid = plugin_id or active_transcriber_id()
    if pid is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    return plugin_host.call_plugin(
        pid,
        op,
        params,
        secrets=secrets,
        endpoint_hint=endpoint_hint,
        timeout=timeout,
        video_path=video_path,
        on_progress=on_progress,
        cancel_check=cancel_check,
        heavy=op in _HEAVY_OPS,
        network=op == "download_model",
        apply_grants=op in _MEDIA_OPS,
        skip_op_lock=_skip_op_lock,
    )


def transcribe_video(
    video_path: str,
    target_language: str,
    *,
    audio_languages: list[str] | None = None,
    task: str | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Transcribe a media file through the active transcriber plugin."""
    pid = active_transcriber_id()
    if pid is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    ctx = plugin_host.context(pid)
    config, secrets = plugin_host.effective_config(ctx)
    timeout = max(30, int(config.get("transcription_timeout_seconds") or 3600))

    def build(cfg: dict[str, Any]) -> dict[str, Any]:
        request: dict[str, Any] = {
            "video_path": str(video_path),
            "language": str(target_language),
            "audio_languages": list(audio_languages or []),
            "config": cfg,
        }
        if task in {"transcribe", "translate"}:
            request["task"] = task
        return {"request": request}

    return plugin_host.execute(
        pid,
        "transcribe",
        build,
        config=config,
        secrets=secrets,
        timeout=timeout + 30,
        video_path=video_path,
        on_progress=on_progress,
        cancel_check=cancel_check,
    )


def smoke_test_transcriber(
    validated,
    bundle_path: Path,
    python_path: Path,
    *,
    timeout: float | None = None,
    data_dir: Path | None = None,
) -> None:
    """Start the staged transcriber once and verify the handshake and ``describe()``."""
    plugin_host.smoke_test_worker(
        validated,
        bundle_path,
        python_path,
        kind=TRANSCRIBER,
        timeout=timeout,
        data_dir=data_dir,
    )


def plugin_changed(plugin_id: str) -> None:
    plugin_host.plugin_changed(plugin_id)


def plugin_activated(plugin_id: str) -> None:
    plugin_host.plugin_activated(plugin_id)


def plugin_detached(
    plugin_id: str, grace: float | None = None
) -> list[threading.Thread]:
    del grace
    return plugin_host.plugin_detached(plugin_id)
