# coding=utf-8
"""Runtime, configuration, and supervised worker pool for the WhisperAI Plugin Hub plugin."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from provider_hub.kinds import TRANSCRIBER, kind_of

logger = logging.getLogger(__name__)

WHISPER_PLUGIN_ID = "whisper"
LEGACY_WHISPER_PROVIDER_ID = "whisperai"

WRAPPED_KEY = "__bazarr_sdk_value__"
IN_DATA_KEY = "__bazarr_sdk_json_in_data__"

_DEFAULT_PORT_OF = {"http": 80, "https": 443}
DEFAULT_PORTS = frozenset({80, 443})
_PLUGIN_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_.-]{0,63}\Z")
_ENTRY_PART_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_CLASS_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

DEFAULT_WHISPER_CONFIG: dict[str, Any] = {
    "api_mode": "local",
    "endpoint": "",
    "gpu_service_id": "",
    "model": "large-v3-turbo-q5_0",
    "custom_model_path": "",
    "threads": 0,
    "beam_size": 5,
    "audio_format": "flac",
    "vad_filter": True,
    "word_timestamps": False,
    "temperature": 0.0,
    "initial_prompt": "",
    "ffmpeg_path": "ffmpeg",
    "response_timeout_seconds": 30,
    "transcription_timeout_seconds": 3600,
    "pass_video_name": False,
}

_GPU_SERVICE_META: tuple[tuple[str, str, str], ...] = (
    ("whisper_gpu_cuda", "Whisper GPU (NVIDIA CUDA)", "whisper_gpu_cuda.v1"),
    (
        "whisper_gpu_vulkan",
        "Whisper GPU (AMD / Intel Vulkan)",
        "whisper_gpu_vulkan.v1",
    ),
)
_GPU_SERVICE_CAPABILITY = {pid: cap for pid, _name, cap in _GPU_SERVICE_META}
_WHISPER_GPU_ANY_CAPABILITY = "whisper_gpu.v1"

_LEGACY_DEFAULT_ENDPOINT = "http://127.0.0.1:9000"

NON_SECRET_CONFIG_KEYS = frozenset(DEFAULT_WHISPER_CONFIG)
ALL_CONFIG_KEYS = NON_SECRET_CONFIG_KEYS | frozenset({"api_key"})

_POOL_LOCK = threading.Lock()
_ACTIVE_SESSIONS: dict[str, Any] = {}
_WITHDRAWN_PLUGINS: set[str] = set()


class WhisperRuntimeError(RuntimeError):
    """Raised when a WhisperAI transcriber worker call fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "internal",
        status_code: int = 502,
        field_errors: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.field_errors = dict(field_errors or {})


@dataclass(frozen=True)
class ResolvedTranscriber:
    plugin_id: str
    interpreter: Path
    bundle: Path
    entry: str
    manifest: Mapping[str, Any]
    data_key: str | None = None


def _sdk_root() -> Path:
    return Path(__file__).resolve().parents[1] / "provider_hub" / "sdk_dist"


def _ports_of(origins: Iterable[str]) -> frozenset[int]:
    ports: set[int] = set()
    for origin in origins:
        try:
            parts = urlsplit(str(origin))
            scheme = parts.scheme.lower()
            port = parts.port or _DEFAULT_PORT_OF.get(scheme)
        except ValueError:
            continue
        if (
            scheme in _DEFAULT_PORT_OF
            and parts.hostname
            and port
            and 1 <= port <= 65535
        ):
            ports.add(port)
    return frozenset(ports)


def _load_installations() -> dict[str, Any]:
    try:
        from provider_hub import state as hub_state

        raw = hub_state.load_state()
        installations = raw.get("installations")
        return installations if isinstance(installations, dict) else {}
    except Exception:
        return {}


def whisper_installation(plugin_id: str = WHISPER_PLUGIN_ID) -> dict[str, Any] | None:
    """Return the installed transcriber plugin row (preferring ``whisper``)."""
    installations = _load_installations()
    direct = installations.get(plugin_id)
    if (
        isinstance(direct, dict)
        and kind_of(direct) == TRANSCRIBER
        and direct.get("state") != "removed"
    ):
        return direct
    for candidate_id in sorted(installations):
        row = installations[candidate_id]
        if (
            isinstance(row, dict)
            and kind_of(row) == TRANSCRIBER
            and row.get("state") != "removed"
        ):
            return row
    return None


def whisper_plugin_installed() -> bool:
    """True when a WhisperAI transcriber plugin is installed (not removed)."""
    return whisper_installation() is not None


def _effective_config_and_secrets(
    installation: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    from provider_hub import service as hub_service
    from provider_hub import state as hub_state

    raw_state = hub_state.load_state()
    effective, _ = hub_service._effective_installation_config(installation, raw_state)
    merged = dict(DEFAULT_WHISPER_CONFIG)
    secrets: dict[str, str] = {}
    for key, value in (effective or {}).items():
        if key == "api_key":
            if isinstance(value, str) and value.strip():
                secrets["api_key"] = value.strip()
        elif key in NON_SECRET_CONFIG_KEYS and value is not None:
            merged[key] = value
    return merged, secrets


def _api_key_configured(installation: dict[str, Any]) -> bool:
    raw_cfg = installation.get("config")
    if not isinstance(raw_cfg, dict):
        return False
    raw_val = raw_cfg.get("api_key")
    if isinstance(raw_val, str) and raw_val.strip():
        return True
    try:
        _, secrets = _effective_config_and_secrets(installation)
        return bool(secrets.get("api_key"))
    except Exception:
        return False


def whisper_gpu_services_status() -> dict[str, Any]:
    """Return install/runtime state for managed GPU container service plugins."""
    installations = _load_installations()
    try:
        from provider_hub import leases as hub_leases
        from provider_hub.runtime import oci as hub_oci

        host_check = hub_oci.offer_status()
        containers_available = bool(host_check.available)
        containers_reason = str(host_check.reason or "")
    except Exception:
        hub_leases = None
        containers_available = False
        containers_reason = "Managed containers are unavailable on this host."

    services: list[dict[str, Any]] = []
    for service_id, display_name, capability in _GPU_SERVICE_META:
        row = installations.get(service_id)
        installed = isinstance(row, dict) and row.get("state") != "removed"
        enabled = bool(row.get("enabled", True)) if isinstance(row, dict) else False
        active = bool(
            installed
            and isinstance(row, dict)
            and row.get("active_version")
            and row.get("state") == "active"
            and not row.get("revoked")
            and not row.get("blocked")
        )
        version = (
            row.get("active_version") or row.get("staged_version")
            if isinstance(row, dict)
            else None
        )
        registered = bool(
            hub_leases is not None
            and active
            and enabled
            and hub_leases.managed_service_for(capability, installations=installations)
            is not None
        )
        services.append(
            {
                "id": service_id,
                "name": display_name,
                "capability": capability,
                "installed": installed,
                "enabled": enabled,
                "active": active,
                "ready": registered,
                "version": version,
            }
        )
    return {
        "managed_containers_available": containers_available,
        "managed_containers_reason": containers_reason,
        "gpu_services": services,
    }


def _open_managed_gpu_lease(config: Mapping[str, Any]):
    from provider_hub import leases as hub_leases

    preferred = str(config.get("gpu_service_id") or "").strip().lower()
    if preferred and preferred not in _GPU_SERVICE_CAPABILITY:
        raise WhisperRuntimeError(
            f"Unknown GPU service plugin: {preferred}",
            code="invalid_config",
            status_code=400,
        )
    capability = (
        _GPU_SERVICE_CAPABILITY[preferred] if preferred else _WHISPER_GPU_ANY_CAPABILITY
    )
    lease = hub_leases.open_managed(capability, owner=WHISPER_PLUGIN_ID)
    if lease is not None:
        return lease

    status = whisper_gpu_services_status()
    if not status["managed_containers_available"]:
        reason = (
            status["managed_containers_reason"]
            or "Enable BAZARR_MANAGED_CONTAINERS=true with Docker access to run managed GPU containers."
        )
        raise WhisperRuntimeError(
            f"Managed GPU containers are not available on this host: {reason}",
            code="unavailable",
            status_code=503,
        )
    if preferred:
        raise WhisperRuntimeError(
            f"GPU service plugin '{preferred}' is not installed or active. Install and enable it in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    raise WhisperRuntimeError(
        "No managed GPU Whisper service plugin is installed. Install 'Whisper GPU (NVIDIA CUDA)' or "
        "'Whisper GPU (AMD / Intel Vulkan)' in Plugin Hub.",
        code="unavailable",
        status_code=503,
    )


def whisper_availability() -> dict[str, Any]:
    """Return structured availability state for the WhisperAI Plugin Hub plugin."""
    installation = whisper_installation()
    if installation is None:
        return {
            "installed": False,
            "active": False,
            "enabled": False,
            "configured": False,
            "available": False,
            "plugin_id": WHISPER_PLUGIN_ID,
            "version": None,
            "reason": "WhisperAI plugin is not installed. Install it from Plugin Hub.",
        }
    plugin_id = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)
    version = installation.get("active_version") or installation.get("staged_version")
    enabled = bool(installation.get("enabled", True))
    active = bool(
        installation.get("active_version")
        and installation.get("state") == "active"
        and not installation.get("revoked")
        and not installation.get("blocked")
    )
    if not enabled:
        return {
            "installed": True,
            "active": active,
            "enabled": False,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": "WhisperAI plugin is disabled in Plugin Hub.",
        }
    if not active or plugin_id in _WITHDRAWN_PLUGINS:
        return {
            "installed": True,
            "active": False,
            "enabled": True,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": "WhisperAI plugin is not active.",
        }
    try:
        config, _ = _effective_config_and_secrets(installation)
    except Exception:
        config = dict(DEFAULT_WHISPER_CONFIG)
    api_mode = str(config.get("api_mode") or "local").strip().lower()
    endpoint = str(config.get("endpoint") or "").strip()
    if api_mode == "managed_gpu":
        gpu_status = whisper_gpu_services_status()
        preferred = str(config.get("gpu_service_id") or "").strip().lower()
        matching = [
            svc
            for svc in gpu_status["gpu_services"]
            if (not preferred or svc["id"] == preferred)
            and svc["installed"]
            and svc["enabled"]
            and svc["active"]
        ]
        if not matching:
            return {
                "installed": True,
                "active": True,
                "enabled": True,
                "configured": False,
                "available": False,
                "plugin_id": plugin_id,
                "version": version,
                "reason": "Install and enable a Whisper GPU container service plugin in Plugin Hub.",
            }
    elif api_mode not in {"local", "local_parakeet"} and not endpoint:
        return {
            "installed": True,
            "active": True,
            "enabled": True,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": "WhisperAI external endpoint is not configured.",
        }
    return {
        "installed": True,
        "active": True,
        "enabled": True,
        "configured": True,
        "available": True,
        "plugin_id": plugin_id,
        "version": version,
        "reason": "",
    }


def get_whisper_settings() -> dict[str, Any]:
    """Return redacted WhisperAI settings, fallback switches, and plugin status."""
    from app.config import settings

    availability = whisper_availability()
    installation = whisper_installation()
    config = dict(DEFAULT_WHISPER_CONFIG)
    api_key_set = False
    if installation is not None:
        try:
            eff, secrets = _effective_config_and_secrets(installation)
            config.update(eff)
            api_key_set = bool(secrets.get("api_key"))
        except Exception:
            api_key_set = _api_key_configured(installation)

    general = getattr(settings, "general", None)
    gpu_status = whisper_gpu_services_status()
    return {
        **availability,
        **gpu_status,
        "config": config,
        "api_key_configured": api_key_set,
        "use_whisper_fallback": bool(getattr(general, "use_whisper_fallback", False)),
        "use_whisper_fallback_series": bool(
            getattr(general, "use_whisper_fallback_series", False)
        ),
    }


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _sanitize_config_patch(raw: Mapping[str, Any]) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if "api_mode" in raw:
        mode = str(raw["api_mode"] or "local").strip().lower()
        if mode not in {
            "local",
            "local_parakeet",
            "managed_gpu",
            "whisper_asr",
            "openai_compatible",
        }:
            raise ValueError(
                "api_mode must be local, local_parakeet, managed_gpu, whisper_asr, or openai_compatible"
            )
        patch["api_mode"] = mode
    if "gpu_service_id" in raw:
        gpu_id = str(raw["gpu_service_id"] or "").strip().lower()
        if gpu_id and gpu_id not in _GPU_SERVICE_CAPABILITY:
            raise ValueError(
                "gpu_service_id must be empty, whisper_gpu_cuda, or whisper_gpu_vulkan"
            )
        patch["gpu_service_id"] = gpu_id
    if "endpoint" in raw:
        endpoint = str(raw["endpoint"] or "").strip()
        if endpoint:
            parsed = urlsplit(endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("endpoint must be a valid http:// or https:// URL")
        patch["endpoint"] = endpoint
    if "model" in raw:
        patch["model"] = str(raw["model"] or "").strip()
    if "custom_model_path" in raw:
        cpath = str(raw["custom_model_path"] or "").strip()
        if "\x00" in cpath:
            raise ValueError("custom_model_path contains invalid characters")
        patch["custom_model_path"] = cpath
    if "threads" in raw:
        val = int(raw["threads"]) if raw["threads"] not in (None, "") else 0
        if val < 0 or val > 64:
            raise ValueError("threads must be between 0 and 64")
        patch["threads"] = val
    if "beam_size" in raw:
        val = int(raw["beam_size"]) if raw["beam_size"] not in (None, "") else 5
        if val < 1 or val > 10:
            raise ValueError("beam_size must be between 1 and 10")
        patch["beam_size"] = val
    if "audio_format" in raw:
        fmt = str(raw["audio_format"] or "flac").strip().lower()
        if fmt not in {"flac", "wav", "mp3", "ogg"}:
            raise ValueError("audio_format must be flac, wav, mp3, or ogg")
        patch["audio_format"] = fmt
    if "vad_filter" in raw:
        patch["vad_filter"] = _coerce_bool(raw["vad_filter"])
    if "word_timestamps" in raw:
        patch["word_timestamps"] = _coerce_bool(raw["word_timestamps"])
    if "temperature" in raw:
        val = raw["temperature"]
        if val in (None, ""):
            patch["temperature"] = 0.0
        else:
            temp = float(val)
            if temp < 0.0 or temp > 1.0:
                raise ValueError("temperature must be between 0.0 and 1.0")
            patch["temperature"] = temp
    if "initial_prompt" in raw:
        patch["initial_prompt"] = str(raw["initial_prompt"] or "").strip()
    if "ffmpeg_path" in raw:
        patch["ffmpeg_path"] = str(raw["ffmpeg_path"] or "ffmpeg").strip() or "ffmpeg"
    if "response_timeout_seconds" in raw:
        val = int(raw["response_timeout_seconds"])
        if val < 1 or val > 3600:
            raise ValueError("response_timeout_seconds must be between 1 and 3600")
        patch["response_timeout_seconds"] = val
    if "transcription_timeout_seconds" in raw:
        val = int(raw["transcription_timeout_seconds"])
        if val < 1 or val > 86400:
            raise ValueError(
                "transcription_timeout_seconds must be between 1 and 86400"
            )
        patch["transcription_timeout_seconds"] = val
    if "pass_video_name" in raw:
        patch["pass_video_name"] = _coerce_bool(raw["pass_video_name"])
    if raw.get("clear_api_key") is True:
        patch["api_key"] = ""
    elif "api_key" in raw and raw["api_key"] is not None:
        api_key = str(raw["api_key"]).strip()
        if api_key:
            patch["api_key"] = api_key
    return patch


def save_whisper_settings(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Persist WhisperAI plugin config (encrypting secrets) and global fallback switches."""
    from app.config import settings, write_config
    from provider_hub import service as hub_service

    installation = whisper_installation()
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=404
        )
    plugin_id = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)

    raw_config = payload.get("config")
    config_input: Mapping[str, Any] = (
        raw_config if isinstance(raw_config, Mapping) else payload
    )
    patch = _sanitize_config_patch(config_input)
    if payload.get("clear_api_key") is True:
        patch["api_key"] = ""
    elif "api_key" in payload and payload["api_key"] is not None:
        key_val = str(payload["api_key"]).strip()
        if key_val:
            patch["api_key"] = key_val

    if patch:
        hub_service.update_provider(plugin_id, config=patch)

    fallback_changed = False
    if "use_whisper_fallback" in payload:
        settings.general.use_whisper_fallback = _coerce_bool(
            payload["use_whisper_fallback"]
        )
        fallback_changed = True
    if "use_whisper_fallback_series" in payload:
        settings.general.use_whisper_fallback_series = _coerce_bool(
            payload["use_whisper_fallback_series"]
        )
        fallback_changed = True
    if fallback_changed:
        write_config()

    plugin_changed(plugin_id)
    return get_whisper_settings()


def migrate_legacy_whisper_settings(plugin_id: str = WHISPER_PLUGIN_ID) -> bool:
    """Idempotently migrate legacy Subtitle Hub or config.yaml WhisperAI settings."""
    from app.config import settings, write_config
    from provider_hub import service as hub_service
    from provider_hub import state as hub_state

    raw_state = hub_state.load_state()
    installations = raw_state.get("installations") or {}
    target = installations.get(plugin_id)
    if not isinstance(target, dict) or kind_of(target) != TRANSCRIBER:
        return False

    raw_existing = target.get("config")
    existing_cfg = raw_existing if isinstance(raw_existing, dict) else {}
    if existing_cfg.get("api_mode") or str(existing_cfg.get("endpoint") or "").strip():
        return False

    migrated: dict[str, Any] = {}
    legacy_row = installations.get(LEGACY_WHISPER_PROVIDER_ID)
    legacy_cfg = legacy_row.get("config") if isinstance(legacy_row, dict) else None
    if isinstance(legacy_cfg, dict):
        lcfg = legacy_cfg
        if str(lcfg.get("endpoint") or "").strip():
            migrated["endpoint"] = str(lcfg["endpoint"]).strip()
        if str(lcfg.get("ffmpeg_path") or "").strip():
            migrated["ffmpeg_path"] = str(lcfg["ffmpeg_path"]).strip()
        if lcfg.get("response_timeout_seconds"):
            migrated["response_timeout_seconds"] = int(lcfg["response_timeout_seconds"])
        if lcfg.get("transcription_timeout_seconds"):
            migrated["transcription_timeout_seconds"] = int(
                lcfg["transcription_timeout_seconds"]
            )
        if "pass_video_name" in lcfg:
            migrated["pass_video_name"] = _coerce_bool(lcfg["pass_video_name"])

    enabled = list(getattr(settings.general, "enabled_providers", None) or [])
    if not migrated.get("endpoint"):
        legacy_section = getattr(settings, "whisperai", None)
        if legacy_section is not None:
            endpoint = str(getattr(legacy_section, "endpoint", "") or "").strip()
            # Only migrate config.yaml whisperai settings when the user actually
            # enabled whisperai or customized the endpoint away from the built-in default.
            customized = bool(
                endpoint and endpoint.rstrip("/") != _LEGACY_DEFAULT_ENDPOINT
            )
            if endpoint and (LEGACY_WHISPER_PROVIDER_ID in enabled or customized):
                migrated["endpoint"] = endpoint
                resp = getattr(legacy_section, "response", None)
                if resp:
                    migrated["response_timeout_seconds"] = max(1, min(int(resp), 3600))
                timeout = getattr(legacy_section, "timeout", None)
                if timeout:
                    migrated["transcription_timeout_seconds"] = max(
                        1, min(int(timeout), 86400)
                    )
                migrated["pass_video_name"] = _coerce_bool(
                    getattr(legacy_section, "pass_video_name", False)
                )

    if not migrated.get("endpoint"):
        return False

    migrated.setdefault("api_mode", "whisper_asr")
    hub_service.update_provider(plugin_id, config=migrated)

    # Remove whisperai from Subtitle Hub waterfall enabled_providers so it does not run twice.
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
        "Migrated legacy WhisperAI settings into Plugin Hub plugin %s", plugin_id
    )
    return True


def _resolve_transcriber(plugin_id: str) -> ResolvedTranscriber | None:
    from provider_hub.seed import resolve_paths
    from provider_hub.state import provider_hub_dir

    if not isinstance(plugin_id, str) or not _PLUGIN_ID_RE.match(plugin_id):
        return None
    installation = whisper_installation(plugin_id)
    if installation is None:
        return None
    bundle = installation.get("active_path")
    python = installation.get("python_path")
    manifest = installation.get("manifest")
    if not bundle or not python or not isinstance(manifest, dict):
        return None
    module, name = manifest.get("entry_module"), manifest.get("entry_class")
    if (
        not isinstance(module, str)
        or not isinstance(name, str)
        or not _ENTRY_PART_RE.match(module)
        or not _CLASS_NAME_RE.match(name)
    ):
        return None
    paths = resolve_paths(provider_hub_dir(), manifest, bundle, python)
    if paths is None:
        return None
    bundle_path, python_path = paths
    data_key = installation.get("active_data_key")
    return ResolvedTranscriber(
        plugin_id=plugin_id,
        interpreter=python_path,
        bundle=bundle_path,
        entry=f"{module}:{name}",
        manifest=manifest,
        data_key=data_key if isinstance(data_key, str) and data_key else None,
    )


def _reserved_ports() -> set[int]:
    try:
        from provider_hub.provider_roots import own_ports

        return set(own_ports())
    except Exception:
        return set()


def _worker_spec(
    resolved: ResolvedTranscriber,
    data: Path,
    temp: Path,
    ports: frozenset[int],
    *,
    include_media: bool = False,
    extra_read_paths: Iterable[str | os.PathLike[str]] = (),
):
    from app.get_args import args
    from provider_hub.provider_roots import (
        backup_folders,
        binary_folders,
        media_root_folders,
        program_folders,
    )
    from provider_hub.runtime.environment import worker_environment
    from provider_hub.sandbox import capabilities
    from provider_hub.sandbox.policy import (
        PROVIDER_EXTRA_READ_PATHS,
        PROVIDER_LIMITS,
        RuntimeSpec,
        SandboxPolicy,
        provider_tree_grants,
    )

    for folder in (data, temp):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    sdk_root = _sdk_root()
    config_dir = Path(args.config_dir)
    backups = backup_folders()
    shields = [config_dir, *backups]
    managed_binaries = config_dir / "managed" / "bin"

    extra_ro: list[Any] = [resolved.bundle, sdk_root, *PROVIDER_EXTRA_READ_PATHS]
    custom_grants = [p for p in extra_read_paths if str(p).strip()]
    if include_media:
        extra_ro.append(managed_binaries)
        extra_ro.extend(
            provider_tree_grants(
                [
                    *program_folders(),
                    *binary_folders(),
                    *media_root_folders(),
                    *custom_grants,
                ],
                shields,
            )
        )
    else:
        extra_ro.append(managed_binaries)
        extra_ro.extend(
            provider_tree_grants(
                [*program_folders(), *binary_folders(), *custom_grants], shields
            )
        )

    policy = SandboxPolicy.for_interpreter(
        resolved.interpreter,
        read_only=extra_ro,
        read_write=[data, temp],
        connect_ports=ports,
        reserved_ports=_reserved_ports(),
        protected_paths=[config_dir / "config", config_dir / "db", *backups],
    )
    env = worker_environment(
        TRANSCRIBER,
        home=data,
        tmpdir=temp,
        path_prepend=[resolved.interpreter.parent],
        extra={
            "BAZARR_PLUGIN_DATA_DIR": os.fspath(data),
            "BAZARR_PLUGIN_TEMP_DIR": os.fspath(temp),
        },
    )
    env["PATH"] = os.environ.get("PATH") or env["PATH"]
    return RuntimeSpec(
        interpreter=os.fspath(resolved.interpreter),
        args=(
            "-I",
            "-B",
            os.fspath(sdk_root / "bazarr_plugin_sdk" / "_bootstrap.py"),
            "--entry",
            resolved.entry,
            "--path",
            os.fspath(resolved.bundle),
        ),
        cwd=os.fspath(resolved.bundle),
        env=env,
        policy=policy,
        limits=PROVIDER_LIMITS,
        seccomp=False,
        block_mptcp=True,
        require_capabilities=capabilities.supported(),
    )


def _unpack_result(result) -> Any:
    raw = result.result
    if isinstance(raw, dict) and raw.get(IN_DATA_KEY) is True:
        raw = json.loads((result.data or b"").decode("utf-8"))
    if isinstance(raw, dict) and WRAPPED_KEY in raw:
        return raw[WRAPPED_KEY]
    return raw


def _translate_worker_error(exc: Exception) -> WhisperRuntimeError:
    from provider_hub.runtime.errors import (
        RequestCancelled,
        RequestFailed,
        RequestTimeout,
    )

    if isinstance(exc, WhisperRuntimeError):
        return exc
    if isinstance(exc, RequestCancelled):
        return WhisperRuntimeError(
            str(exc) or "WhisperAI request cancelled.",
            code="cancelled",
            status_code=499,
        )
    if isinstance(exc, RequestTimeout):
        return WhisperRuntimeError(
            str(exc) or "WhisperAI request timed out.",
            code="dependency_unavailable",
            status_code=504,
        )
    if isinstance(exc, RequestFailed):
        code = str(getattr(exc, "code", "") or "internal")
        message = str(exc) or "WhisperAI worker error"
        status_map = {
            "invalid_config": 400,
            "auth_required": 401,
            "dependency_unavailable": 503,
            "cancelled": 499,
        }
        return WhisperRuntimeError(
            message,
            code=code,
            status_code=status_map.get(code, 502),
        )
    return WhisperRuntimeError(str(exc) or "WhisperAI worker error", code="internal")


def call_transcriber(
    op: str,
    params: dict[str, Any],
    *,
    secrets: Mapping[str, str] | None = None,
    endpoint_hint: str | None = None,
    timeout: float = 60.0,
    include_media: bool = False,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    plugin_id: str | None = None,
) -> Any:
    """Execute one operation against the active WhisperAI transcriber worker."""
    from provider_hub.runtime.pool import launcher_spawn
    from provider_hub.runtime.session import SessionLimits, WorkerSession
    from provider_hub.state import provider_hub_dir

    installation = whisper_installation(plugin_id or WHISPER_PLUGIN_ID)
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    pid = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)
    resolved = _resolve_transcriber(pid)
    if resolved is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin has no active release.",
            code="unavailable",
            status_code=503,
        )

    origins: list[str] = []
    if endpoint_hint:
        origins.append(endpoint_hint)
    cfg = params.get("config") or (params.get("request") or {}).get("config")
    extra_read_paths: list[str] = []
    if isinstance(cfg, Mapping):
        if cfg.get("endpoint"):
            origins.append(str(cfg["endpoint"]))
        custom_path = str(cfg.get("custom_model_path") or "").strip()
        if custom_path and Path(custom_path).is_file():
            extra_read_paths.append(custom_path)
    ports = frozenset((DEFAULT_PORTS | _ports_of(origins)) - _reserved_ports())

    # Persistent data directory keeps downloaded GGML Whisper models across calls and restarts.
    plugin_run_dir = provider_hub_dir() / "run" / pid
    data_dir = plugin_run_dir / "data"
    call_dir = plugin_run_dir / "call" / uuid.uuid4().hex[:12]
    temp_dir = call_dir / "tmp"
    session = None
    session_key = f"{pid}:{call_dir.name}"
    try:
        spawn = launcher_spawn(
            lambda: _worker_spec(
                resolved,
                data_dir,
                temp_dir,
                ports,
                include_media=include_media,
                extra_read_paths=extra_read_paths,
            ),
            require_sandbox=False,
        )
        limits = SessionLimits(handshake_timeout=min(30.0, max(5.0, float(timeout))))
        session = WorkerSession(spawn=spawn, kind=TRANSCRIBER, limits=limits, name=pid)
        with _POOL_LOCK:
            _ACTIVE_SESSIONS[session_key] = session
        session.start()
        handle = session.submit(
            op,
            params,
            timeout=float(timeout),
            secrets=dict(secrets or {}) or None,
            on_progress=on_progress,
        )
        if cancel_check is not None:
            while True:
                if cancel_check():
                    handle.cancel("cancelled")
                    raise WhisperRuntimeError(
                        "WhisperAI transcription cancelled.",
                        code="cancelled",
                        status_code=499,
                    )
                try:
                    result = handle.wait(timeout=0.5)
                    break
                except TimeoutError:
                    continue
        else:
            result = handle.wait(timeout=float(timeout) + 5.0)
        return _unpack_result(result)
    except Exception as exc:
        raise _translate_worker_error(exc) from exc
    finally:
        with _POOL_LOCK:
            _ACTIVE_SESSIONS.pop(session_key, None)
        if session is not None:
            try:
                session.close()
            except Exception:
                logger.debug("Ignoring WhisperAI worker close error", exc_info=True)
        shutil.rmtree(call_dir, ignore_errors=True)


def _merge_draft_config_and_secrets(
    draft: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    installation = whisper_installation()
    base_config = dict(DEFAULT_WHISPER_CONFIG)
    base_secrets: dict[str, str] = {}
    if installation is not None:
        try:
            base_config, base_secrets = _effective_config_and_secrets(installation)
        except Exception:
            pass

    draft_map: Mapping[str, Any] = draft or {}
    raw_cfg = draft_map.get("config")
    config_src: Mapping[str, Any] = (
        raw_cfg if isinstance(raw_cfg, Mapping) else draft_map
    )
    merged = dict(base_config)
    for key in NON_SECRET_CONFIG_KEYS:
        if key in config_src and config_src[key] is not None:
            merged[key] = config_src[key]

    secrets = dict(base_secrets)
    if (
        draft_map.get("clear_api_key") is True
        or config_src.get("clear_api_key") is True
    ):
        secrets.pop("api_key", None)
    else:
        raw_key = draft_map.get("api_key", config_src.get("api_key"))
        if isinstance(raw_key, str) and raw_key.strip():
            secrets["api_key"] = raw_key.strip()
    return merged, secrets


def test_whisper_connection(draft: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run live connectivity & capability check via the WhisperAI plugin worker."""
    config, secrets = _merge_draft_config_and_secrets(draft)
    timeout = max(5, min(int(config.get("response_timeout_seconds") or 30), 120))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        with _open_managed_gpu_lease(config) as lease:
            lease_url = lease.url()
            worker_cfg = {
                **config,
                "api_mode": "openai_compatible",
                "endpoint": lease_url,
            }
            result = call_transcriber(
                "test",
                {"config": worker_cfg},
                secrets={},
                endpoint_hint=lease_url,
                timeout=max(timeout + 10, 60),
                include_media=False,
            )
            if isinstance(result, dict):
                service_id = lease.service_id or "whisper_gpu"
                result = {
                    **result,
                    "api_mode": "managed_gpu",
                    "server": f"Managed GPU Container ({service_id})",
                }
            return result
    return call_transcriber(
        "test",
        {"config": config},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 10,
        include_media=bool(str(config.get("custom_model_path") or "").strip()),
    )


def list_whisper_models(draft: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Fetch live model options (local GGML inventory, managed GPU, or remote server models)."""
    config, secrets = _merge_draft_config_and_secrets(draft)
    timeout = max(5, min(int(config.get("response_timeout_seconds") or 30), 120))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        with _open_managed_gpu_lease(config) as lease:
            lease_url = lease.url()
            worker_cfg = {
                **config,
                "api_mode": "openai_compatible",
                "endpoint": lease_url,
            }
            result = call_transcriber(
                "options",
                {"field": "model", "config": worker_cfg},
                secrets={},
                endpoint_hint=lease_url,
                timeout=max(timeout + 10, 60),
                include_media=False,
            )
            return result if isinstance(result, list) else []
    result = call_transcriber(
        "options",
        {"field": "model", "config": config},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 10,
        include_media=False,
    )
    return result if isinstance(result, list) else []


def download_whisper_model(
    model: str, draft: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Download a GGML Whisper model, Silero VAD, or custom HTTPS .bin into plugin data."""
    model_name = str(model or "").strip()
    if not model_name:
        raise ValueError("model is required")
    config, secrets = _merge_draft_config_and_secrets(draft)
    if isinstance(draft, Mapping) and draft.get("custom_model_name"):
        config = {
            **config,
            "custom_model_name": str(draft["custom_model_name"]).strip(),
        }
    timeout = max(600, int(config.get("transcription_timeout_seconds") or 3600))
    result = call_transcriber(
        "download_model",
        {"model": model_name, "config": config},
        secrets=secrets,
        endpoint_hint=model_name if model_name.startswith("https://") else None,
        timeout=timeout,
        include_media=False,
    )
    return (
        result
        if isinstance(result, dict)
        else {"model": model_name, "downloaded": True}
    )


def delete_whisper_model(
    model: str, draft: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Delete a downloaded GGML Whisper model from the plugin's data directory."""
    model_name = str(model or "").strip()
    if not model_name:
        raise ValueError("model is required")
    config, secrets = _merge_draft_config_and_secrets(draft)
    result = call_transcriber(
        "delete_model",
        {"model": model_name, "config": config},
        secrets=secrets,
        timeout=30.0,
        include_media=False,
    )
    return (
        result if isinstance(result, dict) else {"model": model_name, "deleted": True}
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
    """Run transcription for a media file via the active WhisperAI plugin worker."""
    installation = whisper_installation()
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    config, secrets = _effective_config_and_secrets(installation)
    timeout = max(30, int(config.get("transcription_timeout_seconds") or 3600))
    request_payload: dict[str, Any] = {
        "video_path": str(video_path),
        "language": str(target_language),
        "audio_languages": list(audio_languages or []),
        "config": config,
    }
    if task in {"transcribe", "translate"}:
        request_payload["task"] = task
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        with _open_managed_gpu_lease(config) as lease:
            lease_url = lease.url()
            request_payload["config"] = {
                **config,
                "api_mode": "openai_compatible",
                "endpoint": lease_url,
                "model": str(config.get("model") or "").strip()
                or (
                    "large-v3-turbo-q5_0"
                    if lease.service_id == "whisper_gpu_vulkan"
                    else "Systran/faster-whisper-large-v3"
                ),
            }
            return call_transcriber(
                "transcribe",
                {"request": request_payload},
                secrets={},
                endpoint_hint=lease_url,
                timeout=timeout + 30,
                include_media=True,
                on_progress=on_progress,
                cancel_check=cancel_check,
            )
    return call_transcriber(
        "transcribe",
        {"request": request_payload},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 30,
        include_media=True,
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
    """Start the staged transcriber plugin once and verify handshake + describe()."""
    from provider_hub import datadir
    from provider_hub.runtime.pool import WorkerPool, launcher_spawn
    from provider_hub.runtime.session import SessionLimits, WorkerSession

    manifest = validated.raw
    entry = f"{manifest['entry_module']}:{manifest['entry_class']}"
    resolved = ResolvedTranscriber(
        validated.provider_id, Path(python_path), Path(bundle_path), entry, manifest
    )
    base_dir = (
        Path(data_dir)
        if data_dir is not None
        else Path(mkdtemp(prefix=".whisper-smoke-"))
    )
    base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(mkdtemp(prefix=".smoke-", dir=base_dir.parent))
    session = None
    try:
        spawn = launcher_spawn(
            lambda: _worker_spec(
                resolved, base_dir, temporary, frozenset(), include_media=False
            ),
            require_sandbox=False,
        )
        limits = (
            SessionLimits()
            if timeout is None
            else SessionLimits(handshake_timeout=float(timeout))
        )
        session = WorkerSession(
            spawn=spawn, kind=TRANSCRIBER, limits=limits, name=validated.provider_id
        )
        session.start()
        handle = session.submit(
            "describe", {}, timeout=min(15.0, float(timeout or 15.0))
        )
        info = _unpack_result(handle.wait(timeout=min(20.0, float(timeout or 20.0))))
        if not isinstance(info, dict):
            raise RuntimeError("Transcriber describe() did not return a dict")
    finally:
        try:
            if session is not None:
                session.close()
        finally:
            process = session.process if session is not None else None
            if process is not None and (
                process.returncode is None
                or (session is not None and not session.teardown_confirmed)
                or not WorkerPool._cleanup_confirmed(process)
            ):
                raise datadir.ProbeWorkerUnconfirmed(
                    "The transcriber check could not stop every process using plugin data"
                )
            datadir.remove(temporary)
            if data_dir is None:
                datadir.remove(base_dir)


def plugin_changed(plugin_id: str) -> None:
    """Close any in-flight or idle transcriber sessions for ``plugin_id``."""
    with _POOL_LOCK:
        sessions = [
            (key, sess)
            for key, sess in list(_ACTIVE_SESSIONS.items())
            if key.startswith(f"{plugin_id}:")
        ]
    for _, sess in sessions:
        try:
            sess.close()
        except Exception:
            logger.debug("Ignoring transcriber session close error", exc_info=True)


def plugin_activated(plugin_id: str) -> None:
    _WITHDRAWN_PLUGINS.discard(plugin_id)
    plugin_changed(plugin_id)


def plugin_detached(
    plugin_id: str, grace: float | None = None
) -> list[threading.Thread]:
    del grace
    _WITHDRAWN_PLUGINS.add(plugin_id)
    plugin_changed(plugin_id)
    return []
