# coding=utf-8
"""The declarative ``service_spec`` of an ``(oci, daemon)`` service plugin.

A service plugin describes the container it needs in ``plugin.json`` instead of relying on code in the
host. Every key is checked against a fixed allowlist here, and the host derives everything that touches the
Docker host from closed enums: GPU device requests, device nodes and supplementary groups come from
``gpu_profile``, the reverse-proxy route table comes from ``route_profile``, and the health check is always
the host's own in-container probe against ``port`` and ``health_path``. A manifest can never name a device
path, a Docker flag, a bind mount or a shell command.

This module only reads and validates. ``runtime.oci.build_declarative_container_spec`` turns a parsed
``ServiceSpec`` into a ``ContainerSpec``.
"""

from __future__ import annotations

import math
import re

from dataclasses import dataclass
from typing import Any, Mapping

from .manifest import ManifestValidationError

__all__ = [
    "CACHE_VOLUME_ROOTS",
    "DENIED_ENV_KEYS",
    "DENIED_ENV_PREFIXES",
    "EGRESS_ROUTING_BYPASS",
    "EGRESS_ROUTING_INHERIT",
    "EGRESS_ROUTING_MODES",
    "GPU_PROFILES",
    "GPU_PROFILE_CUDA",
    "GPU_PROFILE_NONE",
    "GPU_PROFILE_VULKAN",
    "HEALTH_MODES",
    "HEALTH_MODE_HTTP_PYTHON",
    "HEALTH_MODE_IMAGE_DEFAULT",
    "LIFECYCLES",
    "LIFECYCLE_ON_DEMAND",
    "LIFECYCLE_PERSISTENT",
    "NETWORK_PROFILES",
    "NETWORK_PROFILE_NONE",
    "NETWORK_PROFILE_VPN_TUNNEL",
    "ROUTE_PROFILES",
    "ROUTE_PROFILE_AI_HARNESS",
    "ROUTE_PROFILE_EGRESS_PROXY",
    "ROUTE_PROFILE_FLARESOLVERR",
    "ROUTE_PROFILE_OPENAI_AUDIO",
    "RUNTIME_ENV_ALLOWLIST_MAX",
    "SECRET_FILE_ALLOWLIST_MAX",
    "SECRET_FILE_RE",
    "SERVICE_SPEC_KEYS",
    "STATE_VOLUMES",
    "ServiceSpec",
    "TMPFS_ROOTS",
    "is_allowed_cache_volume_target",
    "is_allowed_state_volume_target",
    "parse_service_spec",
]

GPU_PROFILE_NONE = "none"
GPU_PROFILE_CUDA = "cuda"
GPU_PROFILE_VULKAN = "vulkan"
GPU_PROFILES = frozenset({GPU_PROFILE_NONE, GPU_PROFILE_CUDA, GPU_PROFILE_VULKAN})

NETWORK_PROFILE_NONE = "none"
NETWORK_PROFILE_VPN_TUNNEL = "vpn_tunnel"
NETWORK_PROFILES = frozenset({NETWORK_PROFILE_NONE, NETWORK_PROFILE_VPN_TUNNEL})

LIFECYCLE_ON_DEMAND = "on_demand"
LIFECYCLE_PERSISTENT = "persistent"
LIFECYCLES = frozenset({LIFECYCLE_ON_DEMAND, LIFECYCLE_PERSISTENT})

HEALTH_MODE_HTTP_PYTHON = "http_python"
HEALTH_MODE_IMAGE_DEFAULT = "image_default"
HEALTH_MODES = frozenset({HEALTH_MODE_HTTP_PYTHON, HEALTH_MODE_IMAGE_DEFAULT})

EGRESS_ROUTING_INHERIT = "inherit"
EGRESS_ROUTING_BYPASS = "bypass"
EGRESS_ROUTING_MODES = frozenset({EGRESS_ROUTING_INHERIT, EGRESS_ROUTING_BYPASS})

STATE_VOLUMES = frozenset({"/data"})
SECRET_FILE_RE = re.compile(r"^/data/secrets/[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
RUNTIME_ENV_ALLOWLIST_MAX = 64
SECRET_FILE_ALLOWLIST_MAX = 16

ROUTE_PROFILE_FLARESOLVERR = "flaresolverr"
ROUTE_PROFILE_AI_HARNESS = "ai_harness"
ROUTE_PROFILE_OPENAI_AUDIO = "openai_audio"
ROUTE_PROFILE_EGRESS_PROXY = "egress_proxy"
ROUTE_PROFILES = frozenset(
    {
        ROUTE_PROFILE_FLARESOLVERR,
        ROUTE_PROFILE_AI_HARNESS,
        ROUTE_PROFILE_OPENAI_AUDIO,
        ROUTE_PROFILE_EGRESS_PROXY,
    }
)

SERVICE_SPEC_KEYS = frozenset(
    {
        "port",
        "control_port",
        "health_mode",
        "health_path",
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
        "idle_timeout_seconds",
        "pull_deadline_seconds",
        "pull_idle_timeout_seconds",
        "health_start_period_seconds",
        "gpu_help",
        "help_url",
    }
)

# Names a container runtime, a dynamic loader, an interpreter or a proxy reads. A service's own image decides
# its process, but these change how the runtime or the Docker host treats the container, so a manifest never
# sets them. NVIDIA_* and AMD_* are read by the GPU container toolkits and would grant devices by env alone.
DENIED_ENV_KEYS = frozenset(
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
DENIED_ENV_PREFIXES = ("NVIDIA_", "AMD_", "DOCKER_", "BAZARR_", "LD_")
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}\Z")
ENV_MAX_ENTRIES = 32
ENV_VALUE_MAX_CHARS = 512

HEALTH_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}\Z")
_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
PATH_MAX_CHARS = 128

# Container paths a Bazarr-managed named cache volume may be mounted at. The volume stays a Docker named
# volume (never a bind mount), so the target only ever names a place inside the plugin's own container.
CACHE_VOLUME_ROOTS = (
    "/cache",
    "/data",
    "/models",
    "/root/.cache",
    "/tmp/cache",  # NOSONAR - container-internal mount path, not host /tmp
    "/var/cache",
)
_HOME_ROOT = "/home"

TMPFS_ROOTS = (
    "/tmp",  # NOSONAR - container-internal tmpfs target, not host /tmp
    "/run",
    "/var/tmp",  # NOSONAR - container-internal tmpfs target, not host /var/tmp
    "/var/run",
    "/var/cache",
)
TMPFS_MAX_ENTRIES = 4
TMPFS_SIZE_RE = re.compile(r"^([1-9][0-9]{0,3})[mM]\Z")
TMPFS_MAX_MB = 2048

GPU_HELP_MAX_CHARS = 512


@dataclass(frozen=True)
class _IntRange:
    low: int
    high: int


PORT_RANGE = _IntRange(1024, 65535)
MEMORY_MB_RANGE = _IntRange(128, 16384)
PIDS_RANGE = _IntRange(32, 4096)
SHM_MB_RANGE = _IntRange(64, 1024)
STARTUP_TIMEOUT_RANGE = _IntRange(5, 3600)
IDLE_TIMEOUT_RANGE = _IntRange(30, 86400)
PULL_DEADLINE_RANGE = _IntRange(60, 3600)
PULL_IDLE_RANGE = _IntRange(30, 600)
HEALTH_START_PERIOD_RANGE = _IntRange(5, 120)
CPUS_LOW = 0.25
CPUS_HIGH = 16.0

DEFAULT_HEALTH_PATH = "/health"
DEFAULT_MEMORY_MB = 1536
DEFAULT_PIDS_LIMIT = 512
DEFAULT_STARTUP_TIMEOUT = 120
DEFAULT_IDLE_TIMEOUT = 600
DEFAULT_TMPFS: tuple[tuple[str, int], ...] = (
    ("/tmp", 256),  # NOSONAR - container-internal tmpfs target, not host /tmp
)


def _is_safe_abs_path(value: Any) -> bool:
    """An absolute, normalised POSIX path of plain segments: no ``..``, no ``.``, no empty or odd segment."""
    if not isinstance(value, str) or not value.startswith("/"):
        return False
    if len(value) > PATH_MAX_CHARS or value == "/":
        return False
    segments = value[1:].split("/")
    return all(
        segment not in (".", "..") and _PATH_SEGMENT_RE.fullmatch(segment) is not None
        for segment in segments
    )


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def is_allowed_cache_volume_target(value: Any) -> bool:
    """Whether ``value`` is a container path a managed named cache volume may be mounted at.

    It is one of ``CACHE_VOLUME_ROOTS`` or a path under one, or a path at least two levels under ``/home``
    (``/home/<user>/<dir>``), written as plain segments with no ``..``.
    """
    if not _is_safe_abs_path(value):
        return False
    if any(_under(value, root) for root in CACHE_VOLUME_ROOTS):
        return True
    return value.startswith(_HOME_ROOT + "/") and value.count("/") >= 3


def is_allowed_state_volume_target(value: Any) -> bool:
    """Whether ``value`` is an allowlisted persistent state volume mount target (``/data``)."""
    return isinstance(value, str) and value in STATE_VOLUMES


def _state_volume(raw: Mapping[str, Any]) -> str | None:
    value = raw.get("state_volume")
    if value is None:
        return None
    if not is_allowed_state_volume_target(value):
        raise _error(
            "state_volume",
            "must be one of " + ", ".join(sorted(STATE_VOLUMES)),
        )
    return value


def _runtime_env_allowlist(raw: Mapping[str, Any]) -> tuple[str, ...]:
    if "runtime_env_allowlist" not in raw or raw["runtime_env_allowlist"] is None:
        return ()
    value = raw["runtime_env_allowlist"]
    if (
        not isinstance(value, list)
        or not value
        or len(value) > RUNTIME_ENV_ALLOWLIST_MAX
        or len(set(value)) != len(value)
        or not all(isinstance(k, str) for k in value)
    ):
        raise _error(
            "runtime_env_allowlist",
            f"must list 1 to {RUNTIME_ENV_ALLOWLIST_MAX} unique variable names",
        )
    for key in value:
        if ENV_KEY_RE.fullmatch(key) is None:
            raise _error(
                "runtime_env_allowlist",
                f"name {key!r} must match {ENV_KEY_RE.pattern}",
            )
        if key in DENIED_ENV_KEYS or key.startswith(DENIED_ENV_PREFIXES):
            raise _error("runtime_env_allowlist", f"name {key} is reserved by the host")
    return tuple(sorted(value))


def _secret_file_allowlist(
    raw: Mapping[str, Any], state_volume: str | None
) -> tuple[str, ...]:
    if "secret_file_allowlist" not in raw or raw["secret_file_allowlist"] is None:
        return ()
    value = raw["secret_file_allowlist"]
    if (
        not isinstance(value, list)
        or not value
        or len(value) > SECRET_FILE_ALLOWLIST_MAX
        or len(set(value)) != len(value)
        or not all(isinstance(p, str) for p in value)
    ):
        raise _error(
            "secret_file_allowlist",
            f"must list 1 to {SECRET_FILE_ALLOWLIST_MAX} unique paths",
        )
    if state_volume != "/data":
        raise _error("secret_file_allowlist", "requires state_volume '/data'")
    for path in value:
        if SECRET_FILE_RE.fullmatch(path) is None or path.rsplit("/", 1)[-1] in (
            ".",
            "..",
        ):
            raise _error(
                "secret_file_allowlist",
                f"path {path!r} must be directly under /data/secrets/",
            )
    return tuple(sorted(value))


def _error(key: str, message: str) -> ManifestValidationError:
    return ManifestValidationError(f"service_spec.{key} {message}")


def _int_in(raw: Mapping[str, Any], key: str, bounds: _IntRange, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(key, "must be an integer")
    if not bounds.low <= value <= bounds.high:
        raise _error(key, f"must be between {bounds.low} and {bounds.high}")
    return value


def _choice(raw: Mapping[str, Any], key: str, allowed: frozenset[str]) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise _error(key, "must be one of " + ", ".join(sorted(allowed)))
    return value


def _health_path(raw: Mapping[str, Any]) -> str:
    value = raw.get("health_path", DEFAULT_HEALTH_PATH)
    if (
        not isinstance(value, str)
        or HEALTH_PATH_RE.fullmatch(value) is None
        or ".." in value
        or "//" in value
    ):
        raise _error(
            "health_path",
            "must be an absolute path of at most 128 plain characters with no '..', query or fragment",
        )
    return value


def _env(raw: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    value = raw.get("env", {})
    if not isinstance(value, Mapping):
        raise _error("env", "must be an object of names to text values")
    if len(value) > ENV_MAX_ENTRIES:
        raise _error("env", f"declares more than {ENV_MAX_ENTRIES} entries")
    pairs: list[tuple[str, str]] = []
    for key, text in value.items():
        if not isinstance(key, str) or ENV_KEY_RE.fullmatch(key) is None:
            raise _error("env", f"name {key!r} must match {ENV_KEY_RE.pattern}")
        if key in DENIED_ENV_KEYS or key.startswith(DENIED_ENV_PREFIXES):
            raise _error("env", f"name {key} is reserved by the host")
        if (
            not isinstance(text, str)
            or len(text) > ENV_VALUE_MAX_CHARS
            or any(ch in text for ch in ("\x00", "\n", "\r"))
        ):
            raise _error(
                "env",
                f"value of {key} must be text of at most {ENV_VALUE_MAX_CHARS} characters on one line",
            )
        pairs.append((key, text))
    return tuple(sorted(pairs))


def _cache_volume(raw: Mapping[str, Any]) -> str | None:
    value = raw.get("cache_volume")
    if value is None:
        return None
    if not is_allowed_cache_volume_target(value):
        raise _error(
            "cache_volume",
            "must be an absolute container path under "
            + ", ".join(CACHE_VOLUME_ROOTS)
            + " or /home/<user>/<dir>, with no '..'",
        )
    return value


def _tmpfs(raw: Mapping[str, Any], memory_mb: int) -> tuple[tuple[str, int], ...]:
    if "tmpfs" not in raw:
        return tuple((path, min(mib, memory_mb)) for path, mib in DEFAULT_TMPFS)
    value = raw.get("tmpfs")
    if not isinstance(value, Mapping):
        raise _error("tmpfs", "must be an object of paths to sizes")
    if len(value) > TMPFS_MAX_ENTRIES:
        raise _error("tmpfs", f"declares more than {TMPFS_MAX_ENTRIES} mounts")
    mounts: list[tuple[str, int]] = []
    for path, size in value.items():
        if not _is_safe_abs_path(path) or not any(
            _under(path, root) for root in TMPFS_ROOTS
        ):
            raise _error(
                "tmpfs",
                f"path {path!r} must be a plain absolute path under "
                + ", ".join(TMPFS_ROOTS),
            )
        match = TMPFS_SIZE_RE.fullmatch(size) if isinstance(size, str) else None
        if match is None:
            raise _error("tmpfs", f"size of {path} must look like '256m'")
        mib = int(match.group(1))
        if mib > TMPFS_MAX_MB or mib > memory_mb:
            raise _error(
                "tmpfs",
                f"size of {path} must be at most {TMPFS_MAX_MB}m and at most memory_mb",
            )
        mounts.append((path, mib))
    return tuple(sorted(mounts))


def _cpus(raw: Mapping[str, Any]) -> float | None:
    value = raw.get("cpus")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _error("cpus", "must be a number")
    number = float(value)
    if not math.isfinite(number) or not CPUS_LOW <= number <= CPUS_HIGH:
        raise _error("cpus", f"must be between {CPUS_LOW} and {CPUS_HIGH}")
    return number


def _read_only_rootfs(raw: Mapping[str, Any]) -> bool:
    value = raw.get("read_only_rootfs", True)
    if not isinstance(value, bool):
        raise _error("read_only_rootfs", "must be true or false")
    return value


def _gpu_help(raw: Mapping[str, Any]) -> str | None:
    value = raw.get("gpu_help")
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > GPU_HELP_MAX_CHARS
        or "\x00" in value
    ):
        raise _error(
            "gpu_help",
            f"must be non-empty text of at most {GPU_HELP_MAX_CHARS} characters",
        )
    return value.strip()


def _help_url(raw: Mapping[str, Any]) -> str | None:
    value = raw.get("help_url")
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 512
        or "\x00" in value
        or not value.strip().lower().startswith("https://")
    ):
        raise _error("help_url", "must be an https:// URL of at most 512 characters")
    return value.strip()


@dataclass(frozen=True)
class ServiceSpec:
    """A validated ``service_spec`` with every optional value resolved to the default the host applies."""

    port: int
    health_path: str | None
    gpu_profile: str
    route_profile: str
    env: tuple[tuple[str, str], ...]
    cache_volume: str | None
    read_only_rootfs: bool
    tmpfs: tuple[tuple[str, int], ...]
    memory_mb: int
    cpus: float | None
    pids_limit: int
    shm_mb: int
    startup_timeout_seconds: int
    idle_timeout_seconds: int
    pull_deadline_seconds: int
    pull_idle_timeout_seconds: int
    health_start_period_seconds: int
    gpu_help: str | None = None
    help_url: str | None = None
    network_profile: str = NETWORK_PROFILE_NONE
    lifecycle: str = LIFECYCLE_ON_DEMAND
    health_mode: str = HEALTH_MODE_HTTP_PYTHON
    state_volume: str | None = None
    control_port: int | None = None
    egress_routing: str = EGRESS_ROUTING_INHERIT
    runtime_env_allowlist: tuple[str, ...] = ()
    secret_file_allowlist: tuple[str, ...] = ()

    @property
    def uses_gpu(self) -> bool:
        return self.gpu_profile != GPU_PROFILE_NONE

    @property
    def uses_vpn_tunnel(self) -> bool:
        return self.network_profile == NETWORK_PROFILE_VPN_TUNNEL

    @property
    def env_map(self) -> dict[str, str]:
        return dict(self.env)

    def to_dict(self) -> dict[str, Any]:
        """The resolved spec as plain JSON, for status payloads and diagnostics."""
        data: dict[str, Any] = {
            "port": self.port,
            "control_port": self.control_port,
            "health_mode": self.health_mode,
            "health_path": self.health_path,
            "gpu_profile": self.gpu_profile,
            "network_profile": self.network_profile,
            "lifecycle": self.lifecycle,
            "route_profile": self.route_profile,
            "egress_routing": self.egress_routing,
            "env": dict(self.env),
            "runtime_env_allowlist": list(self.runtime_env_allowlist),
            "secret_file_allowlist": list(self.secret_file_allowlist),
            "cache_volume": self.cache_volume,
            "state_volume": self.state_volume,
            "read_only_rootfs": self.read_only_rootfs,
            "tmpfs": {path: f"{mib}m" for path, mib in self.tmpfs},
            "memory_mb": self.memory_mb,
            "cpus": self.cpus,
            "pids_limit": self.pids_limit,
            "shm_mb": self.shm_mb,
            "startup_timeout_seconds": self.startup_timeout_seconds,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "pull_deadline_seconds": self.pull_deadline_seconds,
            "pull_idle_timeout_seconds": self.pull_idle_timeout_seconds,
            "health_start_period_seconds": self.health_start_period_seconds,
            "gpu_help": self.gpu_help,
            "help_url": self.help_url,
        }
        return data


def parse_service_spec(value: Any) -> ServiceSpec:
    """Validate a raw ``service_spec`` object against the allowlist. Raises ``ManifestValidationError``."""
    if isinstance(value, ServiceSpec):
        return value
    if not isinstance(value, Mapping):
        raise ManifestValidationError("service_spec must be an object")
    unknown = sorted(str(key) for key in value if key not in SERVICE_SPEC_KEYS)
    if unknown:
        raise ManifestValidationError(
            "service_spec declares keys the host does not allow: " + ", ".join(unknown)
        )
    if "port" not in value:
        raise _error("port", "is required")
    if "route_profile" not in value:
        raise _error("route_profile", "is required")

    port = _int_in(value, "port", PORT_RANGE, 0)
    control_port: int | None = None
    if "control_port" in value and value["control_port"] is not None:
        control_port = _int_in(value, "control_port", PORT_RANGE, 0)
        if control_port == port:
            raise _error("control_port", "must differ from port")

    gpu_profile = (
        _choice(value, "gpu_profile", GPU_PROFILES)
        if "gpu_profile" in value
        else GPU_PROFILE_NONE
    )
    network_profile = (
        _choice(value, "network_profile", NETWORK_PROFILES)
        if "network_profile" in value
        else NETWORK_PROFILE_NONE
    )
    lifecycle = (
        _choice(value, "lifecycle", LIFECYCLES)
        if "lifecycle" in value
        else LIFECYCLE_ON_DEMAND
    )
    health_mode = (
        _choice(value, "health_mode", HEALTH_MODES)
        if "health_mode" in value
        else HEALTH_MODE_HTTP_PYTHON
    )
    route_profile = _choice(value, "route_profile", ROUTE_PROFILES)
    default_egress_routing = (
        EGRESS_ROUTING_BYPASS
        if route_profile == ROUTE_PROFILE_EGRESS_PROXY
        else EGRESS_ROUTING_INHERIT
    )
    egress_routing = (
        _choice(value, "egress_routing", EGRESS_ROUTING_MODES)
        if "egress_routing" in value
        else default_egress_routing
    )
    if (
        route_profile == ROUTE_PROFILE_EGRESS_PROXY
        and egress_routing != EGRESS_ROUTING_BYPASS
    ):
        raise _error(
            "egress_routing",
            "must be 'bypass' when route_profile is 'egress_proxy'",
        )

    health_path: str | None
    if health_mode == HEALTH_MODE_IMAGE_DEFAULT:
        health_path = _health_path(value) if "health_path" in value else None
    else:
        health_path = _health_path(value)

    uses_gpu = gpu_profile != GPU_PROFILE_NONE
    memory_mb = _int_in(value, "memory_mb", MEMORY_MB_RANGE, DEFAULT_MEMORY_MB)
    shm_default = min(512 if gpu_profile == GPU_PROFILE_CUDA else 256, memory_mb)
    shm_mb = _int_in(value, "shm_mb", SHM_MB_RANGE, shm_default)
    if shm_mb > memory_mb:
        raise _error("shm_mb", "must not exceed memory_mb")
    cache_volume = _cache_volume(value)
    state_volume = _state_volume(value)
    if (
        cache_volume is not None
        and state_volume is not None
        and (
            cache_volume == state_volume
            or _under(cache_volume, state_volume)
            or _under(state_volume, cache_volume)
        )
    ):
        raise _error("state_volume", "must not overlap cache_volume")
    tmpfs = _tmpfs(value, memory_mb)
    if cache_volume is not None and any(path == cache_volume for path, _ in tmpfs):
        raise _error("tmpfs", "must not mount over cache_volume")
    if state_volume is not None and any(
        path == state_volume or _under(path, state_volume) or _under(state_volume, path)
        for path, _ in tmpfs
    ):
        raise _error("tmpfs", "must not overlap state_volume")

    runtime_env_allowlist = _runtime_env_allowlist(value)
    secret_file_allowlist = _secret_file_allowlist(value, state_volume)

    return ServiceSpec(
        port=port,
        control_port=control_port,
        health_mode=health_mode,
        health_path=health_path,
        gpu_profile=gpu_profile,
        network_profile=network_profile,
        lifecycle=lifecycle,
        route_profile=route_profile,
        egress_routing=egress_routing,
        env=_env(value),
        runtime_env_allowlist=runtime_env_allowlist,
        secret_file_allowlist=secret_file_allowlist,
        cache_volume=cache_volume,
        state_volume=state_volume,
        read_only_rootfs=_read_only_rootfs(value),
        tmpfs=tmpfs,
        memory_mb=memory_mb,
        cpus=_cpus(value),
        pids_limit=_int_in(value, "pids_limit", PIDS_RANGE, DEFAULT_PIDS_LIMIT),
        shm_mb=shm_mb,
        startup_timeout_seconds=_int_in(
            value,
            "startup_timeout_seconds",
            STARTUP_TIMEOUT_RANGE,
            DEFAULT_STARTUP_TIMEOUT,
        ),
        idle_timeout_seconds=_int_in(
            value, "idle_timeout_seconds", IDLE_TIMEOUT_RANGE, DEFAULT_IDLE_TIMEOUT
        ),
        pull_deadline_seconds=_int_in(
            value,
            "pull_deadline_seconds",
            PULL_DEADLINE_RANGE,
            3600 if uses_gpu else 900,
        ),
        pull_idle_timeout_seconds=_int_in(
            value,
            "pull_idle_timeout_seconds",
            PULL_IDLE_RANGE,
            300 if uses_gpu else 120,
        ),
        health_start_period_seconds=_int_in(
            value,
            "health_start_period_seconds",
            HEALTH_START_PERIOD_RANGE,
            30 if uses_gpu else 20,
        ),
        gpu_help=_gpu_help(value),
        help_url=_help_url(value),
    )
