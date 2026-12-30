"""Manifest validation, bundle hashing, and draft 2020-12 JSON Schema generation.

This module is the standard-library-only source of truth shared by the
``bazarr-plugin`` CLI, plugin tests, and catalog tooling. It handles both
schema-2 plugin manifests (``plugin.json``) and schema-1 subtitle provider
manifests (``provider.json``), and computes per-file SHA-256 and
``bundle_sha256`` digests matching the Bazarr+ host byte-for-byte.
"""

from __future__ import annotations

import email.parser
import hashlib
import io
import itertools
import json
import os
import platform
import re
import sys
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

SCHEMA_VERSION_PROVIDER = 1
SCHEMA_VERSION_PLUGIN = 2

PLUGIN_MANIFEST_FILE = "plugin.json"
PROVIDER_MANIFEST_FILE = "provider.json"
RESERVED_BUNDLE_FILES = frozenset({PROVIDER_MANIFEST_FILE, PLUGIN_MANIFEST_FILE})

LEGACY_PROVIDER_HUB_API = "bazarr.provider-hub.v1"
JSON_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"
PLUGIN_SCHEMA_URL = "https://raw.githubusercontent.com/LavX/bazarr-plugin-sdk/main/schemas/plugin.schema.json"
LOCAL_COMMIT_PLACEHOLDER = "0" * 40
WHEELS_DIR = "wheels"

SUBTITLE_PROVIDER = "subtitle_provider"
TRANSLATOR = "translator"
TRANSCRIBER = "transcriber"
SERVICE = "service"
POST_PROCESSOR = "post_processor"
WORKFLOW = "workflow"
EXTENSION = "extension"
EGRESS_PROXY = "egress_proxy"
SYNC_ENGINE = "sync_engine"
OCR_ENGINE = "ocr_engine"
NOTIFIER = "notifier"
MEDIA_SOURCE = "media_source"

KNOWN_KINDS: tuple[str, ...] = (
    EGRESS_PROXY,
    EXTENSION,
    MEDIA_SOURCE,
    NOTIFIER,
    OCR_ENGINE,
    POST_PROCESSOR,
    SERVICE,
    SUBTITLE_PROVIDER,
    SYNC_ENGINE,
    TRANSCRIBER,
    TRANSLATOR,
    WORKFLOW,
)
KNOWN_KIND_APIS: dict[str, str] = {kind: f"bazarr.{kind}.v1" for kind in KNOWN_KINDS}
KNOWN_KINDS_SET: frozenset[str] = frozenset(KNOWN_KINDS)

PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
KIND_API_RE = re.compile(r"^bazarr\.(?P<kind>[a-z][a-z0-9_]*)\.v(?P<major>[1-9][0-9]*)$")
CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*$")
OPTION_SLOT_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
RESERVED_OPTION_SLOTS = frozenset({"constructor", "__proto__", "prototype"})
SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
CONFIG_KEY_RE = SETTING_KEY_RE
ENTRY_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HEX_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")
LOWER_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
HEX_COMMIT_RE = re.compile(r"^[a-fA-F0-9]{40}$")
PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
EXACT_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.!+~-]*$")
PYTHON_TAG_RE = re.compile(r"^(?:cp3[0-9]{1,2}|py3)$")
SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
ENDPOINT_RE = re.compile(
    r"^(?P<scheme>https|http)://"
    r"(?P<host>(?=.{1,253}:)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r":(?P<port>[1-9][0-9]{0,4})$"
)
OCI_IMAGE_RE = re.compile(
    r"(?:(?:localhost|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?=:))(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*\Z"
)
OCI_INDEX_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
OCI_IMAGE_MAX_CHARS = 255

WHEEL_FILENAME_RE = re.compile(r"^(?P<name>[^-]+)-(?P<version>[^-]+)(?:-\d[^-]*)?-[^-]+-[^-]+-[^-]+\.whl$")

ARCHIVE_FORMATS = frozenset({"tar.gz", "zip"})
ARCHIVE_MAX_SIZE = 1024 * 1024 * 1024  # 1 GiB
ARCHIVE_MAX_URL_CHARS = 2048
MEMORY_REQUEST_MAX_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB

ANY_PLATFORM = "any"
PLATFORMS = frozenset(
    {
        ANY_PLATFORM,
        "linux-x86_64",
        "linux-aarch64",
        "linux-armv7l",
        "linux-i686",
        "linux-musl-x86_64",
        "linux-musl-aarch64",
        "windows-x86_64",
        "macos-x86_64",
        "macos-arm64",
    }
)

PYTHON_BUNDLE = "python"
STDIO_WORKER = "worker"
ARCHIVE = "archive"
OCI = "oci"
RUNTIME_COMBINATIONS = frozenset(
    {
        (PYTHON_BUNDLE, STDIO_WORKER),
        (ARCHIVE, STDIO_WORKER),
        (ARCHIVE, "daemon"),
        (OCI, "daemon"),
        ("none", "external"),
    }
)
PERMISSIONS = frozenset(
    {"network", "media_read", "data_dir", "binaries", "docker", "interactive_login", "vpn_tunnel"}
)
LOGIN_KEYS = frozenset({"argv", "flow", "paths"})
LOGIN_FLOWS = frozenset({"device_code", "paste_code"})
SETTING_TYPES = frozenset(
    {
        "text",
        "secret",
        "number",
        "integer",
        "toggle",
        "choice",
        "list",
        "key_list",
        "orderable_list",
        "options",
    }
)
BACKEND_HOST_FIELD_KEYS = frozenset({"model", "price_input_per_million", "price_output_per_million"})
SECRET_FLAG_TYPES = frozenset({"text", "secret", "key_list"})
HOST_CAPABILITY_PREFIX = "host."

UI_KEYS = frozenset({"entry", "media_panel", "settings_panel", "pages", "widgets"})
UI_MEDIA_PANEL_KEYS = frozenset({"label", "icon", "media_types"})
UI_SETTINGS_PANEL_KEYS = frozenset({"entry", "label", "full_bleed"})
UI_MEDIA_TYPES = frozenset({"movie", "series", "episode", "source", "sports", "sports_event"})
UI_ICON_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
UI_SLOT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
UI_SLOT_LABEL_MAX = 48
UI_MAX_PAGES = 2
UI_MAX_WIDGETS = 2
UI_ICON_ALLOWLIST = frozenset(
    {
        "puzzle",
        "plug",
        "wrench",
        "sliders",
        "bolt",
        "clock",
        "list",
        "table",
        "chart",
        "activity",
        "file",
        "folder",
        "search",
        "globe",
        "film",
        "tv",
    }
)
UI_PAGE_KEYS = frozenset({"id", "label", "entry", "icon", "full_bleed"})
UI_WIDGET_KEYS = frozenset({"id", "label", "entry", "size", "height"})
UI_WIDGET_SIZES = frozenset({"half", "full"})
UI_WIDGET_HEIGHT_MIN = 160
UI_WIDGET_HEIGHT_MAX = 480
UI_WIDGET_HEIGHT_DEFAULT = 240

SUPPORTED_PROVIDER_MEDIA = frozenset({"movie", "episode"})
SUPPORTED_CONFIG_TYPES = frozenset({"string", "boolean", "number", "integer"})
DISALLOWED_CONFIG_SCHEMA_KEYS = frozenset({"$ref", "oneOf", "anyOf", "allOf", "not", "items"})
SCHEMA_2_ONLY_FIELDS = frozenset(
    {
        "id",
        "kind",
        "kind_api",
        "min_host_version",
        "min_sdk_version",
        "platforms",
        "runtime",
        "settings",
        "settings_version",
        "requires",
        "provides",
        "extends",
        "permissions",
        "endpoints",
        "login",
        "settings_page",
        "service_spec",
        "ui",
    }
)

SERVICE_SPEC_KEYS = frozenset(
    {
        "port",
        "control_port",
        "health_path",
        "health_mode",
        "gpu_profile",
        "network_profile",
        "lifecycle",
        "route_profile",
        "egress_routing",
        "env",
        "runtime_env_allowlist",
        "secret_file_allowlist",
        "cache_volume",
        "state_volume",
        "read_only_rootfs",
        "tmpfs",
        "memory_mb",
        "cpus",
        "pids_limit",
        "shm_mb",
        "startup_timeout_seconds",
        "pull_deadline_seconds",
        "pull_idle_timeout_seconds",
        "health_start_period_seconds",
        "idle_timeout_seconds",
        "gpu_help",
    }
)
SERVICE_SPEC_REQUIRED_KEYS = frozenset({"port", "gpu_profile", "route_profile"})
SERVICE_GPU_PROFILES = frozenset({"none", "cuda", "vulkan"})
SERVICE_NETWORK_PROFILES = frozenset({"none", "vpn_tunnel"})
SERVICE_LIFECYCLES = frozenset({"on_demand", "persistent"})
SERVICE_HEALTH_MODES = frozenset({"http_python", "image_default"})
SERVICE_STATE_VOLUMES = frozenset({"/data"})
SERVICE_EGRESS_ROUTING = frozenset({"inherit", "bypass"})
SERVICE_ROUTE_PROFILES = frozenset({"flaresolverr", "ai_harness", "openai_audio", "egress_proxy"})
SERVICE_SPEC_INT_RANGES: dict[str, tuple[int, int]] = {
    "port": (1024, 65535),
    "control_port": (1024, 65535),
    "memory_mb": (128, 16384),
    "pids_limit": (32, 4096),
    "shm_mb": (64, 1024),
    "startup_timeout_seconds": (5, 3600),
    "pull_deadline_seconds": (60, 3600),
    "pull_idle_timeout_seconds": (30, 600),
    "health_start_period_seconds": (5, 120),
    "idle_timeout_seconds": (30, 86400),
}
SERVICE_SPEC_CPUS_RANGE = (0.25, 16.0)
SERVICE_ENV_MAX_ENTRIES = 32
SERVICE_ENV_MAX_VALUE = 512
SERVICE_RUNTIME_ENV_ALLOWLIST_MAX = 64
SERVICE_SECRET_FILE_ALLOWLIST_MAX = 32
SERVICE_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SERVICE_SECRET_FILE_RE = re.compile(r"^/data/secrets/[A-Za-z0-9._-]{1,64}\Z")
SERVICE_ENV_DENIED_KEYS = frozenset(
    {
        "PATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "DOCKER_HOST",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "HOME",
        "TMPDIR",
        "CUDA_VISIBLE_DEVICES",
    }
)
SERVICE_ENV_DENIED_PREFIXES = ("NVIDIA_", "AMD_", "DOCKER_", "BAZARR_", "LD_")
SERVICE_CACHE_ROOTS = (
    "/cache",
    "/data",
    "/models",
    "/root/.cache",
    "/tmp/cache",
    "/var/cache",
    "/home",
)
SERVICE_TMPFS_ROOTS = ("/tmp", "/run", "/var/tmp", "/var/run", "/var/cache")
SERVICE_TMPFS_MAX_ENTRIES = 4
SERVICE_TMPFS_MAX_MB = 2048
SERVICE_TMPFS_SIZE_RE = re.compile(r"^[1-9][0-9]{0,3}[mM]$")
SERVICE_HEALTH_PATH_MAX = 128
SERVICE_GPU_HELP_MAX = 512

SETTINGS_PAGE_KEYS = frozenset(
    {
        "slug",
        "title",
        "description",
        "test_action",
        "service_capability",
        "service_field",
        "service_mode_field",
        "service_mode_value",
        "origin_field",
        "sections",
        "actions",
        "local_assets",
    }
)
SETTINGS_PAGE_SECTION_KEYS = frozenset({"id", "title", "description", "visible_when", "fields"})
SETTINGS_PAGE_FIELD_KEYS = frozenset(
    {
        "key",
        "type",
        "label",
        "description",
        "default",
        "required",
        "options",
        "min",
        "max",
        "step",
        "placeholder",
        "visible_when",
        "options_op",
        "options_depends_on",
        "download_action",
        "delete_action",
        "grant",
        "executable_names",
        "companion_names",
        "extensions",
        "origin_bound_secret",
        "host_only",
        "free_text",
        "options_autoload",
        "pattern",
        "url",
        "max_length",
        "fields",
        "min_items",
        "max_items",
        "item_label_field",
        "add_label",
    }
)
SETTINGS_PAGE_FIELD_TYPES = frozenset(
    {
        "choice",
        "text",
        "secret",
        "integer",
        "number",
        "toggle",
        "textarea",
        "model_picker",
        "service_picker",
        "object_list",
    }
)
SETTINGS_PAGE_OBJECT_LIST_SUBFIELD_TYPES = frozenset({"text", "textarea", "integer", "number", "toggle", "choice"})
SETTINGS_PAGE_STRING_TYPES = frozenset({"text", "secret", "textarea", "model_picker", "service_picker"})
SETTINGS_PAGE_ACTION_KEYS = frozenset(
    {
        "id",
        "op",
        "label",
        "network",
        "heavy",
        "description",
        "section",
        "visible_when",
        "params",
        "inputs",
        "result_field",
        "confirm",
    }
)
SETTINGS_PAGE_INPUT_KEYS = frozenset({"key", "label", "placeholder", "required", "pattern"})
SETTINGS_PAGE_RESERVED_ACTIONS = frozenset({"prepare_service", "service_status"})
SETTINGS_PAGE_ASSET_KEYS = frozenset(
    {
        "when",
        "model_field",
        "file_template",
        "dir_template",
        "required_files",
        "default_model",
        "allowed_models",
        "skip_prefix",
        "ggml_magic",
        "asset_id",
        "relative_path",
        "download_action",
    }
)
SETTINGS_PAGE_MAX_SECTIONS = 32
SETTINGS_PAGE_MAX_FIELDS = 64
SETTINGS_PAGE_MAX_ACTIONS = 16
SETTINGS_PAGE_MAX_ASSETS = 16
SETTINGS_PAGE_MAX_OBJECT_LIST_FIELDS = 24
SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS = 200
SETTINGS_PAGE_TITLE_MAX = 80
SETTINGS_PAGE_LABEL_MAX = 120
SETTINGS_PAGE_TEXT_MAX = 2048
SETTINGS_PAGE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
SETTINGS_PAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SETTINGS_PAGE_EXTENSION_RE = re.compile(r"^\.[a-z0-9]{1,16}$")
SETTINGS_PAGE_TEMPLATE_RE = re.compile(r"\{([^{}]*)\}")

_IGNORED_DIR_NAMES = frozenset({"__pycache__", "venv", "dist", "build", "node_modules"})
_IGNORED_TOP_DIRS = frozenset({"tests"})
_IGNORED_FILE_SUFFIXES = (".pyc", ".pyo", ".zip")

_STANDARD_WORKER_METHODS: frozenset[str] = frozenset(
    {
        "describe",
        "validate",
        "migrate",
        "contributions",
        "options",
        "test",
        "on_task",
        "on_event",
        "on_webhook",
        "run_action",
        "on_install",
        "on_upgrade",
        "on_uninstall",
        "on_enable",
        "on_disable",
    }
)


def _standard_worker_method_params(primary_op: str) -> dict[str, frozenset[str]]:
    return {
        "migrate": frozenset({"from_version", "settings"}),
        "options": frozenset({"field"}),
        primary_op: frozenset({"request"}),
        "on_task": frozenset({"task_id"}),
        "on_event": frozenset({"event"}),
        "on_webhook": frozenset({"request"}),
        "run_action": frozenset({"action"}),
    }


_FALLBACK_KIND_API_METHODS: dict[str, frozenset[str]] = {
    "bazarr.egress_proxy.v1": frozenset(
        {
            "describe",
            "validate",
            "migrate",
            "resolve_route",
            "get_status",
            "test",
            "run_action",
            "on_install",
            "on_upgrade",
            "on_uninstall",
            "on_enable",
            "on_disable",
        }
    ),
    "bazarr.extension.v1": frozenset(
        {
            "describe",
            "validate",
            "migrate",
            "contributions",
            "options",
            "test",
            "run",
            "on_task",
            "on_event",
            "on_webhook",
            "run_action",
            "on_install",
            "on_upgrade",
            "on_uninstall",
            "on_enable",
            "on_disable",
        }
    ),
    "bazarr.media_source.v1": _STANDARD_WORKER_METHODS | {"list_items"},
    "bazarr.notifier.v1": _STANDARD_WORKER_METHODS | {"send"},
    "bazarr.ocr_engine.v1": _STANDARD_WORKER_METHODS | {"recognize"},
    "bazarr.post_processor.v1": _STANDARD_WORKER_METHODS | {"process"},
    "bazarr.subtitle_provider.v1": frozenset(
        {
            "describe",
            "validate",
            "test",
            "search",
            "download",
            "on_install",
            "on_upgrade",
            "on_uninstall",
            "on_enable",
            "on_disable",
        }
    ),
    "bazarr.sync_engine.v1": _STANDARD_WORKER_METHODS | {"sync"},
    "bazarr.transcriber.v1": frozenset(
        {
            "describe",
            "validate",
            "options",
            "test",
            "detect_language",
            "transcribe",
            "download_model",
            "delete_model",
        }
    ),
    "bazarr.translator.v1": frozenset({"describe", "validate", "migrate", "options", "test", "translate"}),
    "bazarr.workflow.v1": frozenset(
        {
            "describe",
            "validate",
            "migrate",
            "contributions",
            "options",
            "test",
            "match",
            "run",
            "on_task",
            "on_event",
            "on_webhook",
            "run_action",
            "on_install",
            "on_upgrade",
            "on_uninstall",
            "on_enable",
            "on_disable",
        }
    ),
}

_FALLBACK_KIND_API_METHOD_PARAMS: dict[str, dict[str, frozenset[str]]] = {
    "bazarr.egress_proxy.v1": {
        "migrate": frozenset({"from_version", "settings"}),
        "run_action": frozenset({"action"}),
    },
    "bazarr.extension.v1": {
        "migrate": frozenset({"from_version", "settings"}),
        "options": frozenset({"field"}),
        "run": frozenset({"request"}),
        "on_task": frozenset({"task_id"}),
        "on_event": frozenset({"event"}),
        "on_webhook": frozenset({"request"}),
        "run_action": frozenset({"action"}),
    },
    "bazarr.media_source.v1": _standard_worker_method_params("list_items"),
    "bazarr.notifier.v1": _standard_worker_method_params("send"),
    "bazarr.ocr_engine.v1": _standard_worker_method_params("recognize"),
    "bazarr.post_processor.v1": _standard_worker_method_params("process"),
    "bazarr.subtitle_provider.v1": {
        "search": frozenset({"video", "languages"}),
        "download": frozenset({"subtitle"}),
    },
    "bazarr.sync_engine.v1": _standard_worker_method_params("sync"),
    "bazarr.transcriber.v1": {
        "options": frozenset({"field"}),
        "detect_language": frozenset({"request"}),
        "transcribe": frozenset({"request"}),
        "download_model": frozenset({"model"}),
        "delete_model": frozenset({"model"}),
    },
    "bazarr.translator.v1": {
        "migrate": frozenset({"from_version", "settings", "connections"}),
        "options": frozenset({"field"}),
        "translate": frozenset({"request"}),
    },
    "bazarr.workflow.v1": {
        "migrate": frozenset({"from_version", "settings"}),
        "options": frozenset({"field"}),
        "match": frozenset({"request"}),
        "run": frozenset({"request"}),
        "on_task": frozenset({"task_id"}),
        "on_event": frozenset({"event"}),
        "on_webhook": frozenset({"request"}),
        "run_action": frozenset({"action"}),
    },
}


class ManifestValidationError(ValueError):
    """Raised when a plugin or provider manifest violates the contract."""


@dataclass(frozen=True)
class DependencyRequirement:
    name: str
    version: str
    hashes: tuple[str, ...]

    @property
    def pip_line(self) -> str:
        hashes = " ".join(f"--hash={item}" for item in self.hashes)
        return f"{self.name}=={self.version} {hashes}".strip()


@dataclass(frozen=True)
class Extends:
    plugin_id: str
    capability: str


@dataclass(frozen=True)
class ArchiveAsset:
    url: str
    sha256: str
    size: int
    format: str
    entrypoint: str


@dataclass(frozen=True)
class ValidatedManifest:
    """Normalized summary of a validated schema-1 or schema-2 manifest."""

    raw: dict[str, Any]
    schema_version: int
    plugin_id: str
    kind: str
    kind_api: str
    name: str
    version: str
    min_host_version: str | None = None
    min_sdk_version: str | None = None
    platforms: tuple[str, ...] = (ANY_PLATFORM,)
    artifact: str = PYTHON_BUNDLE
    process: str = STDIO_WORKER
    entry_module: str = ""
    entry_class: str = ""
    permissions: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    requires_option_slot: str | None = None
    requires_provides: tuple[str, ...] = ()
    provides: tuple[str, ...] = ()
    extends: Extends | None = None
    endpoints: tuple[str, ...] = ()
    python_tags: tuple[str, ...] = ()
    settings_version: int | None = None
    settings_fields: tuple[dict[str, Any], ...] = ()
    ui: dict[str, Any] | None = None
    oci_image: str | None = None
    oci_index_digest: str | None = None
    archives: tuple[tuple[str, ArchiveAsset], ...] = ()
    memory_request: int | None = None
    files: dict[str, str] | None = None
    bundle_sha256: str = ""
    source_type: str = ""
    source_repo: str = ""
    source_ref: str = ""
    source_commit: str = ""
    source_path: str = ""
    trusted: bool = False
    dependency_requirements: tuple[DependencyRequirement, ...] = ()


def normalize_package_name(name: str) -> str:
    """Return PEP 503 normalized distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_wheel_filename(filename: str) -> tuple[str, str] | None:
    """Return ``(normalized_name, version)`` for a wheel filename, or ``None``."""
    if not isinstance(filename, str) or "/" in filename or "\\" in filename:
        return None
    match = WHEEL_FILENAME_RE.match(filename)
    if match is None:
        return None
    return normalize_package_name(match.group("name")), match.group("version").replace("_", "-")


def dump_manifest(data: Mapping[str, Any]) -> str:
    """Serialize a manifest deterministically with sorted keys and trailing newline."""
    return json.dumps(dict(data), indent=2, sort_keys=True) + "\n"


def read_manifest(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and parse a JSON manifest file."""
    target = Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ManifestValidationError(f"missing manifest file: {target}") from exc
    except json.JSONDecodeError as exc:
        raise ManifestValidationError(f"invalid JSON in {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestValidationError(f"{target} must contain a JSON object")
    return raw


def find_manifest_path(directory: str | os.PathLike[str]) -> Path:
    """Return ``plugin.json`` or ``provider.json`` directly inside ``directory``."""
    root = Path(directory)
    if not root.is_dir():
        raise ManifestValidationError(f"not a directory: {root}")
    plugin_path = root / PLUGIN_MANIFEST_FILE
    provider_path = root / PROVIDER_MANIFEST_FILE
    if plugin_path.is_symlink():
        raise ManifestValidationError(f"symlink not allowed: {PLUGIN_MANIFEST_FILE}")
    if provider_path.is_symlink():
        raise ManifestValidationError(f"symlink not allowed: {PROVIDER_MANIFEST_FILE}")
    has_plugin = plugin_path.is_file()
    has_provider = provider_path.is_file()
    if has_plugin and has_provider:
        raise ManifestValidationError(f"{root} contains both {PLUGIN_MANIFEST_FILE} and {PROVIDER_MANIFEST_FILE}")
    if has_plugin:
        return plugin_path
    if has_provider:
        return provider_path
    raise ManifestValidationError(f"{root} must contain {PLUGIN_MANIFEST_FILE} or {PROVIDER_MANIFEST_FILE}")


def file_sha256(path: str | os.PathLike[str]) -> str:
    """Return lowercase hexadecimal SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bundle_sha256_bytes(entries: Mapping[str, bytes]) -> str:
    """Compute ``bundle_sha256`` over an in-memory ``{relative_path: data}`` map.

    Matches ``bazarr/provider_hub/bundle.py`` and catalog tooling byte-for-byte.
    """
    digest = hashlib.sha256()
    for relative_path in sorted(entries):
        data = entries[relative_path]
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def validate_file_path(path: Any, *, python_only: bool = True) -> str:
    """Validate and normalize a manifest-declared relative POSIX file path."""
    if not isinstance(path, str) or not path:
        raise ManifestValidationError("manifest files must use non-empty relative paths")
    if path.startswith("/") or "\\" in path or "\x00" in path:
        raise ManifestValidationError(f"unsafe file path: {path}")
    parsed = PurePosixPath(path)
    if any(part in ("", ".", "..") for part in parsed.parts):
        raise ManifestValidationError(f"unsafe file path: {path}")
    normalized = parsed.as_posix()
    if normalized in RESERVED_BUNDLE_FILES:
        raise ManifestValidationError(f"{normalized} is reserved and must not be listed in files")
    if python_only and parsed.suffix != ".py":
        raise ManifestValidationError(f"only .py files are allowed: {path}")
    return normalized


def bundle_sha256(manifest: Mapping[str, Any], root: str | os.PathLike[str]) -> str:
    """Compute ``bundle_sha256`` for the files declared in ``manifest`` under ``root``."""
    root_path = Path(root).resolve()
    files = manifest.get("files") if isinstance(manifest, Mapping) else None
    if not isinstance(files, Mapping):
        raise ManifestValidationError("files must be an object")
    digest = hashlib.sha256()
    for relative_path in sorted(files):
        safe_path = validate_file_path(relative_path, python_only=False)
        file_path = root_path / safe_path
        try:
            resolved = file_path.resolve(strict=False)
        except OSError as exc:
            raise ManifestValidationError(f"invalid bundle path: {relative_path}") from exc
        if root_path not in resolved.parents:
            raise ManifestValidationError(f"path escapes bundle root: {relative_path}")
        if file_path.is_symlink():
            raise ManifestValidationError(f"symlink not allowed: {relative_path}")
        if not file_path.is_file():
            raise ManifestValidationError(f"missing declared file: {relative_path}")
        data = file_path.read_bytes()
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _is_ignored_dir_parts(parts: tuple[str, ...], *, include_tests: bool = False) -> bool:
    if not parts:
        return True
    if not include_tests and parts[0] in _IGNORED_TOP_DIRS:
        return True
    for part in parts[:-1]:
        if part.startswith(".") or part in _IGNORED_DIR_NAMES:
            return True
    return False


def _is_ignored_rel_parts(parts: tuple[str, ...], *, include_tests: bool = False) -> bool:
    if _is_ignored_dir_parts(parts, include_tests=include_tests):
        return True
    filename = parts[-1]
    if filename.startswith("."):
        return True
    if filename.endswith(_IGNORED_FILE_SUFFIXES):
        return True
    return False


def discover_bundle_files(
    root: str | os.PathLike[str],
    *,
    schema_version: int = SCHEMA_VERSION_PLUGIN,
    include_tests: bool = False,
) -> list[str]:
    """Return sorted relative POSIX paths of bundle payload files under ``root``."""
    root_path = Path(root).resolve()
    files: list[str] = []
    for path in sorted(root_path.rglob("*")):
        rel = path.relative_to(root_path)
        parts = rel.parts
        if _is_ignored_dir_parts(parts, include_tests=include_tests):
            continue
        if path.is_symlink():
            raise ManifestValidationError(f"symlink not allowed: {rel.as_posix()}")
        if _is_ignored_rel_parts(parts, include_tests=include_tests):
            continue
        if not path.is_file():
            continue
        posix = rel.as_posix()
        if posix in RESERVED_BUNDLE_FILES:
            continue
        if schema_version == SCHEMA_VERSION_PROVIDER and path.suffix != ".py":
            continue
        files.append(posix)
    return sorted(files)


def parse_schema_version(value: Any) -> int:
    """Return validated ``schema_version`` (1 or 2), rejecting booleans and other types."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value not in (SCHEMA_VERSION_PROVIDER, SCHEMA_VERSION_PLUGIN)
    ):
        raise ManifestValidationError("schema_version must be 1 or 2")
    return value


def compute_manifest_hashes(
    manifest: Mapping[str, Any],
    root: str | os.PathLike[str],
    *,
    schema_version: int | None = None,
) -> tuple[dict[str, str], str]:
    """Compute ``(files, bundle_sha256)`` for a plugin or provider directory."""
    root_path = Path(root).resolve()
    version = schema_version
    if version is None:
        raw_version = manifest.get("schema_version")
        if (
            not isinstance(raw_version, bool)
            and isinstance(raw_version, int)
            and raw_version in (SCHEMA_VERSION_PROVIDER, SCHEMA_VERSION_PLUGIN)
        ):
            version = raw_version
        else:
            version = SCHEMA_VERSION_PLUGIN
    rel_files = discover_bundle_files(root_path, schema_version=version)
    files = {rel: file_sha256(root_path / rel) for rel in rel_files}
    digest = bundle_sha256({"files": files}, root_path)
    return files, digest


def refresh_manifest_hashes(
    directory: str | os.PathLike[str],
    *,
    write: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Compute refreshed ``files`` and ``bundle_sha256`` for ``directory``."""
    root = Path(directory).resolve()
    manifest_path = find_manifest_path(root)
    manifest = read_manifest(manifest_path)
    schema_version = parse_schema_version(manifest.get("schema_version"))
    files, digest = compute_manifest_hashes(manifest, root, schema_version=schema_version)
    updated = dict(manifest)
    updated["files"] = files
    updated["bundle_sha256"] = digest
    if write:
        tmp_path = manifest_path.with_name(f".{manifest_path.name}.tmp.{os.getpid()}")
        try:
            tmp_path.write_text(dump_manifest(updated), encoding="utf-8")
            os.replace(tmp_path, manifest_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    return manifest_path, updated


def _load_kind_api_tables() -> tuple[dict[str, frozenset[str]], dict[str, dict[str, frozenset[str]]]]:
    methods = {k: set(v) for k, v in _FALLBACK_KIND_API_METHODS.items()}
    params = {k: dict(v) for k, v in _FALLBACK_KIND_API_METHOD_PARAMS.items()}
    try:
        from . import kinds as sdk_kinds
    except Exception:
        return {k: frozenset(v) for k, v in methods.items()}, params
    known = getattr(sdk_kinds, "known_kind_apis", None)
    getter = getattr(sdk_kinds, "get_kind", None)
    if not callable(known) or not callable(getter):
        return {k: frozenset(v) for k, v in methods.items()}, params
    try:
        raw_apis = known()
        kind_apis = [str(api) for api in raw_apis] if isinstance(raw_apis, (list, tuple, set, frozenset)) else []
    except Exception:
        return {k: frozenset(v) for k, v in methods.items()}, params
    for kind_api in kind_apis:
        try:
            spec = getter(kind_api)
        except Exception:
            continue
        spec_methods = getattr(spec, "methods", None)
        if spec is None or not isinstance(spec_methods, Mapping):
            continue
        methods.setdefault(kind_api, set()).update(spec_methods)
        params[kind_api] = {
            name: frozenset(p for p in getattr(method, "params", ()) if p != "config")
            for name, method in spec_methods.items()
            if any(p != "config" for p in getattr(method, "params", ()))
        }
    return {k: frozenset(v) for k, v in methods.items()}, params


def _require_mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ManifestValidationError(f"{field} must be an object")
    return value


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestValidationError(f"{field} must be a non-empty string")
    return value


def _validate_sha256(value: Any, field: str) -> str:
    text = _text(value, field)
    if not HEX_SHA256_RE.match(text):
        raise ManifestValidationError(f"{field} must be a SHA-256 hex digest")
    return text.lower()


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ManifestValidationError(f"{field} must be a list of strings")
    if len(set(value)) != len(value):
        raise ManifestValidationError(f"{field} must not repeat a value")
    return list(value)


def _capabilities(value: Any, field: str) -> tuple[str, ...]:
    items = _string_list(value, field)
    for item in items:
        if not CAPABILITY_RE.match(item):
            raise ManifestValidationError(f"{field} entry {item!r} must look like name.v1")
    return tuple(items)


def _validate_option_slot(value: Any, field: str = "requires_option_slot") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ManifestValidationError(f"{field} must be a non-empty slot key string")
    if value in RESERVED_OPTION_SLOTS:
        raise ManifestValidationError(f"{field} cannot use reserved name {value!r}")
    if not OPTION_SLOT_RE.match(value):
        raise ManifestValidationError(f"{field} entry {value!r} must match ^[a-z][a-z0-9_-]{{0,63}}$")
    return value


def _validate_requires_provides(value: Any, field: str = "requires_provides") -> tuple[str, ...]:
    items = _string_list(value, field)
    for item in items:
        if not item.strip():
            raise ManifestValidationError(f"{field} entries must be non-empty strings")
        if not CAPABILITY_RE.match(item):
            raise ManifestValidationError(f"{field} entry {item!r} must look like name.v1")
        if item.startswith(HOST_CAPABILITY_PREFIX):
            raise ManifestValidationError(f"{field} entry {item!r} must be a plugin capability, not a host capability")
    return tuple(items)


def _validate_semver(value: Any, field: str) -> str:
    text = _text(value, field)
    if not SEMVER_RE.match(text):
        raise ManifestValidationError(f"{field} must be a semantic version such as 2.8.0")
    return text


def _validate_bundle_version(value: Any, field: str = "version") -> str:
    text = _text(value, field)
    if not EXACT_VERSION_RE.match(text) or text in (".", "..") or any(sep in text for sep in ("/", "\\")):
        raise ManifestValidationError(
            f"{field} must be a safe identifier (letters, digits, '.', '_', '-', '+', '!', '~')"
        )
    return text


def _validate_source_path(path: Any) -> str:
    if path in (None, ""):
        return ""
    if not isinstance(path, str):
        raise ManifestValidationError("source.path must be a relative path")
    if path.startswith("/") or "\\" in path or "\x00" in path:
        raise ManifestValidationError(f"unsafe source path: {path}")
    parsed = PurePosixPath(path)
    if any(part in ("", ".", "..") for part in parsed.parts):
        raise ManifestValidationError(f"unsafe source path: {path}")
    return parsed.as_posix()


def _validate_source(
    raw_source: Any,
    *,
    bundle_digest: str,
    allow_local_source: bool,
) -> tuple[str, str, str, str, str, bool]:
    if raw_source is None:
        if allow_local_source:
            commit = bundle_digest[:40] if bundle_digest else LOCAL_COMMIT_PLACEHOLDER
            return "local", "", "local", commit, "", False
        raise ManifestValidationError("source must be an object")
    source = _require_mapping(raw_source, "source")
    source_type = source.get("type")
    if source_type == "local" and allow_local_source:
        raw_commit = source.get("commit")
        if raw_commit is not None:
            if not isinstance(raw_commit, str) or not HEX_COMMIT_RE.match(raw_commit.strip()):
                raise ManifestValidationError("source.commit must be a 40-character hex commit SHA")
            commit = raw_commit.strip().lower()
        else:
            commit = bundle_digest[:40] if bundle_digest else LOCAL_COMMIT_PLACEHOLDER
        return "local", "", "local", commit, "", False
    if source_type != "github":
        raise ManifestValidationError(
            "source.type must be github or local" if allow_local_source else "source.type must be github"
        )
    repo = _text(source.get("repo"), "source.repo")
    if repo.count("/") != 1:
        raise ManifestValidationError("source.repo must be owner/repo")
    ref = _text(source.get("ref"), "source.ref")
    commit = _text(source.get("commit"), "source.commit")
    if not HEX_COMMIT_RE.match(commit):
        raise ManifestValidationError("source.commit must be an immutable commit SHA")
    source_path = _validate_source_path(source.get("path") or source.get("bundle_path") or "")
    return "github", repo, ref, commit.lower(), source_path, bool(source.get("trusted", False))


def _validate_dependencies(raw_dependencies: Any) -> tuple[DependencyRequirement, ...]:
    dependencies = _require_mapping(raw_dependencies, "dependencies")
    requirements = dependencies.get("requirements", [])
    if requirements is None:
        requirements = []
    if not isinstance(requirements, list):
        raise ManifestValidationError("dependencies.requirements must be a list")
    validated: list[DependencyRequirement] = []
    for item in requirements:
        if not isinstance(item, dict):
            raise ManifestValidationError("dependency must be an object")
        name = _text(item.get("name"), "dependency.name")
        version = _text(item.get("version"), "dependency.version")
        hashes = item.get("hashes")
        if ";" in name or name.startswith(("git+", "http:", "https:", "file:")):
            raise ManifestValidationError(f"unsafe dependency name: {name}")
        if not PACKAGE_RE.match(name):
            raise ManifestValidationError(f"unsafe dependency name: {name}")
        if not EXACT_VERSION_RE.match(version) or any(op in version for op in ("<", ">", "=", "*")):
            raise ManifestValidationError(f"dependency {name} must be pinned to an exact version")
        if not isinstance(hashes, list) or not hashes:
            raise ManifestValidationError(f"dependency {name} must include at least one SHA-256 hash")
        normalized_hashes: list[str] = []
        for digest in hashes:
            if not isinstance(digest, str) or not digest.startswith("sha256:"):
                raise ManifestValidationError(f"dependency {name} has an invalid hash")
            _validate_sha256(digest.removeprefix("sha256:"), f"dependency {name} hash")
            normalized_hashes.append(digest.lower())
        validated.append(DependencyRequirement(name=name, version=version, hashes=tuple(normalized_hashes)))
    return tuple(validated)


def _validate_config_schema(config_schema: Any, secret_fields: list[str]) -> None:
    schema = _require_mapping(config_schema, "config_schema")
    if schema.get("type") != "object":
        raise ManifestValidationError("config_schema.type must be object")
    if any(key in schema for key in DISALLOWED_CONFIG_SCHEMA_KEYS):
        raise ManifestValidationError("config_schema contains unsupported composition keys")
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        raise ManifestValidationError("config_schema.properties must be an object")
    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise ManifestValidationError("config_schema.required must be a string list")
    for key, field in properties.items():
        if not isinstance(key, str) or not CONFIG_KEY_RE.match(key):
            raise ManifestValidationError(f"config key is invalid: {key}")
        if not isinstance(field, dict):
            raise ManifestValidationError(f"config field {key} must be an object")
        if any(item in field for item in DISALLOWED_CONFIG_SCHEMA_KEYS | {"properties"}):
            raise ManifestValidationError(f"config field {key} contains unsupported nested schema")
        if field.get("type") not in SUPPORTED_CONFIG_TYPES:
            raise ManifestValidationError(f"config field {key} has unsupported type")
        enum = field.get("enum")
        if enum is not None:
            if not isinstance(enum, list) or not enum:
                raise ManifestValidationError(f"config field {key} enum must be a non-empty list")
            if any(not isinstance(item, (str, int, float, bool)) for item in enum):
                raise ManifestValidationError(f"config field {key} enum must use scalar values")
    for key in required:
        if key not in properties:
            raise ManifestValidationError(f"required config field is not declared: {key}")
    for key in secret_fields:
        field = properties.get(key)
        if field is None:
            raise ManifestValidationError(f"secret field is not declared in config_schema: {key}")
        if field.get("type") != "string":
            raise ManifestValidationError(f"secret field must be a string: {key}")


def _validate_platforms(value: Any) -> tuple[str, ...]:
    if value is None:
        return (ANY_PLATFORM,)
    items = _string_list(value, "platforms")
    if not items:
        raise ManifestValidationError("platforms must not be empty")
    unknown = sorted(set(items) - PLATFORMS)
    if unknown:
        raise ManifestValidationError(f"platforms names an unknown platform: {', '.join(unknown)}")
    if ANY_PLATFORM in items and len(items) > 1:
        raise ManifestValidationError("platforms lists 'any' together with specific platforms")
    return tuple(items)


def _validate_runtime(value: Any) -> tuple[str, str]:
    if value is None:
        return PYTHON_BUNDLE, STDIO_WORKER
    if not isinstance(value, dict):
        raise ManifestValidationError("runtime must be an object")
    artifact = _text(value.get("artifact"), "runtime.artifact")
    process = _text(value.get("process"), "runtime.process")
    if (artifact, process) not in RUNTIME_COMBINATIONS:
        raise ManifestValidationError(f"runtime {artifact} run as {process} is not a supported combination")
    return artifact, process


def _validate_oci_pin(value: Any, artifact: str) -> tuple[str | None, str | None]:
    if artifact != OCI:
        return None, None
    image = value.get("image")
    if not isinstance(image, str) or not image:
        raise ManifestValidationError("runtime.image must name the image an oci runtime starts")
    if "@" in image:
        raise ManifestValidationError("runtime.image must not carry a digest: put it in runtime.index_digest")
    last = image.rsplit("/", 1)[-1]
    if ":" in last:
        raise ManifestValidationError("runtime.image must not name a tag: pin the image with runtime.index_digest")
    if len(image) > OCI_IMAGE_MAX_CHARS or not OCI_IMAGE_RE.fullmatch(image):
        raise ManifestValidationError("runtime.image must be an image name such as ghcr.io/owner/name")
    digest = value.get("index_digest")
    if not isinstance(digest, str) or not digest:
        raise ManifestValidationError("runtime.index_digest is required for an oci runtime")
    if not OCI_INDEX_DIGEST_RE.fullmatch(digest):
        raise ManifestValidationError(
            "runtime.index_digest must be a sha256 digest written as sha256:<64 lowercase hex digits>"
        )
    return image, digest


def _validate_archive_url(url: Any, plat: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ManifestValidationError(f"runtime.archives.{plat}.url must be a non-empty https URL")
    if len(url) > ARCHIVE_MAX_URL_CHARS or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ManifestValidationError(f"runtime.archives.{plat}.url must be a clean https URL")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ManifestValidationError(f"runtime.archives.{plat}.url must use https with a host name and no credentials")
    return url


def _validate_archive_entrypoint(entrypoint: Any, plat: str) -> str:
    if (
        not isinstance(entrypoint, str)
        or not entrypoint.strip()
        or "\\" in entrypoint
        or "\x00" in entrypoint
        or entrypoint.startswith("/")
        or any(part in ("", ".", "..") for part in entrypoint.split("/"))
    ):
        raise ManifestValidationError(f"runtime.archives.{plat}.entrypoint must be a relative POSIX path")
    pure = PurePosixPath(entrypoint)
    if pure.is_absolute() or ".." in pure.parts:
        raise ManifestValidationError(f"runtime.archives.{plat}.entrypoint must be a relative POSIX path")
    return pure.as_posix()


def _validate_archive_pins(
    value: Any,
    artifact: str,
    process: str,
    platforms: tuple[str, ...],
) -> tuple[tuple[tuple[str, ArchiveAsset], ...], int | None]:
    memory_request: int | None = None
    if isinstance(value, dict) and value.get("memory_request") is not None:
        raw_mem = value["memory_request"]
        if not isinstance(raw_mem, int) or isinstance(raw_mem, bool) or not 1 <= raw_mem <= MEMORY_REQUEST_MAX_BYTES:
            raise ManifestValidationError(
                f"runtime.memory_request must be an integer between 1 and {MEMORY_REQUEST_MAX_BYTES}"
            )
        memory_request = raw_mem
    if artifact != ARCHIVE or process != "daemon":
        return (), memory_request
    raw_archives = value.get("archives") if isinstance(value, dict) else None
    if not isinstance(raw_archives, dict) or not raw_archives:
        raise ManifestValidationError("runtime.archives is required for an archive daemon plugin")
    unknown = sorted(set(raw_archives) - PLATFORMS)
    if unknown:
        raise ManifestValidationError(f"runtime.archives names an unknown platform: {', '.join(unknown)}")
    if set(raw_archives) != set(platforms):
        raise ManifestValidationError("runtime.archives must declare one asset for each platform in platforms")
    assets: list[tuple[str, ArchiveAsset]] = []
    for plat in sorted(raw_archives):
        item = raw_archives[plat]
        if not isinstance(item, dict):
            raise ManifestValidationError(f"runtime.archives.{plat} must be an object")
        url = _validate_archive_url(item.get("url"), plat)
        sha = item.get("sha256")
        if not isinstance(sha, str) or not LOWER_SHA256_RE.fullmatch(sha):
            raise ManifestValidationError(f"runtime.archives.{plat}.sha256 must be 64 lowercase hex digits")
        size = item.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= ARCHIVE_MAX_SIZE:
            raise ManifestValidationError(
                f"runtime.archives.{plat}.size must be an integer between 1 and {ARCHIVE_MAX_SIZE}"
            )
        fmt = item.get("format")
        if not isinstance(fmt, str) or fmt not in ARCHIVE_FORMATS:
            raise ManifestValidationError(
                f"runtime.archives.{plat}.format must be one of: {', '.join(sorted(ARCHIVE_FORMATS))}"
            )
        entrypoint = _validate_archive_entrypoint(item.get("entrypoint"), plat)
        assets.append((plat, ArchiveAsset(url=url, sha256=sha, size=size, format=fmt, entrypoint=entrypoint)))
    return tuple(assets), memory_request


def _validate_endpoints(value: Any, field: str = "endpoints") -> tuple[str, ...]:
    items = _string_list(value, field)
    for item in items:
        match = ENDPOINT_RE.match(item)
        if not match or int(match.group("port")) > 65535:
            raise ManifestValidationError(f"{field} entry {item!r} must be an origin written as scheme://host:port")
    return tuple(sorted(items))


def _validate_permissions(value: Any) -> tuple[str, ...]:
    items = _string_list(value, "permissions")
    unknown = sorted(set(items) - PERMISSIONS)
    if unknown:
        raise ManifestValidationError(f"permissions names an unknown permission: {', '.join(unknown)}")
    return tuple(sorted(items))


def _validate_python_tags(value: Any) -> tuple[str, ...]:
    items = _string_list(value, "python_tags")
    for item in items:
        if not PYTHON_TAG_RE.match(item):
            raise ManifestValidationError(f"python_tags entry {item!r} must be a tag such as cp314 or py3")
    return tuple(items)


def _validate_extends(value: Any) -> Extends | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ManifestValidationError("extends must be an object with id and capability")
    plugin_id = _text(value.get("id"), "extends.id")
    if not PLUGIN_ID_RE.match(plugin_id):
        raise ManifestValidationError("extends.id must be a plugin id")
    capability = _text(value.get("capability"), "extends.capability")
    if not CAPABILITY_RE.match(capability) or capability.startswith(HOST_CAPABILITY_PREFIX):
        raise ManifestValidationError("extends.capability must be a plugin capability such as ai_translator.backend.v1")
    return Extends(plugin_id=plugin_id, capability=capability)


def _validate_login(manifest: Mapping[str, Any], permissions: tuple[str, ...]) -> None:
    if "login" not in manifest or manifest["login"] is None:
        return
    login = manifest["login"]
    if not isinstance(login, dict):
        raise ManifestValidationError("login must be an object with argv, flow and paths")
    unknown = sorted(str(key) for key in login if key not in LOGIN_KEYS)
    if unknown:
        raise ManifestValidationError(f"login names an unknown key: {', '.join(unknown)}")
    if not LOGIN_KEYS <= set(login):
        raise ManifestValidationError("login must name argv, flow and paths")
    if not isinstance(login["flow"], str) or login["flow"] not in LOGIN_FLOWS:
        raise ManifestValidationError("login.flow must be one of device_code or paste_code")
    argv = login["argv"]
    if (
        not isinstance(argv, list)
        or not 1 <= len(argv) <= 64
        or not all(isinstance(arg, str) and arg and "\x00" not in arg for arg in argv)
    ):
        raise ManifestValidationError("login.argv must be a list of 1 to 64 non-empty strings without NUL bytes")
    paths = login["paths"]
    if not isinstance(paths, list) or not paths:
        raise ManifestValidationError("login.paths must be a non-empty list of relative paths")
    for path in paths:
        if (
            not isinstance(path, str)
            or path.startswith("/")
            or "\\" in path
            or any(part in ("", "..") for part in path.split("/"))
        ):
            raise ManifestValidationError(
                f"login.paths entry {path!r} must be a relative POSIX path with no empty or '..' segment"
            )
    if "interactive_login" not in permissions:
        raise ManifestValidationError("login needs the interactive_login permission")


def _validate_field_list(
    fields: Any,
    where: str,
    *,
    host_keys: frozenset[str] = frozenset(),
    allow_constraints: bool = False,
) -> tuple[dict[str, Any], ...]:
    if not isinstance(fields, list):
        raise ManifestValidationError(f"{where} must be a list")
    seen: set[str] = set()
    for index, item in enumerate(fields):
        if not isinstance(item, dict):
            raise ManifestValidationError(f"{where}[{index}] must be an object")
        key = item.get("key")
        if not isinstance(key, str) or not SETTING_KEY_RE.match(key):
            raise ManifestValidationError(f"{where}[{index}].key is invalid")
        if key in seen:
            raise ManifestValidationError(f"settings field {key} is declared twice")
        seen.add(key)
        if item.get("type") not in SETTING_TYPES:
            raise ManifestValidationError(f"settings field {key} has an unsupported type")
        if item.get("secret") is True and item.get("type") not in SECRET_FLAG_TYPES:
            raise ManifestValidationError(
                f"settings field {key} is marked secret, which only a text, secret, or key_list field can be"
            )
        if key in host_keys and (
            item.get("type") == "secret" or item.get("secret") is True or item.get("destination") is True
        ):
            raise ManifestValidationError(
                f"settings field {key} is kept by the host as a plain value and cannot be a secret or an address"
            )
    declared = {item["key"]: item for item in fields}
    for item in fields:
        if "forbidden_if" not in item:
            continue
        name = f"{where}.{item['key']}.forbidden_if"
        if not allow_constraints:
            raise ManifestValidationError(f"{name} is only supported on translator connection fields")
        condition = item["forbidden_if"]
        if (
            item["type"] != "list"
            or item.get("secret") is True
            or not isinstance(condition, dict)
            or set(condition) != {"key", "equals"}
            or not isinstance(condition["key"], str)
            or not isinstance(condition["equals"], str)
            or not condition["equals"].strip()
        ):
            raise ManifestValidationError(f"{name} needs a public list, key and nonempty equals")
        required = item.get("required")
        if (required is not None and required is not False) or item.get("default") not in (None, []):
            raise ManifestValidationError(f"{name} needs an optional clearable list with no default entries")
        minima = (item.get("min"), item.get("min_items"), item.get("minItems"))
        max_items = item.get("max_items")
        if any(val is not None and (type(val) not in (int, float) or val != 0) for val in minima) or (
            max_items is not None and (type(max_items) is not int or max_items < 0)
        ):
            raise ManifestValidationError(f"{name} needs a clearable list with limits that allow zero entries")
        if (
            "const" in item
            or "enum" in item
            or item.get("items") not in (None, [])
            or item.get("choices") not in (None, [])
        ):
            raise ManifestValidationError(f"{name} needs a clearable list without fixed values")
        controller = declared.get(condition["key"], {})
        choices = controller.get("choices")
        if controller.get("type") != "choice" or not isinstance(choices, list):
            raise ManifestValidationError(f"{name} must name a declared choice field")
        values: set[str] = set()
        for choice in choices:
            if isinstance(choice, dict):
                title, sets = choice.get("label"), choice.get("sets")
                if (title is not None and not isinstance(title, str)) or (
                    sets is not None and not isinstance(sets, dict)
                ):
                    raise ManifestValidationError(f"{name} controller has an invalid choice")
                choice = choice.get("value")
            if not isinstance(choice, str) or not choice.strip() or choice in values:
                raise ManifestValidationError(f"{name} controller needs distinct nonempty choice values")
            values.add(choice)
        if condition["equals"] not in values:
            raise ManifestValidationError(f"{name} must name a declared choice value")
    return tuple(dict(item) for item in fields)


def _validate_settings(manifest: Mapping[str, Any]) -> tuple[int | None, tuple[dict[str, Any], ...]]:
    settings = manifest.get("settings")
    settings_version = manifest.get("settings_version")
    if settings is None:
        if settings_version is not None:
            if manifest.get("settings_page") is None:
                raise ManifestValidationError("settings_version is set but there are no settings")
            if isinstance(settings_version, bool) or not isinstance(settings_version, int) or settings_version < 1:
                raise ManifestValidationError("settings_version must be a positive integer")
            return settings_version, ()
        return None, ()
    if not isinstance(settings, dict):
        raise ManifestValidationError("settings must be an object")
    if isinstance(settings_version, bool) or not isinstance(settings_version, int) or settings_version < 1:
        raise ManifestValidationError("settings_version must be a positive integer when settings are declared")
    fields = _validate_field_list(settings.get("fields"), "settings.fields")
    types = settings.get("backend_types")
    if types is not None:
        if not isinstance(types, dict):
            raise ManifestValidationError("settings.backend_types must be an object")
        for type_id in sorted(types):
            definition = types[type_id]
            if not isinstance(type_id, str) or not SETTING_KEY_RE.match(type_id) or not isinstance(definition, dict):
                raise ManifestValidationError(f"settings.backend_types.{type_id} must be an object under a type id")
            _validate_endpoints(definition.get("endpoints"), f"settings.backend_types.{type_id}.endpoints")
            _validate_field_list(
                definition.get("fields") or [],
                f"settings.backend_types.{type_id}.fields",
                host_keys=BACKEND_HOST_FIELD_KEYS,
                allow_constraints=manifest.get("kind") == TRANSLATOR,
            )
    return settings_version, fields


def _spec_container_path(path: Any) -> bool:
    if not isinstance(path, str) or not path.startswith("/") or path == "/" or len(path) > 256:
        return False
    if any(ch.isspace() or ch in "\\,:\x00" for ch in path):
        return False
    return not any(part in ("", ".", "..") for part in path[1:].split("/"))


def _under_roots(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == root or path.startswith(root + "/") for root in roots)


def _validate_service_spec(
    manifest: Mapping[str, Any],
    kind: str,
    artifact: str,
    process: str,
    permissions: tuple[str, ...] = (),
) -> None:
    spec = manifest.get("service_spec")
    if spec is None:
        return
    if kind != SERVICE or (artifact, process) != (OCI, "daemon"):
        raise ManifestValidationError("service_spec is only allowed on a service plugin with an (oci, daemon) runtime")
    if not isinstance(spec, dict):
        raise ManifestValidationError("service_spec must be an object")
    unknown = sorted(str(key) for key in spec if key not in SERVICE_SPEC_KEYS)
    if unknown:
        raise ManifestValidationError(f"service_spec names an unknown key: {', '.join(unknown)}")
    missing = sorted(SERVICE_SPEC_REQUIRED_KEYS - set(spec))
    if missing:
        raise ManifestValidationError(f"service_spec must declare {', '.join(missing)}")
    for key, (low, high) in SERVICE_SPEC_INT_RANGES.items():
        if key in spec:
            val = spec[key]
            if isinstance(val, bool) or not isinstance(val, int) or not low <= val <= high:
                raise ManifestValidationError(f"service_spec.{key} must be an integer from {low} to {high}")
    if "control_port" in spec and spec["control_port"] == spec["port"]:
        raise ManifestValidationError("service_spec.control_port must differ from service_spec.port")
    health_mode = spec.get("health_mode", "http_python")
    if not isinstance(health_mode, str) or health_mode not in SERVICE_HEALTH_MODES:
        raise ManifestValidationError(
            f"service_spec.health_mode must be one of {', '.join(sorted(SERVICE_HEALTH_MODES))}"
        )
    if "health_path" in spec:
        health_path = spec["health_path"]
        if (
            not isinstance(health_path, str)
            or not health_path.startswith("/")
            or len(health_path) > SERVICE_HEALTH_PATH_MAX
            or ".." in health_path
            or any(ch.isspace() or ch in "?#\\\x00" for ch in health_path)
        ):
            raise ManifestValidationError(
                f"service_spec.health_path must be an absolute URL path of at most {SERVICE_HEALTH_PATH_MAX} characters"
            )
    elif health_mode == "http_python":
        raise ManifestValidationError("service_spec must declare health_path when health_mode is http_python")
    if spec["gpu_profile"] not in SERVICE_GPU_PROFILES:
        raise ManifestValidationError(
            f"service_spec.gpu_profile must be one of {', '.join(sorted(SERVICE_GPU_PROFILES))}"
        )
    network_profile = spec.get("network_profile", "none")
    if not isinstance(network_profile, str) or network_profile not in SERVICE_NETWORK_PROFILES:
        raise ManifestValidationError(
            f"service_spec.network_profile must be one of {', '.join(sorted(SERVICE_NETWORK_PROFILES))}"
        )
    if network_profile == "vpn_tunnel" and "vpn_tunnel" not in permissions:
        raise ManifestValidationError(
            "service_spec.network_profile 'vpn_tunnel' requires the vpn_tunnel permission"
        )
    lifecycle = spec.get("lifecycle", "on_demand")
    if not isinstance(lifecycle, str) or lifecycle not in SERVICE_LIFECYCLES:
        raise ManifestValidationError(
            f"service_spec.lifecycle must be one of {', '.join(sorted(SERVICE_LIFECYCLES))}"
        )
    if spec["route_profile"] not in SERVICE_ROUTE_PROFILES:
        raise ManifestValidationError(
            f"service_spec.route_profile must be one of {', '.join(sorted(SERVICE_ROUTE_PROFILES))}"
        )
    if "egress_routing" in spec:
        egress_routing = spec["egress_routing"]
        if not isinstance(egress_routing, str) or egress_routing not in SERVICE_EGRESS_ROUTING:
            raise ManifestValidationError(
                f"service_spec.egress_routing must be one of {', '.join(sorted(SERVICE_EGRESS_ROUTING))}"
            )
        if spec["route_profile"] == "egress_proxy" and egress_routing == "inherit":
            raise ManifestValidationError(
                "service_spec.egress_routing cannot be inherit for an egress_proxy route_profile"
            )
    env = spec.get("env", {})
    if not isinstance(env, dict) or len(env) > SERVICE_ENV_MAX_ENTRIES:
        raise ManifestValidationError(
            f"service_spec.env must be an object of at most {SERVICE_ENV_MAX_ENTRIES} entries"
        )
    for key, val in env.items():
        if not isinstance(key, str) or not SERVICE_ENV_KEY_RE.match(key):
            raise ManifestValidationError(f"service_spec.env key {key!r} must be an upper-case variable name")
        if key in SERVICE_ENV_DENIED_KEYS or key.startswith(SERVICE_ENV_DENIED_PREFIXES):
            raise ManifestValidationError(f"service_spec.env must not set {key}")
        if not isinstance(val, str) or len(val) > SERVICE_ENV_MAX_VALUE or any(ch in val for ch in "\x00\r\n"):
            raise ManifestValidationError(
                f"service_spec.env.{key} must be single-line text of at most {SERVICE_ENV_MAX_VALUE} characters"
            )
    if "runtime_env_allowlist" in spec:
        allowlist = _string_list(spec["runtime_env_allowlist"], "service_spec.runtime_env_allowlist")
        if not allowlist or len(allowlist) > SERVICE_RUNTIME_ENV_ALLOWLIST_MAX:
            raise ManifestValidationError(
                f"service_spec.runtime_env_allowlist must list 1 to {SERVICE_RUNTIME_ENV_ALLOWLIST_MAX} keys"
            )
        for key in allowlist:
            if not SERVICE_ENV_KEY_RE.match(key):
                raise ManifestValidationError(
                    f"service_spec.runtime_env_allowlist key {key!r} must be an upper-case variable name"
                )
            if key in SERVICE_ENV_DENIED_KEYS or key.startswith(SERVICE_ENV_DENIED_PREFIXES):
                raise ManifestValidationError(f"service_spec.runtime_env_allowlist must not allow {key}")
    if spec["route_profile"] == "flaresolverr" and env.get("LOG_LEVEL", "warning") != "warning":
        raise ManifestValidationError("service_spec.env.LOG_LEVEL must stay warning for a flaresolverr route profile")
    cache: str | None = None
    if "cache_volume" in spec:
        cache = spec["cache_volume"]
        if not _spec_container_path(cache) or not _under_roots(cache, SERVICE_CACHE_ROOTS) or cache == "/home":
            raise ManifestValidationError("service_spec.cache_volume is not under an allowed root")
    state_vol: str | None = None
    if "state_volume" in spec:
        state_vol = spec["state_volume"]
        if not isinstance(state_vol, str) or state_vol not in SERVICE_STATE_VOLUMES:
            raise ManifestValidationError(
                f"service_spec.state_volume must be one of {', '.join(sorted(SERVICE_STATE_VOLUMES))}"
            )
        if cache is not None and (
            cache == state_vol or cache.startswith(state_vol + "/") or state_vol.startswith(cache + "/")
        ):
            raise ManifestValidationError("service_spec.state_volume must not overlap service_spec.cache_volume")
    if "secret_file_allowlist" in spec:
        secret_files = _string_list(spec["secret_file_allowlist"], "service_spec.secret_file_allowlist")
        if not secret_files or len(secret_files) > SERVICE_SECRET_FILE_ALLOWLIST_MAX:
            raise ManifestValidationError(
                f"service_spec.secret_file_allowlist must list 1 to {SERVICE_SECRET_FILE_ALLOWLIST_MAX} paths"
            )
        if state_vol != "/data":
            raise ManifestValidationError(
                "service_spec.secret_file_allowlist requires service_spec.state_volume '/data'"
            )
        for path in secret_files:
            if not SERVICE_SECRET_FILE_RE.match(path) or path.rsplit("/", 1)[-1] in (".", ".."):
                raise ManifestValidationError(
                    f"service_spec.secret_file_allowlist path {path!r} must be a file directly under /data/secrets/"
                )
    if "read_only_rootfs" in spec and not isinstance(spec["read_only_rootfs"], bool):
        raise ManifestValidationError("service_spec.read_only_rootfs must be true or false")
    if "tmpfs" in spec:
        tmpfs = spec["tmpfs"]
        if not isinstance(tmpfs, dict) or not tmpfs or len(tmpfs) > SERVICE_TMPFS_MAX_ENTRIES:
            raise ManifestValidationError(
                f"service_spec.tmpfs must be an object of 1 to {SERVICE_TMPFS_MAX_ENTRIES} mounts"
            )
        for path, size in tmpfs.items():
            if not _spec_container_path(path) or not _under_roots(path, SERVICE_TMPFS_ROOTS):
                raise ManifestValidationError(f"service_spec.tmpfs path {path!r} is not allowed")
            if state_vol is not None and (path == state_vol or path.startswith(state_vol + "/")):
                raise ManifestValidationError("service_spec.tmpfs must not mount over service_spec.state_volume")
            if (
                not isinstance(size, str)
                or not SERVICE_TMPFS_SIZE_RE.match(size)
                or int(size[:-1]) > SERVICE_TMPFS_MAX_MB
            ):
                raise ManifestValidationError(
                    f"service_spec.tmpfs.{path} size must look like 256m, at most {SERVICE_TMPFS_MAX_MB}m"
                )
    if "cpus" in spec:
        cpus = spec["cpus"]
        low_c, high_c = SERVICE_SPEC_CPUS_RANGE
        if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not low_c <= cpus <= high_c:
            raise ManifestValidationError(f"service_spec.cpus must be a number from {low_c} to {high_c}")
    if "gpu_help" in spec:
        help_text = spec["gpu_help"]
        if not isinstance(help_text, str) or not help_text.strip() or len(help_text) > SERVICE_GPU_HELP_MAX:
            raise ManifestValidationError(
                f"service_spec.gpu_help must be text of at most {SERVICE_GPU_HELP_MAX} characters"
            )
        if spec["gpu_profile"] == "none":
            raise ManifestValidationError("service_spec.gpu_help only applies to a GPU profile")


def _page_text(value: Any, field: str, *, limit: int = SETTINGS_PAGE_TEXT_MAX, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ManifestValidationError(f"settings_page {field} must be non-empty text of at most {limit} characters")
    return value


def _page_scalar(value: Any) -> bool:
    return isinstance(value, (str, bool, int, float))


def _page_unknown(item: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(str(key) for key in item if key not in allowed)
    if unknown:
        raise ManifestValidationError(f"settings_page {label} names an unknown key: {', '.join(unknown)}")


def _page_basenames(value: Any, label: str) -> None:
    if (
        not isinstance(value, list)
        or not value
        or len(set(value)) != len(value)
        or not all(
            isinstance(name, str)
            and name
            and name not in (".", "..")
            and "/" not in name
            and "\\" not in name
            and "\x00" not in name
            for name in value
        )
    ):
        raise ManifestValidationError(f"settings_page {label} must be a non-empty list of distinct file names")


def _page_relative_path(value: Any, label: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("/")
        or "\\" in value
        or "\x00" in value
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise ManifestValidationError(f"settings_page {label} must be a relative POSIX path with no '..' segment")


def _page_regex(value: Any, label: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ManifestValidationError(f"settings_page {label} must be a regular expression of at most 256 characters")
    try:
        re.compile(value)
    except re.error as exc:
        raise ManifestValidationError(f"settings_page {label} is not a valid regular expression: {exc}") from exc


def _page_visible_when(condition: Any, fields: Mapping[str, dict[str, Any]], label: str) -> None:
    if not isinstance(condition, dict) or not condition:
        raise ManifestValidationError(f"settings_page {label} visible_when must be a non-empty object")
    for key, expected in condition.items():
        controller = fields.get(key)
        if controller is None:
            raise ManifestValidationError(f"settings_page {label} visible_when names undeclared field {key!r}")
        if controller["type"] == "object_list":
            raise ManifestValidationError(
                f"settings_page {label} visible_when cannot reference object_list field {key!r}"
            )
        values = expected if isinstance(expected, list) else [expected]
        if not values or not all(_page_scalar(value) for value in values):
            raise ManifestValidationError(
                f"settings_page {label} visible_when.{key} must be a scalar or list of scalars"
            )
        if controller["type"] == "toggle" and not all(isinstance(value, bool) for value in values):
            raise ManifestValidationError(
                f"settings_page {label} visible_when.{key} must compare a toggle with true or false"
            )


def _page_field_default(item: Mapping[str, Any]) -> None:
    if "default" not in item:
        return
    key, ftype, default = item["key"], item["type"], item["default"]
    name = f"field {key} default"
    if ftype == "secret":
        raise ManifestValidationError(f"settings_page {name}: a secret field cannot carry a default")
    if ftype == "toggle":
        ok = isinstance(default, bool)
    elif ftype == "integer":
        ok = isinstance(default, int) and not isinstance(default, bool)
    elif ftype == "number":
        ok = isinstance(default, (int, float)) and not isinstance(default, bool)
    elif ftype == "object_list":
        ok = isinstance(default, list) and all(isinstance(row, dict) for row in default)
    else:
        ok = isinstance(default, str) and "\x00" not in default
    if not ok:
        raise ManifestValidationError(f"settings_page {name} does not match the {ftype} type")
    if ftype in ("integer", "number"):
        if ("min" in item and default < item["min"]) or ("max" in item and default > item["max"]):
            raise ManifestValidationError(f"settings_page {name} lies outside min and max")
    if ftype == "choice":
        options = item.get("options") or []
        option_values = {opt["value"] for opt in options}
        is_dynamic = bool(item.get("options_op")) or item.get("free_text") is True
        if options and default not in option_values and not is_dynamic:
            raise ManifestValidationError(f"settings_page {name} is not one of its options")
    if ftype == "object_list" and isinstance(default, list):
        min_items = item.get("min_items", 0)
        max_items = item.get("max_items", SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS)
        if not min_items <= len(default) <= max_items:
            raise ManifestValidationError(
                f"settings_page {name} must contain between {min_items} and {max_items} items"
            )
    if ftype == "text" and item.get("grant") == "executable" and isinstance(default, str) and default:
        names = set(item["executable_names"])
        if default not in names and not (default.startswith("/") and PurePosixPath(default).name in names):
            raise ManifestValidationError(
                f"settings_page {name} must be one of executable_names or an absolute path to one"
            )


def _page_field(item: Any, index: int, *, allow_object_list: bool = True) -> str:
    if not isinstance(item, dict):
        raise ManifestValidationError(f"settings_page field {index} must be an object")
    _page_unknown(item, SETTINGS_PAGE_FIELD_KEYS, f"field {item.get('key', index)}")
    key = item.get("key")
    if not isinstance(key, str) or not SETTING_KEY_RE.match(key):
        raise ManifestValidationError(f"settings_page field {index} key is invalid")
    ftype = item.get("type")
    if ftype not in SETTINGS_PAGE_FIELD_TYPES:
        raise ManifestValidationError(f"settings_page field {key} has unsupported type {ftype!r}")
    if not allow_object_list and ftype not in SETTINGS_PAGE_OBJECT_LIST_SUBFIELD_TYPES:
        raise ManifestValidationError(
            f"settings_page field {key} type {ftype!r} is not allowed inside an object_list field"
        )
    _page_text(item.get("label"), f"field {key} label", limit=SETTINGS_PAGE_TITLE_MAX * 2)
    _page_text(item.get("description"), f"field {key} description", optional=True)
    _page_text(item.get("placeholder"), f"field {key} placeholder", optional=True)
    for flag in ("required", "free_text", "options_autoload", "origin_bound_secret", "host_only", "url"):
        if flag in item and not isinstance(item[flag], bool):
            raise ManifestValidationError(f"settings_page field {key} {flag} must be true or false")
    for bound in ("min", "max", "step"):
        if bound in item:
            val = item[bound]
            if ftype not in ("integer", "number") or isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ManifestValidationError(f"settings_page field {key} {bound} needs a numeric field")
            if ftype == "integer" and not isinstance(val, int):
                raise ManifestValidationError(f"settings_page field {key} {bound} must be an integer")
    if "min" in item and "max" in item and item["min"] > item["max"]:
        raise ManifestValidationError(f"settings_page field {key} min is above max")
    if "step" in item and item["step"] <= 0:
        raise ManifestValidationError(f"settings_page field {key} step must be positive")
    if "max_length" in item:
        limit = item["max_length"]
        allows = ftype in SETTINGS_PAGE_STRING_TYPES or (
            ftype == "choice" and (bool(item.get("options_op")) or item.get("free_text") is True)
        )
        if not allows or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 65536:
            raise ManifestValidationError(f"settings_page field {key} max_length must be an integer from 1 to 65536")
    if "pattern" in item:
        if ftype not in ("text", "textarea", "model_picker"):
            raise ManifestValidationError(f"settings_page field {key} pattern needs a text field")
        _page_regex(item["pattern"], f"field {key} pattern")
    if item.get("url") is True and ftype != "text":
        raise ManifestValidationError(f"settings_page field {key} url needs a text field")
    if item.get("origin_bound_secret") is True and ftype != "secret":
        raise ManifestValidationError(f"settings_page field {key} origin_bound_secret needs a secret field")
    if item.get("host_only") is True and ftype != "secret":
        raise ManifestValidationError(f"settings_page field {key} host_only needs a secret field")
    if "options" in item or (ftype == "choice" and not item.get("options_op")):
        options = item.get("options")
        if ftype != "choice" or not isinstance(options, list) or (not options and not item.get("options_op")):
            raise ManifestValidationError(
                f"settings_page field {key} options must be a non-empty list on a choice field"
            )
        values: set[str] = set()
        for opt in options:
            if not isinstance(opt, dict) or set(opt) - {"value", "label", "description"}:
                raise ManifestValidationError(
                    f"settings_page field {key} options entries are value, label, description"
                )
            val = opt.get("value")
            if not isinstance(val, str) or val in values:
                raise ManifestValidationError(f"settings_page field {key} options need distinct text values")
            values.add(val)
            _page_text(opt.get("label"), f"field {key} option {val} label", limit=200)
            _page_text(opt.get("description"), f"field {key} option {val} description", optional=True)
    grant = item.get("grant")
    if grant is not None:
        if not allow_object_list or grant not in ("executable", "read_file") or ftype != "text":
            raise ManifestValidationError(
                f"settings_page field {key} grant must be executable or read_file on a top-level text field"
            )
    if grant == "executable":
        _page_basenames(item.get("executable_names"), f"field {key} executable_names")
        if "companion_names" in item:
            _page_basenames(item["companion_names"], f"field {key} companion_names")
    if "extensions" in item:
        exts = item["extensions"]
        if (
            grant != "read_file"
            or not isinstance(exts, list)
            or not exts
            or not all(isinstance(ext, str) and SETTINGS_PAGE_EXTENSION_RE.match(ext) for ext in exts)
        ):
            raise ManifestValidationError(
                f"settings_page field {key} extensions must list .ext names on a read_file field"
            )
    if ftype == "object_list":
        raw_sub = item.get("fields")
        if not isinstance(raw_sub, list) or not 1 <= len(raw_sub) <= SETTINGS_PAGE_MAX_OBJECT_LIST_FIELDS:
            raise ManifestValidationError(
                f"settings_page field {key} fields must list 1 to {SETTINGS_PAGE_MAX_OBJECT_LIST_FIELDS} sub-fields"
            )
        sub_fields: dict[str, dict[str, Any]] = {}
        for sub_idx, raw_sf in enumerate(raw_sub):
            sub_key = _page_field(raw_sf, sub_idx, allow_object_list=False)
            if sub_key in sub_fields:
                raise ManifestValidationError(f"settings_page field {key} declares duplicate sub-field {sub_key}")
            sub_fields[sub_key] = raw_sf
        for sub_key, raw_sf in sub_fields.items():
            if "visible_when" in raw_sf:
                _page_visible_when(raw_sf["visible_when"], sub_fields, f"field {key}.fields.{sub_key}")
    _page_field_default(item)
    return key


def _validate_settings_page(manifest: Mapping[str, Any]) -> None:
    page = manifest.get("settings_page")
    if page is None:
        return
    if not isinstance(page, dict):
        raise ManifestValidationError("settings_page must be an object")
    _page_unknown(page, SETTINGS_PAGE_KEYS, "")
    _page_text(page.get("title"), "title", limit=SETTINGS_PAGE_TITLE_MAX)
    _page_text(page.get("description"), "description", optional=True)
    slug = page.get("slug")
    if slug is not None and (not isinstance(slug, str) or not SETTINGS_PAGE_SLUG_RE.match(slug)):
        raise ManifestValidationError("settings_page slug must use lowercase letters, digits, '_' or '-'")
    methods_table, params_table = _load_kind_api_tables()
    kind_api = manifest.get("kind_api")
    kind_methods = methods_table.get(kind_api) if isinstance(kind_api, str) else None

    sections = page.get("sections")
    if not isinstance(sections, list) or not 1 <= len(sections) <= SETTINGS_PAGE_MAX_SECTIONS:
        raise ManifestValidationError(f"settings_page sections must list 1 to {SETTINGS_PAGE_MAX_SECTIONS} sections")
    fields: dict[str, dict[str, Any]] = {}
    section_ids: set[str] = set()
    for section in sections:
        if not isinstance(section, dict):
            raise ManifestValidationError("settings_page sections entries must be objects")
        _page_unknown(section, SETTINGS_PAGE_SECTION_KEYS, f"section {section.get('id')}")
        section_id = section.get("id")
        if not isinstance(section_id, str) or not SETTINGS_PAGE_ID_RE.match(section_id) or section_id in section_ids:
            raise ManifestValidationError(f"settings_page section id {section_id!r} is invalid or repeated")
        section_ids.add(section_id)
        _page_text(section.get("title"), f"section {section_id} title", limit=SETTINGS_PAGE_TITLE_MAX)
        _page_text(section.get("description"), f"section {section_id} description", optional=True)
        items = section.get("fields")
        if not isinstance(items, list) or not 1 <= len(items) <= SETTINGS_PAGE_MAX_FIELDS:
            raise ManifestValidationError(
                f"settings_page section {section_id} fields must list 1 to {SETTINGS_PAGE_MAX_FIELDS} fields"
            )
        for index, item in enumerate(items):
            key = _page_field(item, index)
            if key in fields:
                raise ManifestValidationError(f"settings_page field {key} is declared twice")
            fields[key] = item
    for section in sections:
        if "visible_when" in section:
            _page_visible_when(section["visible_when"], fields, f"section {section['id']}")
        for item in section["fields"]:
            if "visible_when" in item:
                _page_visible_when(item["visible_when"], fields, f"field {item['key']}")
            if "options_op" in item and kind_methods is not None and item["options_op"] not in kind_methods:
                raise ManifestValidationError(
                    f"settings_page field {item['key']} options_op is not a method of its kind API"
                )
    test_action = page.get("test_action")
    if test_action is not None:
        if not isinstance(test_action, dict) or set(test_action) != {"label", "op"}:
            raise ManifestValidationError("settings_page test_action must be an object with label and op")
        _page_text(test_action["label"], "test_action label", limit=SETTINGS_PAGE_TITLE_MAX)
        op = test_action["op"]
        if (
            not isinstance(op, str)
            or not SETTINGS_PAGE_ID_RE.match(op)
            or (kind_methods is not None and op not in kind_methods)
        ):
            raise ManifestValidationError("settings_page test_action op must be a method of the plugin's kind API")
    actions: dict[str, dict[str, Any]] = {}
    raw_actions = page.get("actions", [])
    if not isinstance(raw_actions, list) or len(raw_actions) > SETTINGS_PAGE_MAX_ACTIONS:
        raise ManifestValidationError(f"settings_page actions must list at most {SETTINGS_PAGE_MAX_ACTIONS} actions")
    for action in raw_actions:
        if not isinstance(action, dict):
            raise ManifestValidationError("settings_page actions entries must be objects")
        _page_unknown(action, SETTINGS_PAGE_ACTION_KEYS, f"action {action.get('id')}")
        action_id = action.get("id")
        if not isinstance(action_id, str) or not SETTINGS_PAGE_ID_RE.match(action_id):
            raise ManifestValidationError(f"settings_page action id {action_id!r} is invalid")
        if action_id in SETTINGS_PAGE_RESERVED_ACTIONS:
            raise ManifestValidationError(f"settings_page action id {action_id} is reserved for the host")
        if action_id in actions:
            raise ManifestValidationError(f"settings_page action {action_id} is declared twice")
        op = action.get("op")
        if (
            not isinstance(op, str)
            or not SETTINGS_PAGE_ID_RE.match(op)
            or (kind_methods is not None and op not in kind_methods)
        ):
            raise ManifestValidationError(
                f"settings_page action {action_id} op {op!r} is not a method of the plugin's kind API"
            )
        _page_text(action.get("label"), f"action {action_id} label", limit=SETTINGS_PAGE_TITLE_MAX)
        for flag in ("network", "heavy"):
            if not isinstance(action.get(flag), bool):
                raise ManifestValidationError(f"settings_page action {action_id} must state {flag} as true or false")
        if "section" in action and action["section"] not in section_ids:
            raise ManifestValidationError(f"settings_page action {action_id} section must name a declared section")
        if "visible_when" in action:
            _page_visible_when(action["visible_when"], fields, f"action {action_id}")
        method_params = params_table.get(str(kind_api), {}).get(op, frozenset())
        names = list(action.get("params") or {}) + [
            entry["key"] for entry in action.get("inputs") or [] if isinstance(entry, dict)
        ]
        for name in names:
            if name == "config" or (name in fields and name not in method_params):
                raise ManifestValidationError(
                    f"settings_page action {action_id} input or param {name!r} would override a settings field"
                )
        if "result_field" in action and action["result_field"] not in fields:
            raise ManifestValidationError(f"settings_page action {action_id} result_field must name a declared field")
        actions[action_id] = action
    assets = page.get("local_assets", [])
    if not isinstance(assets, list) or len(assets) > SETTINGS_PAGE_MAX_ASSETS:
        raise ManifestValidationError(f"settings_page local_assets must list at most {SETTINGS_PAGE_MAX_ASSETS} rules")
    if assets and "data_dir" not in (manifest.get("permissions") or []):
        raise ManifestValidationError("settings_page local_assets needs the data_dir permission")
    for idx, asset in enumerate(assets):
        if not isinstance(asset, dict):
            raise ManifestValidationError(f"settings_page local_assets[{idx}] must be an object")
        _page_unknown(asset, SETTINGS_PAGE_ASSET_KEYS, f"local_assets[{idx}]")
        if "relative_path" in asset:
            _page_relative_path(asset["relative_path"], f"local_assets[{idx}] relative_path")
        download = asset.get("download_action", "download_model")
        if download not in actions or actions[download].get("network") is not True:
            raise ManifestValidationError(
                f"settings_page local_assets[{idx}] download_action {download!r} must name a declared network action"
            )
    settings = manifest.get("settings")
    if isinstance(settings, dict) and isinstance(settings.get("fields"), list):
        declared = {
            str(item["key"]): item
            for item in settings["fields"]
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
        missing = sorted(set(fields) - set(declared))
        if missing:
            raise ManifestValidationError(f"settings_page shows fields settings does not declare: {', '.join(missing)}")
        unplaced = sorted(set(declared) - set(fields))
        if unplaced:
            raise ManifestValidationError(
                f"settings declares fields the settings_page does not show: {', '.join(unplaced)}"
            )
        for key, item in fields.items():
            stored_secret = declared[key].get("type") == "secret" or declared[key].get("secret") is True
            if (item["type"] == "secret") != stored_secret:
                raise ManifestValidationError(
                    f"settings_page field {key} must be a secret exactly when settings stores it as one"
                )


def _validate_ui_html_entry(
    raw_value: Any,
    field: str,
    raw_files: Any,
    *,
    ignore_hashes: bool,
) -> str:
    if not isinstance(raw_value, str) or not raw_value.strip() or raw_value != raw_value.strip():
        raise ManifestValidationError(f"unsafe {field} path: {raw_value!r}")
    entry = raw_value
    if (
        entry.startswith("/")
        or "\\" in entry
        or entry != entry.strip()
        or any(ch in entry for ch in ("#", "?", "%"))
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in entry)
    ):
        raise ManifestValidationError(f"unsafe {field} path: {entry}")
    if any(part in ("", ".", "..") for part in entry.split("/")):
        raise ManifestValidationError(f"unsafe {field} path: {entry}")
    parsed = PurePosixPath(entry)
    if any(part in ("", ".", "..") for part in parsed.parts):
        raise ManifestValidationError(f"unsafe {field} path: {entry}")
    if len(parsed.parts) < 2 or parsed.parts[0] != "ui":
        raise ManifestValidationError(f"{field} must be a relative path under ui/")
    filename = parsed.name
    if not filename.endswith(".html") or len(filename) <= 5 or set(filename[:-5]) == {"."}:
        raise ManifestValidationError(f"{field} must end with .html")
    entry_posix = parsed.as_posix()
    if raw_files is not None:
        if not isinstance(raw_files, dict) or entry_posix not in raw_files:
            raise ManifestValidationError(f"{field} must be declared in files with a SHA-256 digest: {entry_posix}")
        if not ignore_hashes:
            digest = raw_files.get(entry_posix)
            if not isinstance(digest, str) or not LOWER_SHA256_RE.fullmatch(digest.lower()):
                raise ManifestValidationError(f"files.{entry_posix} must be a SHA-256 hex digest")
    return entry_posix


def _validate_ui_slot_id(raw_value: Any, field: str, seen: set[str]) -> str:
    if not isinstance(raw_value, str) or not raw_value:
        raise ManifestValidationError(f"{field} must be a non-empty slot identifier")
    if raw_value in RESERVED_OPTION_SLOTS:
        raise ManifestValidationError(f"{field} cannot use reserved name {raw_value!r}")
    if UI_SLOT_ID_RE.fullmatch(raw_value) is None:
        raise ManifestValidationError(f"{field} entry {raw_value!r} must match {UI_SLOT_ID_RE.pattern}")
    if raw_value in seen:
        raise ManifestValidationError(f"{field} duplicates slot id {raw_value!r}")
    seen.add(raw_value)
    return raw_value


def _validate_ui_slot_label(raw_value: Any, field: str, limit: int = UI_SLOT_LABEL_MAX) -> str:
    if not isinstance(raw_value, str):
        raise ManifestValidationError(f"{field} must be a non-empty string")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_value):
        raise ManifestValidationError(f"{field} must not contain control characters")
    label = raw_value.strip()
    if not label or len(raw_value) > limit:
        raise ManifestValidationError(f"{field} must be 1 to {limit} characters with non-whitespace text")
    return label


def _resolve_ui_slot_entry(
    item: Mapping[str, Any],
    field: str,
    default_entry: str | None,
    raw_files: Any,
    *,
    ignore_hashes: bool,
) -> str:
    if "entry" in item:
        return _validate_ui_html_entry(item["entry"], field, raw_files, ignore_hashes=ignore_hashes)
    if default_entry is not None:
        return default_entry
    raise ManifestValidationError(f"{field} is required when ui.entry is omitted")


def _validate_ui(manifest: Mapping[str, Any], *, ignore_hashes: bool) -> dict[str, Any] | None:
    if "ui" not in manifest:
        return None
    raw = manifest["ui"]
    if not isinstance(raw, dict):
        raise ManifestValidationError("ui must be an object")
    unknown = sorted(str(key) for key in raw if key not in UI_KEYS)
    if unknown:
        raise ManifestValidationError(f"ui contains unsupported keys: {', '.join(unknown)}")
    raw_files = manifest.get("files")
    result: dict[str, Any] = {}
    entry_posix: str | None = None
    if "entry" in raw:
        entry_posix = _validate_ui_html_entry(raw["entry"], "ui.entry", raw_files, ignore_hashes=ignore_hashes)
        result["entry"] = entry_posix
    if "media_panel" in raw:
        panel = raw["media_panel"]
        if not isinstance(panel, dict):
            raise ManifestValidationError("ui.media_panel must be an object")
        if entry_posix is None:
            raise ManifestValidationError("ui.entry is required when ui.media_panel is declared")
        unknown_p = sorted(str(key) for key in panel if key not in UI_MEDIA_PANEL_KEYS)
        if unknown_p:
            raise ManifestValidationError(f"ui.media_panel contains unsupported keys: {', '.join(unknown_p)}")
        label = _validate_ui_slot_label(panel.get("label"), "ui.media_panel.label", limit=SETTINGS_PAGE_TITLE_MAX)
        if "icon" not in panel:
            icon = "puzzle"
        else:
            icon_raw = panel["icon"]
            if not isinstance(icon_raw, str) or UI_ICON_RE.fullmatch(icon_raw) is None:
                raise ManifestValidationError("ui.media_panel.icon must be a lowercase icon identifier")
            icon = icon_raw
        media_types = _string_list(panel.get("media_types"), "ui.media_panel.media_types")
        if not media_types:
            raise ManifestValidationError("ui.media_panel.media_types must not be empty")
        unknown_types = [mt for mt in media_types if mt not in UI_MEDIA_TYPES]
        if unknown_types:
            raise ManifestValidationError(
                f"ui.media_panel.media_types contains unsupported types: {', '.join(unknown_types)}"
            )
        result["media_panel"] = {
            "label": label,
            "icon": icon,
            "media_types": media_types,
        }
    if "settings_panel" in raw:
        settings_panel = raw["settings_panel"]
        if not isinstance(settings_panel, dict):
            raise ManifestValidationError("ui.settings_panel must be an object")
        unknown_sp = sorted(str(key) for key in settings_panel if key not in UI_SETTINGS_PANEL_KEYS)
        if unknown_sp:
            raise ManifestValidationError(f"ui.settings_panel contains unsupported keys: {', '.join(unknown_sp)}")
        sp_entry = _resolve_ui_slot_entry(
            settings_panel,
            "ui.settings_panel.entry",
            entry_posix,
            raw_files,
            ignore_hashes=ignore_hashes,
        )
        sp_label = (
            _validate_ui_slot_label(settings_panel["label"], "ui.settings_panel.label", limit=SETTINGS_PAGE_TITLE_MAX)
            if "label" in settings_panel
            else None
        )
        full_bleed = settings_panel.get("full_bleed", False)
        if not isinstance(full_bleed, bool):
            raise ManifestValidationError("ui.settings_panel.full_bleed must be a boolean")
        sp_out: dict[str, Any] = {"entry": sp_entry, "full_bleed": full_bleed}
        if sp_label is not None:
            sp_out["label"] = sp_label
        result["settings_panel"] = sp_out
    if "pages" in raw:
        pages = raw["pages"]
        if not isinstance(pages, list) or not (1 <= len(pages) <= UI_MAX_PAGES):
            raise ManifestValidationError(f"ui.pages must be a list of 1 to {UI_MAX_PAGES} items")
        seen_page_ids: set[str] = set()
        parsed_pages: list[dict[str, Any]] = []
        for idx, item in enumerate(pages):
            if not isinstance(item, dict):
                raise ManifestValidationError(f"ui.pages[{idx}] must be an object")
            unknown_pg = sorted(str(key) for key in item if key not in UI_PAGE_KEYS)
            if unknown_pg:
                raise ManifestValidationError(f"ui.pages[{idx}] contains unsupported keys: {', '.join(unknown_pg)}")
            pid = _validate_ui_slot_id(item.get("id"), f"ui.pages[{idx}].id", seen_page_ids)
            plabel = _validate_ui_slot_label(item.get("label"), f"ui.pages[{idx}].label")
            pentry = _resolve_ui_slot_entry(
                item,
                f"ui.pages[{idx}].entry",
                entry_posix,
                raw_files,
                ignore_hashes=ignore_hashes,
            )
            if "icon" not in item:
                picon = "puzzle"
            else:
                picon_raw = item["icon"]
                if not isinstance(picon_raw, str) or picon_raw not in UI_ICON_ALLOWLIST:
                    raise ManifestValidationError(
                        f"ui.pages[{idx}].icon must be one of: {', '.join(sorted(UI_ICON_ALLOWLIST))}"
                    )
                picon = picon_raw
            pfull_bleed = item.get("full_bleed", False)
            if not isinstance(pfull_bleed, bool):
                raise ManifestValidationError(f"ui.pages[{idx}].full_bleed must be a boolean")
            parsed_pages.append(
                {
                    "id": pid,
                    "label": plabel,
                    "entry": pentry,
                    "icon": picon,
                    "full_bleed": pfull_bleed,
                }
            )
        result["pages"] = parsed_pages
    if "widgets" in raw:
        widgets = raw["widgets"]
        if not isinstance(widgets, list) or not (1 <= len(widgets) <= UI_MAX_WIDGETS):
            raise ManifestValidationError(f"ui.widgets must be a list of 1 to {UI_MAX_WIDGETS} items")
        seen_widget_ids: set[str] = set()
        parsed_widgets: list[dict[str, Any]] = []
        for idx, item in enumerate(widgets):
            if not isinstance(item, dict):
                raise ManifestValidationError(f"ui.widgets[{idx}] must be an object")
            unknown_wg = sorted(str(key) for key in item if key not in UI_WIDGET_KEYS)
            if unknown_wg:
                raise ManifestValidationError(f"ui.widgets[{idx}] contains unsupported keys: {', '.join(unknown_wg)}")
            wid = _validate_ui_slot_id(item.get("id"), f"ui.widgets[{idx}].id", seen_widget_ids)
            wlabel = _validate_ui_slot_label(item.get("label"), f"ui.widgets[{idx}].label")
            wentry = _resolve_ui_slot_entry(
                item,
                f"ui.widgets[{idx}].entry",
                entry_posix,
                raw_files,
                ignore_hashes=ignore_hashes,
            )
            if "size" not in item:
                wsize = "half"
            else:
                wsize_raw = item["size"]
                if not isinstance(wsize_raw, str) or wsize_raw not in UI_WIDGET_SIZES:
                    raise ManifestValidationError(
                        f"ui.widgets[{idx}].size must be one of: {', '.join(sorted(UI_WIDGET_SIZES))}"
                    )
                wsize = wsize_raw
            if "height" in item:
                wheight = item["height"]
                if (
                    isinstance(wheight, bool)
                    or not isinstance(wheight, int)
                    or not (UI_WIDGET_HEIGHT_MIN <= wheight <= UI_WIDGET_HEIGHT_MAX)
                ):
                    raise ManifestValidationError(
                        f"ui.widgets[{idx}].height must be an integer between "
                        f"{UI_WIDGET_HEIGHT_MIN} and {UI_WIDGET_HEIGHT_MAX}"
                    )
            else:
                wheight = UI_WIDGET_HEIGHT_DEFAULT
            parsed_widgets.append(
                {
                    "id": wid,
                    "label": wlabel,
                    "entry": wentry,
                    "size": wsize,
                    "height": wheight,
                }
            )
        result["widgets"] = parsed_widgets
    if not result:
        raise ManifestValidationError("ui.entry is required when no UI slot declares an entry")
    return result


def validate_provider_manifest(
    manifest: Any,
    *,
    allow_local_source: bool = True,
    ignore_hashes: bool = False,
) -> ValidatedManifest:
    """Validate a schema-1 subtitle provider manifest (``provider.json``)."""
    data = _require_mapping(manifest, "manifest")
    if data.get("schema_version") != SCHEMA_VERSION_PROVIDER:
        raise ManifestValidationError("schema_version must be 1")
    newer = sorted(SCHEMA_2_ONLY_FIELDS & set(data))
    if newer:
        raise ManifestValidationError(
            f"schema-1 provider manifest must not include schema-2 fields: {', '.join(newer)}"
        )
    provider_id = _text(data.get("provider_id"), "provider_id")
    if not PLUGIN_ID_RE.match(provider_id):
        raise ManifestValidationError("provider_id must use lowercase plugin id syntax")
    name = _text(data.get("name"), "name")
    version = _validate_bundle_version(data.get("version"), "version")
    api_version = _text(data.get("api_version"), "api_version")
    if api_version != LEGACY_PROVIDER_HUB_API:
        raise ManifestValidationError(f"unsupported Provider Hub API version: {api_version}")
    entry_module = _text(data.get("entry_module"), "entry_module")
    if not ENTRY_MODULE_RE.match(entry_module):
        raise ManifestValidationError("entry_module must be a simple Python module name")
    entry_class = _text(data.get("entry_class"), "entry_class")
    secret_fields = data.get("secret_fields", [])
    if not isinstance(secret_fields, list) or not all(isinstance(x, str) for x in secret_fields):
        raise ManifestValidationError("secret_fields must be a string list")
    _validate_config_schema(data.get("config_schema"), secret_fields)
    supported_media = data.get("supported_media", [])
    if not isinstance(supported_media, list) or not supported_media:
        raise ManifestValidationError("supported_media must be a non-empty string list")
    if any(item not in SUPPORTED_PROVIDER_MEDIA for item in supported_media):
        raise ManifestValidationError("supported_media contains unsupported media type")
    languages = data.get("languages", [])
    if not isinstance(languages, list) or not all(isinstance(x, str) for x in languages):
        raise ManifestValidationError("languages must be a string list")
    raw_files = _require_mapping(data.get("files"), "files")
    files: dict[str, str] = {}
    for path, digest in raw_files.items():
        safe_path = validate_file_path(path, python_only=True)
        if ignore_hashes and isinstance(digest, str):
            files[safe_path] = digest.lower()
        else:
            files[safe_path] = _validate_sha256(digest, f"files.{path}")
    if not files:
        raise ManifestValidationError("files must not be empty")
    entry_file = validate_file_path(f"{entry_module}.py", python_only=True)
    if entry_file not in files:
        raise ManifestValidationError(f"entry_module must resolve to a declared file: {entry_file}")
    raw_bundle_sha = data.get("bundle_sha256")
    if ignore_hashes and isinstance(raw_bundle_sha, str):
        bundle_digest = raw_bundle_sha.lower()
    else:
        bundle_digest = _validate_sha256(raw_bundle_sha, "bundle_sha256")
    source_type, repo, ref, commit, source_path, trusted = _validate_source(
        data.get("source"),
        bundle_digest=bundle_digest,
        allow_local_source=allow_local_source,
    )
    requires_option_slot = _validate_option_slot(data.get("requires_option_slot"))
    requires_provides = _validate_requires_provides(data.get("requires_provides"))
    deps = _validate_dependencies(data.get("dependencies", {}))
    return ValidatedManifest(
        raw=dict(data),
        schema_version=SCHEMA_VERSION_PROVIDER,
        plugin_id=provider_id,
        kind=SUBTITLE_PROVIDER,
        kind_api=KNOWN_KIND_APIS[SUBTITLE_PROVIDER],
        name=name,
        version=version,
        entry_module=entry_module,
        entry_class=entry_class,
        requires_option_slot=requires_option_slot,
        requires_provides=requires_provides,
        files=files,
        bundle_sha256=bundle_digest,
        source_type=source_type,
        source_repo=repo,
        source_ref=ref,
        source_commit=commit,
        source_path=source_path,
        trusted=trusted,
        dependency_requirements=deps,
    )


def validate_plugin_manifest(
    manifest: Any,
    *,
    allow_local_source: bool = True,
    require_files: bool = True,
    ignore_hashes: bool = False,
    allow_unknown_kind: bool = False,
) -> ValidatedManifest:
    """Validate a schema-2 plugin manifest (``plugin.json``)."""
    data = _require_mapping(manifest, "manifest")
    if data.get("schema_version") != SCHEMA_VERSION_PLUGIN:
        raise ManifestValidationError("schema_version must be 2")
    if "$schema" in data and data["$schema"] is not None:
        schema_uri = _text(data["$schema"], "$schema")
        if len(schema_uri) > 2048 or any(ord(ch) < 32 for ch in schema_uri):
            raise ManifestValidationError("$schema must be a clean string")
    plugin_id = _text(data.get("id"), "id")
    if not PLUGIN_ID_RE.match(plugin_id):
        raise ManifestValidationError("id must use lowercase plugin id syntax")
    legacy_id = data.get("provider_id")
    if legacy_id is not None and legacy_id != plugin_id:
        raise ManifestValidationError("provider_id, when present, must equal id")
    kind = _text(data.get("kind"), "kind")
    if not KIND_RE.match(kind):
        raise ManifestValidationError("kind must use lowercase kind syntax")
    if not allow_unknown_kind and kind not in KNOWN_KINDS_SET:
        raise ManifestValidationError(f"kind {kind!r} must be one of: {', '.join(KNOWN_KINDS)}")
    kind_api = _text(data.get("kind_api"), "kind_api")
    api_match = KIND_API_RE.match(kind_api)
    if not api_match:
        raise ManifestValidationError("kind_api must look like bazarr.<kind>.v<major>")
    if api_match.group("kind") != kind:
        raise ManifestValidationError(f"kind_api {kind_api} does not belong to kind {kind}")
    name = _text(data.get("name"), "name")
    version = _validate_bundle_version(data.get("version"), "version")
    min_host_version = (
        _validate_semver(data["min_host_version"], "min_host_version")
        if data.get("min_host_version") is not None
        else None
    )
    min_sdk_version = (
        _validate_semver(data["min_sdk_version"], "min_sdk_version")
        if data.get("min_sdk_version") is not None
        else None
    )
    artifact, process = _validate_runtime(data.get("runtime"))
    if kind == SUBTITLE_PROVIDER and data.get("settings") is not None:
        raise ManifestValidationError("a subtitle provider declares config_schema, not settings")
    settings_version, settings_fields = _validate_settings(data)
    provides = _capabilities(data.get("provides"), "provides")
    if any(item.startswith(HOST_CAPABILITY_PREFIX) for item in provides):
        raise ManifestValidationError("a plugin cannot provide a host capability")
    requires = _capabilities(data.get("requires"), "requires")
    requires_option_slot = _validate_option_slot(data.get("requires_option_slot"))
    requires_provides = _validate_requires_provides(data.get("requires_provides"))
    extends = _validate_extends(data.get("extends"))
    if extends is not None and extends.plugin_id == plugin_id:
        raise ManifestValidationError("a plugin cannot extend itself")
    permissions = _validate_permissions(data.get("permissions"))
    platforms = _validate_platforms(data.get("platforms"))
    if artifact == ARCHIVE and ANY_PLATFORM in platforms:
        raise ManifestValidationError(
            f"runtime {artifact} run as {process} ships a native build per platform, "
            "so platforms must name the platforms it is built for, not any"
        )
    if artifact == ARCHIVE and process == "daemon" and "binaries" not in permissions:
        raise ManifestValidationError("runtime archive run as daemon requires the binaries permission")
    if artifact == OCI and "docker" not in permissions:
        raise ManifestValidationError("runtime oci starts a managed container, so permissions must include docker")
    oci_image, oci_index_digest = _validate_oci_pin(data.get("runtime"), artifact)
    archives, memory_request = _validate_archive_pins(data.get("runtime"), artifact, process, platforms)
    _validate_login(data, permissions)
    endpoints = _validate_endpoints(data.get("endpoints"))
    python_tags = _validate_python_tags(data.get("python_tags"))
    _validate_service_spec(data, kind, artifact, process, permissions)
    _validate_settings_page(data)
    ui = _validate_ui(data, ignore_hashes=ignore_hashes)

    if kind == SUBTITLE_PROVIDER:
        raw_secret_fields = data.get("secret_fields", [])
        if not isinstance(raw_secret_fields, list) or not all(isinstance(x, str) for x in raw_secret_fields):
            raise ManifestValidationError("secret_fields must be a string list")
        raw_config_schema = data.get("config_schema")
        if raw_config_schema is None:
            if raw_secret_fields:
                raise ManifestValidationError("secret_fields requires a matching config_schema declaration")
        else:
            _validate_config_schema(raw_config_schema, raw_secret_fields)
        if data.get("supported_media") is not None:
            supported_media = data.get("supported_media")
            if (
                not isinstance(supported_media, list)
                or not supported_media
                or any(item not in SUPPORTED_PROVIDER_MEDIA for item in supported_media)
            ):
                raise ManifestValidationError("supported_media must contain movie and/or episode")
        if data.get("languages") is not None:
            languages = data.get("languages")
            if not isinstance(languages, list) or not all(isinstance(x, str) for x in languages):
                raise ManifestValidationError("languages must be a string list")

    files: dict[str, str] | None = None
    bundle_digest = ""
    if require_files or "files" in data:
        raw_files = _require_mapping(data.get("files"), "files")
        files = {}
        for path, digest in raw_files.items():
            safe_path = validate_file_path(path, python_only=False)
            if ignore_hashes and isinstance(digest, str):
                files[safe_path] = digest.lower()
            else:
                files[safe_path] = _validate_sha256(digest, f"files.{path}")
        if not files:
            raise ManifestValidationError("files must not be empty")
        raw_bundle_sha = data.get("bundle_sha256")
        if ignore_hashes and isinstance(raw_bundle_sha, str):
            bundle_digest = raw_bundle_sha.lower()
        else:
            bundle_digest = _validate_sha256(raw_bundle_sha, "bundle_sha256")

    entry_module = str(data.get("entry_module") or "")
    entry_class = str(data.get("entry_class") or "")
    if (artifact, process) == (PYTHON_BUNDLE, STDIO_WORKER) and require_files:
        entry_module = _text(data.get("entry_module"), "entry_module")
        if not ENTRY_MODULE_RE.match(entry_module):
            raise ManifestValidationError("entry_module must be a simple Python module name")
        entry_class = _text(data.get("entry_class"), "entry_class")
        if not ENTRY_MODULE_RE.match(entry_class):
            raise ManifestValidationError("entry_class must be a valid Python class name")
        if files is not None:
            entry_file = validate_file_path(f"{entry_module}.py", python_only=True)
            if entry_file not in files:
                raise ManifestValidationError(f"entry_module must resolve to a declared file: {entry_file}")

    source_type, repo, ref, commit, source_path, trusted = _validate_source(
        data.get("source"),
        bundle_digest=bundle_digest,
        allow_local_source=allow_local_source,
    )
    deps = _validate_dependencies(data.get("dependencies", {}))
    return ValidatedManifest(
        raw=dict(data),
        schema_version=SCHEMA_VERSION_PLUGIN,
        plugin_id=plugin_id,
        kind=kind,
        kind_api=kind_api,
        name=name,
        version=version,
        min_host_version=min_host_version,
        min_sdk_version=min_sdk_version,
        platforms=platforms,
        artifact=artifact,
        process=process,
        entry_module=entry_module,
        entry_class=entry_class,
        permissions=permissions,
        requires=requires,
        requires_option_slot=requires_option_slot,
        requires_provides=requires_provides,
        provides=provides,
        extends=extends,
        endpoints=endpoints,
        python_tags=python_tags,
        settings_version=settings_version,
        settings_fields=settings_fields,
        ui=ui,
        oci_image=oci_image,
        oci_index_digest=oci_index_digest,
        archives=archives,
        memory_request=memory_request,
        files=files,
        bundle_sha256=bundle_digest,
        source_type=source_type,
        source_repo=repo,
        source_ref=ref,
        source_commit=commit,
        source_path=source_path,
        trusted=trusted,
        dependency_requirements=deps,
    )


def validate_manifest(
    manifest: Any,
    *,
    allow_local_source: bool = True,
    require_files: bool = True,
    ignore_hashes: bool = False,
    allow_unknown_kind: bool = False,
) -> ValidatedManifest:
    """Validate either a schema-1 ``provider.json`` or schema-2 ``plugin.json``."""
    data = _require_mapping(manifest, "manifest")
    schema_version = data.get("schema_version")
    if schema_version == SCHEMA_VERSION_PROVIDER:
        return validate_provider_manifest(
            data,
            allow_local_source=allow_local_source,
            ignore_hashes=ignore_hashes,
        )
    if schema_version == SCHEMA_VERSION_PLUGIN:
        return validate_plugin_manifest(
            data,
            allow_local_source=allow_local_source,
            require_files=require_files,
            ignore_hashes=ignore_hashes,
            allow_unknown_kind=allow_unknown_kind,
        )
    raise ManifestValidationError("schema_version must be 1 or 2")


WHEEL_METADATA_MAX_BYTES = 4 * 1024 * 1024
MAX_REQUIRES_DIST_LINE_LEN = 4096
MAX_MARKER_DEPTH = 32
MAX_MARKER_TOKENS = 256
MAX_REQUIRES_DIST = 512
MAX_EXTRAS = 128
_MAX_VERSION_LEN = 256
_PEP440_RE = re.compile(
    r"\Av?(?:(?P<epoch>[0-9]+)!)?"
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre_l>a|b|c|rc|alpha|beta|pre|preview)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:-(?P<post_n1>[0-9]+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?)?"
    r"(?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?\Z",
    re.IGNORECASE,
)
_PEP508_IDENT_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?\Z")
_PEP508_REQ_RE = re.compile(
    r"\A(?P<name>[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?)"
    r"(?:[ \t]*\[(?P<extras>[^\[\]]*)\])?"
    r"[ \t]*(?P<rest>.*)\Z",
    re.DOTALL,
)
_MARKER_TOKEN_RE = re.compile(
    r"(?P<lparen>\()"
    r"|(?P<rparen>\))"
    r"|(?P<op>===|==|!=|<=|>=|~=|not\s+in\b|in\b|<|>)"
    r"|(?P<logic>\band\b|\bor\b)"
    r"|(?P<str>'[^']*'|\"[^\"]*\")"
    r"|(?P<ident>[a-zA-Z_][a-zA-Z0-9_.]*)"
)
_SPEC_CLAUSE_RE = re.compile(r"\A(===|==|!=|<=|>=|~=|<(?!>)|>)\s*([^\s,]+)\Z")
_VERSION_MARKER_VARS = frozenset({"python_version", "python_full_version", "implementation_version"})
_PRE_LABEL_MAP = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}


def _preview_text(text: str, limit: int = 120) -> str:
    if len(text) <= limit:
        return repr(text)
    return repr(text[:limit] + "...")


@dataclass(frozen=True)
class _ParsedVersion:
    raw: str
    epoch: int
    release: tuple[int, ...]
    trimmed: tuple[int, ...]
    pre: tuple[str, int] | None
    post: int | None
    dev: int | None
    key_no_local: tuple[int, tuple[int, ...], tuple[int, str, int], tuple[int, int], tuple[int, int]]
    local: tuple[tuple[int, int, str], ...]

    @property
    def is_prerelease(self) -> bool:
        return self.pre is not None or self.dev is not None

    @property
    def full_key(
        self,
    ) -> tuple[
        int,
        tuple[int, ...],
        tuple[int, str, int],
        tuple[int, int],
        tuple[int, int],
        tuple[tuple[int, int, str], ...],
    ]:
        return (*self.key_no_local, self.local)


def _parse_pep440(text: str) -> _ParsedVersion | None:
    stripped = text.strip()
    if not stripped or len(stripped) > _MAX_VERSION_LEN:
        return None
    match = _PEP440_RE.match(stripped)
    if match is None:
        return None
    epoch = int(match.group("epoch") or 0)
    release = tuple(int(part) for part in match.group("release").split("."))
    trimmed = tuple(reversed(list(itertools.dropwhile(lambda x: x == 0, reversed(release)))))
    pre_l = match.group("pre_l")
    pre = (_PRE_LABEL_MAP.get(pre_l.lower(), pre_l.lower()), int(match.group("pre_n") or 0)) if pre_l else None
    post_raw = match.group("post_n1") if match.group("post_n1") is not None else match.group("post_n2")
    post = int(post_raw or 0) if (match.group("post_n1") is not None or match.group("post_l") is not None) else None
    dev = int(match.group("dev_n") or 0) if match.group("dev_l") is not None else None
    local_raw = match.group("local")
    local = (
        tuple((1, int(seg), "") if seg.isdigit() else (0, 0, seg.lower()) for seg in re.split(r"[-_.]", local_raw))
        if local_raw
        else ()
    )
    if pre is None and post is None and dev is not None:
        pre_key = (-1, "", 0)
    elif pre is None:
        pre_key = (1, "", 0)
    else:
        pre_key = (0, pre[0], pre[1])
    post_key = (-1, 0) if post is None else (0, post)
    dev_key = (0, dev) if dev is not None else (1, 0)
    return _ParsedVersion(
        raw=stripped,
        epoch=epoch,
        release=release,
        trimmed=trimmed,
        pre=pre,
        post=post,
        dev=dev,
        key_no_local=(epoch, trimmed, pre_key, post_key, dev_key),
        local=local,
    )


def _prefix_match(candidate: _ParsedVersion, target: _ParsedVersion) -> bool:
    if candidate.epoch != target.epoch:
        return False
    n = len(target.release)
    padded = candidate.release + (0,) * max(0, n - len(candidate.release))
    return padded[:n] == target.release


def _validate_specifier_clause(op: str, rhs_str: str, where: str) -> None:
    if op == "===":
        # Match packaging.requirements.Requirement: arbitrary equality takes any
        # non-empty token containing no whitespace, ';', ',', or ')'.
        if not rhs_str or any(ch.isspace() or ch in ";,)" for ch in rhs_str):
            raise ManifestValidationError(f"{where} has invalid version specifier {op}{rhs_str!r}")
        return
    if op in ("==", "!=") and rhs_str.endswith(".*"):
        prefix = rhs_str[:-2]
        if not prefix or prefix != prefix.strip():
            raise ManifestValidationError(f"{where} has invalid version specifier {op}{rhs_str!r}")
        target = _parse_pep440(prefix)
        if (
            target is None
            or target.pre is not None
            or target.post is not None
            or target.dev is not None
            or target.local
        ):
            raise ManifestValidationError(f"{where} has invalid version specifier {op}{rhs_str!r}")
        return
    target = _parse_pep440(rhs_str)
    if target is None:
        raise ManifestValidationError(f"{where} has invalid version specifier {op}{rhs_str!r}")
    if op == "~=" and (target.local or len(target.release) < 2):
        raise ManifestValidationError(
            f"{where} compatible release {op}{rhs_str!r} needs at least two segments and no local label"
        )
    if op in ("<=", ">=", "<", ">") and target.local:
        raise ManifestValidationError(f"{where} ordering specifier {op}{rhs_str!r} cannot include a local version")
    if op not in ("==", "!=", "<=", ">=", "<", ">", "~="):
        raise ManifestValidationError(f"{where} has unsupported specifier operator {op!r}")


def _parse_specifier(specifier: str, where: str) -> tuple[tuple[str, str], ...]:
    cleaned = specifier.strip(" \t")
    if len(cleaned) > MAX_REQUIRES_DIST_LINE_LEN:
        raise ManifestValidationError(f"{where} has overly long version specifier")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = cleaned[1:-1].strip(" \t")
    if not cleaned:
        return ()
    parts = cleaned.split(",")
    if parts and not parts[-1].strip(" \t") and len(parts) > 1:
        parts = parts[:-1]
    clauses: list[tuple[str, str]] = []
    for raw_clause in parts:
        clause = raw_clause.strip(" \t")
        if not clause or len(clause) > _MAX_VERSION_LEN + 8:
            raise ManifestValidationError(f"{where} has invalid version specifier {_preview_text(specifier)}")
        match = _SPEC_CLAUSE_RE.match(clause)
        if match is None:
            raise ManifestValidationError(f"{where} has invalid version specifier {_preview_text(specifier)}")
        op, rhs = match.group(1), match.group(2)
        _validate_specifier_clause(op, rhs, where)
        clauses.append((op, rhs))
    return tuple(clauses)


def _version_matches_clause(candidate_str: str, op: str, rhs_str: str, where: str) -> bool:
    _validate_specifier_clause(op, rhs_str, where)
    if op == "===":
        return candidate_str.strip().lower() == rhs_str.strip().lower()
    cand = _parse_pep440(candidate_str)
    if cand is None:
        raise ManifestValidationError(f"{where} has invalid version {candidate_str!r}")
    if op in ("==", "!=") and rhs_str.endswith(".*"):
        target = _parse_pep440(rhs_str[:-2])
        assert target is not None
        matched = _prefix_match(cand, target)
        return matched if op == "==" else not matched
    target = _parse_pep440(rhs_str)
    assert target is not None
    if op == "~=":
        prefix_target = _ParsedVersion(
            raw=rhs_str,
            epoch=target.epoch,
            release=target.release[:-1],
            trimmed=target.trimmed,
            pre=None,
            post=None,
            dev=None,
            key_no_local=target.key_no_local,
            local=(),
        )
        return cand.key_no_local >= target.key_no_local and _prefix_match(cand, prefix_target)
    if op == "==":
        return (cand.full_key == target.full_key) if target.local else (cand.key_no_local == target.key_no_local)
    if op == "!=":
        return (cand.full_key != target.full_key) if target.local else (cand.key_no_local != target.key_no_local)
    if op == "<=":
        return cand.key_no_local <= target.key_no_local
    if op == ">=":
        return cand.key_no_local >= target.key_no_local
    if op == "<":
        # PEP 440 exclusive ordered comparison: <V excludes pre/dev releases of V
        # when V is not itself a pre-release (and dev releases of V.postN).
        if target.is_prerelease:
            return cand.key_no_local < target.key_no_local
        bound_pre_key = (-1, "", 0) if target.post is None else target.key_no_local[2]
        upper_bound = (target.epoch, target.trimmed, bound_pre_key, target.key_no_local[3], (0, 0))
        return cand.key_no_local < upper_bound
    # op == ">": excludes V, V+local, and any post-release of V (including
    # V.postN.devM) when V has no post or dev label.
    if target.dev is not None or target.post is not None:
        return cand.key_no_local > target.key_no_local
    return cand.key_no_local[:3] > target.key_no_local[:3]


def _version_matches_specifier(candidate_str: str, specifier: str, where: str) -> bool:
    clauses = _parse_specifier(specifier, where)
    for op, rhs in clauses:
        if not _version_matches_clause(candidate_str, op, rhs, where):
            return False
    return True


def _marker_environment(extra: str) -> dict[str, str]:
    impl_ver_info = getattr(sys, "implementation", None)
    impl_name = getattr(impl_ver_info, "name", "") if impl_ver_info is not None else ""
    if impl_ver_info is not None and hasattr(impl_ver_info, "version"):
        vi = impl_ver_info.version
        impl_ver = f"{vi.major}.{vi.minor}.{vi.micro}"
        if vi.releaselevel != "final":
            impl_ver += vi.releaselevel[0] + str(vi.serial)
    else:
        impl_ver = "0"
    return {
        "os_name": os.name,
        "sys_platform": sys.platform,
        "platform_machine": platform.machine(),
        "platform_python_implementation": platform.python_implementation(),
        "platform_release": platform.release(),
        "platform_system": platform.system(),
        "platform_version": platform.version(),
        "python_version": ".".join(platform.python_version_tuple()[:2]),
        "python_full_version": platform.python_version(),
        "implementation_name": impl_name,
        "implementation_version": impl_ver,
        "extra": extra,
    }


_MARKER_ENV_KEYS = frozenset(
    {
        "os_name",
        "sys_platform",
        "platform_machine",
        "platform_python_implementation",
        "platform_release",
        "platform_system",
        "platform_version",
        "python_version",
        "python_full_version",
        "implementation_name",
        "implementation_version",
        "extra",
    }
)


def _tokenize_marker(marker: str, where: str) -> list[tuple[str, str]]:
    if len(marker) > MAX_REQUIRES_DIST_LINE_LEN:
        raise ManifestValidationError(f"{where} has a marker exceeding {MAX_REQUIRES_DIST_LINE_LEN} characters")
    tokens: list[tuple[str, str]] = []
    pos = 0
    length = len(marker)
    while pos < length:
        if marker[pos] in " \t":
            pos += 1
            continue
        match = _MARKER_TOKEN_RE.match(marker, pos)
        if match is None:
            raise ManifestValidationError(f"{where} has a marker that cannot be parsed: {_preview_text(marker)}")
        kind = match.lastgroup
        assert kind is not None
        val = match.group(kind)
        if kind == "op":
            val = " ".join(val.split())
        if len(tokens) >= MAX_MARKER_TOKENS:
            raise ManifestValidationError(f"{where} has a marker exceeding {MAX_MARKER_TOKENS} tokens")
        tokens.append((kind, val))
        pos = match.end()
    return tokens


def _validate_marker_syntax(marker: str, where: str) -> None:
    tokens = _tokenize_marker(marker, where)
    idx = 0
    depth = 0

    def parse_or() -> None:
        nonlocal idx
        parse_and()
        while idx < len(tokens) and tokens[idx] == ("logic", "or"):
            idx += 1
            parse_and()

    def parse_and() -> None:
        nonlocal idx
        parse_atom()
        while idx < len(tokens) and tokens[idx] == ("logic", "and"):
            idx += 1
            parse_atom()

    def parse_value() -> None:
        nonlocal idx
        if idx >= len(tokens):
            raise ManifestValidationError(f"{where} has an incomplete marker: {_preview_text(marker)}")
        kind, val = tokens[idx]
        idx += 1
        if kind == "str":
            return
        if kind == "ident" and val in _MARKER_ENV_KEYS:
            return
        raise ManifestValidationError(f"{where} has an unsupported marker term {val!r} in {_preview_text(marker)}")

    def parse_atom() -> None:
        nonlocal idx, depth
        if idx < len(tokens) and tokens[idx][0] == "lparen":
            depth += 1
            if depth > MAX_MARKER_DEPTH:
                raise ManifestValidationError(f"{where} has a marker exceeding nesting depth {MAX_MARKER_DEPTH}")
            idx += 1
            try:
                parse_or()
            finally:
                depth -= 1
            if idx >= len(tokens) or tokens[idx][0] != "rparen":
                raise ManifestValidationError(f"{where} has an unmatched '(' in marker {_preview_text(marker)}")
            idx += 1
            return
        parse_value()
        if idx >= len(tokens) or tokens[idx][0] != "op":
            raise ManifestValidationError(f"{where} expects a comparison operator in marker {_preview_text(marker)}")
        idx += 1
        parse_value()

    try:
        parse_or()
    except RecursionError as exc:
        raise ManifestValidationError(f"{where} has a marker exceeding nesting depth {MAX_MARKER_DEPTH}") from exc
    if idx != len(tokens):
        raise ManifestValidationError(f"{where} has trailing tokens in marker {_preview_text(marker)}")


def _evaluate_marker(marker: str, extra: str, where: str) -> bool:
    tokens = _tokenize_marker(marker, where)

    env = _marker_environment(extra)
    idx = 0
    depth = 0

    def parse_or() -> bool:
        nonlocal idx
        left = parse_and()
        while idx < len(tokens) and tokens[idx] == ("logic", "or"):
            idx += 1
            right = parse_and()
            left = left or right
        return left

    def parse_and() -> bool:
        nonlocal idx
        left = parse_atom()
        while idx < len(tokens) and tokens[idx] == ("logic", "and"):
            idx += 1
            right = parse_atom()
            left = left and right
        return left

    def parse_value() -> tuple[str | None, str]:
        nonlocal idx
        if idx >= len(tokens):
            raise ManifestValidationError(f"{where} has an incomplete marker: {_preview_text(marker)}")
        kind, val = tokens[idx]
        idx += 1
        if kind == "str":
            return None, val[1:-1]
        if kind == "ident" and val in env:
            return val, env[val]
        raise ManifestValidationError(f"{where} has an unsupported marker term {val!r} in {_preview_text(marker)}")

    def parse_atom() -> bool:
        nonlocal idx, depth
        if idx < len(tokens) and tokens[idx][0] == "lparen":
            depth += 1
            if depth > MAX_MARKER_DEPTH:
                raise ManifestValidationError(f"{where} has a marker exceeding nesting depth {MAX_MARKER_DEPTH}")
            idx += 1
            try:
                result = parse_or()
            finally:
                depth -= 1
            if idx >= len(tokens) or tokens[idx][0] != "rparen":
                raise ManifestValidationError(f"{where} has an unmatched '(' in marker {_preview_text(marker)}")
            idx += 1
            return result
        lhs_var, lhs_val = parse_value()
        if idx >= len(tokens) or tokens[idx][0] != "op":
            raise ManifestValidationError(f"{where} expects a comparison operator in marker {_preview_text(marker)}")
        op = tokens[idx][1]
        idx += 1
        rhs_var, rhs_val = parse_value()
        if op == "in":
            return lhs_val in rhs_val
        if op == "not in":
            return lhs_val not in rhs_val
        if (lhs_var == "extra" or rhs_var == "extra") and op in ("==", "!="):
            same = normalize_package_name(lhs_val) == normalize_package_name(rhs_val)
            return same if op == "==" else not same
        if lhs_var in _VERSION_MARKER_VARS and rhs_var is None:
            return _version_matches_clause(lhs_val, op, rhs_val, where)
        if rhs_var in _VERSION_MARKER_VARS and lhs_var is None:
            flipped = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(op, op)
            return _version_matches_clause(rhs_val, flipped, lhs_val, where)
        if op in ("==", "==="):
            return lhs_val == rhs_val
        if op == "!=":
            return lhs_val != rhs_val
        if op == "<":
            return lhs_val < rhs_val
        if op == "<=":
            return lhs_val <= rhs_val
        if op == ">":
            return lhs_val > rhs_val
        if op == ">=":
            return lhs_val >= rhs_val
        raise ManifestValidationError(f"{where} has unsupported marker operator {op!r} in {_preview_text(marker)}")

    try:
        outcome = parse_or()
    except RecursionError as exc:
        raise ManifestValidationError(f"{where} has a marker exceeding nesting depth {MAX_MARKER_DEPTH}") from exc
    if idx != len(tokens):
        raise ManifestValidationError(f"{where} has trailing tokens in marker {_preview_text(marker)}")
    return outcome


@dataclass(frozen=True)
class _ParsedRequirement:
    raw: str
    name: str
    normalized: str
    extras: tuple[str, ...]
    specifier: str
    marker: str | None


def _parse_requires_dist(line: str, path: str) -> _ParsedRequirement:
    where = f"{path} requirement {_preview_text(line)}"
    if len(line) > MAX_REQUIRES_DIST_LINE_LEN:
        raise ManifestValidationError(
            f"{path} has a Requires-Dist line exceeding {MAX_REQUIRES_DIST_LINE_LEN} characters: {_preview_text(line)}"
        )
    if ";" in line:
        req_part, marker_part = line.split(";", 1)
        marker = marker_part.strip(" \t")
        if not marker:
            raise ManifestValidationError(f"{path} asks for {_preview_text(line)}, which has an empty marker")
    else:
        req_part = line
        marker = None
    match = _PEP508_REQ_RE.match(req_part.strip(" \t"))
    if match is None:
        raise ManifestValidationError(f"{path} asks for {_preview_text(line)}, which is not a valid requirement")
    name = match.group("name")
    raw_extras_group = match.group("extras")
    raw_extra_items: list[str] = []
    if raw_extras_group is not None and raw_extras_group.strip(" \t"):
        for raw_item in raw_extras_group.split(","):
            item = raw_item.strip(" \t")
            if not item or not _PEP508_IDENT_RE.match(item):
                raise ManifestValidationError(f"{path} asks for {_preview_text(line)}, which has malformed extras")
            raw_extra_items.append(item)
    if len(raw_extra_items) > MAX_EXTRAS:
        raise ManifestValidationError(f"{path} asks for {name} with more than {MAX_EXTRAS} extras")
    extras = tuple(normalize_package_name(item) for item in raw_extra_items)
    rest = match.group("rest").strip(" \t")
    if rest.startswith("["):
        raise ManifestValidationError(f"{path} asks for {_preview_text(line)}, which has malformed extras")
    if rest.startswith("@"):
        url = rest[1:].strip()
        raise ManifestValidationError(f"{path} asks for {name} from a URL ({url}), which is not allowed")
    # Validate every specifier clause and marker syntax upfront, before marker
    # applicability is evaluated.
    if rest:
        _parse_specifier(rest, where)
    if marker is not None:
        _validate_marker_syntax(marker, where)
    return _ParsedRequirement(
        raw=line,
        name=name,
        normalized=normalize_package_name(name),
        extras=extras,
        specifier=rest,
        marker=marker,
    )


def _read_wheel_requires_dist(path: str, data: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [
                name for name in archive.namelist() if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            ]
            if len(names) != 1:
                raise ManifestValidationError(f"{path} has no single dist-info/METADATA")
            if archive.getinfo(names[0]).file_size > WHEEL_METADATA_MAX_BYTES:
                raise ManifestValidationError(f"{path} has oversized metadata")
            with archive.open(names[0]) as handle:
                raw = handle.read(WHEEL_METADATA_MAX_BYTES + 1)
            if len(raw) > WHEEL_METADATA_MAX_BYTES:
                raise ManifestValidationError(f"{path} has oversized metadata")
    except ManifestValidationError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise ManifestValidationError(f"{path} is not a readable wheel: {exc}") from exc
    message = email.parser.BytesParser().parsebytes(raw, headersonly=True)
    values = [str(value) for value in message.get_all("Requires-Dist") or []]
    if len(values) > MAX_REQUIRES_DIST:
        raise ManifestValidationError(f"{path} declares more than {MAX_REQUIRES_DIST} Requires-Dist entries")
    return values


def _validate_wheel_requires_dist(
    wheels: list[tuple[str, str, str]],
    payloads: Mapping[str, bytes],
) -> None:
    versions = {key: version for key, version, _path in wheels}
    parsed: list[tuple[str, str, _ParsedRequirement]] = []
    for key, _version, path in wheels:
        for line in _read_wheel_requires_dist(path, payloads[path]):
            parsed.append((key, path, _parse_requires_dist(line, path)))

    requested: dict[str, set[str]] = {key: set() for key in versions}
    applying: set[tuple[str, str, int]] = set()
    marker_cache: dict[tuple[str, str], bool] = {}
    changed = True
    while changed:
        changed = False
        for index, (key, path, req) in enumerate(parsed):
            for extra in {""} | requested[key]:
                if req.marker is None:
                    applies = True
                else:
                    cache_key = (req.marker, extra)
                    cached = marker_cache.get(cache_key)
                    if cached is None:
                        cached = _evaluate_marker(req.marker, extra, f"{path} requirement {_preview_text(req.raw)}")
                        marker_cache[cache_key] = cached
                    applies = cached
                if not applies:
                    continue
                applying.add((key, path, index))
                if req.normalized not in versions:
                    continue
                wanted = set(req.extras) - requested[req.normalized]
                if wanted:
                    if len(requested[req.normalized]) + len(wanted) > MAX_EXTRAS:
                        raise ManifestValidationError(
                            f"{path} requests more than {MAX_EXTRAS} cumulative extras for {req.name}"
                        )
                    requested[req.normalized] |= wanted
                    changed = True

    for _key, path, index in sorted(applying, key=lambda item: (item[1], item[2])):
        req = parsed[index][2]
        found = versions.get(req.normalized)
        if found is None:
            raise ManifestValidationError(f"{path} needs {req.name}, which the bundle carries no wheel for")
        if req.specifier and not _version_matches_specifier(found, req.specifier, f"{path} requirement {req.raw!r}"):
            raise ManifestValidationError(f"{path} needs {req.name}{req.specifier}, but the bundle carries {found}")


def validate_baked_wheels(
    manifest: Mapping[str, Any],
    wheel_digests: Mapping[str, str],
    *,
    root: str | os.PathLike[str] | None = None,
    wheel_bytes: Mapping[str, bytes] | None = None,
) -> None:
    """Verify bundled ``wheels/*.whl`` files against ``dependencies.requirements``.

    When ``root`` or ``wheel_bytes`` is supplied, also inspects each wheel's
    ``.dist-info/METADATA`` and verifies every applicable ``Requires-Dist``
    (evaluated for the current Python interpreter and platform, including
    transitive requested extras) is satisfied by another bundled wheel.
    """
    baked = sorted(path for path in wheel_digests if path == WHEELS_DIR or path.startswith(f"{WHEELS_DIR}/"))
    if not baked:
        return
    deps = _validate_dependencies(manifest.get("dependencies", {}))
    if not deps:
        raise ManifestValidationError("bundle carries wheels under wheels/ but dependencies.requirements is empty")
    locked = {normalize_package_name(req.name): req for req in deps}
    covered: set[str] = set()
    wheels: list[tuple[str, str, str]] = []
    payloads: dict[str, bytes] = {}
    root_path = Path(root).resolve() if root is not None else None
    for relative in baked:
        filename = relative.removeprefix(f"{WHEELS_DIR}/")
        identity = parse_wheel_filename(filename) if "/" not in filename else None
        if identity is None:
            raise ManifestValidationError(f"{relative} is not a wheel directly under {WHEELS_DIR}/")
        dist_name, dist_version = identity
        requirement = locked.get(dist_name)
        if requirement is None:
            raise ManifestValidationError(f"{relative} is not a locked dependency")
        if dist_version.lower() != requirement.version.replace("_", "-").lower():
            raise ManifestValidationError(
                f"{relative} is version {dist_version} but the lock pins {requirement.name} {requirement.version}"
            )
        digest = wheel_digests[relative].lower()
        if f"sha256:{digest}" not in {h.lower() for h in requirement.hashes}:
            raise ManifestValidationError(
                f"{relative} digest sha256:{digest} is not among the hashes locked for {requirement.name}"
            )
        covered.add(dist_name)
        wheels.append((dist_name, requirement.version.replace("_", "-"), relative))
        if wheel_bytes is not None and relative in wheel_bytes:
            payloads[relative] = wheel_bytes[relative]
        elif root_path is not None:
            wheel_file = root_path / relative
            if wheel_file.is_symlink() or not wheel_file.is_file():
                raise ManifestValidationError(f"{relative} is missing from the bundle")
            payloads[relative] = wheel_file.read_bytes()
    missing = sorted(set(locked) - covered)
    if missing:
        raise ManifestValidationError(
            f"dependencies.requirements locks {', '.join(missing)} but {WHEELS_DIR}/ carries no wheel for it"
        )
    if len(payloads) == len(wheels):
        _validate_wheel_requires_dist(wheels, payloads)


def validate_manifest_dir(
    directory: str | os.PathLike[str],
    *,
    ignore_hashes: bool = False,
    allow_local_source: bool = True,
    allow_undeclared: bool = False,
    allow_unknown_kind: bool = False,
) -> ValidatedManifest:
    """Validate a plugin or provider directory on disk, including file integrity."""
    root = Path(directory).resolve()
    manifest_path = find_manifest_path(root)
    raw = read_manifest(manifest_path)
    if manifest_path.name == PLUGIN_MANIFEST_FILE and raw.get("schema_version") != SCHEMA_VERSION_PLUGIN:
        raise ManifestValidationError(f"{PLUGIN_MANIFEST_FILE} must declare schema_version 2")
    if manifest_path.name == PROVIDER_MANIFEST_FILE and raw.get("schema_version") != SCHEMA_VERSION_PROVIDER:
        raise ManifestValidationError(f"{PROVIDER_MANIFEST_FILE} must declare schema_version 1")
    validated = validate_manifest(
        raw,
        allow_local_source=allow_local_source,
        require_files=True,
        ignore_hashes=ignore_hashes,
        allow_unknown_kind=allow_unknown_kind,
    )
    assert validated.files is not None
    actual_digests: dict[str, str] = {}
    for relative_path, expected in validated.files.items():
        file_path = root / relative_path
        resolved = file_path.resolve(strict=False)
        if root not in resolved.parents:
            raise ManifestValidationError(f"path escapes bundle root: {relative_path}")
        if file_path.is_symlink():
            raise ManifestValidationError(f"symlink not allowed: {relative_path}")
        if not file_path.is_file():
            raise ManifestValidationError(f"missing declared file: {relative_path}")
        actual = file_sha256(file_path)
        actual_digests[relative_path] = actual
        if not ignore_hashes and actual != expected:
            raise ManifestValidationError(f"SHA-256 mismatch for {relative_path}: expected {expected}, got {actual}")
    if not ignore_hashes:
        actual_bundle = bundle_sha256(raw, root)
        if actual_bundle != validated.bundle_sha256:
            raise ManifestValidationError(
                f"bundle_sha256 mismatch: expected {validated.bundle_sha256}, got {actual_bundle}"
            )
    if not allow_undeclared:
        discovered = discover_bundle_files(root, schema_version=validated.schema_version)
        undeclared = [rel for rel in discovered if rel not in validated.files]
        if undeclared:
            raise ManifestValidationError(f"undeclared bundle file: {', '.join(undeclared)}")
    if validated.schema_version == SCHEMA_VERSION_PLUGIN:
        validate_baked_wheels(raw, actual_digests, root=root)
    return validated


def generate_plugin_json_schema() -> dict[str, Any]:
    """Generate the draft 2020-12 JSON Schema for schema-2 ``plugin.json``."""
    return {
        "$schema": JSON_SCHEMA_DRAFT,
        "$id": PLUGIN_SCHEMA_URL,
        "title": "Bazarr+ Plugin Manifest",
        "description": "Schema-2 manifest (plugin.json) for Bazarr+ plugins.",
        "type": "object",
        "required": [
            "schema_version",
            "id",
            "kind",
            "kind_api",
            "name",
            "version",
            "files",
            "bundle_sha256",
        ],
        "additionalProperties": True,
        "properties": {
            "$schema": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "description": "Optional JSON Schema URI for editor validation and autocomplete.",
            },
            "schema_version": {
                "const": SCHEMA_VERSION_PLUGIN,
                "description": "Manifest envelope schema version (must be 2 for plugin.json).",
            },
            "id": {
                "$ref": "#/$defs/pluginId",
                "description": "Unique lowercase plugin identifier.",
            },
            "provider_id": {
                "$ref": "#/$defs/pluginId",
                "description": "Optional legacy identifier; when present, must equal id.",
            },
            "kind": {
                "type": "string",
                "enum": list(KNOWN_KINDS),
                "description": "Plugin kind defining the lifecycle and host integration contract.",
            },
            "kind_api": {
                "type": "string",
                "pattern": "^bazarr\\.[a-z][a-z0-9_]*\\.v[1-9][0-9]*$",
                "description": "Versioned kind API contract, such as bazarr.extension.v1.",
            },
            "name": {
                "type": "string",
                "minLength": 1,
                "description": "Human-readable display name shown in Bazarr+.",
            },
            "version": {
                "type": "string",
                "pattern": "^[A-Za-z0-9][A-Za-z0-9_.!+~-]*$",
                "description": "Plugin release version identifier.",
            },
            "description": {
                "type": "string",
                "description": "Short summary of what the plugin does.",
            },
            "min_host_version": {
                "$ref": "#/$defs/semver",
                "description": "Optional minimum Bazarr+ host version required to install this plugin.",
            },
            "min_sdk_version": {
                "$ref": "#/$defs/semver",
                "description": "Optional minimum bazarr-plugin-sdk version required by this plugin.",
            },
            "platforms": {
                "type": "array",
                "minItems": 1,
                "uniqueItems": True,
                "items": {"type": "string", "enum": sorted(PLATFORMS)},
                "description": "Supported host platforms, or ['any'] for platform-independent plugins.",
            },
            "python_tags": {
                "type": "array",
                "uniqueItems": True,
                "items": {"type": "string", "pattern": "^(?:cp3[0-9]{1,2}|py3)$"},
                "description": "Compatible CPython tags (e.g. cp313, cp314, cp315) or py3.",
            },
            "runtime": {"$ref": "#/$defs/runtime"},
            "entry_module": {
                "type": "string",
                "pattern": "^[A-Za-z_][A-Za-z0-9_]*$",
                "description": "Top-level Python module name for python worker plugins (without .py).",
            },
            "entry_class": {
                "type": "string",
                "pattern": "^[A-Za-z_][A-Za-z0-9_]*$",
                "description": "Plugin subclass name exported by entry_module.",
            },
            "permissions": {
                "type": "array",
                "uniqueItems": True,
                "items": {"type": "string", "enum": sorted(PERMISSIONS)},
                "description": "Sandbox permissions requested by this plugin.",
            },
            "requires": {
                "type": "array",
                "uniqueItems": True,
                "items": {"$ref": "#/$defs/capability"},
                "description": "Host or plugin capabilities required at runtime.",
            },
            "requires_option_slot": {
                "type": "string",
                "pattern": "^[a-z][a-z0-9_-]{0,63}$",
                "not": {"enum": sorted(RESERVED_OPTION_SLOTS)},
                "description": "Optional profile option slot consumed by this plugin (matches a producer's selectable_options key).",
            },
            "requires_provides": {
                "type": "array",
                "uniqueItems": True,
                "items": {
                    "allOf": [
                        {"$ref": "#/$defs/capability"},
                        {"not": {"pattern": "^host\\."}},
                    ]
                },
                "description": "Optional plugin-provided capabilities (such as workflow.v1) expected alongside this plugin.",
            },
            "provides": {
                "type": "array",
                "uniqueItems": True,
                "items": {
                    "allOf": [
                        {"$ref": "#/$defs/capability"},
                        {"not": {"pattern": "^host\\."}},
                    ]
                },
                "description": "Capabilities exported by this plugin (cannot start with host.).",
            },
            "extends": {
                "type": "object",
                "required": ["id", "capability"],
                "additionalProperties": False,
                "properties": {
                    "id": {"$ref": "#/$defs/pluginId"},
                    "capability": {
                        "allOf": [
                            {"$ref": "#/$defs/capability"},
                            {"not": {"pattern": "^host\\."}},
                        ]
                    },
                },
            },
            "endpoints": {
                "type": "array",
                "uniqueItems": True,
                "items": {"$ref": "#/$defs/endpoint"},
                "description": "Fixed outbound origins contacted by the plugin (scheme://host:port).",
            },
            "login": {
                "type": "object",
                "required": ["argv", "flow", "paths"],
                "additionalProperties": False,
                "properties": {
                    "argv": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 64,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "flow": {"type": "string", "enum": sorted(LOGIN_FLOWS)},
                    "paths": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "minLength": 1, "pattern": "^[^/\\\\].*$"},
                    },
                },
            },
            "service_spec": {"$ref": "#/$defs/serviceSpec"},
            "settings_version": {
                "type": "integer",
                "minimum": 1,
                "description": "Positive integer version for stored plugin settings schema.",
            },
            "settings": {"$ref": "#/$defs/settings"},
            "settings_page": {"$ref": "#/$defs/settingsPage"},
            "ui": {"$ref": "#/$defs/ui"},
            "config_schema": {"$ref": "#/$defs/providerConfigSchema"},
            "secret_fields": {
                "type": "array",
                "uniqueItems": True,
                "items": {"$ref": "#/$defs/settingKey"},
            },
            "supported_media": {
                "type": "array",
                "minItems": 1,
                "uniqueItems": True,
                "items": {"type": "string", "enum": sorted(SUPPORTED_PROVIDER_MEDIA)},
            },
            "languages": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "dependencies": {"$ref": "#/$defs/dependencies"},
            "files": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": {"$ref": "#/$defs/sha256"},
                "propertyNames": {
                    "type": "string",
                    "minLength": 1,
                    "not": {
                        "anyOf": [
                            {"const": PLUGIN_MANIFEST_FILE},
                            {"const": PROVIDER_MANIFEST_FILE},
                            {"pattern": "^/"},
                            {"pattern": "\\\\"},
                            {"pattern": "(^|/)\\.\\.(/|$)"},
                        ]
                    },
                },
                "description": "Map of relative POSIX bundle file paths to lowercase SHA-256 hex digests.",
            },
            "bundle_sha256": {
                "$ref": "#/$defs/sha256",
                "description": "SHA-256 digest over sorted (path, NUL, byte length, NUL, bytes, NUL).",
            },
            "source": {"$ref": "#/$defs/source"},
        },
        "allOf": [
            {
                "if": {
                    "properties": {"settings": {"type": "object"}},
                    "required": ["settings"],
                },
                "then": {"required": ["settings_version"]},
            },
            {
                "if": {
                    "properties": {
                        "settings_version": {"type": "integer"},
                    },
                    "required": ["settings_version"],
                },
                "then": {
                    "anyOf": [
                        {"required": ["settings"]},
                        {"required": ["settings_page"]},
                    ]
                },
            },
            {
                "if": {"properties": {"kind": {"const": SUBTITLE_PROVIDER}}},
                "then": {
                    "not": {"required": ["settings"]},
                },
            },
            {
                "if": {
                    "required": ["secret_fields"],
                    "properties": {"secret_fields": {"type": "array", "minItems": 1}},
                },
                "then": {"required": ["config_schema"]},
            },
            {
                "if": {
                    "properties": {"login": {"type": "object"}},
                    "required": ["login"],
                },
                "then": {
                    "required": ["permissions"],
                    "properties": {"permissions": {"contains": {"const": "interactive_login"}}},
                },
            },
            {
                "if": {
                    "properties": {
                        "service_spec": {
                            "type": "object",
                            "properties": {"network_profile": {"const": "vpn_tunnel"}},
                            "required": ["network_profile"],
                        }
                    },
                    "required": ["service_spec"],
                },
                "then": {
                    "required": ["permissions"],
                    "properties": {"permissions": {"contains": {"const": "vpn_tunnel"}}},
                },
            },
            {
                "if": {
                    "properties": {
                        "runtime": {
                            "type": "object",
                            "properties": {"artifact": {"const": OCI}},
                            "required": ["artifact"],
                        }
                    },
                    "required": ["runtime"],
                },
                "then": {
                    "required": ["permissions"],
                    "properties": {
                        "permissions": {"contains": {"const": "docker"}},
                        "runtime": {"required": ["image", "index_digest"]},
                    },
                },
            },
            {
                "if": {
                    "properties": {
                        "runtime": {
                            "type": "object",
                            "properties": {
                                "artifact": {"const": ARCHIVE},
                                "process": {"const": "daemon"},
                            },
                            "required": ["artifact", "process"],
                        }
                    },
                    "required": ["runtime"],
                },
                "then": {
                    "required": ["permissions", "platforms"],
                    "properties": {
                        "permissions": {"contains": {"const": "binaries"}},
                        "platforms": {"not": {"contains": {"const": ANY_PLATFORM}}},
                        "runtime": {"required": ["archives"]},
                    },
                },
            },
            {
                "if": {
                    "properties": {
                        "runtime": {
                            "type": "object",
                            "properties": {"artifact": {"const": ARCHIVE}},
                            "required": ["artifact"],
                        }
                    },
                    "required": ["runtime"],
                },
                "then": {
                    "required": ["platforms"],
                    "properties": {"platforms": {"not": {"contains": {"const": ANY_PLATFORM}}}},
                },
            },
            {
                "if": {
                    "properties": {
                        "platforms": {
                            "type": "array",
                            "contains": {"const": ANY_PLATFORM},
                        }
                    },
                    "required": ["platforms"],
                },
                "then": {"properties": {"platforms": {"maxItems": 1}}},
            },
        ],
        "$defs": {
            "pluginId": {"type": "string", "pattern": "^[a-z][a-z0-9_]{1,63}$"},
            "settingKey": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
            "capability": {
                "type": "string",
                "pattern": "^[a-z][a-z0-9_]*(?:\\.[a-z][a-z0-9_]*)*\\.v[1-9][0-9]*$",
            },
            "semver": {
                "type": "string",
                "pattern": (
                    "^v?(?:0|[1-9][0-9]*)\\.(?:0|[1-9][0-9]*)\\.(?:0|[1-9][0-9]*)"
                    "(?:-[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?"
                    "(?:\\+[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?$"
                ),
            },
            "sha256": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$"},
            "endpoint": {
                "type": "string",
                "pattern": (
                    "^(?:https|http)://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]{2,63}:[1-9][0-9]{0,4}$"
                ),
            },
            "archiveAsset": {
                "type": "object",
                "required": ["url", "sha256", "size", "format", "entrypoint"],
                "additionalProperties": False,
                "properties": {
                    "url": {
                        "type": "string",
                        "format": "uri",
                        "pattern": "^https://",
                        "maxLength": ARCHIVE_MAX_URL_CHARS,
                    },
                    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "size": {"type": "integer", "minimum": 1, "maximum": ARCHIVE_MAX_SIZE},
                    "format": {"type": "string", "enum": sorted(ARCHIVE_FORMATS)},
                    "entrypoint": {"type": "string", "minLength": 1, "pattern": "^[^/\\\\].*$"},
                },
            },
            "runtime": {
                "type": "object",
                "required": ["artifact", "process"],
                "additionalProperties": True,
                "properties": {
                    "artifact": {
                        "type": "string",
                        "enum": sorted({a for a, _ in RUNTIME_COMBINATIONS}),
                    },
                    "process": {
                        "type": "string",
                        "enum": sorted({p for _, p in RUNTIME_COMBINATIONS}),
                    },
                    "image": {"type": "string", "minLength": 1, "maxLength": OCI_IMAGE_MAX_CHARS},
                    "index_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    "memory_request": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MEMORY_REQUEST_MAX_BYTES,
                    },
                    "archives": {
                        "type": "object",
                        "minProperties": 1,
                        "propertyNames": {"enum": sorted(PLATFORMS - {ANY_PLATFORM})},
                        "additionalProperties": {"$ref": "#/$defs/archiveAsset"},
                    },
                },
                "oneOf": [
                    {
                        "properties": {
                            "artifact": {"const": artifact},
                            "process": {"const": process},
                        }
                    }
                    for artifact, process in sorted(RUNTIME_COMBINATIONS)
                ],
            },
            "settingField": {
                "type": "object",
                "required": ["key", "type"],
                "additionalProperties": True,
                "properties": {
                    "key": {"$ref": "#/$defs/settingKey"},
                    "type": {"type": "string", "enum": sorted(SETTING_TYPES)},
                    "label": {"type": "string"},
                    "description": {"type": "string"},
                    "secret": {"type": "boolean"},
                    "required": {"type": "boolean"},
                    "destination": {"type": "boolean"},
                },
            },
            "settings": {
                "type": "object",
                "required": ["fields"],
                "additionalProperties": True,
                "properties": {
                    "fields": {"type": "array", "items": {"$ref": "#/$defs/settingField"}},
                    "backend_types": {
                        "type": "object",
                        "propertyNames": {"$ref": "#/$defs/settingKey"},
                        "additionalProperties": {
                            "type": "object",
                            "additionalProperties": True,
                            "properties": {
                                "endpoints": {
                                    "type": "array",
                                    "items": {"$ref": "#/$defs/endpoint"},
                                },
                                "fields": {
                                    "type": "array",
                                    "items": {"$ref": "#/$defs/settingField"},
                                },
                            },
                        },
                    },
                },
            },
            "settingsPage": {
                "type": "object",
                "required": ["title", "sections"],
                "additionalProperties": False,
                "properties": {
                    "slug": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                    "title": {"type": "string", "minLength": 1, "maxLength": SETTINGS_PAGE_TITLE_MAX},
                    "description": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": SETTINGS_PAGE_TEXT_MAX,
                    },
                    "test_action": {
                        "type": "object",
                        "required": ["label", "op"],
                        "additionalProperties": False,
                        "properties": {
                            "label": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": SETTINGS_PAGE_TITLE_MAX,
                            },
                            "op": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
                        },
                    },
                    "service_capability": {"$ref": "#/$defs/capability"},
                    "service_field": {"$ref": "#/$defs/settingKey"},
                    "service_mode_field": {"$ref": "#/$defs/settingKey"},
                    "service_mode_value": {"type": "string"},
                    "origin_field": {"$ref": "#/$defs/settingKey"},
                    "sections": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": SETTINGS_PAGE_MAX_SECTIONS,
                        "items": {
                            "type": "object",
                            "required": ["id", "title", "fields"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
                                "title": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": SETTINGS_PAGE_TITLE_MAX,
                                },
                                "description": {"type": "string", "maxLength": SETTINGS_PAGE_TEXT_MAX},
                                "visible_when": {"type": "object", "minProperties": 1},
                                "fields": {
                                    "type": "array",
                                    "minItems": 1,
                                    "maxItems": SETTINGS_PAGE_MAX_FIELDS,
                                    "items": {
                                        "type": "object",
                                        "required": ["key", "type", "label"],
                                        "additionalProperties": False,
                                        "properties": {
                                            "key": {"$ref": "#/$defs/settingKey"},
                                            "type": {
                                                "type": "string",
                                                "enum": sorted(SETTINGS_PAGE_FIELD_TYPES),
                                            },
                                            "label": {
                                                "type": "string",
                                                "minLength": 1,
                                                "maxLength": SETTINGS_PAGE_TITLE_MAX * 2,
                                            },
                                            "description": {"type": "string"},
                                            "default": {},
                                            "required": {"type": "boolean"},
                                            "options": {"type": "array"},
                                            "min": {"type": "number"},
                                            "max": {"type": "number"},
                                            "step": {"type": "number"},
                                            "placeholder": {"type": "string"},
                                            "visible_when": {"type": "object"},
                                            "options_op": {
                                                "type": "string",
                                                "pattern": "^[a-z][a-z0-9_]{0,63}$",
                                            },
                                            "options_depends_on": {
                                                "type": "array",
                                                "items": {"$ref": "#/$defs/settingKey"},
                                            },
                                            "download_action": {"type": "string"},
                                            "delete_action": {"type": "string"},
                                            "grant": {
                                                "type": "string",
                                                "enum": ["executable", "read_file"],
                                            },
                                            "executable_names": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                            "companion_names": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                            "extensions": {
                                                "type": "array",
                                                "items": {
                                                    "type": "string",
                                                    "pattern": "^\\.[a-z0-9]{1,16}$",
                                                },
                                            },
                                            "origin_bound_secret": {"type": "boolean"},
                                            "host_only": {"type": "boolean"},
                                            "free_text": {"type": "boolean"},
                                            "options_autoload": {"type": "boolean"},
                                            "pattern": {"type": "string", "maxLength": 256},
                                            "url": {"type": "boolean"},
                                            "max_length": {
                                                "type": "integer",
                                                "minimum": 1,
                                                "maximum": 65536,
                                            },
                                            "fields": {"type": "array"},
                                            "min_items": {"type": "integer", "minimum": 0},
                                            "max_items": {
                                                "type": "integer",
                                                "minimum": 1,
                                                "maximum": SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS,
                                            },
                                            "item_label_field": {"$ref": "#/$defs/settingKey"},
                                            "add_label": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "actions": {
                        "type": "array",
                        "maxItems": SETTINGS_PAGE_MAX_ACTIONS,
                        "items": {
                            "type": "object",
                            "required": ["id", "op", "label", "network", "heavy"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
                                "op": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
                                "label": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": SETTINGS_PAGE_TITLE_MAX,
                                },
                                "network": {"type": "boolean"},
                                "heavy": {"type": "boolean"},
                                "description": {"type": "string"},
                                "section": {"type": "string"},
                                "visible_when": {"type": "object"},
                                "params": {"type": "object"},
                                "inputs": {"type": "array", "minItems": 1, "maxItems": 8},
                                "result_field": {"$ref": "#/$defs/settingKey"},
                                "confirm": {"type": ["boolean", "string"]},
                            },
                        },
                    },
                    "local_assets": {
                        "type": "array",
                        "maxItems": SETTINGS_PAGE_MAX_ASSETS,
                        "items": {"type": "object"},
                    },
                },
            },
            "serviceSpec": {
                "type": "object",
                "required": sorted(SERVICE_SPEC_REQUIRED_KEYS),
                "additionalProperties": False,
                "allOf": [
                    {
                        "if": {
                            "not": {
                                "properties": {"health_mode": {"const": "image_default"}},
                                "required": ["health_mode"],
                            }
                        },
                        "then": {"required": ["health_path"]},
                    },
                    {
                        "if": {"required": ["secret_file_allowlist"]},
                        "then": {
                            "required": ["state_volume"],
                            "properties": {"state_volume": {"const": "/data"}},
                        },
                    },
                ],
                "properties": {
                    **{
                        key: {"type": "integer", "minimum": low, "maximum": high}
                        for key, (low, high) in SERVICE_SPEC_INT_RANGES.items()
                    },
                    "health_path": {
                        "type": "string",
                        "pattern": "^/",
                        "maxLength": SERVICE_HEALTH_PATH_MAX,
                    },
                    "health_mode": {
                        "type": "string",
                        "enum": sorted(SERVICE_HEALTH_MODES),
                        "default": "http_python",
                    },
                    "gpu_profile": {"type": "string", "enum": sorted(SERVICE_GPU_PROFILES)},
                    "network_profile": {
                        "type": "string",
                        "enum": sorted(SERVICE_NETWORK_PROFILES),
                        "default": "none",
                    },
                    "lifecycle": {
                        "type": "string",
                        "enum": sorted(SERVICE_LIFECYCLES),
                        "default": "on_demand",
                    },
                    "route_profile": {"type": "string", "enum": sorted(SERVICE_ROUTE_PROFILES)},
                    "egress_routing": {
                        "type": "string",
                        "enum": sorted(SERVICE_EGRESS_ROUTING),
                        "default": "inherit",
                    },
                    "env": {
                        "type": "object",
                        "maxProperties": SERVICE_ENV_MAX_ENTRIES,
                        "propertyNames": {"pattern": "^[A-Z][A-Z0-9_]{1,63}$"},
                        "additionalProperties": {
                            "type": "string",
                            "maxLength": SERVICE_ENV_MAX_VALUE,
                        },
                    },
                    "runtime_env_allowlist": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": SERVICE_RUNTIME_ENV_ALLOWLIST_MAX,
                        "uniqueItems": True,
                        "items": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]{1,63}$"},
                    },
                    "secret_file_allowlist": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": SERVICE_SECRET_FILE_ALLOWLIST_MAX,
                        "uniqueItems": True,
                        "items": {
                            "type": "string",
                            "pattern": "^/data/secrets/[A-Za-z0-9._-]{1,64}$",
                        },
                    },
                    "cache_volume": {"type": "string", "pattern": "^/", "maxLength": 256},
                    "state_volume": {"type": "string", "enum": sorted(SERVICE_STATE_VOLUMES)},
                    "read_only_rootfs": {"type": "boolean"},
                    "tmpfs": {
                        "type": "object",
                        "minProperties": 1,
                        "maxProperties": SERVICE_TMPFS_MAX_ENTRIES,
                        "additionalProperties": {
                            "type": "string",
                            "pattern": "^[1-9][0-9]{0,3}[mM]$",
                        },
                    },
                    "cpus": {
                        "type": "number",
                        "minimum": SERVICE_SPEC_CPUS_RANGE[0],
                        "maximum": SERVICE_SPEC_CPUS_RANGE[1],
                    },
                    "gpu_help": {"type": "string", "minLength": 1, "maxLength": SERVICE_GPU_HELP_MAX},
                },
            },
            "uiHtmlEntry": {
                "type": "string",
                "pattern": r"^ui/(?:(?!\.\.?/)[^/\\#?%\x00-\x1f\x7f]+/)*(?!\.+\.html(?!\n)$)[^/\\#?%\x00-\x1f\x7f]+\.html(?!\n)$",
                "description": "Relative POSIX path to a lowercase .html entrypoint under ui/ declared in files.",
            },
            "ui": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": False,
                "allOf": [
                    {
                        "if": {"required": ["media_panel"]},
                        "then": {"required": ["entry"]},
                    },
                    {
                        "if": {
                            "required": ["settings_panel"],
                            "properties": {"settings_panel": {"not": {"required": ["entry"]}}},
                        },
                        "then": {"required": ["entry"]},
                    },
                    {
                        "if": {
                            "required": ["pages"],
                            "properties": {"pages": {"contains": {"not": {"required": ["entry"]}}}},
                        },
                        "then": {"required": ["entry"]},
                    },
                    {
                        "if": {
                            "required": ["widgets"],
                            "properties": {"widgets": {"contains": {"not": {"required": ["entry"]}}}},
                        },
                        "then": {"required": ["entry"]},
                    },
                ],
                "properties": {
                    "entry": {"$ref": "#/$defs/uiHtmlEntry"},
                    "settings_panel": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "entry": {"$ref": "#/$defs/uiHtmlEntry"},
                            "label": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": SETTINGS_PAGE_TITLE_MAX,
                                "pattern": r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*(?!\n)$",
                            },
                            "full_bleed": {"type": "boolean"},
                        },
                    },
                    "media_panel": {
                        "type": "object",
                        "required": ["label", "media_types"],
                        "additionalProperties": False,
                        "properties": {
                            "label": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": SETTINGS_PAGE_TITLE_MAX,
                                "pattern": r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*(?!\n)$",
                            },
                            "icon": {
                                "type": "string",
                                "pattern": r"^[a-z][a-z0-9_-]{0,31}(?!\n)$",
                            },
                            "media_types": {
                                "type": "array",
                                "minItems": 1,
                                "uniqueItems": True,
                                "items": {"type": "string", "enum": sorted(UI_MEDIA_TYPES)},
                                "description": (
                                    "Supported mounted media-panel types: movie, series, episode, source, sports "
                                    "(league view with entity 'league'), and sports_event (event row modal, delivered "
                                    "with canonical target media_type 'sports' and entity 'event')."
                                ),
                            },
                        },
                    },
                    "pages": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": UI_MAX_PAGES,
                        "description": "Optional top-level sidebar pages hosted at /plugins/<plugin_id>/<id>.",
                        "items": {
                            "type": "object",
                            "required": ["id", "label"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "pattern": r"^[a-z][a-z0-9_-]{0,31}(?!\n)$",
                                    "not": {"enum": sorted(RESERVED_OPTION_SLOTS)},
                                },
                                "label": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": UI_SLOT_LABEL_MAX,
                                    "pattern": r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*(?!\n)$",
                                },
                                "entry": {"$ref": "#/$defs/uiHtmlEntry"},
                                "icon": {
                                    "type": "string",
                                    "enum": sorted(UI_ICON_ALLOWLIST),
                                    "default": "puzzle",
                                },
                                "full_bleed": {"type": "boolean", "default": False},
                            },
                        },
                    },
                    "widgets": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": UI_MAX_WIDGETS,
                        "description": "Optional dashboard widgets rendered in the Discover Plugins section.",
                        "items": {
                            "type": "object",
                            "required": ["id", "label"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "pattern": r"^[a-z][a-z0-9_-]{0,31}(?!\n)$",
                                    "not": {"enum": sorted(RESERVED_OPTION_SLOTS)},
                                },
                                "label": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": UI_SLOT_LABEL_MAX,
                                    "pattern": r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*(?!\n)$",
                                },
                                "entry": {"$ref": "#/$defs/uiHtmlEntry"},
                                "size": {
                                    "type": "string",
                                    "enum": sorted(UI_WIDGET_SIZES),
                                    "default": "half",
                                },
                                "height": {
                                    "type": "integer",
                                    "minimum": UI_WIDGET_HEIGHT_MIN,
                                    "maximum": UI_WIDGET_HEIGHT_MAX,
                                    "default": UI_WIDGET_HEIGHT_DEFAULT,
                                },
                            },
                        },
                    },
                },
            },
            "providerConfigSchema": {
                "type": "object",
                "required": ["type"],
                "properties": {
                    "type": {"const": "object"},
                    "properties": {
                        "type": "object",
                        "propertyNames": {"$ref": "#/$defs/settingKey"},
                        "additionalProperties": {
                            "type": "object",
                            "required": ["type"],
                            "properties": {
                                "type": {
                                    "type": "string",
                                    "enum": sorted(SUPPORTED_CONFIG_TYPES),
                                }
                            },
                        },
                    },
                    "required": {
                        "type": "array",
                        "items": {"$ref": "#/$defs/settingKey"},
                    },
                    "additionalProperties": {"type": "boolean"},
                },
            },
            "dependencyRequirement": {
                "type": "object",
                "required": ["name", "version", "hashes"],
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]*$"},
                    "version": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.!+~-]*$"},
                    "hashes": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "pattern": "^sha256:[0-9a-fA-F]{64}$"},
                    },
                },
            },
            "dependencies": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "requirements": {
                        "type": "array",
                        "items": {"$ref": "#/$defs/dependencyRequirement"},
                    }
                },
            },
            "source": {
                "oneOf": [
                    {
                        "type": "object",
                        "required": ["type"],
                        "additionalProperties": True,
                        "properties": {
                            "type": {"const": "local"},
                            "commit": {"type": "string", "pattern": "^[0-9a-fA-F]{40}$"},
                        },
                    },
                    {
                        "type": "object",
                        "required": ["type", "repo", "ref", "commit"],
                        "additionalProperties": True,
                        "properties": {
                            "type": {"const": "github"},
                            "repo": {"type": "string", "pattern": "^[^/]+/[^/]+$"},
                            "ref": {"type": "string", "minLength": 1},
                            "commit": {"type": "string", "pattern": "^[0-9a-fA-F]{40}$"},
                            "path": {"type": "string"},
                            "bundle_path": {"type": "string"},
                            "trusted": {"type": "boolean"},
                            "catalog_url": {"type": "string"},
                        },
                    },
                ]
            },
        },
    }


def load_plugin_json_schema() -> dict[str, Any]:
    """Load the packaged draft 2020-12 JSON Schema, falling back to generation."""
    try:
        resource = resources.files("bazarr_plugin_sdk").joinpath("schemas").joinpath("plugin.schema.json")
        if resource.is_file():
            return json.loads(resource.read_text(encoding="utf-8"))
    except Exception:
        pass
    return generate_plugin_json_schema()


__all__ = [
    "ANY_PLATFORM",
    "ARCHIVE",
    "ARCHIVE_FORMATS",
    "ArchiveAsset",
    "CAPABILITY_RE",
    "DependencyRequirement",
    "EGRESS_PROXY",
    "ENDPOINT_RE",
    "ENTRY_MODULE_RE",
    "EXACT_VERSION_RE",
    "EXTENSION",
    "Extends",
    "HEX_COMMIT_RE",
    "HEX_SHA256_RE",
    "JSON_SCHEMA_DRAFT",
    "KIND_API_RE",
    "KIND_RE",
    "KNOWN_KINDS",
    "KNOWN_KIND_APIS",
    "LEGACY_PROVIDER_HUB_API",
    "LOCAL_COMMIT_PLACEHOLDER",
    "LOGIN_FLOWS",
    "LOGIN_KEYS",
    "MEDIA_SOURCE",
    "ManifestValidationError",
    "NOTIFIER",
    "OCI",
    "OCR_ENGINE",
    "OPTION_SLOT_RE",
    "PERMISSIONS",
    "PLATFORMS",
    "PLUGIN_ID_RE",
    "PLUGIN_MANIFEST_FILE",
    "PLUGIN_SCHEMA_URL",
    "POST_PROCESSOR",
    "PROVIDER_MANIFEST_FILE",
    "PYTHON_BUNDLE",
    "PYTHON_TAG_RE",
    "RESERVED_OPTION_SLOTS",
    "RUNTIME_COMBINATIONS",
    "SCHEMA_VERSION_PLUGIN",
    "SCHEMA_VERSION_PROVIDER",
    "SEMVER_RE",
    "SERVICE",
    "SERVICE_EGRESS_ROUTING",
    "SERVICE_HEALTH_MODES",
    "SERVICE_LIFECYCLES",
    "SERVICE_NETWORK_PROFILES",
    "SERVICE_ROUTE_PROFILES",
    "SERVICE_STATE_VOLUMES",
    "SETTING_TYPES",
    "STDIO_WORKER",
    "SUBTITLE_PROVIDER",
    "SYNC_ENGINE",
    "TRANSCRIBER",
    "TRANSLATOR",
    "UI_ICON_ALLOWLIST",
    "UI_ICON_RE",
    "UI_KEYS",
    "UI_MAX_PAGES",
    "UI_MAX_WIDGETS",
    "UI_MEDIA_PANEL_KEYS",
    "UI_MEDIA_TYPES",
    "UI_PAGE_KEYS",
    "UI_SETTINGS_PANEL_KEYS",
    "UI_SLOT_ID_RE",
    "UI_SLOT_LABEL_MAX",
    "UI_WIDGET_HEIGHT_DEFAULT",
    "UI_WIDGET_HEIGHT_MAX",
    "UI_WIDGET_HEIGHT_MIN",
    "UI_WIDGET_KEYS",
    "UI_WIDGET_SIZES",
    "ValidatedManifest",
    "WHEELS_DIR",
    "WORKFLOW",
    "bundle_sha256",
    "bundle_sha256_bytes",
    "compute_manifest_hashes",
    "discover_bundle_files",
    "dump_manifest",
    "file_sha256",
    "find_manifest_path",
    "generate_plugin_json_schema",
    "load_plugin_json_schema",
    "normalize_package_name",
    "parse_schema_version",
    "parse_wheel_filename",
    "read_manifest",
    "refresh_manifest_hashes",
    "validate_baked_wheels",
    "validate_file_path",
    "validate_manifest",
    "validate_manifest_dir",
    "validate_plugin_manifest",
    "validate_provider_manifest",
]
