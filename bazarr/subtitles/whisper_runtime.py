# coding=utf-8
"""Runtime, configuration, and supervised worker pool for the WhisperAI Plugin Hub plugin."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import stat
import threading
import time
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
_WHISPER_SETTINGS_FILENAME = "whisper_settings.json"
_HEAVY_TRANSCRIBER_OPS = frozenset({"transcribe", "download_model"})
_MEDIA_TOOL_TRANSCRIBER_OPS = frozenset({"transcribe", "test", "detect_language"})
_LOCAL_MODEL_SLUG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_SILERO_VAD_MODEL_ID = "silero-vad"
_SILERO_VAD_FILENAME = "ggml-silero-v5.1.2.bin"
_SILERO_VAD_ONNX_MODEL_ID = "silero-vad-onnx"
_SILERO_VAD_ONNX_FILENAME = "silero_vad.onnx"
_DEFAULT_LOCAL_PARAKEET_MODEL = "parakeet-tdt-0.6b-v3-int8"
_PARAKEET_MODEL_FILES: dict[str, tuple[str, ...]] = {
    _DEFAULT_LOCAL_PARAKEET_MODEL: (
        "encoder.int8.onnx",
        "decoder.int8.onnx",
        "joiner.int8.onnx",
        "tokens.txt",
    ),
}
_VALID_GGML_MAGICS: frozenset[bytes] = frozenset(
    {
        b"lmgg",
        b"fmgg",
        b"tjgg",
        b"ggml",
        b"ggmf",
        b"ggjt",
        b"GGUF",
    }
)

NON_SECRET_CONFIG_KEYS = frozenset(DEFAULT_WHISPER_CONFIG)
ALL_CONFIG_KEYS = NON_SECRET_CONFIG_KEYS | frozenset({"api_key"})

_POOL_LOCK = threading.Lock()
_ACTIVE_SESSIONS: dict[str, Any] = {}
_WITHDRAWN_PLUGINS: set[str] = set()
_PLUGIN_OP_LOCKS_GUARD = threading.Lock()
_PLUGIN_OP_LOCKS: dict[str, threading.Lock] = {}
_SETTINGS_LOCK = threading.RLock()
_GPU_PREPARE_LOCK = threading.Lock()
_GPU_PREPARE_STATE: dict[str, dict[str, Any]] = {}
_GPU_PREPARE_CANCEL: dict[str, threading.Event] = {}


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


def whisper_installation(
    plugin_id: str = WHISPER_PLUGIN_ID, *, exact: bool = False
) -> dict[str, Any] | None:
    """Return the installed transcriber plugin row (preferring ``whisper``)."""
    installations = _load_installations()
    direct = installations.get(plugin_id)
    if (
        isinstance(direct, dict)
        and kind_of(direct) == TRANSCRIBER
        and direct.get("state") != "removed"
    ):
        return direct
    if exact:
        return None
    for candidate_id in sorted(installations):
        row = installations[candidate_id]
        if (
            isinstance(row, dict)
            and kind_of(row) == TRANSCRIBER
            and row.get("state") != "removed"
        ):
            return row
    return None


def whisper_gpu_service_installation(
    preferred_id: str | None = None,
) -> dict[str, Any] | None:
    """Return an installed managed Whisper GPU service plugin row, if any."""
    installations = _load_installations()
    ordered = (
        [preferred_id]
        if preferred_id and preferred_id in _GPU_SERVICE_CAPABILITY
        else [pid for pid, _name, _cap in _GPU_SERVICE_META]
    )
    for service_id in ordered:
        row = installations.get(service_id)
        if isinstance(row, dict) and row.get("state") != "removed":
            return row
    return None


def _config_owner_installation() -> dict[str, Any] | None:
    """Return the active WhisperAI installation (live transcriber, live GPU service, or installed fallback)."""
    transcriber = whisper_installation()
    if _is_installation_live(transcriber):
        return transcriber
    for service_id, _name, _cap in _GPU_SERVICE_META:
        row = whisper_gpu_service_installation(service_id)
        if _is_installation_live(row):
            return row
    return transcriber or whisper_gpu_service_installation()


def whisper_plugin_installed() -> bool:
    """True when either the WhisperAI transcriber or a Whisper GPU service plugin is installed."""
    return _config_owner_installation() is not None


def _is_installation_live(row: Mapping[str, Any] | None) -> bool:
    if not isinstance(row, Mapping):
        return False
    pid = str(row.get("provider_id") or "")
    if pid and pid in _WITHDRAWN_PLUGINS:
        return False
    return bool(
        row.get("enabled", True)
        and row.get("active_version")
        and row.get("state") == "active"
        and not row.get("revoked")
        and not row.get("blocked")
    )


def _default_config_for_installation(installation: Mapping[str, Any]) -> dict[str, Any]:
    base = dict(DEFAULT_WHISPER_CONFIG)
    if kind_of(installation) != TRANSCRIBER:
        service_id = str(installation.get("provider_id") or "").strip().lower()
        base["api_mode"] = "managed_gpu"
        base["gpu_service_id"] = (
            service_id if service_id in _GPU_SERVICE_CAPABILITY else ""
        )
        base["model"] = ""
    return base


def _whisper_settings_path() -> Path:
    from app.get_args import args

    return Path(args.config_dir) / _WHISPER_SETTINGS_FILENAME


def _encrypt_api_key(plaintext: str) -> str:
    from secret_store.crypto import encrypt_secret, is_encrypted, persist_master_key
    from secret_store.scrub import add_runtime_secret_values

    cleaned = plaintext.strip()
    if not cleaned:
        return ""
    if is_encrypted(cleaned):
        return cleaned
    persist_master_key()
    encrypted = encrypt_secret(cleaned)
    if not encrypted or not is_encrypted(encrypted):
        raise WhisperRuntimeError(
            "Unable to encrypt WhisperAI API key for storage.",
            code="internal",
            status_code=500,
        )
    add_runtime_secret_values([cleaned])
    return encrypted


def _decrypt_api_key(stored_value: Any) -> str:
    if not isinstance(stored_value, str) or not stored_value.strip():
        return ""
    from secret_store.crypto import decrypt_secret
    from secret_store.scrub import add_runtime_secret_values

    plaintext = decrypt_secret(stored_value.strip())
    cleaned = str(plaintext or "").strip()
    if cleaned:
        add_runtime_secret_values([cleaned])
    return cleaned


def _write_canonical_settings(data: Mapping[str, Any]) -> None:
    payload = json.dumps(dict(data), indent=2, sort_keys=True).encode("utf-8")
    with _SETTINGS_LOCK:
        path = _whisper_settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(
            os.fspath(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != "nt":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
            if os.name != "nt":
                os.chmod(path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _extract_plugin_row_config(
    row: Mapping[str, Any], raw_state: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    raw_cfg = row.get("config")
    effective: dict[str, Any] = {}
    if isinstance(raw_cfg, Mapping) and raw_cfg:
        try:
            from provider_hub import service as hub_service
            from provider_hub import state as hub_state

            state_doc = raw_state if raw_state is not None else hub_state.load_state()
            eff, _ = hub_service._effective_installation_config(
                dict(row), dict(state_doc) if state_doc is not None else None
            )
            if isinstance(eff, Mapping):
                effective = dict(eff)
        except Exception:
            effective = dict(raw_cfg)
    extracted: dict[str, Any] = {}
    for key, val in effective.items():
        if key not in ALL_CONFIG_KEYS or val is None:
            continue
        if key == "api_key":
            try:
                plain = _decrypt_api_key(val)
            except Exception:
                plain = ""
            if plain:
                extracted["api_key"] = plain
        else:
            try:
                part = _sanitize_config_patch({key: val})
                if key in part:
                    extracted[key] = part[key]
            except ValueError:
                continue
    return extracted


def _auto_migrate_canonical_settings(
    installations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rows = installations if installations is not None else _load_installations()
    if not rows:
        return {}
    candidate_ids = [
        WHISPER_PLUGIN_ID,
        *(pid for pid, _name, _cap in _GPU_SERVICE_META),
        LEGACY_WHISPER_PROVIDER_ID,
    ]
    raw_state = {"installations": rows}
    migrated: dict[str, Any] = {}
    for cid in candidate_ids:
        row = rows.get(cid)
        if not isinstance(row, Mapping) or row.get("state") == "removed":
            continue
        extracted = _extract_plugin_row_config(row, raw_state=raw_state)
        if extracted:
            if cid == LEGACY_WHISPER_PROVIDER_ID and extracted.get("endpoint"):
                extracted.setdefault("api_mode", "whisper_asr")
            migrated = extracted
            break
    if not migrated:
        return {}
    to_store = dict(migrated)
    raw_key = to_store.pop("api_key", "")
    if isinstance(raw_key, str) and raw_key.strip():
        try:
            to_store["api_key"] = _encrypt_api_key(raw_key)
        except Exception:
            logger.warning(
                "Could not encrypt migrated WhisperAI API key; omitting from store",
                exc_info=True,
            )
    try:
        _write_canonical_settings(to_store)
    except OSError:
        logger.debug(
            "Could not persist auto-migrated WhisperAI settings file", exc_info=True
        )
    return to_store


def _load_canonical_settings(
    installations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    with _SETTINGS_LOCK:
        try:
            path = _whisper_settings_path()
        except Exception:
            return {}
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                return dict(raw) if isinstance(raw, dict) else {}
            except (OSError, ValueError):
                logger.warning(
                    "Could not read canonical WhisperAI settings at %s",
                    path,
                    exc_info=True,
                )
                return {}
        return _auto_migrate_canonical_settings(installations=installations)


def _effective_config_and_secrets(
    installation: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    merged = (
        _default_config_for_installation(installation)
        if installation is not None
        else dict(DEFAULT_WHISPER_CONFIG)
    )
    stored = _load_canonical_settings()
    secrets: dict[str, str] = {}
    for key, value in stored.items():
        if key == "api_key":
            try:
                plain = _decrypt_api_key(value)
            except Exception:
                logger.warning(
                    "Could not decrypt stored WhisperAI API key", exc_info=True
                )
                plain = ""
            if plain:
                secrets["api_key"] = plain
        elif key in NON_SECRET_CONFIG_KEYS and value is not None:
            merged[key] = value
    return merged, secrets


def _api_key_configured(installation: Mapping[str, Any] | None) -> bool:
    stored = _load_canonical_settings()
    raw_val = stored.get("api_key")
    if isinstance(raw_val, str) and raw_val.strip():
        return True
    if installation is not None:
        try:
            _, secrets = _effective_config_and_secrets(installation)
            return bool(secrets.get("api_key"))
        except Exception:
            return False
    return False


def _origin_of(url: str | None) -> tuple[str, str, int] | None:
    text = str(url or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORT_OF or not host:
        return None
    port = parts.port or _DEFAULT_PORT_OF[scheme]
    return (scheme, host, int(port))


def _friendly_gpu_error(exc: Exception, service_id: str) -> str:
    raw = str(exc) or type(exc).__name__
    lower = raw.lower()
    if "could not select device driver" in lower or (
        "nvidia" in lower and ("driver" in lower or "runtime" in lower)
    ):
        return (
            "Docker on this host does not have the NVIDIA Container Toolkit runtime enabled. "
            "Configure nvidia-container-toolkit on the Docker host, or install 'Whisper GPU (AMD / Intel Vulkan)' "
            "which works via /dev/dri with standard runc."
        )
    if "/dev/dri" in lower and ("no such file" in lower or "not found" in lower):
        return (
            "Host GPU render device /dev/dri was not found. Verify AMD or Intel GPU drivers "
            "are loaded on the host."
        )
    if service_id == "whisper_gpu_cuda" and "not available" in lower:
        return raw
    return raw


def _inspect_gpu_image_present(
    row: Mapping[str, Any] | None, docker_client: Any | None
) -> bool | None:
    if not isinstance(row, Mapping) or docker_client is None:
        return None
    manifest = row.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    runtime = manifest.get("runtime")
    if not isinstance(runtime, Mapping):
        return None
    image = str(runtime.get("image") or "").strip()
    digest = str(runtime.get("index_digest") or "").strip()
    if not image or not digest:
        return None
    from provider_hub.runtime.docker_api import DockerNotFound

    try:
        docker_client.inspect_image(f"{image}@{digest}")
        return True
    except DockerNotFound:
        return False
    except Exception:
        return None


def _default_prepare_entry(
    service_id: str, image_present: bool | None
) -> dict[str, Any]:
    return {
        "service_id": service_id,
        "phase": "idle",
        "image_present": image_present,
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "percent": 100 if image_present else None,
        "layers_done": 0,
        "layers_total": 0,
        "message": (
            "Container image is cached locally and ready to start."
            if image_present
            else "Container image has not been pulled yet."
        ),
        "error": "",
        "updated_at": 0.0,
    }


def _set_gpu_prepare_state(
    service_id: str,
    *,
    owner: threading.Event | None = None,
    **updates: Any,
) -> dict[str, Any]:
    with _GPU_PREPARE_LOCK:
        if owner is not None and _GPU_PREPARE_CANCEL.get(service_id) is not owner:
            return dict(_GPU_PREPARE_STATE.get(service_id) or {})
        cur = dict(
            _GPU_PREPARE_STATE.get(service_id)
            or _default_prepare_entry(service_id, None)
        )
        cur.update(updates)
        if cur.get("phase") == "error" and "percent" not in updates:
            cur["percent"] = None
        cur["updated_at"] = time.time()
        _GPU_PREPARE_STATE[service_id] = cur
        return dict(cur)


def _invalidate_gpu_prepare_state(
    service_id: str,
    *,
    cancel: bool = False,
    owner: threading.Event | None = None,
) -> None:
    with _GPU_PREPARE_LOCK:
        if owner is not None and _GPU_PREPARE_CANCEL.get(service_id) is not owner:
            return
        if cancel or owner is not None:
            ev = _GPU_PREPARE_CANCEL.pop(service_id, None)
            if cancel and ev is not None:
                ev.set()
        _GPU_PREPARE_STATE.pop(service_id, None)


def _format_bytes_human(num: int) -> str:
    if num >= 1024 * 1024 * 1024:
        return f"{num / (1024 * 1024 * 1024):.2f} GB"
    if num >= 1024 * 1024:
        return f"{num / (1024 * 1024):.0f} MB"
    if num >= 1024:
        return f"{num / 1024:.0f} KB"
    return f"{num} B"


def whisper_gpu_services_status(
    include_image_inspect: bool = False,
) -> dict[str, Any]:
    """Return install/runtime/image-pull state for managed GPU container service plugins."""
    installations = _load_installations()
    docker_client = None
    try:
        from provider_hub import leases as hub_leases
        from provider_hub.runtime import docker_api as hub_docker
        from provider_hub.runtime import oci as hub_oci

        host_check = hub_oci.offer_status()
        containers_available = bool(host_check.available)
        containers_reason = str(host_check.reason or "")
        if include_image_inspect and containers_available:
            endpoint = hub_docker.endpoint_from_env(os.environ)
            if endpoint is not None:
                docker_client = hub_docker.DockerClient(endpoint)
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
            and service_id not in _WITHDRAWN_PLUGINS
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
        image_present = (
            _inspect_gpu_image_present(row, docker_client)
            if include_image_inspect and installed and containers_available
            else None
        )
        with _GPU_PREPARE_LOCK:
            if not installed or not enabled or not active:
                ev = _GPU_PREPARE_CANCEL.pop(service_id, None)
                if ev is not None:
                    ev.set()
                _GPU_PREPARE_STATE.pop(service_id, None)
                cached = None
            else:
                cached = _GPU_PREPARE_STATE.get(service_id)
                if (
                    image_present is False
                    and cached is not None
                    and cached.get("phase") != "pulling"
                ):
                    _GPU_PREPARE_STATE.pop(service_id, None)
                    cached = None
            prepare = (
                dict(cached)
                if cached is not None
                else _default_prepare_entry(service_id, image_present)
            )
        if image_present is None and prepare.get("image_present") is not None:
            image_present = prepare.get("image_present")
        elif image_present is not None:
            prepare["image_present"] = image_present
            if prepare["phase"] == "idle":
                prepare["percent"] = 100 if image_present else None
                prepare["message"] = (
                    "Container image is cached locally and ready to start."
                    if image_present
                    else "Container image has not been pulled yet."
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
                "image_present": image_present,
                "prepare": prepare,
                "version": version,
            }
        )
    return {
        "managed_containers_available": containers_available,
        "managed_containers_reason": containers_reason,
        "gpu_services": services,
    }


def get_whisper_gpu_status(service_id: str | None = None) -> dict[str, Any]:
    """Return live GPU container image-pull and startup status."""
    status = whisper_gpu_services_status(include_image_inspect=True)
    target_id = str(service_id or "").strip().lower()
    if target_id:
        for svc in status["gpu_services"]:
            if svc["id"] == target_id:
                return {**status, "selected": svc}
    return status


def _resolve_target_gpu_service_id(preferred_id: str | None = None) -> str:
    preferred = str(preferred_id or "").strip().lower()
    if preferred:
        if preferred not in _GPU_SERVICE_CAPABILITY:
            raise WhisperRuntimeError(
                f"Unknown GPU service plugin: {preferred}",
                code="invalid_config",
                status_code=400,
            )
        return preferred
    status = whisper_gpu_services_status()
    for svc in status["gpu_services"]:
        if svc["installed"] and svc["enabled"] and svc["active"]:
            return str(svc["id"])
    raise WhisperRuntimeError(
        "No managed GPU Whisper service plugin is installed. Install 'Whisper GPU (NVIDIA CUDA)' or "
        "'Whisper GPU (AMD / Intel Vulkan)' in Plugin Hub.",
        code="unavailable",
        status_code=503,
    )


def prepare_whisper_gpu_service(service_id: str | None = None) -> dict[str, Any]:
    """Start an asynchronous GPU container image pull + startup job with live progress."""
    sid = _resolve_target_gpu_service_id(service_id)
    status = whisper_gpu_services_status()
    if not status["managed_containers_available"]:
        reason = (
            status["managed_containers_reason"]
            or "Enable BAZARR_MANAGED_CONTAINERS=true with Docker access."
        )
        raise WhisperRuntimeError(
            f"Managed GPU containers are not available on this host: {reason}",
            code="unavailable",
            status_code=503,
        )

    installations = _load_installations()
    row = installations.get(sid)
    if not _is_installation_live(row):
        raise WhisperRuntimeError(
            f"GPU service plugin '{sid}' is not installed and active in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    assert isinstance(row, Mapping)
    manifest = row.get("manifest")
    runtime_cfg = manifest.get("runtime") if isinstance(manifest, Mapping) else None
    image = str((runtime_cfg or {}).get("image") or "").strip()
    digest = str((runtime_cfg or {}).get("index_digest") or "").strip()
    if not image or not digest:
        raise WhisperRuntimeError(
            f"GPU service plugin '{sid}' manifest is missing OCI image metadata.",
            code="internal",
            status_code=500,
        )

    already_running = False
    cancel_event = threading.Event()
    with _GPU_PREPARE_LOCK:
        existing = _GPU_PREPARE_STATE.get(sid)
        if existing and existing.get("phase") in {"pulling", "starting"}:
            already_running = True
        else:
            prev_cancel = _GPU_PREPARE_CANCEL.get(sid)
            if prev_cancel is not None:
                prev_cancel.set()
            _GPU_PREPARE_CANCEL[sid] = cancel_event
            _GPU_PREPARE_STATE[sid] = {
                "service_id": sid,
                "phase": "pulling",
                "image_present": False,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "percent": 0,
                "layers_done": 0,
                "layers_total": 0,
                "message": f"Checking container image for {sid}...",
                "error": "",
                "updated_at": time.time(),
            }
    if already_running:
        return get_whisper_gpu_status(sid)

    def _run_prepare() -> None:
        from provider_hub.runtime import docker_api as hub_docker

        docker_cancelled_cls = getattr(hub_docker, "DockerCancelled", None)
        try:
            if cancel_event.is_set():
                return
            endpoint = hub_docker.endpoint_from_env(os.environ)
            if endpoint is None:
                raise WhisperRuntimeError(
                    "Docker socket is not reachable from Bazarr+.",
                    code="unavailable",
                    status_code=503,
                )
            client = hub_docker.DockerClient(endpoint)
            client.ping()
            if cancel_event.is_set():
                return
            present = _inspect_gpu_image_present(row, client)
            if not present:
                layers_cur: dict[str, int] = {}
                layers_tot: dict[str, int] = {}
                layers_done: set[str] = set()
                all_layers: set[str] = set()

                def _on_pull_event(event: dict[str, Any]) -> None:
                    if cancel_event.is_set():
                        return
                    layer_id = str(event.get("id") or "").strip()
                    st = str(event.get("status") or "").strip()
                    detail = event.get("progressDetail")
                    if layer_id:
                        all_layers.add(layer_id)
                    if st in ("Pull complete", "Already exists", "Download complete"):
                        if layer_id:
                            layers_done.add(layer_id)
                            if layer_id in layers_tot:
                                layers_cur[layer_id] = layers_tot[layer_id]
                    elif st == "Downloading" and isinstance(detail, Mapping):
                        cur = int(detail.get("current") or 0)
                        tot = int(detail.get("total") or 0)
                        if layer_id and tot > 0:
                            layers_cur[layer_id] = max(layers_cur.get(layer_id, 0), cur)
                            layers_tot[layer_id] = max(layers_tot.get(layer_id, 0), tot)
                    downloaded = sum(layers_cur.values())
                    total = sum(layers_tot.values())
                    if total > 0:
                        pct = min(99, int((downloaded * 100) / total))
                        msg = (
                            f"Pulling GPU image: {_format_bytes_human(downloaded)} / "
                            f"{_format_bytes_human(total)} ({pct}%)"
                        )
                    elif all_layers:
                        pct = min(
                            99,
                            int((len(layers_done) * 100) / max(1, len(all_layers))),
                        )
                        msg = f"{st or 'Pulling layers'} ({len(layers_done)}/{len(all_layers)} layers)..."
                    else:
                        pct = 0
                        msg = st or "Pulling GPU container image..."
                    _set_gpu_prepare_state(
                        sid,
                        owner=cancel_event,
                        phase="pulling",
                        image_present=False,
                        downloaded_bytes=downloaded,
                        total_bytes=total,
                        percent=pct,
                        layers_done=len(layers_done),
                        layers_total=len(all_layers),
                        message=msg,
                        error="",
                    )

                _set_gpu_prepare_state(
                    sid,
                    owner=cancel_event,
                    phase="pulling",
                    image_present=False,
                    percent=0,
                    message=f"Pulling {image} (first-time download can take several minutes)...",
                    error="",
                )
                client.pull_image(
                    image,
                    digest,
                    deadline=3600.0,
                    idle_timeout=300.0,
                    cancel=cancel_event,
                    on_progress=_on_pull_event,
                )

            if cancel_event.is_set() or not _is_installation_live(
                _load_installations().get(sid)
            ):
                _invalidate_gpu_prepare_state(sid, owner=cancel_event)
                return

            _set_gpu_prepare_state(
                sid,
                owner=cancel_event,
                phase="starting",
                image_present=True,
                percent=99,
                message="Starting isolated GPU container and waiting for health check...",
                error="",
            )
            with _open_managed_gpu_lease({"gpu_service_id": sid}) as lease:
                lease.url()
            if cancel_event.is_set() or not _is_installation_live(
                _load_installations().get(sid)
            ):
                _invalidate_gpu_prepare_state(sid, owner=cancel_event)
                return
            _set_gpu_prepare_state(
                sid,
                owner=cancel_event,
                phase="ready",
                image_present=True,
                percent=100,
                message="GPU container is running and healthy.",
                error="",
            )
        except Exception as exc:
            if cancel_event.is_set() or (
                docker_cancelled_cls is not None
                and isinstance(exc, docker_cancelled_cls)
            ):
                logger.info("GPU container prepare cancelled for %s", sid)
                _invalidate_gpu_prepare_state(sid, owner=cancel_event)
                return
            friendly = _friendly_gpu_error(exc, sid)
            logger.warning("GPU container prepare failed for %s: %s", sid, friendly)
            _set_gpu_prepare_state(
                sid,
                owner=cancel_event,
                phase="error",
                percent=None,
                message="GPU container setup failed.",
                error=friendly,
            )
        finally:
            with _GPU_PREPARE_LOCK:
                if _GPU_PREPARE_CANCEL.get(sid) is cancel_event:
                    _GPU_PREPARE_CANCEL.pop(sid, None)

    thread = threading.Thread(
        target=_run_prepare, name=f"whisper-gpu-prepare-{sid}", daemon=True
    )
    thread.start()
    return get_whisper_gpu_status(sid)


def _open_managed_gpu_lease(config: Mapping[str, Any]) -> Any:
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
    open_strict = getattr(hub_leases, "open_managed_strict", None)
    if callable(open_strict):
        try:
            lease = open_strict(capability, WHISPER_PLUGIN_ID)
        except WhisperRuntimeError:
            raise
        except Exception as exc:
            raise WhisperRuntimeError(
                _friendly_gpu_error(exc, preferred or "whisper_gpu"),
                code="unavailable",
                status_code=503,
            ) from exc
        if lease is not None:
            return lease
    else:
        service = hub_leases.managed_service_for(capability)
        if service is not None:
            try:
                if not service.ready():
                    raise WhisperRuntimeError(
                        f"GPU service '{service.service_id}' is currently unavailable.",
                        code="unavailable",
                        status_code=503,
                    )
                front_lease = service.open_lease()
                lease = hub_leases.ManagedLease(
                    capability, WHISPER_PLUGIN_ID, service.service_id, front_lease
                )
                with hub_leases._MANAGED_LOCK:
                    still = hub_leases._MANAGED.get(service.service_id) is service
                if not still:
                    lease.close()
                    raise WhisperRuntimeError(
                        f"GPU service '{service.service_id}' was detached while opening a lease.",
                        code="unavailable",
                        status_code=503,
                    )
                return lease
            except WhisperRuntimeError:
                raise
            except Exception as exc:
                raise WhisperRuntimeError(
                    _friendly_gpu_error(exc, service.service_id),
                    code="unavailable",
                    status_code=503,
                ) from exc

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
    """Return structured availability state for WhisperAI (transcriber or standalone GPU service)."""
    transcriber = whisper_installation()
    transcriber_live = _is_installation_live(transcriber)
    gpu_row = whisper_gpu_service_installation()
    if transcriber is None and gpu_row is None:
        return {
            "installed": False,
            "transcriber_plugin_installed": False,
            "active": False,
            "enabled": False,
            "configured": False,
            "available": False,
            "plugin_id": WHISPER_PLUGIN_ID,
            "version": None,
            "reason": "WhisperAI plugin is not installed. Install it from Plugin Hub.",
        }

    gpu_status = whisper_gpu_services_status()
    live_gpu_row: dict[str, Any] | None = None
    if gpu_status.get("managed_containers_available"):
        for svc in gpu_status.get("gpu_services", ()):
            if svc["installed"] and svc["enabled"] and svc["active"] and svc["ready"]:
                live_gpu_row = whisper_gpu_service_installation(str(svc["id"]))
                if live_gpu_row is not None:
                    break
    if live_gpu_row is None:
        for svc in gpu_status.get("gpu_services", ()):
            if svc["installed"] and svc["enabled"] and svc["active"]:
                live_gpu_row = whisper_gpu_service_installation(str(svc["id"]))
                if live_gpu_row is not None:
                    break

    if transcriber_live:
        installation = transcriber
    elif live_gpu_row is not None:
        installation = live_gpu_row
    else:
        installation = transcriber or gpu_row
    assert installation is not None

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
            "transcriber_plugin_installed": transcriber is not None,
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
            "transcriber_plugin_installed": transcriber is not None,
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
        config = _default_config_for_installation(installation)
    api_mode = str(config.get("api_mode") or "local").strip().lower()
    endpoint = str(config.get("endpoint") or "").strip()
    if not transcriber_live:
        reason = (
            "WhisperAI plugin is disabled or inactive in Plugin Hub. Re-enable it to run transcription."
            if transcriber is not None
            else "WhisperAI plugin is required to run transcription (including Managed GPU mode). Install WhisperAI from Plugin Hub."
        )
        return {
            "installed": True,
            "transcriber_plugin_installed": transcriber is not None,
            "active": active,
            "enabled": enabled,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": reason,
        }
    if api_mode == "managed_gpu":
        if not gpu_status.get("managed_containers_available"):
            reason = (
                str(gpu_status.get("managed_containers_reason") or "").strip()
                or "Managed GPU containers are not available on this host."
            )
            return {
                "installed": True,
                "transcriber_plugin_installed": transcriber is not None,
                "active": True,
                "enabled": True,
                "configured": False,
                "available": False,
                "plugin_id": plugin_id,
                "version": version,
                "reason": reason,
            }
        preferred = str(config.get("gpu_service_id") or "").strip().lower()
        matching_active = [
            svc
            for svc in gpu_status.get("gpu_services", ())
            if (not preferred or svc["id"] == preferred)
            and svc["installed"]
            and svc["enabled"]
            and svc["active"]
        ]
        matching_ready = [svc for svc in matching_active if svc.get("ready")]
        if not matching_ready:
            reason = (
                "Whisper GPU container service plugin is not ready yet."
                if matching_active
                else "Install and enable a Whisper GPU container service plugin in Plugin Hub."
            )
            return {
                "installed": True,
                "transcriber_plugin_installed": transcriber is not None,
                "active": True,
                "enabled": True,
                "configured": False,
                "available": False,
                "plugin_id": plugin_id,
                "version": version,
                "reason": reason,
            }
    elif api_mode not in {"local", "local_parakeet"} and not endpoint:
        return {
            "installed": True,
            "transcriber_plugin_installed": True,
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
        "transcriber_plugin_installed": transcriber is not None,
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
    installation = _config_owner_installation()
    config = (
        _default_config_for_installation(installation)
        if installation is not None
        else dict(DEFAULT_WHISPER_CONFIG)
    )
    api_key_set = False
    if installation is not None:
        try:
            eff, secrets = _effective_config_and_secrets(installation)
            config.update(eff)
            api_key_set = bool(secrets.get("api_key"))
        except Exception:
            api_key_set = _api_key_configured(installation)

    general = getattr(settings, "general", None)
    gpu_status = whisper_gpu_services_status(include_image_inspect=True)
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


def _parse_int_field(value: Any, name: str, *, default: int | None = None) -> int:
    if value in (None, ""):
        if default is not None:
            return default
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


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
        val = _parse_int_field(raw["threads"], "threads", default=0)
        if val < 0 or val > 64:
            raise ValueError("threads must be between 0 and 64")
        patch["threads"] = val
    if "beam_size" in raw:
        val = _parse_int_field(raw["beam_size"], "beam_size", default=5)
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
            if isinstance(val, bool):
                raise ValueError("temperature must be a number between 0.0 and 1.0")
            try:
                temp = float(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "temperature must be a number between 0.0 and 1.0"
                ) from exc
            if not math.isfinite(temp) or temp < 0.0 or temp > 1.0:
                raise ValueError("temperature must be between 0.0 and 1.0")
            patch["temperature"] = temp
    if "initial_prompt" in raw:
        patch["initial_prompt"] = str(raw["initial_prompt"] or "").strip()
    if "ffmpeg_path" in raw:
        ff_raw = str(raw["ffmpeg_path"] or "ffmpeg").strip() or "ffmpeg"
        if "\x00" in ff_raw:
            raise ValueError("ffmpeg_path contains invalid characters")
        if ff_raw.lower() not in {"ffmpeg", "ffmpeg.exe"}:
            ff_path = Path(ff_raw)
            if not ff_path.is_absolute() or ff_path.name.lower() not in {
                "ffmpeg",
                "ffmpeg.exe",
            }:
                raise ValueError(
                    "ffmpeg_path must be 'ffmpeg' or an absolute path to an ffmpeg executable"
                )
        patch["ffmpeg_path"] = ff_raw
    if "response_timeout_seconds" in raw:
        val = _parse_int_field(
            raw["response_timeout_seconds"], "response_timeout_seconds"
        )
        if val < 1 or val > 3600:
            raise ValueError("response_timeout_seconds must be between 1 and 3600")
        patch["response_timeout_seconds"] = val
    if "transcription_timeout_seconds" in raw:
        val = _parse_int_field(
            raw["transcription_timeout_seconds"], "transcription_timeout_seconds"
        )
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
    """Persist WhisperAI settings to the canonical Bazarr-owned store and global fallback switches."""
    from app.config import settings, write_config

    installation = _config_owner_installation()
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=404
        )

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
        with _SETTINGS_LOCK:
            stored = dict(_load_canonical_settings())
            if "endpoint" in patch and "api_key" not in patch:
                old_endpoint = str(
                    stored.get("endpoint")
                    or DEFAULT_WHISPER_CONFIG.get("endpoint")
                    or ""
                )
                if _origin_of(old_endpoint) != _origin_of(str(patch["endpoint"] or "")):
                    stored.pop("api_key", None)
            for key, value in patch.items():
                if key == "api_key":
                    if value == "":
                        stored.pop("api_key", None)
                    else:
                        stored["api_key"] = _encrypt_api_key(str(value))
                else:
                    stored[key] = value
            _write_canonical_settings(stored)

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

    return get_whisper_settings()


def migrate_legacy_whisper_settings(plugin_id: str = WHISPER_PLUGIN_ID) -> bool:
    """Idempotently migrate legacy Subtitle Hub or config.yaml WhisperAI settings."""
    from app.config import settings, write_config
    from provider_hub import state as hub_state

    raw_state = hub_state.load_state()
    installations = raw_state.get("installations") or {}
    target = installations.get(plugin_id)
    if not isinstance(target, dict) or kind_of(target) != TRANSCRIBER:
        return False

    existing_cfg = _load_canonical_settings(installations=installations)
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
    sanitized = _sanitize_config_patch(migrated)
    with _SETTINGS_LOCK:
        stored = dict(existing_cfg)
        stored.update(sanitized)
        _write_canonical_settings(stored)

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
        "Migrated legacy WhisperAI settings into canonical store for plugin %s",
        plugin_id,
    )
    return True


def _plugin_op_lock(plugin_id: str) -> threading.Lock:
    with _PLUGIN_OP_LOCKS_GUARD:
        lock = _PLUGIN_OP_LOCKS.get(plugin_id)
        if lock is None:
            lock = threading.Lock()
            _PLUGIN_OP_LOCKS[plugin_id] = lock
        return lock


def _resolve_transcriber(plugin_id: str) -> ResolvedTranscriber | None:
    from provider_hub.seed import resolve_paths
    from provider_hub.state import provider_hub_dir

    if not isinstance(plugin_id, str) or not _PLUGIN_ID_RE.match(plugin_id):
        return None
    installation = whisper_installation(plugin_id)
    if installation is None or not _is_installation_live(installation):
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


def _allowed_custom_model_roots(data_dir: Path, config_dir: Path) -> tuple[Path, ...]:
    roots = [
        data_dir,
        config_dir / "whisper_models",
        config_dir / "models",
    ]
    models_mount = Path("/models")
    if models_mount.is_dir():
        roots.append(models_mount)
    return tuple(roots)


def _validate_custom_model_path(raw_path: str, allowed_roots: Iterable[Path]) -> Path:
    """Validate that custom_model_path is a non-symlink regular .bin/.gguf file in an allowed directory."""
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise WhisperRuntimeError(
            "custom_model_path is invalid.",
            code="invalid_config",
            status_code=400,
        )
    path = Path(cleaned)
    if not path.is_absolute():
        raise WhisperRuntimeError(
            "custom_model_path must be an absolute file path.",
            code="invalid_config",
            status_code=400,
        )
    if path.suffix.lower() not in {".bin", ".gguf"}:
        raise WhisperRuntimeError(
            "custom_model_path must point to a .bin or .gguf model file.",
            code="invalid_config",
            status_code=400,
        )
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise WhisperRuntimeError(
            f"custom_model_path does not exist: {cleaned}",
            code="invalid_config",
            status_code=400,
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise WhisperRuntimeError(
            "custom_model_path must be a regular non-symlink file.",
            code="invalid_config",
            status_code=400,
        )
    real_target = os.path.realpath(path)
    if os.path.normpath(os.fspath(path)) != real_target:
        # Reject paths traversing symlinks to reach outside allowed directories.
        raise WhisperRuntimeError(
            "custom_model_path must not traverse symlinks.",
            code="invalid_config",
            status_code=400,
        )
    allowed_real = [os.path.realpath(r) for r in allowed_roots]
    if not any(
        real_target.startswith(root.rstrip("/") + "/")
        for root in allowed_real
        if root and root != "/"
    ):
        raise WhisperRuntimeError(
            "custom_model_path must reside inside the Whisper plugin data or models directory.",
            code="invalid_config",
            status_code=400,
        )
    return Path(real_target)


def _secret_files_for_policy(config_dir: Path) -> list[Path]:
    try:
        from provider_hub.worker import _secret_files

        return list(_secret_files(config_dir))
    except Exception:
        return []


def _resolve_ffmpeg_execute_files(cfg: Mapping[str, Any] | None) -> list[Path]:
    """Return lexical candidate paths for an explicit ffmpeg_path (and sibling ffprobe)."""
    if not isinstance(cfg, Mapping):
        return []
    ff_raw = str(cfg.get("ffmpeg_path") or "").strip()
    if not ff_raw or "\x00" in ff_raw or ff_raw.lower() in {"ffmpeg", "ffmpeg.exe"}:
        return []
    ff_path = Path(ff_raw)
    if not ff_path.is_absolute() or ff_path.name.lower() not in {
        "ffmpeg",
        "ffmpeg.exe",
    }:
        return []
    probe_name = "ffprobe.exe" if ff_path.name.lower().endswith(".exe") else "ffprobe"
    return [ff_path, ff_path.with_name(probe_name)]


def _is_path_inside(path: Path, roots: Iterable[Path]) -> bool:
    try:
        real_target = os.path.realpath(path)
    except OSError:
        return False
    for root in roots:
        try:
            real_root = os.path.realpath(root)
        except OSError:
            continue
        if not real_root or real_root == "/":
            continue
        if real_target == real_root or real_target.startswith(
            real_root.rstrip("/") + "/"
        ):
            return True
    return False


def _is_valid_cached_file(
    path: Path, models_root: Path, *, check_ggml_magic: bool = False
) -> bool:
    """Return True when ``path`` is a regular non-symlink cached asset under ``models_root``."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return False
    real_target = os.path.realpath(path)
    real_root = os.path.realpath(models_root)
    if not real_root or real_root == "/":
        return False
    if not real_target.startswith(real_root.rstrip("/") + "/"):
        return False
    if check_ggml_magic:
        try:
            with open(real_target, "rb") as handle:
                header = handle.read(4)
        except OSError:
            return False
        if len(header) < 4 or header not in _VALID_GGML_MAGICS:
            return False
    return True


def _missing_local_assets(config: Mapping[str, Any], models_dir: Path) -> list[str]:
    """Return local model / VAD asset IDs that must be downloaded before offline transcription."""
    api_mode = str(config.get("api_mode") or "local").strip().lower()
    vad_enabled = _coerce_bool(config.get("vad_filter"), default=True)
    missing: list[str] = []
    if api_mode == "local":
        custom_path = str(config.get("custom_model_path") or "").strip()
        if not custom_path:
            model_name = (
                str(config.get("model") or DEFAULT_WHISPER_CONFIG["model"]).strip()
                or DEFAULT_WHISPER_CONFIG["model"]
            )
            if not model_name.startswith("custom/") and _LOCAL_MODEL_SLUG_RE.match(
                model_name
            ):
                model_file = models_dir / f"ggml-{model_name}.bin"
                if not _is_valid_cached_file(
                    model_file, models_dir, check_ggml_magic=True
                ):
                    missing.append(model_name)
        if vad_enabled:
            vad_file = models_dir / "vad" / _SILERO_VAD_FILENAME
            if not _is_valid_cached_file(vad_file, models_dir, check_ggml_magic=True):
                missing.append(_SILERO_VAD_MODEL_ID)
    elif api_mode == "local_parakeet":
        model_name = str(config.get("model") or "").strip()
        if model_name not in _PARAKEET_MODEL_FILES:
            model_name = _DEFAULT_LOCAL_PARAKEET_MODEL
        model_dir = models_dir / "parakeet" / model_name
        if any(
            not _is_valid_cached_file(model_dir / fname, models_dir)
            for fname in _PARAKEET_MODEL_FILES[model_name]
        ):
            missing.append(model_name)
        if vad_enabled:
            vad_file = models_dir / "vad" / _SILERO_VAD_ONNX_FILENAME
            if not _is_valid_cached_file(vad_file, models_dir):
                missing.append(_SILERO_VAD_ONNX_MODEL_ID)
    return missing


def _worker_spec(
    resolved: ResolvedTranscriber,
    data: Path,
    temp: Path,
    ports: frozenset[int],
    *,
    include_media: bool = False,
    video_path: str | os.PathLike[str] | None = None,
    extra_read_files: Iterable[str | os.PathLike[str]] = (),
    extra_execute_files: Iterable[str | os.PathLike[str]] = (),
):
    from app.get_args import args
    from provider_hub.provider_roots import (
        backup_folders,
        binary_folders,
        program_folders,
    )
    from provider_hub.runtime.environment import worker_environment
    from provider_hub.sandbox import capabilities
    from provider_hub.sandbox.policy import (
        PROVIDER_EXTRA_READ_PATHS,
        PROVIDER_LIMITS,
        RuntimeSpec,
        SandboxPolicy,
        _trace,
        provider_tree_grants,
    )
    from provider_hub.state import provider_hub_dir

    del include_media  # Media access is scoped to single video_path via read_files.

    for folder in (data, temp):
        if folder.is_symlink():
            raise WhisperRuntimeError(
                f"Refusing to use symlinked plugin directory: {folder}",
                code="internal",
                status_code=500,
            )
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if folder.is_symlink():
            raise WhisperRuntimeError(
                f"Refusing to use symlinked plugin directory: {folder}",
                code="internal",
                status_code=500,
            )
        if os.name != "nt":
            try:
                os.chmod(folder, 0o700)
            except OSError:
                pass

    sdk_root = _sdk_root()
    config_dir = Path(args.config_dir)
    backups = backup_folders()
    shields = [config_dir, *backups]
    managed_binaries = config_dir / "managed" / "bin"

    extra_ro: list[Any] = [
        resolved.bundle,
        sdk_root,
        *PROVIDER_EXTRA_READ_PATHS,
        managed_binaries,
    ]
    extra_ro.extend(
        provider_tree_grants([*program_folders(), *binary_folders()], shields)
    )

    read_files: list[str | os.PathLike[str]] = []
    if video_path is not None and str(video_path).strip():
        vpath = Path(os.fspath(video_path))
        if vpath.is_file():
            read_files.append(vpath)
    read_files.extend(item for item in extra_read_files if str(item).strip())

    protected: list[Path] = [
        config_dir / "config",
        config_dir / "db",
        config_dir / _WHISPER_SETTINGS_FILENAME,
        *_secret_files_for_policy(config_dir),
        *backups,
    ]
    hub_dir = provider_hub_dir()
    writable_roots = (
        os.path.normpath(os.path.abspath(os.fspath(data))),
        os.path.normpath(os.path.abspath(os.fspath(temp))),
        os.path.realpath(os.fspath(data)),
        os.path.realpath(os.fspath(temp)),
    )
    disallowed_exec_roots = [config_dir, hub_dir, *protected, data, temp]
    allowed_exec_roots = [managed_binaries]

    def _can_grant_exec(candidate: Path) -> tuple[bool, str | None]:
        lexical = os.path.normpath(os.path.abspath(os.fspath(candidate)))
        resolved_target, tainted = _trace(lexical, writable_roots)
        if tainted:
            return False, None
        for form in (Path(lexical), Path(resolved_target)):
            if _is_path_inside(form, disallowed_exec_roots) and not _is_path_inside(
                form, allowed_exec_roots
            ):
                return False, None
        try:
            st = os.stat(resolved_target)
        except OSError:
            return False, None
        if not stat.S_ISREG(st.st_mode):
            return False, None
        if os.name != "nt" and not (st.st_mode & 0o111):
            return False, None
        return True, resolved_target

    execute_files: list[Path] = []
    seen_exec_real: set[str] = set()
    for item in extra_execute_files:
        if not str(item).strip():
            continue
        candidate = Path(os.fspath(item))
        ok, resolved_target = _can_grant_exec(candidate)
        if not ok or resolved_target is None:
            continue
        if resolved_target not in seen_exec_real:
            seen_exec_real.add(resolved_target)
            execute_files.append(candidate)
        if candidate.name.lower() in {"ffmpeg", "ffmpeg.exe"}:
            resolved_path = Path(resolved_target)
            if resolved_path != candidate:
                probe_name = (
                    "ffprobe.exe"
                    if candidate.name.lower().endswith(".exe")
                    else "ffprobe"
                )
                sibling = resolved_path.with_name(probe_name)
                sib_ok, sib_real = _can_grant_exec(sibling)
                if sib_ok and sib_real is not None and sib_real not in seen_exec_real:
                    seen_exec_real.add(sib_real)
                    execute_files.append(sibling)

    policy = SandboxPolicy.for_interpreter(
        resolved.interpreter,
        read_only=extra_ro,
        read_write=[data, temp],
        read_files=read_files,
        execute_files=execute_files,
        connect_ports=ports,
        reserved_ports=_reserved_ports(),
        protected_paths=protected,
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
    interp_bin = os.fspath(resolved.interpreter.parent)
    host_path = os.environ.get("PATH") or ""
    base_parts = (
        host_path.split(os.pathsep)
        if host_path
        else env.get("PATH", "").split(os.pathsep)
    )
    merged_parts = [p for p in [interp_bin, *base_parts] if p]
    env["PATH"] = os.pathsep.join(dict.fromkeys(merged_parts))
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


def _ports_for_transcriber_op(
    op: str, cfg: Mapping[str, Any] | None, endpoint_hint: str | None
) -> frozenset[int]:
    """Compute minimal outbound TCP ports for a transcriber worker call."""
    if op == "delete_model":
        return frozenset()
    api_mode = str((cfg or {}).get("api_mode") or "local").strip().lower()
    if op == "download_model":
        origins = [endpoint_hint] if endpoint_hint else []
        return frozenset((DEFAULT_PORTS | _ports_of(origins)) - _reserved_ports())
    if api_mode in {"local", "local_parakeet"}:
        return frozenset()
    origins: list[str] = []
    if endpoint_hint:
        origins.append(endpoint_hint)
    if isinstance(cfg, Mapping) and cfg.get("endpoint"):
        origins.append(str(cfg["endpoint"]))
    return frozenset(_ports_of(origins) - _reserved_ports())


def _require_resolved_transcriber(
    plugin_id: str | None = None,
    *,
    exact: bool = False,
) -> tuple[str, ResolvedTranscriber]:
    """Validate installation liveness and resolve the active transcriber release."""
    installation = whisper_installation(plugin_id or WHISPER_PLUGIN_ID, exact=exact)
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    pid = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)
    if not installation.get("enabled", True):
        raise WhisperRuntimeError(
            "WhisperAI plugin is disabled in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    if (
        installation.get("state") != "active"
        or not installation.get("active_version")
        or installation.get("revoked")
        or installation.get("blocked")
        or pid in _WITHDRAWN_PLUGINS
    ):
        raise WhisperRuntimeError(
            "WhisperAI plugin is not active.",
            code="unavailable",
            status_code=503,
        )
    resolved = _resolve_transcriber(pid)
    if resolved is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin has no active release.",
            code="unavailable",
            status_code=503,
        )
    return pid, resolved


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
    """Execute one operation against the active WhisperAI transcriber worker."""
    from app.get_args import args
    from provider_hub.runtime.pool import launcher_spawn
    from provider_hub.runtime.session import SessionLimits, WorkerSession
    from provider_hub.state import provider_hub_dir

    pid, resolved = _require_resolved_transcriber(
        plugin_id, exact=plugin_id is not None
    )

    plugin_run_dir = provider_hub_dir() / "run" / pid
    data_dir = plugin_run_dir / "data"
    config_dir = Path(args.config_dir)

    cfg = params.get("config") or (params.get("request") or {}).get("config")

    if video_path is None and op == "transcribe":
        req_obj = params.get("request")
        if isinstance(req_obj, Mapping) and req_obj.get("video_path"):
            video_path = str(req_obj["video_path"])

    ports = _ports_for_transcriber_op(
        op, cfg if isinstance(cfg, Mapping) else None, endpoint_hint
    )

    op_lock = (
        _plugin_op_lock(pid)
        if not _skip_op_lock and op in _HEAVY_TRANSCRIBER_OPS
        else None
    )
    lock_acquired = False
    if op_lock is not None:
        while not lock_acquired:
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            lock_acquired = op_lock.acquire(timeout=0.25)

    call_dir = plugin_run_dir / "call" / uuid.uuid4().hex[:12]
    temp_dir = call_dir / "tmp"
    session = None
    session_key = f"{pid}:{call_dir.name}"
    try:
        if cancel_check and cancel_check():
            raise WhisperRuntimeError(
                "WhisperAI transcription cancelled.",
                code="cancelled",
                status_code=499,
            )
        if lock_acquired:
            # Re-check exact installation, withdrawal, and active release after
            # waiting for the lock so disabling, removing, or revoking this plugin
            # stops queued work without switching to a different plugin.
            _, resolved = _require_resolved_transcriber(pid, exact=True)

        extra_read_files: list[Path] = []
        extra_execute_files: list[Path] = []
        if op in _MEDIA_TOOL_TRANSCRIBER_OPS and isinstance(cfg, Mapping):
            if str(cfg.get("api_mode") or "local").strip().lower() == "local":
                custom_path = str(cfg.get("custom_model_path") or "").strip()
                if custom_path:
                    validated_model = _validate_custom_model_path(
                        custom_path, _allowed_custom_model_roots(data_dir, config_dir)
                    )
                    extra_read_files.append(validated_model)
            extra_execute_files = _resolve_ffmpeg_execute_files(cfg)

        spawn = launcher_spawn(
            lambda: _worker_spec(
                resolved,
                data_dir,
                temp_dir,
                ports,
                include_media=include_media,
                video_path=video_path,
                extra_read_files=extra_read_files,
                extra_execute_files=extra_execute_files,
            ),
            require_sandbox=False,
        )
        limits = SessionLimits(handshake_timeout=min(30.0, max(5.0, float(timeout))))
        session = WorkerSession(spawn=spawn, kind=TRANSCRIBER, limits=limits, name=pid)
        with _POOL_LOCK:
            if pid in _WITHDRAWN_PLUGINS:
                raise WhisperRuntimeError(
                    "WhisperAI plugin is not active.",
                    code="unavailable",
                    status_code=503,
                )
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
        if lock_acquired and op_lock is not None:
            op_lock.release()


def _merge_draft_config_and_secrets(
    draft: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    installation = _config_owner_installation()
    base_config = (
        _default_config_for_installation(installation)
        if installation is not None
        else dict(DEFAULT_WHISPER_CONFIG)
    )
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
    sanitized = _sanitize_config_patch(config_src)
    merged = dict(base_config)
    for key in NON_SECRET_CONFIG_KEYS:
        if key in sanitized:
            merged[key] = sanitized[key]

    secrets = dict(base_secrets)
    explicit_key = False
    if (
        draft_map.get("clear_api_key") is True
        or config_src.get("clear_api_key") is True
    ):
        secrets.pop("api_key", None)
    else:
        raw_key = draft_map.get("api_key", config_src.get("api_key"))
        if isinstance(raw_key, str) and raw_key.strip():
            secrets["api_key"] = raw_key.strip()
            explicit_key = True

    if not explicit_key and "endpoint" in sanitized:
        saved_origin = _origin_of(str(base_config.get("endpoint") or ""))
        draft_origin = _origin_of(str(merged.get("endpoint") or ""))
        if saved_origin != draft_origin:
            secrets.pop("api_key", None)

    return merged, secrets


def _require_live_transcriber(
    plugin_id: str = WHISPER_PLUGIN_ID, *, exact: bool = False
) -> str:
    """Verify the WhisperAI transcriber plugin is installed and active before opening a GPU lease."""
    installation = whisper_installation(plugin_id, exact=exact)
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    pid = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)
    if not installation.get("enabled", True):
        raise WhisperRuntimeError(
            "WhisperAI plugin is disabled in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    if not _is_installation_live(installation):
        raise WhisperRuntimeError(
            "WhisperAI plugin is not active.",
            code="unavailable",
            status_code=503,
        )
    return pid


def _test_managed_gpu_via_plugin(
    config: Mapping[str, Any], timeout: int
) -> dict[str, Any]:
    """Check host GPU container readiness, then delegate connection probing to the WhisperAI plugin worker."""
    sid = _resolve_target_gpu_service_id(str(config.get("gpu_service_id") or ""))
    status = get_whisper_gpu_status(sid)
    selected = status.get("selected") if isinstance(status, Mapping) else None
    prepare = (
        selected.get("prepare")
        if isinstance(selected, Mapping)
        and isinstance(selected.get("prepare"), Mapping)
        else None
    )
    image_present = (
        selected.get("image_present") if isinstance(selected, Mapping) else None
    )
    phase = str((prepare or {}).get("phase") or "idle")
    if phase in {"pulling", "starting"} or image_present is False:
        updated = prepare_whisper_gpu_service(sid)
        sel = updated.get("selected") if isinstance(updated, Mapping) else None
        prep = sel.get("prepare") if isinstance(sel, Mapping) else None
        return {
            "ok": False,
            "pending": True,
            "api_mode": "managed_gpu",
            "service_id": sid,
            "server": f"Managed GPU Container ({sid})",
            "version": "",
            "latency_ms": 0,
            "message": str(
                (prep or {}).get("message")
                or "Pulling and starting GPU container in the background..."
            ),
            "prepare": prep,
        }

    _require_live_transcriber()
    try:
        with _open_managed_gpu_lease({**config, "gpu_service_id": sid}) as lease:
            lease_url = lease.url()
            service_id = lease.service_id or sid
            gpu_cfg = {
                **config,
                "endpoint": lease_url,
                "gpu_service_id": service_id,
                "custom_model_path": "",
            }
            result = call_transcriber(
                "test",
                {"config": gpu_cfg},
                secrets=None,
                endpoint_hint=lease_url,
                timeout=max(timeout, 30) + 15,
                include_media=False,
            )
    except Exception:
        _invalidate_gpu_prepare_state(sid)
        raise

    _set_gpu_prepare_state(
        service_id,
        phase="ready",
        image_present=True,
        percent=100,
        message="GPU container is running and healthy.",
        error="",
    )
    if isinstance(result, dict):
        return {"pending": False, "service_id": service_id, **result}
    return {
        "ok": True,
        "pending": False,
        "api_mode": "managed_gpu",
        "service_id": service_id,
        "server": f"Managed GPU Container ({service_id})",
        "message": f"Connected to Managed GPU Container ({service_id}).",
    }


def test_whisper_connection(draft: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run live connectivity & capability check via the WhisperAI plugin worker."""
    config, secrets = _merge_draft_config_and_secrets(draft)
    timeout = max(5, min(int(config.get("response_timeout_seconds") or 30), 120))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        return _test_managed_gpu_via_plugin(config, timeout)
    return call_transcriber(
        "test",
        {"config": config},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 10,
        include_media=bool(str(config.get("custom_model_path") or "").strip()),
    )


def list_whisper_models(draft: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Fetch live model options via the WhisperAI plugin worker."""
    config, secrets = _merge_draft_config_and_secrets(draft)
    timeout = max(5, min(int(config.get("response_timeout_seconds") or 30), 120))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        sid = _resolve_target_gpu_service_id(str(config.get("gpu_service_id") or ""))
        status = get_whisper_gpu_status(sid)
        selected = status.get("selected") if isinstance(status, Mapping) else None
        prepare = (
            selected.get("prepare")
            if isinstance(selected, Mapping)
            and isinstance(selected.get("prepare"), Mapping)
            else None
        )
        image_present = (
            selected.get("image_present") if isinstance(selected, Mapping) else None
        )
        phase = str((prepare or {}).get("phase") or "idle")
        if phase in {"pulling", "starting"}:
            raise WhisperRuntimeError(
                str(
                    (prepare or {}).get("message")
                    or "GPU container is still being prepared. Wait until setup completes before fetching models."
                ),
                code="unavailable",
                status_code=503,
            )
        if image_present is False:
            raise WhisperRuntimeError(
                "GPU container image has not been pulled yet. Pull and start the GPU container before fetching models.",
                code="unavailable",
                status_code=503,
            )
        _require_live_transcriber()
        with _open_managed_gpu_lease({**config, "gpu_service_id": sid}) as lease:
            lease_url = lease.url()
            service_id = lease.service_id or sid
            gpu_cfg = {
                **config,
                "endpoint": lease_url,
                "gpu_service_id": service_id,
                "custom_model_path": "",
            }
            result = call_transcriber(
                "options",
                {"field": "model", "config": gpu_cfg},
                secrets=None,
                endpoint_hint=lease_url,
                timeout=max(timeout, 30) + 15,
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
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        raise ValueError(
            "Local model downloads are not supported in Managed GPU mode; models are downloaded automatically by the GPU container."
        )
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
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        raise ValueError("Local model deletion is not supported in Managed GPU mode.")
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
    """Run transcription for a media file via the active WhisperAI plugin or standalone GPU container."""
    installation = _config_owner_installation()
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    config, secrets = _effective_config_and_secrets(installation)
    timeout = max(30, int(config.get("transcription_timeout_seconds") or 3600))
    api_mode = str(config.get("api_mode") or "local").strip().lower()
    if api_mode == "managed_gpu":
        pid = _require_live_transcriber()
        sid = _resolve_target_gpu_service_id(str(config.get("gpu_service_id") or ""))
        op_lock = _plugin_op_lock(pid)
        lock_acquired = False
        while not lock_acquired:
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            lock_acquired = op_lock.acquire(timeout=0.25)
        try:
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            _require_live_transcriber(pid, exact=True)
            with _open_managed_gpu_lease({**config, "gpu_service_id": sid}) as lease:
                lease_url = lease.url()
                service_id = lease.service_id or sid
                gpu_cfg = {
                    **config,
                    "endpoint": lease_url,
                    "gpu_service_id": service_id,
                    "custom_model_path": "",
                }
                gpu_request: dict[str, Any] = {
                    "video_path": str(video_path),
                    "language": str(target_language),
                    "audio_languages": list(audio_languages or []),
                    "config": gpu_cfg,
                }
                if task in {"transcribe", "translate"}:
                    gpu_request["task"] = task
                return call_transcriber(
                    "transcribe",
                    {"request": gpu_request},
                    secrets=None,
                    endpoint_hint=lease_url,
                    timeout=timeout + 30,
                    include_media=True,
                    video_path=video_path,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                    plugin_id=pid,
                    _skip_op_lock=True,
                )
        finally:
            op_lock.release()
    if api_mode in {"local", "local_parakeet"}:
        from provider_hub.state import provider_hub_dir

        pid = _require_live_transcriber()
        op_lock = _plugin_op_lock(pid)
        lock_acquired = False
        while not lock_acquired:
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            lock_acquired = op_lock.acquire(timeout=0.25)
        try:
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            _require_live_transcriber(pid, exact=True)
            models_dir = provider_hub_dir() / "run" / pid / "data" / "models"
            for asset in _missing_local_assets(config, models_dir):
                if cancel_check and cancel_check():
                    raise WhisperRuntimeError(
                        "WhisperAI transcription cancelled.",
                        code="cancelled",
                        status_code=499,
                    )
                call_transcriber(
                    "download_model",
                    {"model": asset, "config": config},
                    secrets=None,
                    timeout=max(600, timeout),
                    include_media=False,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                    plugin_id=pid,
                    _skip_op_lock=True,
                )
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            local_request: dict[str, Any] = {
                "video_path": str(video_path),
                "language": str(target_language),
                "audio_languages": list(audio_languages or []),
                "config": config,
            }
            if task in {"transcribe", "translate"}:
                local_request["task"] = task
            return call_transcriber(
                "transcribe",
                {"request": local_request},
                secrets=None,
                endpoint_hint="",
                timeout=timeout + 30,
                include_media=True,
                video_path=video_path,
                on_progress=on_progress,
                cancel_check=cancel_check,
                plugin_id=pid,
                _skip_op_lock=True,
            )
        finally:
            op_lock.release()
    request_payload: dict[str, Any] = {
        "video_path": str(video_path),
        "language": str(target_language),
        "audio_languages": list(audio_languages or []),
        "config": config,
    }
    if task in {"transcribe", "translate"}:
        request_payload["task"] = task
    return call_transcriber(
        "transcribe",
        {"request": request_payload},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 30,
        include_media=True,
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
    """Close any in-flight or idle transcriber sessions and cancel GPU prepares for ``plugin_id``."""
    _invalidate_gpu_prepare_state(plugin_id, cancel=True)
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
