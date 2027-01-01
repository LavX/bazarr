# coding=utf-8
"""The OCI daemon runtime: a managed container Bazarr+ starts, watches and removes.

This is the runtime behind ``(oci, daemon)`` plugins such as FlareSolverr. It plugs into
``WorkerPool`` through the ``WorkerRuntime`` seam (see ``oci_worker_definition``), so the pool's
states, crash-loop breaker, idle stop and process cap apply unchanged. What it adds is the container
lifecycle on a Docker daemon the user has opted into (a socket volume, or ``DOCKER_HOST``).

Offered only when all of these hold (``check_daemon_host``): Bazarr+ runs in a container, a Docker
endpoint is configured and answers, the daemon knows the container Bazarr+ runs in (so it is the same
host, and the private network can be shared), and that container is not on the host network.

What a managed container is:

* Run from ``image@sha256:<index digest>``, never a tag. The image is pulled by digest when it is not
  local, and ``RepoDigests`` of the local image must name that digest before anything is created.
* Alone on a private bridge network of its own. Bazarr+ itself is not on it, so a plugin worker, which
  only has Bazarr+'s network, cannot reach the container. The authenticating front that reaches it
  (``front_runtime``) joins that network and a second one it shares with Bazarr+. Nothing else may be
  attached to it.
* No published ports, no bind mounts, no devices, no privileged mode, no host namespaces, all
  capabilities dropped, ``no-new-privileges``, a read-only root filesystem with small tmpfs mounts, a hard
  memory cap with no swap, a process cap, bounded logs, no restart policy (the pool's breaker decides).
* Labelled as Bazarr+'s own (``MANAGED_LABEL``, ``OWNER_LABEL``, ``PLUGIN_LABEL``, ``ROLE_LABEL``). Every removal
  checks those labels on what the daemon listed, so a container Bazarr+ did not create is never touched.
* Inspected after creation and before start: the daemon's own record of the container must match what was
  asked, or the container is removed and the start fails.

Not wired in yet: ``cleanup_orphans`` must be called once at boot, after the install's owner id is loaded
(``load_owner_id``) and before any plugin starts, by the code that starts the plugin runtimes, and
``remove_plugin`` by the uninstall path. Until that is done the offer stays off: ``current_host`` adds
``(oci, daemon)`` only when ``BAZARR_MANAGED_CONTAINERS`` is set to a true value (see ``offer_status``).

The container is removed whenever the pool stops it (idle, drain, uninstall, failure): FlareSolverr keeps
no state, so a start is always from the pinned image. ``cleanup_orphans`` removes what a crash left behind
at boot, ``remove_plugin`` is the call an uninstall makes.
"""

from __future__ import annotations

import errno
import io
import logging
import os
import re
import secrets
import socket
import stat
import tarfile
import threading
import time

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ..plugin_manifest import (
    OCI,
    OCI_IMAGE_RE,
    OCI_INDEX_DIGEST_RE,
    PLUGIN_ID_RE,
    PluginManifest,
)
from ..service_spec import (
    DENIED_ENV_KEYS,
    DENIED_ENV_PREFIXES,
    EGRESS_ROUTING_INHERIT,
    EGRESS_ROUTING_MODES,
    GPU_PROFILE_CUDA,
    GPU_PROFILE_VULKAN,
    HEALTH_MODES,
    HEALTH_MODE_HTTP_PYTHON,
    HEALTH_MODE_IMAGE_DEFAULT,
    LIFECYCLES,
    LIFECYCLE_ON_DEMAND,
    NETWORK_PROFILES,
    NETWORK_PROFILE_NONE,
    NETWORK_PROFILE_VPN_TUNNEL,
    ROUTE_PROFILE_AI_HARNESS,
    ROUTE_PROFILE_FLARESOLVERR,
    SECRET_FILE_RE,
    ServiceSpec,
    is_allowed_cache_volume_target,
    is_allowed_state_volume_target,
    parse_service_spec,
)
from .docker_api import (
    ALLOWED_GPU_DEVICES,
    ALLOWED_TUN_DEVICE,
    ALLOWED_VPN_CAP,
    DockerApiError,
    DockerCancelled,
    DockerClient,
    DockerNotFound,
    DockerRefused,
    endpoint_from_env,
    excluded_gpu_gids,
    is_allowed_gpu_device,
    is_valid_cache_volume_mount,
    is_valid_gpu_group_add,
    is_valid_state_volume_mount,
)
from .errors import RequestError, SessionClosed
from .frames import Codes
from .pool import WorkerDefinition
from .session import RequestResult

logger = logging.getLogger(__name__)

__all__ = [
    "ALLOWED_GPU_DEVICES",
    "CACHE_VOLUME_TARGET_HF",
    "CleanupReport",
    "ContainerSpec",
    "DAEMON_ALIAS",
    "DaemonEndpoint",
    "EGRESS_NET_PLUGIN_ID",
    "HealthSpec",
    "HostCheck",
    "CREATOR_LABEL",
    "MANAGED_LABEL",
    "OWNER_LABEL",
    "OciDaemonRuntime",
    "OciError",
    "OciUnavailable",
    "PLUGIN_LABEL",
    "ROLE_CACHE",
    "ROLE_DAEMON",
    "ROLE_EGRESS",
    "ROLE_LABEL",
    "ROLE_STATE",
    "audit_network_members",
    "build_declarative_container_spec",
    "build_secret_files_tar",
    "cache_volume_name",
    "check_create_warnings",
    "cleanup_orphans",
    "check_daemon_host",
    "container_config",
    "container_name",
    "egress_network_name",
    "ensure_egress_network",
    "ensure_private_network",
    "flaresolverr_spec",
    "load_owner_id",
    "network_name",
    "new_owner_id",
    "oci_worker_definition",
    "offered_runtimes",
    "own_container_id",
    "remove_egress_network",
    "remove_if_ours",
    "remove_plugin",
    "remove_private_network",
    "remove_stale_container",
    "state_volume_name",
    "whisper_gpu_cuda_spec",
    "whisper_gpu_vulkan_spec",
]

CACHE_VOLUME_TARGET_HF = "/home/ubuntu/.cache/huggingface"
_RENDER_NODE_NAME_RE = re.compile(r"^renderD[0-9]{1,6}\Z")
_CARD_NODE_NAME_RE = re.compile(r"^card[0-9]{1,6}\Z")
_RENDER_NODE_PATH_RE = re.compile(r"^/dev/dri/renderD[0-9]{1,6}\Z")
_NVIDIA_GPU_DEVICE_REQUEST: dict[str, Any] = {
    "Driver": "nvidia",
    "Count": -1,
    "Capabilities": [["gpu"]],
}

MIB = 1024 * 1024
GIB = 1024 * MIB

MANAGED_LABEL = "bazarr-plus.managed"
OWNER_LABEL = "bazarr-plus.owner"
PLUGIN_LABEL = "bazarr-plus.plugin"
ROLE_LABEL = "bazarr-plus.role"
# The id of the Bazarr+ container that created the object. Two installs that share an owner id (a copied config)
# still tell their objects apart by it: what a different, still existing container made is never removed.
CREATOR_LABEL = "bazarr-plus.creator"
ROLE_DAEMON = "daemon"
ROLE_CACHE = "cache"
ROLE_STATE = "state"
ROLE_EGRESS = "egress"
EGRESS_NET_PLUGIN_ID = "_egress"
# The name a daemon answers to on its private network, besides its container name.
DAEMON_ALIAS = "daemon"

OWNER_ID_RE = re.compile(r"[0-9a-f]{16}\Z")
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}\Z")
_MOUNTINFO_ID_RE = re.compile(r"/containers/([0-9a-f]{64})/")

DEFAULT_MEMORY_BYTES = 1536 * MIB
MIN_MEMORY_BYTES = 64 * MIB
MAX_MEMORY_BYTES = 16 * GIB
DEFAULT_PIDS_LIMIT = 512
DEFAULT_SHM_BYTES = 256 * MIB
DEFAULT_START_TIMEOUT = 120.0
DEFAULT_STOP_TIMEOUT = 10
DEFAULT_IDLE_TIMEOUT = 600.0
NANO_CPUS_PER_CPU = 1_000_000_000
MIN_NANO_CPUS = NANO_CPUS_PER_CPU // 4
MAX_NANO_CPUS = 16 * NANO_CPUS_PER_CPU
LOG_MAX_SIZE = "10m"
LOG_MAX_FILES = "2"

_OFFER_TTL = 60.0
_OFFER_FAIL_TTL = 30.0


class OciError(Exception):
    """A managed container could not be started, checked or ended. The text is short and fit to show."""


class OciUnavailable(OciError):
    """This host cannot run managed containers, or the daemon cannot be used now."""


# --------------------------------------------------------------------------- identity and names


def new_owner_id() -> str:
    """A fresh random id for one Bazarr+ install, written on everything it creates.

    Two Bazarr+ containers can share a Docker host (a test copy beside the real one), and each must only
    ever clean up its own containers.
    """
    return secrets.token_hex(8)


_owner_lock = threading.Lock()


def load_owner_id(path: str | os.PathLike) -> str:
    """The install's owner id from ``path``, minted (mode 0600) only when the file is missing.

    A file that cannot be read, or holds something other than an id, is never replaced: the id on it may be on
    containers that are still running, so Bazarr+ refuses to start the runtime and says why. The first
    creation is race-safe: the id goes to a uniquely named temp file that is linked into place (the link fails
    if the file now exists), and whatever ended up at ``path`` is read back, so concurrent first uses agree.
    """
    path = os.fspath(path)
    with _owner_lock:
        found = _read_owner_id(path)
        if found is not None:
            return found
        value = new_owner_id()
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = f"{path}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as handle:
                    handle.write(value + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    pass
                except OSError as error:
                    if error.errno not in _NO_HARD_LINKS:
                        raise
                    # A filesystem without hard links: create the final file exclusively instead.
                    _create_exclusively(path, value)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        except OSError as error:
            raise OciUnavailable(
                "the install id file cannot be created: %s" % type(error).__name__
            ) from error
        found = _read_owner_id(path)
        if found is None:
            raise OciUnavailable("the install id file is missing after it was created")
        return found


_NO_HARD_LINKS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP})


def _create_exclusively(path: str, value: str) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(value + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _read_owner_id(path: str) -> str | None:
    """The id in ``path``; None when the file does not exist. Anything else wrong raises.

    An empty file is looked at again for a moment: a process on a filesystem without hard links creates the file
    before it writes the id, and is caught mid-write.
    """
    value = ""
    for _attempt in range(20):
        try:
            with open(path, encoding="ascii") as handle:
                value = handle.read(256).strip()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as error:
            raise OciUnavailable(
                "the install id file cannot be read (%s), so it is left alone"
                % type(error).__name__
            ) from error
        if value:
            break
        time.sleep(0.05)
    if not OWNER_ID_RE.fullmatch(value):
        raise OciUnavailable(
            "the install id file does not hold an install id, so it is left alone"
        )
    return value


def container_name(owner_id: str, plugin_id: str, role: str = ROLE_DAEMON) -> str:
    return f"bazarr-plus-{owner_id[:8]}-{plugin_id}-{role}"


def network_name(owner_id: str, plugin_id: str) -> str:
    """The private network of one plugin's managed containers, the only one they join."""
    return f"bazarr-plus-{owner_id[:8]}-{plugin_id}-net"


def cache_volume_name(owner_id: str, plugin_id: str) -> str:
    """The persistent Bazarr-managed cache volume for one plugin's managed containers."""
    return f"bazarr-plus-{owner_id[:8]}-{plugin_id}-cache"


def state_volume_name(owner_id: str, plugin_id: str) -> str:
    """The persistent Bazarr-managed state volume mounted at ``/data``."""
    return f"bazarr-plus-{owner_id[:8]}-{plugin_id}-state"


def egress_network_name(owner_id: str) -> str:
    """Shared Internal:true Docker network isolating companion containers behind the egress front."""
    return f"bazarr-plus-{owner_id[:8]}-egress-net"


def build_secret_files_tar(
    secret_files: Mapping[str, bytes | str],
    allowlist: Sequence[str],
) -> bytes:
    """Build an in-memory POSIX tar archive rooted at ``/data`` with 0600 files under ``secrets/``."""
    allowed = set(allowlist)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        dir_info = tarfile.TarInfo(name="secrets")
        dir_info.type = tarfile.DIRTYPE
        dir_info.mode = 0o700
        dir_info.uid = 0
        dir_info.gid = 0
        dir_info.mtime = 0
        archive.addfile(dir_info)
        for path, raw_content in sorted(secret_files.items()):
            if (
                not isinstance(path, str)
                or path not in allowed
                or SECRET_FILE_RE.fullmatch(path) is None
            ):
                raise OciError(
                    f"secret file path {path!r} is not in service_spec.secret_file_allowlist"
                )
            data = (
                raw_content.encode("utf-8")
                if isinstance(raw_content, str)
                else bytes(raw_content)
            )
            rel_name = path.removeprefix("/data/")
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(data)
            info.mode = 0o600
            info.uid = 0
            info.gid = 0
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _resolve_gpu_devices(
    spec_devices: Sequence[str], *, dri_dir: str = "/dev/dri"
) -> tuple[str, ...]:
    """Resolve ``/dev/dri`` to host ``/dev/dri/renderD*`` nodes when present, falling back to ``/dev/dri``."""
    resolved: list[str] = []
    for dev in spec_devices:
        if dev == "/dev/dri":
            render_nodes: list[tuple[int, str]] = []
            try:
                entries = os.listdir(dri_dir)
            except OSError:
                entries = []
            for entry in entries:
                if _RENDER_NODE_NAME_RE.fullmatch(entry) is None:
                    continue
                full = os.path.join(dri_dir, entry)
                try:
                    if os.path.islink(full):
                        continue
                    mode = os.stat(full).st_mode
                except OSError:
                    continue
                if stat.S_ISCHR(mode):
                    render_nodes.append((int(entry[7:]), f"/dev/dri/{entry}"))
            if render_nodes:
                render_nodes.sort()
                for _num, node_path in render_nodes:
                    if node_path not in resolved:
                        resolved.append(node_path)
            elif dev not in resolved:
                resolved.append(dev)
        elif dev not in resolved:
            resolved.append(dev)
    return tuple(resolved)


def _gpu_supplementary_gids(
    devices: Sequence[str],
    *,
    dri_dir: str = "/dev/dri",
    excluded: frozenset[int] | None = None,
) -> tuple[str, ...]:
    """Numeric GIDs for host GPU render/video nodes, excluding root (0) and the Docker socket GID."""
    if not devices:
        return ()
    blocked = excluded_gpu_gids() if excluded is None else excluded
    gids: set[int] = set()
    inspect_dri = any(
        dev == "/dev/dri" or dev.startswith("/dev/dri/") for dev in devices
    )
    if inspect_dri:
        try:
            entries = os.listdir(dri_dir)
        except OSError:
            entries = []
        for entry in entries:
            if (
                _RENDER_NODE_NAME_RE.fullmatch(entry) is None
                and _CARD_NODE_NAME_RE.fullmatch(entry) is None
            ):
                continue
            full = os.path.join(dri_dir, entry)
            try:
                if os.path.islink(full):
                    continue
                st = os.stat(full)
            except OSError:
                continue
            gid = int(st.st_gid)
            if 0 < gid <= 2147483647 and gid not in blocked:
                gids.add(gid)
    for dev in devices:
        if dev == "/dev/dri" or dev.startswith("/dev/dri/"):
            continue
        try:
            if os.path.islink(dev):
                continue
            st = os.stat(dev)
        except OSError:
            continue
        gid = int(st.st_gid)
        if 0 < gid <= 2147483647 and gid not in blocked:
            gids.add(gid)
    return tuple(str(gid) for gid in sorted(gids)[:8])


def _labels(
    owner_id: str, plugin_id: str, role: str, creator: str | None = None
) -> dict[str, str]:
    labels = {
        MANAGED_LABEL: "true",
        OWNER_LABEL: owner_id,
        PLUGIN_LABEL: plugin_id,
        ROLE_LABEL: role,
    }
    if creator:
        labels[CREATOR_LABEL] = creator
    return labels


# --------------------------------------------------------------------------- the spec


@dataclass(frozen=True)
class HealthSpec:
    """A health check Docker runs inside the container. ``test`` is a command and its arguments."""

    test: tuple[str, ...]
    interval: float = 10.0
    timeout: float = 5.0
    retries: int = 3
    start_period: float = 20.0

    def __post_init__(self):
        if not self.test or not all(
            isinstance(item, str) and item and "\x00" not in item for item in self.test
        ):
            raise ValueError("a health check needs a command")
        if not (
            1 <= self.interval <= 300
            and 1 <= self.timeout <= 60
            and 1 <= self.retries <= 20
            and 0 <= self.start_period <= 600
        ):
            raise ValueError("health check timings are out of range")

    def docker(self) -> dict[str, Any]:
        return {
            "Test": ["CMD", *self.test],
            "Interval": int(self.interval * 1e9),
            "Timeout": int(self.timeout * 1e9),
            "Retries": int(self.retries),
            "StartPeriod": int(self.start_period * 1e9),
        }


@dataclass(frozen=True)
class ContainerSpec:
    """What to run, and the limits it runs under. Validated when built."""

    plugin_id: str
    image: str
    index_digest: str
    port: int
    env: Mapping[str, str] = field(default_factory=dict)
    memory_bytes: int = DEFAULT_MEMORY_BYTES
    pids_limit: int = DEFAULT_PIDS_LIMIT
    shm_bytes: int = DEFAULT_SHM_BYTES
    read_only_rootfs: bool = True
    # (absolute path, size in bytes) of each writable tmpfs mount. These are the only writable places
    # besides what the image declares as volumes (container-local tmpfs mount path).
    tmpfs: Sequence[tuple[str, int]] = (("/tmp", 256 * MIB),)  # NOSONAR
    user: str | None = None
    health: HealthSpec | None = None
    start_timeout: float = DEFAULT_START_TIMEOUT
    stop_timeout: int = DEFAULT_STOP_TIMEOUT
    pull_deadline: float = 900.0
    pull_idle_timeout: float = 120.0
    # Strictly allowlisted GPU device nodes (e.g. /dev/dri for AMD/Intel Vulkan) and NVIDIA CUDA passthrough.
    devices: tuple[str, ...] = ()
    nvidia_gpu: bool = False
    # Optional Bazarr-managed named cache volume mount target (e.g. HuggingFace cache).
    cache_volume_target: str | None = None
    # Optional Bazarr-managed named persistent state volume mount target (strictly '/data').
    state_volume_target: str | None = None
    # Optional CPU cap in units of 1e-9 CPUs (Docker ``NanoCpus``). None leaves the CPU share unset.
    nano_cpus: int | None = None
    # Closed-enum network profile ('none' or 'vpn_tunnel' granting NET_ADMIN + /dev/net/tun).
    network_profile: str = NETWORK_PROFILE_NONE
    # Lifecycle policy ('on_demand' or 'persistent' with no idle shutdown).
    lifecycle: str = LIFECYCLE_ON_DEMAND
    # Health probe mode ('http_python' or 'image_default' keeping image built-in HEALTHCHECK).
    health_mode: str = HEALTH_MODE_HTTP_PYTHON
    # Optional secondary control port inside the container (e.g. 8000 alongside proxy port 8888).
    control_port: int | None = None
    # Companion egress isolation policy ('inherit' or 'bypass').
    egress_routing: str = EGRESS_ROUTING_INHERIT
    # When True, isolate this companion on Internal:true networks (private net + shared egress-net).
    egress_isolated: bool = False
    # Allowlisted runtime env override keys and secret file paths under /data/secrets/.
    runtime_env_allowlist: tuple[str, ...] = ()
    secret_file_allowlist: tuple[str, ...] = ()
    # In-memory secret file payloads uploaded via PUT /containers/{id}/archive before start (never in Env).
    secret_files: Mapping[str, bytes | str] = field(default_factory=dict)

    def __post_init__(self):
        if not PLUGIN_ID_RE.fullmatch(str(self.plugin_id)):
            raise ValueError("plugin_id is not a plugin id")
        if (
            not isinstance(self.image, str)
            or "@" in self.image
            or ":" in self.image.rsplit("/", 1)[-1]
            or not OCI_IMAGE_RE.fullmatch(self.image)
        ):
            raise ValueError("image must be a name without a tag or a digest")
        if not isinstance(self.index_digest, str) or not OCI_INDEX_DIGEST_RE.fullmatch(
            self.index_digest
        ):
            raise ValueError("index_digest must be a sha256 digest")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("port must be a TCP port")
        if not MIN_MEMORY_BYTES <= self.memory_bytes <= MAX_MEMORY_BYTES:
            raise ValueError("memory_bytes is out of range")
        if not 16 <= self.pids_limit <= 32768:
            raise ValueError("pids_limit is out of range")
        if not 0 <= self.shm_bytes <= self.memory_bytes:
            raise ValueError("shm_bytes is out of range")
        for key, value in dict(self.env).items():
            if (
                not isinstance(key, str)
                or not _ENV_KEY_RE.fullmatch(key)
                or not isinstance(value, str)
                or "\x00" in value
            ):
                raise ValueError("env must map names to text values")
        for path, size in self.tmpfs:
            if (
                not isinstance(path, str)
                or not path.startswith("/")
                or path == "/"
                or ".." in path.split("/")
                or "," in path
                or "\x00" in path
                or not 1 * MIB <= size <= self.memory_bytes
            ):
                raise ValueError("tmpfs entries must be an absolute path and a size")
        if self.user is not None and not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,64}(?::[A-Za-z0-9_.-]{1,64})?", self.user
        ):
            raise ValueError("user is not a user or a user:group")
        if (
            not 1 <= self.start_timeout <= 3600
            or not 0 <= self.stop_timeout <= 120
            or not 1 <= self.pull_deadline <= 7200
            or not 1 <= self.pull_idle_timeout <= 600
        ):
            raise ValueError("timeouts are out of range")
        for device in self.devices:
            if not is_allowed_gpu_device(device) and not (
                self.network_profile == NETWORK_PROFILE_VPN_TUNNEL
                and device == ALLOWED_TUN_DEVICE
            ):
                raise ValueError(f"device {device!r} is not an allowlisted device")
        if not isinstance(self.nvidia_gpu, bool):
            raise ValueError("nvidia_gpu must be a bool")
        if self.network_profile not in NETWORK_PROFILES:
            raise ValueError("network_profile must be 'none' or 'vpn_tunnel'")
        if self.lifecycle not in LIFECYCLES:
            raise ValueError("lifecycle must be 'on_demand' or 'persistent'")
        if self.health_mode not in HEALTH_MODES:
            raise ValueError("health_mode must be 'http_python' or 'image_default'")
        if self.egress_routing not in EGRESS_ROUTING_MODES:
            raise ValueError("egress_routing must be 'inherit' or 'bypass'")
        if self.control_port is not None and (
            isinstance(self.control_port, bool)
            or not isinstance(self.control_port, int)
            or not 1 <= self.control_port <= 65535
            or self.control_port == self.port
        ):
            raise ValueError("control_port must be a TCP port different from port")
        if self.cache_volume_target is not None and (
            not isinstance(self.cache_volume_target, str)
            or not is_allowed_cache_volume_target(self.cache_volume_target)
        ):
            raise ValueError(
                f"cache_volume_target {self.cache_volume_target!r} is not an allowlisted cache mount target"
            )
        if self.state_volume_target is not None and not is_allowed_state_volume_target(
            self.state_volume_target
        ):
            raise ValueError(
                f"state_volume_target {self.state_volume_target!r} is not an allowlisted state mount target"
            )
        if self.secret_files:
            if self.state_volume_target != "/data":
                raise ValueError("secret_files require state_volume_target '/data'")
            allowed_sf = set(self.secret_file_allowlist)
            for spath in self.secret_files:
                if (
                    not isinstance(spath, str)
                    or spath not in allowed_sf
                    or SECRET_FILE_RE.fullmatch(spath) is None
                ):
                    raise ValueError(
                        f"secret file {spath!r} is not in secret_file_allowlist"
                    )
        if self.nano_cpus is not None and (
            isinstance(self.nano_cpus, bool)
            or not isinstance(self.nano_cpus, int)
            or not MIN_NANO_CPUS <= self.nano_cpus <= MAX_NANO_CPUS
        ):
            raise ValueError("nano_cpus is out of range")

    @property
    def reference(self) -> str:
        return f"{self.image}@{self.index_digest}"

    @classmethod
    def from_manifest(
        cls, plugin: PluginManifest, *, port: int, **kwargs
    ) -> "ContainerSpec":
        """A spec for a parsed ``(oci, daemon)`` manifest. The image and its digest come from the manifest."""
        if (
            plugin.artifact != OCI
            or plugin.oci_image is None
            or plugin.oci_index_digest is None
        ):
            raise ValueError("the manifest does not declare an oci runtime")
        return cls(
            plugin_id=plugin.plugin_id,
            image=plugin.oci_image,
            index_digest=plugin.oci_index_digest,
            port=port,
            **kwargs,
        )


# Legacy built-in specs. They serve only an installed manifest written before ``service_spec`` existed; a
# manifest that declares ``service_spec`` always goes through ``build_declarative_container_spec``.


def flaresolverr_spec(
    plugin_id: str, image: str, index_digest: str, **overrides
) -> ContainerSpec:
    """The spec for a managed FlareSolverr: its port, a 1.5 GiB cap and ``LOG_LEVEL=warning``.

    Logging stays at warning because FlareSolverr logs cookies at info. FlareSolverr's upstream image patches
    ``/app/chromedriver`` in place and stores browser/fontconfig state under its ``/app`` home directory, so its
    rootfs stays writable while keeping all other sandboxing limits; ``ContainerSpec`` still defaults
    ``read_only_rootfs=True`` for services and fronts that support it.
    """
    values: dict[str, Any] = {
        "plugin_id": plugin_id,
        "image": image,
        "index_digest": index_digest,
        "port": 8191,
        "env": {"LOG_LEVEL": "warning", "LOG_HTML": "false", "CAPTCHA_SOLVER": "none"},
        "memory_bytes": 1536 * MIB,
        "read_only_rootfs": False,
        "tmpfs": (("/tmp", 256 * MIB),),  # NOSONAR - container-local tmpfs mount path
        "health": HealthSpec(
            test=(
                "python3",
                "-c",
                "import urllib.request,sys;"
                "sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8191/health',"
                "timeout=4).status==200 else 1)",
            )
        ),
    }
    values.update(overrides)
    env = dict(values["env"])
    # Whatever an override adds, the log level stays at warning.
    env["LOG_LEVEL"] = "warning"
    values["env"] = env
    return ContainerSpec(**values)


def ai_harness_spec(
    plugin_id: str, image: str, index_digest: str, **overrides
) -> ContainerSpec:
    """The spec for a managed AI Harness daemon exposing an OpenAI-compatible HTTP API."""
    values: dict[str, Any] = {
        "plugin_id": plugin_id,
        "image": image,
        "index_digest": index_digest,
        "port": 8195,
        "env": {
            # Managed containers run on a private Docker bridge reachable only
            # through FrontRuntime, so bind all container interfaces explicitly.
            "HARNESS_HOST": "0.0.0.0",
            "HARNESS_PORT": "8195",
            "DISABLE_AUTOUPDATER": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        },
        "memory_bytes": 1536 * MIB,
        "pids_limit": 256,
        "shm_bytes": 64 * MIB,
        "read_only_rootfs": True,
        "tmpfs": (("/tmp", 512 * MIB),),  # NOSONAR - container-local tmpfs mount path
        "start_timeout": 300.0,
        "health": HealthSpec(
            test=(
                "python3",
                "-c",
                "import urllib.request,sys;"
                "sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8195/health',timeout=4).status==200 else 1)",
            )
        ),
    }
    values.update(overrides)
    return ContainerSpec(**values)


def whisper_gpu_cuda_spec(
    plugin_id: str, image: str, index_digest: str, **overrides
) -> ContainerSpec:
    """The spec for a managed NVIDIA CUDA Whisper daemon (Speaches on port 8000)."""
    values: dict[str, Any] = {
        "plugin_id": plugin_id,
        "image": image,
        "index_digest": index_digest,
        "port": 8000,
        "env": {
            "UVICORN_HOST": "0.0.0.0",
            "UVICORN_PORT": "8000",
            "WHISPER__INFERENCE_DEVICE": "cuda",
        },
        "memory_bytes": 8 * GIB,
        "pids_limit": 512,
        "shm_bytes": 512 * MIB,
        "read_only_rootfs": False,
        "tmpfs": (("/tmp", 1024 * MIB),),  # NOSONAR - container-local tmpfs mount path
        "start_timeout": 3600.0,
        "pull_deadline": 3600.0,
        "pull_idle_timeout": 300.0,
        "nvidia_gpu": True,
        "cache_volume_target": CACHE_VOLUME_TARGET_HF,
        "health": HealthSpec(
            test=(
                "python3",
                "-c",
                "import urllib.request,sys;"
                "sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4).status==200 else 1)",
            ),
            start_period=30.0,
        ),
    }
    values.update(overrides)
    return ContainerSpec(**values)


def whisper_gpu_vulkan_spec(
    plugin_id: str, image: str, index_digest: str, **overrides
) -> ContainerSpec:
    """The spec for a managed AMD/Intel Vulkan Whisper daemon (/dev/dri on port 8000)."""
    values: dict[str, Any] = {
        "plugin_id": plugin_id,
        "image": image,
        "index_digest": index_digest,
        "port": 8000,
        "env": {
            "UVICORN_HOST": "0.0.0.0",
            "UVICORN_PORT": "8000",
            "TRANSCRIBE_BACKEND": "vulkan",
        },
        "memory_bytes": 6 * GIB,
        "pids_limit": 512,
        "shm_bytes": 256 * MIB,
        "read_only_rootfs": False,
        "tmpfs": (("/tmp", 1024 * MIB),),  # NOSONAR - container-local tmpfs mount path
        "start_timeout": 3600.0,
        "pull_deadline": 3600.0,
        "pull_idle_timeout": 300.0,
        "devices": ("/dev/dri",),
        "cache_volume_target": CACHE_VOLUME_TARGET_HF,
        "health": HealthSpec(
            test=(
                "python3",
                "-c",
                "import urllib.request,sys;"
                "sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4).status==200 else 1)",
            ),
            start_period=30.0,
        ),
    }
    values.update(overrides)
    return ContainerSpec(**values)


def _health_probe(port: int, health_path: str, start_period: float) -> HealthSpec:
    """The host's own in-container health probe: an HTTP GET of ``health_path`` on the loopback ``port``.

    ``health_path`` is validated by ``service_spec`` to plain URL path characters (no quotes), so it can sit
    inside the probe's string literal; it is checked again here so no caller can pass anything else.
    """
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("port must be a TCP port")
    if (
        not isinstance(health_path, str)
        or not re.fullmatch(r"/[A-Za-z0-9._~/-]{0,127}", health_path)
        or ".." in health_path
        or "//" in health_path
    ):
        raise ValueError("health_path is not a plain absolute URL path")
    return HealthSpec(
        test=(
            "python3",
            "-c",
            "import urllib.request,sys;"
            f"sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:{port}{health_path}',"
            "timeout=4).status==200 else 1)",
        ),
        start_period=float(start_period),
    )


def build_declarative_container_spec(
    plugin_id: str,
    image: str,
    index_digest: str,
    service_spec: ServiceSpec | Mapping[str, Any],
    *,
    runtime_env: Mapping[str, str] | None = None,
    secret_files: Mapping[str, bytes | str] | None = None,
) -> ContainerSpec:
    """The container spec for an ``(oci, daemon)`` service that declares ``service_spec`` in its manifest.

    Nothing here looks at the plugin id. Every value comes from the allowlisted spec, and what reaches the
    Docker host beyond plain limits is derived from closed enums only: ``gpu_profile`` ``cuda`` adds the
    NVIDIA device request, ``vulkan`` adds ``/dev/dri`` (resolved to render nodes, with their supplementary
    groups, when the container is created), ``network_profile`` ``vpn_tunnel`` adds ``NET_ADMIN`` and
    ``/dev/net/tun`` (``rw``) while preserving ``CapDrop: ["ALL"]``, ``no-new-privileges``, and
    ``Privileged: False``. ``runtime_env`` overrides are checked strictly against ``runtime_env_allowlist``
    and ``secret_files`` against ``secret_file_allowlist``.
    """
    spec = parse_service_spec(service_spec)
    env = spec.env_map
    if runtime_env:
        allowed_env = set(spec.runtime_env_allowlist)
        for key, value in runtime_env.items():
            if (
                not isinstance(key, str)
                or key not in allowed_env
                or key in DENIED_ENV_KEYS
                or key.startswith(DENIED_ENV_PREFIXES)
            ):
                raise ValueError(
                    f"runtime env key {key!r} is not in service_spec.runtime_env_allowlist"
                )
            if (
                not isinstance(value, str)
                or "\x00" in value
                or "\n" in value
                or "\r" in value
            ):
                raise ValueError(f"runtime env value for {key!r} is invalid")
            env[key] = value
    if spec.route_profile == ROUTE_PROFILE_FLARESOLVERR:
        env["LOG_LEVEL"] = "warning"
    elif spec.route_profile == ROUTE_PROFILE_AI_HARNESS:
        env.setdefault("HARNESS_HOST", "0.0.0.0")
    devices_list: list[str] = []
    if spec.gpu_profile == GPU_PROFILE_VULKAN:
        devices_list.append("/dev/dri")
    if spec.network_profile == NETWORK_PROFILE_VPN_TUNNEL:
        devices_list.append(ALLOWED_TUN_DEVICE)
    health_spec = (
        None
        if spec.health_mode == HEALTH_MODE_IMAGE_DEFAULT
        else _health_probe(
            spec.port,
            spec.health_path or "/health",
            spec.health_start_period_seconds,
        )
    )
    return ContainerSpec(
        plugin_id=plugin_id,
        image=image,
        index_digest=index_digest,
        port=spec.port,
        control_port=spec.control_port,
        env=env,
        memory_bytes=spec.memory_mb * MIB,
        pids_limit=spec.pids_limit,
        shm_bytes=spec.shm_mb * MIB,
        read_only_rootfs=spec.read_only_rootfs,
        tmpfs=tuple((path, mib * MIB) for path, mib in spec.tmpfs),
        health=health_spec,
        health_mode=spec.health_mode,
        start_timeout=float(spec.startup_timeout_seconds),
        pull_deadline=float(spec.pull_deadline_seconds),
        pull_idle_timeout=float(spec.pull_idle_timeout_seconds),
        devices=tuple(devices_list),
        nvidia_gpu=spec.gpu_profile == GPU_PROFILE_CUDA,
        network_profile=spec.network_profile,
        lifecycle=spec.lifecycle,
        egress_routing=spec.egress_routing,
        cache_volume_target=spec.cache_volume,
        state_volume_target=spec.state_volume,
        runtime_env_allowlist=spec.runtime_env_allowlist,
        secret_file_allowlist=spec.secret_file_allowlist,
        secret_files=dict(secret_files or {}),
        nano_cpus=(
            int(round(spec.cpus * NANO_CPUS_PER_CPU)) if spec.cpus is not None else None
        ),
    )


def _endpoint(
    network_id: str | None, aliases: Sequence[str] = (DAEMON_ALIAS,)
) -> dict[str, Any]:
    entry: dict[str, Any] = {"Aliases": list(aliases)}
    if network_id:
        entry["NetworkID"] = network_id
    return entry


def container_config(
    spec: ContainerSpec,
    *,
    owner_id: str,
    role: str = ROLE_DAEMON,
    network: str | None = None,
    creator: str | None = None,
    network_id: str | None = None,
    aliases: Sequence[str] = (DAEMON_ALIAS,),
    entrypoint: Sequence[str] | None = None,
    cmd: Sequence[str] | None = None,
    extra_tmpfs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The body of ``POST /containers/create`` for ``spec``. Every limit is stated; nothing is left to a default.

    ``network_id`` is the id of the label-checked private network. It goes into the endpoint entry, so the daemon
    attaches the container to that exact network and not to whatever the name resolves to later.

    ``spec`` may be any object with the fields ``ContainerSpec`` has (the authenticating front's resolved spec is
    one). ``aliases`` are the names the container answers to on its network, ``entrypoint`` and ``cmd`` replace
    the image's own, and ``extra_tmpfs`` adds mounts whose option string is stated in full (the front uses it to
    cover the image's declared ``/config`` volume with an empty read-only mount).
    """
    network = network or network_name(owner_id, spec.plugin_id)
    memory = int(spec.memory_bytes)
    host: dict[str, Any] = {
        "NetworkMode": network,
        "Privileged": False,
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges:true"],
        "ReadonlyRootfs": bool(spec.read_only_rootfs),
        "Memory": memory,
        "MemorySwap": memory,
        "PidsLimit": int(spec.pids_limit),
        "ShmSize": int(spec.shm_bytes),
        "RestartPolicy": {"Name": "no"},
        "AutoRemove": False,
        "PublishAllPorts": False,
        "PortBindings": {},
        "IpcMode": "private",
        "LogConfig": {
            "Type": "json-file",
            "Config": {"max-size": LOG_MAX_SIZE, "max-file": LOG_MAX_FILES},
        },
        "Tmpfs": {
            path: f"rw,nosuid,nodev,size={size},mode=1777" for path, size in spec.tmpfs
        },
    }
    host["Tmpfs"].update(dict(extra_tmpfs or {}))
    raw_devices: Any = getattr(spec, "devices", ()) or ()
    gpu_raw = tuple(str(dev) for dev in raw_devices if str(dev) != ALLOWED_TUN_DEVICE)
    has_tun = ALLOWED_TUN_DEVICE in raw_devices or (
        getattr(spec, "network_profile", NETWORK_PROFILE_NONE)
        == NETWORK_PROFILE_VPN_TUNNEL
    )
    spec_gpu_devices: tuple[str, ...] = _resolve_gpu_devices(gpu_raw) if gpu_raw else ()
    spec_devices: list[str] = list(spec_gpu_devices)
    if has_tun and ALLOWED_TUN_DEVICE not in spec_devices:
        spec_devices.append(ALLOWED_TUN_DEVICE)
    if spec_devices:
        host["Devices"] = [
            {
                "PathOnHost": dev,
                "PathInContainer": dev,
                "CgroupPermissions": "rw",
            }
            for dev in spec_devices
        ]
        if spec_gpu_devices:
            gids = _gpu_supplementary_gids(spec_gpu_devices)
            if gids:
                host["GroupAdd"] = list(gids)
    if (
        getattr(spec, "network_profile", NETWORK_PROFILE_NONE)
        == NETWORK_PROFILE_VPN_TUNNEL
    ):
        host["CapAdd"] = [ALLOWED_VPN_CAP]
    if bool(getattr(spec, "nvidia_gpu", False)):
        host["DeviceRequests"] = [dict(_NVIDIA_GPU_DEVICE_REQUEST)]
    nano_cpus = getattr(spec, "nano_cpus", None)
    if nano_cpus:
        host["NanoCpus"] = int(nano_cpus)
    mounts_list: list[dict[str, Any]] = []
    cache_target = getattr(spec, "cache_volume_target", None)
    if cache_target:
        mounts_list.append(
            {
                "Type": "volume",
                "Source": cache_volume_name(owner_id, spec.plugin_id),
                "Target": str(cache_target),
                "ReadOnly": False,
                "VolumeOptions": {
                    "Labels": _labels(owner_id, spec.plugin_id, ROLE_CACHE, creator),
                },
            }
        )
    state_target = getattr(spec, "state_volume_target", None)
    if state_target:
        mounts_list.append(
            {
                "Type": "volume",
                "Source": state_volume_name(owner_id, spec.plugin_id),
                "Target": str(state_target),
                "ReadOnly": False,
                "VolumeOptions": {
                    "Labels": _labels(owner_id, spec.plugin_id, ROLE_STATE, creator),
                },
            }
        )
    if mounts_list:
        host["Mounts"] = mounts_list
    body: dict[str, Any] = {
        "Image": spec.reference,
        "Env": [f"{key}={value}" for key, value in sorted(dict(spec.env).items())],
        "Labels": _labels(owner_id, spec.plugin_id, role, creator),
        "StopTimeout": int(spec.stop_timeout),
        "HostConfig": host,
        "NetworkingConfig": {
            "EndpointsConfig": {network: _endpoint(network_id, aliases)}
        },
    }
    if entrypoint is not None:
        body["Entrypoint"] = list(entrypoint)
    if cmd is not None:
        body["Cmd"] = list(cmd)
    if spec.user:
        body["User"] = spec.user
    if spec.health is not None:
        body["Healthcheck"] = spec.health.docker()
    return body


# --------------------------------------------------------------------------- the host


@dataclass(frozen=True)
class HostCheck:
    """Whether managed containers can run here, and why not. ``reason`` is fit to show."""

    available: bool
    reason: str | None = None
    container_id: str | None = None
    image_id: str | None = None
    networks: tuple[str, ...] = ()
    api_version: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "api_version": self.api_version,
        }


def own_container_id(
    mountinfo: str | None = None, hostname: str | None = None
) -> str | None:
    """The id of the container this process runs in.

    The container's own mounts name it (``/var/lib/docker/containers/<id>/hostname``), which holds when the
    container has a custom hostname. A hostname that looks like a short container id is the fallback.
    """
    text = mountinfo
    if text is None:
        try:
            with open(
                "/proc/self/mountinfo", encoding="utf-8", errors="replace"
            ) as handle:
                text = handle.read(1024 * 1024)
        except OSError:
            text = ""
    found = _MOUNTINFO_ID_RE.search(text or "")
    if found:
        return found.group(1)
    if hostname is None:
        try:
            hostname = socket.gethostname()
        except OSError:
            hostname = ""
    return hostname if _CONTAINER_ID_RE.fullmatch(hostname or "") else None


def check_daemon_host(
    client: DockerClient | None, *, in_container: bool, container_id: str | None
) -> HostCheck:
    """The four conditions for offering managed containers; the first that fails is the reason."""
    if not in_container:
        return HostCheck(
            False, "managed containers need Bazarr+ itself to run in a container"
        )
    if client is None:
        return HostCheck(False, "no Docker socket or DOCKER_HOST is configured")
    try:
        version = client.ping()
    except DockerApiError as error:
        return HostCheck(
            False, "the Docker daemon cannot be used: " + error.message[:120]
        )
    if not container_id:
        return HostCheck(
            False, "Bazarr+ cannot tell which container it runs in", api_version=version
        )
    try:
        info = client.inspect_container(container_id)
    except DockerNotFound:
        return HostCheck(
            False,
            "the Docker daemon does not know the container Bazarr+ runs in, "
            "so it is not the same host",
            api_version=version,
        )
    except DockerApiError as error:
        return HostCheck(
            False,
            "the Docker daemon cannot be used: " + error.message[:120],
            api_version=version,
        )
    full_id = str(info.get("Id") or "")
    if not full_id.startswith(container_id[:12]) or not _CONTAINER_ID_RE.fullmatch(
        full_id
    ):
        return HostCheck(
            False,
            "the Docker daemon answered for another container",
            api_version=version,
        )
    mode = str((info.get("HostConfig") or {}).get("NetworkMode") or "")
    if mode == "host":
        return HostCheck(
            False,
            "Bazarr+ runs on the host network, so a private network cannot be shared with it",
            api_version=version,
        )
    if mode in ("none", "") or mode.startswith("container:"):
        return HostCheck(
            False, "Bazarr+ has no network of its own to share", api_version=version
        )
    networks = tuple(sorted((info.get("NetworkSettings") or {}).get("Networks") or ()))
    return HostCheck(
        True,
        None,
        container_id=full_id,
        image_id=str(info.get("Image") or "") or None,
        networks=networks,
        api_version=version,
    )


# The switch for offering managed containers. Off unless set to a true value: nothing installs an oci plugin
# yet, and the boot cleanup that must go with it is not called yet, so no host offers the runtime by itself.
ENABLE_ENV = "BAZARR_MANAGED_CONTAINERS"
PROBE_TIMEOUT = 3.0

_offer_lock = threading.Lock()
_offer_cache: dict[str, Any] = {"at": 0.0, "check": None, "ttl": 0.0, "probing": False}


def reset_offer_cache() -> None:
    with _offer_lock:
        _offer_cache.update(at=0.0, check=None, ttl=0.0, probing=False)


def managed_containers_enabled(environ: Mapping[str, str] | None = None) -> bool:
    value = (os.environ if environ is None else environ).get(ENABLE_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


def _probe(
    environ: Mapping[str, str],
    in_container: bool,
    client_factory: Callable[[Any], DockerClient] | None,
) -> HostCheck:
    if not managed_containers_enabled(environ):
        return HostCheck(False, "managed containers are switched off (%s)" % ENABLE_ENV)
    client = None
    if in_container:
        try:
            endpoint = endpoint_from_env(environ)
        except DockerRefused as error:
            return HostCheck(False, error.message)
        if endpoint is not None:
            client = (
                client_factory or (lambda ep: DockerClient(ep, timeout=PROBE_TIMEOUT))
            )(endpoint)
    return check_daemon_host(
        client,
        in_container=in_container,
        container_id=own_container_id() if client is not None else None,
    )


def offer_status(
    *,
    environ: Mapping[str, str] | None = None,
    in_container: bool | None = None,
    client_factory: Callable[[Any], DockerClient] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> HostCheck:
    """``check_daemon_host`` for this process, cached for a minute (30 seconds after a failure).

    Off unless ``ENABLE_ENV`` is set. Nothing is contacted when the switch is off, Bazarr+ is not in a container
    or no Docker endpoint is configured. The probe is read-only (a ping and an inspect of Bazarr+'s own
    container) with a short timeout, and runs outside the cache lock: a caller that arrives while another
    probes gets the last answer, or "still checking" the first time, and never waits for the daemon.
    """
    with _offer_lock:
        cached = _offer_cache["check"]
        if cached is not None and clock() - _offer_cache["at"] < _offer_cache["ttl"]:
            return cached
        if _offer_cache["probing"]:
            return cached or HostCheck(False, "still checking the Docker daemon")
        _offer_cache["probing"] = True
    try:
        if in_container is None:
            from ..compatibility import running_in_container

            in_container = running_in_container()
        result = _probe(
            os.environ if environ is None else environ, in_container, client_factory
        )
    except BaseException:
        with _offer_lock:
            _offer_cache["probing"] = False
        raise
    with _offer_lock:
        _offer_cache.update(
            at=clock(),
            check=result,
            ttl=_OFFER_TTL if result.available else _OFFER_FAIL_TTL,
            probing=False,
        )
    return result


def offered_runtimes(**kwargs) -> frozenset[tuple[str, str]]:
    """The runtime pairs the daemon runtime adds to this host: ``{(oci, daemon)}`` or nothing."""
    return (
        frozenset({(OCI, "daemon")})
        if offer_status(**kwargs).available
        else frozenset()
    )


# --------------------------------------------------------------------------- the runtime


@dataclass(frozen=True)
class DaemonEndpoint:
    """Where a running daemon listens, on its private network. For the authenticating front, not for plugins."""

    network: str
    alias: str
    ip: str | None
    port: int
    container_id: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "alias": self.alias,
            "ip": self.ip,
            "port": self.port,
            "container": self.container_id[:12],
        }


class _DoneHandle:
    """A request that was answered when it was made: a daemon has no work queue."""

    def __init__(
        self,
        request_id: int,
        result: RequestResult | None = None,
        error: BaseException | None = None,
    ):
        self.id = request_id
        self.error = error
        self._result = result

    def done(self) -> bool:
        return True

    def add_done_callback(self, callback) -> None:
        callback()

    def cancel(self, reason: str = "cancelled") -> None:
        return None

    def wait(self, timeout=None):
        if self.error is not None:
            raise self.error
        return self._result


def _creator_elsewhere(
    client, labels: Mapping[str, str] | None, self_id: str | None
) -> bool:
    """Whether ``labels`` name a creator that is not this Bazarr+ and still exists on the daemon.

    Such an object belongs to another running install that shares this owner id (a copied config). A creator
    that is gone (its container was recreated) leaves its objects to whoever runs now. A daemon that cannot say
    counts as "still exists": the safe answer is to leave the object alone.
    """
    creator = (labels or {}).get(CREATOR_LABEL)
    if not creator or creator == self_id:
        return False
    try:
        client.inspect_container(creator)
    except DockerNotFound:
        return False
    except DockerApiError:
        return True
    return True


def _ownership(
    client, ident: str, owner_id: str, plugin_id: str | None, self_id: str | None
) -> tuple[str, str | None]:
    """Who owns the container ``ident``: ``("ours", full id)``, ``("gone", None)`` or ``("foreign", full id)``.

    Every stop and removal goes through this first, and acts on the full id it returns, never on a name. A
    container is ours only when the daemon's own record carries our managed, owner and plugin labels, it is not
    Bazarr+'s own container, and no other running Bazarr+ created it. Raises ``DockerApiError`` when the daemon
    cannot answer.
    """
    try:
        info = client.inspect_container(ident)
    except DockerNotFound:
        return "gone", None
    full = str(info.get("Id") or "")
    labels = (info.get("Config") or {}).get("Labels") or {}
    if (
        not full
        or full == self_id
        or (self_id and len(self_id) < 64 and full.startswith(self_id))
    ):
        return "foreign", full or None
    if not _ours(labels, owner_id, plugin_id) or _creator_elsewhere(
        client, labels, self_id
    ):
        return "foreign", full
    return "ours", full


def _negotiate(client) -> None:
    """Make the client ping, so its requests carry the daemon's API version, before anything else is sent."""
    if getattr(client, "api_version", "set") is None:
        client.ping()


class OciDaemonRuntime:
    """One managed container, as the pool's ``WorkerRuntime``.

    ``submit`` answers two operations locally: ``status`` and ``endpoint``. A call marks the container as
    used, which is what keeps the pool from stopping it for idleness. Traffic to the daemon itself does not
    pass through here.

    ``alive`` never calls Docker (the pool reads it under its lock): a monitor thread polls the container
    and ``alive`` reports what it saw. After ``close`` it stays true until the container is confirmed
    removed, so the pool keeps the slot and retries.

    Crash-loop rule: a locally answered operation proves nothing about the container, so
    ``answers_prove_health`` is False and the pool does not clear its failure history when one is answered.
    Every death the monitor reports, however long the container ran before it, is a failure in the pool's
    window (five in five minutes open the breaker), and failures leave the window by age alone. A container
    that runs for a long time between crashes never opens the breaker, one that keeps dying does.

    Nothing is stopped or removed before the daemon's own record of it shows the labels this install put on
    it (``_ownership``); a container that fails the check is left alone and reported in ``last_error``.
    """

    process = None
    recycle_needed = False
    answers_prove_health = False

    def __init__(
        self,
        spec: ContainerSpec,
        *,
        client: DockerClient,
        owner_id: str,
        host_check: Callable[[DockerClient], HostCheck] | None = None,
        poll_interval: float = 5.0,
        ready_interval: float = 0.5,
        clock=time.monotonic,
        sleep=time.sleep,
        on_event: Callable[[str, dict], None] | None = None,
    ):
        if not OWNER_ID_RE.fullmatch(str(owner_id)):
            raise ValueError("owner_id must be an install id")
        self.spec = spec
        self.owner_id = owner_id
        self.exit_code: int | None = None
        self._client = client
        self._host_check = host_check or self._default_host_check
        self._poll = poll_interval
        self._ready_interval = ready_interval
        self._clock = clock
        self._sleep = sleep
        self._on_event = on_event
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self._next_id = 1
        self._started = False
        self._ready = False
        self._closing = False
        self._gone = False
        self._container_id: str | None = None
        self._network_id: str | None = None
        self._egress_network_id: str | None = None
        self._image_id: str | None = None
        self._swap_unlimited = False
        self._created_devices: tuple[str, ...] | None = None
        self._created_group_add: tuple[str, ...] | None = None
        self._healthy = False
        self._health: str | None = None
        self._failures = 0
        self._self_id: str | None = None
        self.last_error: str | None = None
        self.names = (
            container_name(owner_id, spec.plugin_id),
            network_name(owner_id, spec.plugin_id),
        )

    # -------------------------------------------------------------- WorkerRuntime surface

    @property
    def alive(self) -> bool:
        with self._lock:
            if self._gone:
                return False
            if self._closing:
                return True
            return self._ready and self._healthy

    @property
    def in_flight(self) -> int:
        return 0

    @property
    def container_id(self) -> str | None:
        return self._container_id

    @property
    def network(self) -> str:
        return self.names[1]

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._closing:
                raise SessionClosed("the container runtime is closed")
            if self._started:
                raise RuntimeError("container runtime already started")
            self._started = True
        try:
            info = self._start()
        except BaseException:
            self._abort_start()
            raise
        with self._lock:
            self._ready = True
            self._healthy = True
            event = self._record_state(info)
        self._emit(event)
        self._monitor = threading.Thread(
            target=self._watch, name="oci-monitor-" + self.spec.plugin_id, daemon=True
        )
        self._monitor.start()
        return {"container": (self._container_id or "")[:12], "network": self.names[1]}

    def submit(
        self,
        op,
        params=None,
        *,
        timeout=None,
        max_result_bytes=None,
        secrets=None,
        on_progress=None,
    ):
        if secrets:
            raise ValueError("a managed container takes no per-request secrets")
        if not self.alive or self._closing:
            raise SessionClosed("the container is not running")
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
        if op == "status":
            return _DoneHandle(request_id, RequestResult(result=self.status()))
        if op == "endpoint":
            try:
                result = self.endpoint().as_dict()
            except OciError as error:
                return _DoneHandle(
                    request_id,
                    error=RequestError(str(error), code=Codes.HOST_CALL_FAILED),
                )
            return _DoneHandle(request_id, RequestResult(result=result))
        return _DoneHandle(
            request_id, error=RequestError("unknown operation", code=Codes.UNKNOWN_OP)
        )

    def request(self, op, params=None, *, timeout=None, **kwargs):
        return self.submit(op, params, timeout=timeout, **kwargs).wait()

    def close(self, grace: float = 5.0) -> None:
        """Stop and remove the container. Idempotent; a failure leaves ``alive`` true so the pool tries again."""
        with self._lock:
            self._closing = True
            container = self._container_id
        self._stop.set()
        gone = True
        if container is not None:
            gone = self._remove(container, grace)
        monitor = self._monitor
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=2.0)
        with self._lock:
            self._gone = gone

    # -------------------------------------------------------------- what the pool and the front read

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._gone:
                state = "removed"
            elif self._ready and self._healthy:
                state = "running" if self._health in (None, "healthy") else "starting"
            elif self._ready:
                state = "unhealthy"
            else:
                state = "starting"
            return {
                "state": state,
                "health": self._health,
                "container": (self._container_id or "")[:12],
                "image": self.spec.reference,
                "error": self.last_error,
            }

    def endpoint(self) -> DaemonEndpoint:
        """The daemon's address on its private network, read from the daemon now."""
        with self._lock:
            container = self._container_id
        if container is None or not self.alive:
            raise OciError("the container is not running")
        try:
            info = self._client.inspect_container(container)
        except DockerApiError as error:
            raise OciError(
                "the Docker daemon cannot be used: " + error.message[:120]
            ) from error
        entry = ((info.get("NetworkSettings") or {}).get("Networks") or {}).get(
            self.names[1]
        ) or {}
        return DaemonEndpoint(
            network=self.names[1],
            alias=DAEMON_ALIAS,
            ip=entry.get("IPAddress") or None,
            port=self.spec.port,
            container_id=container,
        )

    # -------------------------------------------------------------- start

    def _default_host_check(self, client: DockerClient) -> HostCheck:
        from ..compatibility import running_in_container

        return check_daemon_host(
            client, in_container=running_in_container(), container_id=own_container_id()
        )

    def _start(self) -> dict[str, Any]:
        client = self._client
        try:
            check = self._host_check(client)
            if not check.available or not check.container_id:
                raise OciUnavailable(
                    check.reason or "managed containers are not available here"
                )
            _negotiate(client)
            self._self_id = check.container_id
            self._check_cancelled()
            self._ensure_network()
            self._audit_network()
            self._ensure_image()
            self._check_cancelled()
            self._remove_stale()
            self._create()
            self._audit_container()
            self._upload_secret_files()
            if self._egress_network_id is not None and self._container_id is not None:
                client.connect_network(self._egress_network_id, self._container_id)
            self._check_cancelled()
            client.start_container(self._container_id)
            return self._wait_ready()
        except DockerCancelled as error:
            raise OciError("the start was cancelled") from error
        except DockerApiError as error:
            raise OciError(
                "the Docker daemon refused the request: " + error.message[:160]
            ) from error

    def _ensure_network(self) -> None:
        self._network_id = ensure_private_network(
            self._client,
            self.names[1],
            owner_id=self.owner_id,
            plugin_id=self.spec.plugin_id,
            self_id=self._self_id,
            internal=bool(self.spec.egress_isolated),
        )
        if self.spec.egress_isolated:
            self._egress_network_id = ensure_egress_network(
                self._client,
                self.owner_id,
                self_id=self._self_id,
            )
        else:
            self._egress_network_id = None

    def _audit_network(self) -> None:
        """Nothing but this plugin's own managed containers may share the private network, and Bazarr+ may not."""
        audit_network_members(
            self._client,
            self._network_id,
            owner_id=self.owner_id,
            plugin_id=self.spec.plugin_id,
            self_id=self._self_id,
        )

    def _ensure_image(self) -> None:
        client, spec = self._client, self.spec
        info = None
        try:
            info = client.inspect_image(spec.reference)
        except DockerNotFound:
            info = None
        if info is None or not _names_digest(info, spec):
            logger.info(
                "Pulling managed container image %s for plugin %s",
                spec.reference,
                spec.plugin_id,
            )
            client.pull_image(
                spec.image,
                spec.index_digest,
                deadline=spec.pull_deadline,
                idle_timeout=spec.pull_idle_timeout,
                cancel=self._stop,
            )
            logger.info(
                "Finished pulling managed container image %s for plugin %s",
                spec.reference,
                spec.plugin_id,
            )
            try:
                info = client.inspect_image(spec.reference)
            except DockerNotFound as error:
                raise OciError("the image is not there after the pull") from error
            if not _names_digest(info, spec):
                raise OciError("the pulled image does not carry the pinned digest")
        self._image_id = str(info.get("Id") or "")

    def _remove_stale(self) -> None:
        remove_stale_container(
            self._client,
            self.names[0],
            owner_id=self.owner_id,
            plugin_id=self.spec.plugin_id,
            self_id=self._self_id,
        )

    def _create(self) -> None:
        body = container_config(
            self.spec,
            owner_id=self.owner_id,
            creator=self._self_id,
            network_id=self._network_id,
        )
        host = body.get("HostConfig") or {}
        raw_devs = host.get("Devices") or ()
        self._created_devices = (
            tuple(str(entry["PathOnHost"]) for entry in raw_devs) if raw_devs else ()
        )
        raw_groups = host.get("GroupAdd") or ()
        self._created_group_add = tuple(str(g) for g in raw_groups)
        identity, warnings = self._client.create_container(self.names[0], body)
        self._container_id = identity
        if check_create_warnings(warnings):
            self._swap_unlimited = True

    def _upload_secret_files(self) -> None:
        if not self.spec.secret_files or not self._container_id:
            return
        tar_bytes = build_secret_files_tar(
            self.spec.secret_files, self.spec.secret_file_allowlist
        )
        self._client.put_container_archive(
            self._container_id, path="/data", tar_bytes=tar_bytes
        )

    def _audit_container(self) -> None:
        info = self._client.inspect_container(self._container_id)
        problem = _audit(
            info,
            self.spec,
            self.owner_id,
            self.names[1],
            self._network_id,
            self._image_id,
            self._self_id,
            self._swap_unlimited,
            expected_devices_resolved=self._created_devices,
            expected_group_add=self._created_group_add,
        )
        if problem:
            raise OciError(
                "the container Docker built does not match what was asked: " + problem
            )

    def _check_attached(self, info: Mapping[str, Any]) -> None:
        """After the start: the daemon connected the container to the checked network(s) and to no other."""
        attached = (info.get("NetworkSettings") or {}).get("Networks") or {}
        expected_nets: dict[str, str | None] = {self.names[1]: self._network_id}
        if self._egress_network_id is not None:
            expected_nets[egress_network_name(self.owner_id)] = self._egress_network_id
        if set(attached) != set(expected_nets):
            raise OciError("the started container is on the wrong networks")
        for net_name, net_id in expected_nets.items():
            if (attached.get(net_name) or {}).get("NetworkID") != net_id:
                raise OciError(
                    "the started container is on a network with the wrong id"
                )

    def _check_cancelled(self) -> None:
        if self._stop.is_set():
            raise OciError("the start was cancelled")

    def cancel_start(self) -> None:
        """Ask a start in progress to end soon. Safe from any thread and never blocks: a pull in flight is cut."""
        self._stop.set()

    def _wait_ready(self) -> dict[str, Any]:
        deadline = self._clock() + self.spec.start_timeout
        first = True
        while True:
            self._check_cancelled()
            info = self._client.inspect_container(self._container_id)
            if first:
                self._check_attached(info)
                first = False
            state = info.get("State") or {}
            if not state.get("Running"):
                raise OciError(
                    _exit_text("the container exited while it started", state)
                )
            health = (state.get("Health") or {}).get("Status")
            if health == "healthy":
                return info
            if health is None and self.spec.health is None:
                return info
            if health == "unhealthy":
                raise OciError(
                    "the container reported itself unhealthy while it started"
                )
            if self._clock() >= deadline:
                raise OciError(
                    "the container did not become healthy in %d seconds"
                    % self.spec.start_timeout
                )
            self._sleep(self._ready_interval)

    def _abort_start(self) -> None:
        with self._lock:
            self._closing = True
            container = self._container_id
        self._stop.set()
        gone = True
        if container is not None:
            gone = self._remove(container, 0)
        with self._lock:
            self._gone = gone

    # -------------------------------------------------------------- watch and end

    def _record_state(self, info: Mapping[str, Any]) -> tuple[str, dict] | None:
        """Take in an inspect. Caller holds the lock. Returns the event to emit once the lock is let go."""
        state = info.get("State") or {}
        health = (state.get("Health") or {}).get("Status")
        running = bool(state.get("Running"))
        healthy = running and health != "unhealthy"
        changed = health != self._health or healthy != self._healthy
        self._health = health
        self._healthy = healthy
        if not running:
            self.exit_code = (
                state.get("ExitCode")
                if isinstance(state.get("ExitCode"), int)
                else None
            )
            self.last_error = _exit_text("the container stopped", state)
        elif not healthy:
            self.last_error = "the container reported itself unhealthy"
        else:
            self.last_error = None
        if changed and self._on_event is not None:
            return "container", {"running": running, "health": health}
        return None

    def _emit(self, event: tuple[str, dict] | None) -> None:
        if event is None or self._on_event is None:
            return
        try:
            self._on_event(*event)
        except Exception as error:
            logger.debug("a container event handler failed (%s)", type(error).__name__)

    def _watch(self) -> None:
        container = self._container_id
        while not self._stop.wait(self._poll):
            try:
                info = self._client.inspect_container(container)
            except DockerNotFound:
                with self._lock:
                    self._healthy = False
                    self.last_error = "the container was removed from outside"
                return
            except DockerApiError:
                # One missed answer is not a death; several in a row are.
                with self._lock:
                    self._failures += 1
                    if self._failures >= 3:
                        self._healthy = False
                        self.last_error = "the Docker daemon stopped answering"
                continue
            with self._lock:
                self._failures = 0
                if self._closing:
                    return
                event = self._record_state(info)
            self._emit(event)

    def _remove(self, container: str, grace: float) -> bool:
        """Stop and remove ``container`` if it is ours. True only when it is certainly gone or was never ours.

        See ``remove_if_ours``. A container that is not ours is reported in ``last_error`` and counts as released.
        """
        gone, refusal = remove_if_ours(
            self._client,
            container,
            owner_id=self.owner_id,
            plugin_id=self.spec.plugin_id,
            self_id=self._self_id,
            grace=grace,
            sleep=self._sleep,
        )
        if refusal:
            self.last_error = refusal
        return gone


def check_create_warnings(warnings: Sequence[str]) -> bool:
    """Read the warnings a create returned. Raises when a limit cannot be enforced; True when swap is unlimited.

    A host without swap accounting (cgroup v1) keeps the memory cap and stores the swap limit as -1. That one
    value is accepted, and only on the word of this warning.
    """
    swap_unlimited = False
    for warning in warnings:
        text = warning.lower()
        if "not support memory limit" in text or "pids limit" in text:
            raise OciError(
                "the Docker host cannot enforce the container's limits: "
                + warning[:120]
            )
        if "not support swap limit" in text:
            swap_unlimited = True
    return swap_unlimited


def ensure_private_network(
    client: DockerClient,
    name: str,
    *,
    owner_id: str,
    plugin_id: str,
    self_id: str | None,
    internal: bool = False,
) -> str:
    """The id of the plugin's private network ``name``: found and label-checked, or created. Raises ``OciError``.

    A network of that name that Bazarr+ did not create, or that another running install created under a shared
    owner id, is never used. ``internal`` networks have no outbound route; one that exists without the flag is
    refused, because a network cannot be changed after it is made.
    """
    labels = _labels(owner_id, plugin_id, ROLE_DAEMON, self_id)
    wanted = {
        key: labels[key]
        for key in (MANAGED_LABEL, OWNER_LABEL, PLUGIN_LABEL, CREATOR_LABEL)
        if key in labels
    }
    for _attempt in range(2):
        found = [
            net for net in client.list_networks(name=name) if net.get("Name") == name
        ]
        if found:
            net = found[0]
            have = net.get("Labels") or {}
            if not _ours(have, owner_id, plugin_id):
                raise OciError(
                    "a network named %s exists that Bazarr+ did not create" % name
                )
            if _creator_elsewhere(client, have, self_id):
                raise OciError(
                    "the network %s belongs to another running Bazarr+ that shares this install id"
                    % name
                )
            if internal and not net.get("Internal"):
                raise OciError("the network %s is not internal" % name)
            return str(net.get("Id"))
        try:
            if internal:
                return client.create_network(name, labels=wanted, internal=True)
            return client.create_network(name, labels=wanted)
        except DockerApiError as error:
            if error.status != 409:
                raise
    raise OciError("the private network could not be created")


def remove_private_network(
    client: DockerClient,
    network: str,
    *,
    owner_id: str,
    plugin_id: str,
    self_id: str | None,
) -> bool:
    """Remove ``network`` if it is this plugin's own: Bazarr+'s container is disconnected first, then it is removed.

    True when the network is gone or was never ours (left alone), False when it is still there.
    """
    try:
        net = client.inspect_network(network)
    except DockerNotFound:
        return True
    except DockerApiError as error:
        logger.warning(
            "%s: checking the network failed: %s", plugin_id, error.message[:120]
        )
        return False
    labels = net.get("Labels") or {}
    if not _ours(labels, owner_id, plugin_id) or _creator_elsewhere(
        client, labels, self_id
    ):
        return True
    identity = str(net.get("Id") or network)
    try:
        _detach_self(client, identity, self_id)
        client.remove_network(identity)
    except DockerApiError as error:
        logger.warning(
            "%s: removing the network failed: %s", plugin_id, error.message[:120]
        )
        return False
    return True


def ensure_egress_network(
    client: DockerClient,
    owner_id: str,
    *,
    self_id: str | None,
) -> str:
    """Create or reuse the install's shared ``Internal: true`` companion egress isolation network."""
    return ensure_private_network(
        client,
        egress_network_name(owner_id),
        owner_id=owner_id,
        plugin_id=EGRESS_NET_PLUGIN_ID,
        self_id=self_id,
        internal=True,
    )


def remove_egress_network(
    client: DockerClient,
    owner_id: str,
    *,
    self_id: str | None,
) -> bool:
    """Disconnect managed containers and remove the shared ``egress-net`` network if ours."""
    name = egress_network_name(owner_id)
    try:
        net = client.inspect_network(name)
    except DockerNotFound:
        return True
    except DockerApiError as error:
        logger.warning("checking egress network failed: %s", error.message[:120])
        return False
    labels = net.get("Labels") or {}
    if not _ours(labels, owner_id, EGRESS_NET_PLUGIN_ID) or _creator_elsewhere(
        client, labels, self_id
    ):
        return True
    identity = str(net.get("Id") or name)
    for member_id in list((net.get("Containers") or {}).keys()):
        try:
            client.disconnect_network(identity, str(member_id), force=True)
        except DockerApiError:
            pass
    return remove_private_network(
        client,
        identity,
        owner_id=owner_id,
        plugin_id=EGRESS_NET_PLUGIN_ID,
        self_id=self_id,
    )


def audit_network_members(
    client: DockerClient,
    network_id: str | None,
    *,
    owner_id: str,
    plugin_id: str,
    self_id: str | None,
    allow_self: bool = False,
) -> None:
    """Nothing but this plugin's own managed containers may share the network, and Bazarr+ only when allowed."""
    members = client.list_containers(network=network_id, include_stopped=True)
    for member in members:
        labels = member.get("Labels") or {}
        identity = str(member.get("Id") or "")
        if identity == self_id:
            if allow_self:
                continue
            raise OciError("Bazarr+ itself is attached to the plugin's private network")
        if not _ours(labels, owner_id, plugin_id):
            raise OciError(
                "a container that Bazarr+ did not create is attached to the plugin's private network"
            )


def remove_stale_container(
    client: DockerClient,
    name: str,
    *,
    owner_id: str,
    plugin_id: str,
    self_id: str | None,
) -> None:
    """A container left under ``name`` by an earlier run is removed, if it is ours; a stranger's is never touched."""
    verdict, full = _ownership(client, name, owner_id, plugin_id, self_id)
    if verdict == "gone":
        return
    if verdict == "foreign":
        raise OciError("a container named %s exists that Bazarr+ did not create" % name)
    client.stop_container(full, 0)
    client.remove_container(full, force=True)


def remove_if_ours(
    client: DockerClient,
    container: str,
    *,
    owner_id: str,
    plugin_id: str,
    self_id: str | None,
    grace: float,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, str | None]:
    """Stop and remove ``container`` if it is ours. Returns ``(gone, refusal)``.

    ``gone`` is True only when the container is certainly gone or was never ours. The daemon's record is checked
    first. A container that is not ours (wrong or missing labels, Bazarr+'s own id, another running install's) is
    left alone: ``refusal`` says so and it counts as released, because there is nothing of ours to wait for.
    Everything after the check uses the id the daemon returned.
    """
    try:
        verdict, full = _ownership(client, container, owner_id, plugin_id, self_id)
    except DockerApiError as error:
        logger.warning(
            "%s: checking the container failed: %s", plugin_id, error.message[:120]
        )
        return False, None
    if verdict == "gone":
        return True, None
    if verdict == "foreign":
        refusal = "refused to remove a container that Bazarr+ does not own"
        logger.warning("%s: %s", plugin_id, refusal)
        return True, refusal
    try:
        client.stop_container(full, int(max(0, grace)))
    except DockerNotFound:
        pass
    except DockerApiError as error:
        # The forced removal below stops it too; a failed stop is only worth a line in the log.
        logger.debug(
            "%s: stopping the container failed: %s", plugin_id, error.message[:120]
        )
    try:
        client.remove_container(full, force=True)
        for _attempt in range(5):
            try:
                client.inspect_container(full)
            except DockerNotFound:
                return True, None
            sleep(0.2)
        return False, None
    except DockerApiError as error:
        logger.warning(
            "%s: removing the container failed: %s", plugin_id, error.message[:120]
        )
        return False, None


def _familiar(name: str) -> str:
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    return name[len("library/") :] if name.startswith("library/") else name


def _names_digest(info: Mapping[str, Any], spec: ContainerSpec) -> bool:
    """Whether the local image's ``RepoDigests`` name this image at the pinned index digest."""
    wanted = _familiar(spec.image) + "@" + spec.index_digest
    return any(_familiar(str(item)) == wanted for item in info.get("RepoDigests") or ())


def _exit_text(prefix: str, state: Mapping[str, Any]) -> str:
    code = state.get("ExitCode")
    text = prefix
    if isinstance(code, int):
        text += " (exit code %d)" % code
    if state.get("OOMKilled"):
        text += ": it ran out of memory"
    return text


def _audit(
    info: Mapping[str, Any],
    spec: ContainerSpec,
    owner_id: str,
    network: str,
    network_id: str | None,
    image_id: str | None,
    creator: str | None,
    swap_unlimited: bool = False,
    role: str = ROLE_DAEMON,
    *,
    expected_devices_resolved: Sequence[str] | None = None,
    expected_group_add: Sequence[str] | None = None,
) -> str | None:
    """The first way the daemon's record of a container differs from what was asked, or None.

    ``swap_unlimited`` is set only when create warned that the host cannot limit swap: then, and only then, a
    swap limit of -1 is what was asked for. This runs between create and start, when the daemon has stored the
    endpoint exactly as it was sent: the network id there is the one that was sent or still empty. The id the
    daemon assigns when it connects the container is checked after the start (``_check_attached``).
    """
    host = info.get("HostConfig") or {}
    config = info.get("Config") or {}
    labels = config.get("Labels") or {}
    if image_id and info.get("Image") != image_id:
        return "it is not the verified image"
    for key, value in _labels(owner_id, spec.plugin_id, role, creator).items():
        if labels.get(key) != value:
            return "its labels are wrong"
    if host.get("Privileged"):
        return "it is privileged"
    for key in (
        "Binds",
        "VolumesFrom",
        "Links",
        "ExtraHosts",
        "DeviceCgroupRules",
        "Sysctls",
        "CgroupParent",
    ):
        if host.get(key):
            return "it sets " + key
    is_vpn_tunnel = (
        getattr(spec, "network_profile", NETWORK_PROFILE_NONE)
        == NETWORK_PROFILE_VPN_TUNNEL
    )
    actual_cap_add = host.get("CapAdd") or []
    if is_vpn_tunnel:
        if actual_cap_add != [ALLOWED_VPN_CAP]:
            return "its VPN tunnel capabilities differ"
    elif actual_cap_add:
        return "it sets CapAdd"
    if host.get("Runtime") not in (None, "", "runc"):
        return "it sets Runtime"
    raw_expected_devices: Any = getattr(spec, "devices", ()) or ()
    expected_devices_list = [str(dev) for dev in raw_expected_devices]
    if is_vpn_tunnel and ALLOWED_TUN_DEVICE not in expected_devices_list:
        expected_devices_list.append(ALLOWED_TUN_DEVICE)
    expected_devices: tuple[str, ...] = tuple(expected_devices_list)
    actual_devices = host.get("Devices") or []
    actual_groups = host.get("GroupAdd") or []
    if not expected_devices:
        if actual_devices:
            return "it sets Devices"
        if actual_groups:
            return "it sets GroupAdd"
    else:
        if not isinstance(actual_devices, list) or not actual_devices:
            return "its devices differ"
        seen_devices: set[str] = set()
        for entry in actual_devices:
            if (
                not isinstance(entry, Mapping)
                or not set(entry).issubset(
                    {"PathOnHost", "PathInContainer", "CgroupPermissions"}
                )
                or not isinstance(entry.get("PathOnHost"), str)
                or not isinstance(entry.get("PathInContainer"), str)
                or not isinstance(entry.get("CgroupPermissions"), str)
                or entry["CgroupPermissions"] != "rw"
            ):
                return "it sets unexpected Devices"
            host_path = entry["PathOnHost"]
            container_path = entry["PathInContainer"]
            allowed_by_spec = host_path in expected_devices or (
                "/dev/dri" in expected_devices
                and _RENDER_NODE_PATH_RE.fullmatch(host_path) is not None
            )
            valid_dev = is_allowed_gpu_device(host_path) or (
                is_vpn_tunnel and host_path == ALLOWED_TUN_DEVICE
            )
            if host_path != container_path or not valid_dev or not allowed_by_spec:
                return "it sets unexpected Devices"
            seen_devices.add(host_path)
        if expected_devices_resolved is not None:
            if seen_devices != set(expected_devices_resolved):
                return "its devices differ"
        else:
            for req_dev in expected_devices:
                if req_dev == "/dev/dri":
                    if "/dev/dri" not in seen_devices and not any(
                        _RENDER_NODE_PATH_RE.fullmatch(d) for d in seen_devices
                    ):
                        return "its GPU devices differ"
                elif req_dev not in seen_devices:
                    return "its devices differ"
        has_gpu_expected = any(is_allowed_gpu_device(d) for d in expected_devices)
        if actual_groups and (
            not has_gpu_expected or not is_valid_gpu_group_add(actual_groups)
        ):
            return "it sets GroupAdd"
        if expected_group_add is not None and list(actual_groups) != list(
            expected_group_add
        ):
            return "its GPU GroupAdd differs"
    expected_nvidia = bool(getattr(spec, "nvidia_gpu", False))
    actual_requests = host.get("DeviceRequests") or []
    if not expected_nvidia:
        if actual_requests:
            return "it sets DeviceRequests"
    else:
        if not isinstance(actual_requests, list) or len(actual_requests) != 1:
            return "its GPU DeviceRequests differ"
        req = actual_requests[0]
        count = req.get("Count") if isinstance(req, Mapping) else None
        valid_nvidia = (
            isinstance(req, Mapping)
            and set(req).issubset(
                {"Driver", "Count", "Capabilities", "DeviceIDs", "Options"}
            )
            and req.get("Driver") == "nvidia"
            and req.get("Capabilities") == [["gpu"]]
            and not isinstance(count, bool)
            and isinstance(count, int)
            and (count == -1 or count >= 1)
            and not req.get("DeviceIDs")
            and not req.get("Options")
        )
        if not valid_nvidia:
            return "its GPU DeviceRequests differ"
    if host.get("PortBindings") or host.get("PublishAllPorts"):
        return "it publishes ports"
    for key in ("PidMode", "UsernsMode", "UTSMode"):
        if host.get(key) not in (None, "", "private"):
            return "it shares a namespace (%s)" % key
    if host.get("IpcMode") not in ("private", ""):
        return "it shares a namespace (IpcMode)"
    if str(host.get("NetworkMode") or "") != network:
        return "it is on the wrong network"
    attached = (info.get("NetworkSettings") or {}).get("Networks") or {}
    if set(attached) - {network}:
        return "it is on another network"
    if network_id and (attached.get(network) or {}).get("NetworkID") not in (
        "",
        None,
        network_id,
    ):
        return "it is on a network with the wrong id"
    if "ALL" not in [str(item).upper() for item in host.get("CapDrop") or ()]:
        return "it keeps capabilities"
    if not any(
        "no-new-privileges" in str(item) for item in host.get("SecurityOpt") or ()
    ):
        return "it may gain privileges"
    expected_swap = -1 if swap_unlimited else spec.memory_bytes
    if (
        host.get("Memory") != spec.memory_bytes
        or host.get("MemorySwap") != expected_swap
    ):
        return "its memory cap differs"
    if host.get("PidsLimit") != spec.pids_limit:
        return "its process cap differs"
    if int(host.get("NanoCpus") or 0) != int(getattr(spec, "nano_cpus", None) or 0):
        return "its CPU cap differs"
    if bool(host.get("ReadonlyRootfs")) != bool(spec.read_only_rootfs):
        return "its root filesystem differs"
    if (host.get("RestartPolicy") or {}).get("Name") not in ("no", "", None):
        return "it restarts by itself"
    expected_cache_target = getattr(spec, "cache_volume_target", None)
    expected_cache_vol = (
        cache_volume_name(owner_id, spec.plugin_id) if expected_cache_target else None
    )
    expected_state_target = getattr(spec, "state_volume_target", None)
    expected_state_vol = (
        state_volume_name(owner_id, spec.plugin_id) if expected_state_target else None
    )
    host_mounts = host.get("Mounts") or []
    if not isinstance(host_mounts, list):
        return "it mounts something from the host"
    cache_volume_count = 0
    state_volume_count = 0
    for mount in host_mounts:
        if not isinstance(mount, Mapping):
            return "it mounts something from the host"
        mount_type = mount.get("Type")
        if mount_type == "tmpfs":
            continue
        if (
            mount_type == "volume"
            and expected_cache_target is not None
            and is_valid_cache_volume_mount(mount, strict_keys=False)
            and mount.get("Source") == expected_cache_vol
            and mount.get("Target") == expected_cache_target
        ):
            cache_volume_count += 1
            continue
        if (
            mount_type == "volume"
            and expected_state_target is not None
            and is_valid_state_volume_mount(mount, strict_keys=False)
            and mount.get("Source") == expected_state_vol
            and mount.get("Target") == expected_state_target
        ):
            state_volume_count += 1
            continue
        return "it mounts something from the host"
    if expected_cache_target is not None and cache_volume_count != 1:
        return "its cache volume differs"
    if expected_state_target is not None and state_volume_count != 1:
        return "its state volume differs"
    for mount in info.get("Mounts") or ():
        if not isinstance(mount, Mapping) or mount.get("Type") not in (
            "tmpfs",
            "volume",
        ):
            return "it mounts something from the host"
        if (
            mount.get("Type") == "volume"
            and expected_cache_target is not None
            and mount.get("Destination") == expected_cache_target
            and mount.get("Name") != expected_cache_vol
        ):
            return "its cache volume differs"
        if (
            mount.get("Type") == "volume"
            and expected_state_target is not None
            and mount.get("Destination") == expected_state_target
            and mount.get("Name") != expected_state_vol
        ):
            return "its state volume differs"
    return None


# --------------------------------------------------------------------------- removal


@dataclass(frozen=True)
class CleanupReport:
    containers: int = 0
    networks: int = 0
    errors: tuple[str, ...] = ()
    volumes: int = 0


def _ours(
    labels: Mapping[str, str] | None, owner_id: str, plugin_id: str | None
) -> bool:
    labels = labels or {}
    if labels.get(MANAGED_LABEL) != "true" or labels.get(OWNER_LABEL) != owner_id:
        return False
    return plugin_id is None or labels.get(PLUGIN_LABEL) == plugin_id


def _detach_self(client: DockerClient, network: str, self_id: str | None) -> None:
    """Disconnect Bazarr+'s own container from ``network`` if it is attached, so the network can be removed.

    Only networks that carry this install's labels get here. The one Bazarr+ joins itself is the front's
    (see ``front_runtime``): the front must be reachable from Bazarr+, and Docker refuses to remove a network
    that something is still attached to.
    """
    if not self_id:
        return
    try:
        attached = client.inspect_network(network).get("Containers") or {}
    except DockerNotFound:
        return
    if any(
        str(key) == self_id
        or str(key).startswith(self_id)
        or self_id.startswith(str(key))
        for key in attached
    ):
        client.disconnect_network(network, self_id, force=True)


def _remove_managed(
    client: DockerClient,
    owner_id: str,
    plugin_id: str | None,
    self_id: str,
    stop_timeout: int,
    *,
    remove_volumes: bool = False,
) -> CleanupReport:
    if not OWNER_ID_RE.fullmatch(str(owner_id)):
        raise ValueError("owner_id must be an install id")
    if not isinstance(self_id, str) or not _CONTAINER_ID_RE.fullmatch(self_id):
        raise ValueError("self_id must be the id of the Bazarr+ container")
    wanted = {MANAGED_LABEL: "true", OWNER_LABEL: owner_id}
    if plugin_id is not None:
        wanted[PLUGIN_LABEL] = plugin_id
    containers = networks = volumes = 0
    errors: list[str] = []
    try:
        # The API version is settled first: nothing here is sent as an unversioned path.
        _negotiate(client)
        for item in client.list_containers(labels=wanted, include_stopped=True):
            identity = str(item.get("Id") or "")
            if not identity:
                continue
            # The filter alone is not trusted: the daemon's own record of each container is read again, and
            # the removal acts on the id it returns.
            try:
                verdict, full = _ownership(
                    client, identity, owner_id, plugin_id, self_id
                )
            except DockerApiError as error:
                errors.append("checking a container failed: " + error.message[:100])
                continue
            if verdict != "ours":
                continue
            try:
                client.stop_container(full, stop_timeout)
            except DockerNotFound:
                pass
            except DockerApiError as error:
                errors.append("stopping a container failed: " + error.message[:100])
            try:
                client.remove_container(full, force=True)
                containers += 1
            except DockerApiError as error:
                errors.append("removing a container failed: " + error.message[:100])
        for net in client.list_networks(labels=wanted):
            identity = str(net.get("Id") or "")
            if (
                not identity
                or not _ours(net.get("Labels"), owner_id, plugin_id)
                or _creator_elsewhere(client, net.get("Labels"), self_id)
            ):
                continue
            try:
                _detach_self(client, identity, self_id)
                client.remove_network(identity)
                networks += 1
            except DockerApiError as error:
                # A network something else is still attached to stays; that is not ours to force.
                errors.append("removing a network failed: " + error.message[:100])
        if remove_volumes and plugin_id is not None:
            for vol_name in (
                cache_volume_name(owner_id, plugin_id),
                state_volume_name(owner_id, plugin_id),
            ):
                vol: dict[str, Any] | None = None
                try:
                    vol = client.inspect_volume(vol_name)
                except DockerNotFound:
                    vol = None
                except DockerApiError as error:
                    if error.status != 403:
                        errors.append(
                            "checking a volume failed: " + error.message[:100]
                        )
                    else:
                        logger.debug(
                            "%s: skipping volume cleanup (daemon denied volume inspect)",
                            plugin_id,
                        )
                if vol is not None:
                    vol_labels = vol.get("Labels") or {}
                    if _ours(
                        vol_labels, owner_id, plugin_id
                    ) and not _creator_elsewhere(client, vol_labels, self_id):
                        try:
                            client.remove_volume(vol_name)
                            volumes += 1
                        except DockerApiError as error:
                            errors.append(
                                "removing a volume failed: " + error.message[:100]
                            )
    except DockerApiError as error:
        errors.append("the Docker daemon cannot be used: " + error.message[:100])
    return CleanupReport(containers, networks, tuple(errors), volumes=volumes)


def cleanup_orphans(
    client: DockerClient, owner_id: str, *, self_id: str, stop_timeout: int = 5
) -> CleanupReport:
    """At boot: remove every managed container and network of this install that an earlier run left behind.

    The pool is empty at boot, so anything carrying this install's labels is an orphan. Containers of
    another install on the same host carry another owner id and are skipped, and so is Bazarr+'s own.
    ``self_id`` is required: the id of the Bazarr+ container (``HostCheck.container_id``). An object that a
    different, still running Bazarr+ created under a shared owner id (a copied config) is left alone.
    Persistent cache volumes are preserved across restarts and removed only on plugin uninstall.
    """
    return _remove_managed(
        client, owner_id, None, self_id, stop_timeout, remove_volumes=False
    )


def remove_plugin(
    client: DockerClient,
    owner_id: str,
    plugin_id: str,
    *,
    self_id: str,
    stop_timeout: int = 5,
) -> CleanupReport:
    """On uninstall: remove the plugin's containers, private network, and managed cache volume."""
    if not PLUGIN_ID_RE.fullmatch(str(plugin_id)):
        raise ValueError("plugin_id is not a plugin id")
    return _remove_managed(
        client, owner_id, plugin_id, self_id, stop_timeout, remove_volumes=True
    )


# --------------------------------------------------------------------------- the pool seam


def oci_worker_definition(
    key: str,
    spec: ContainerSpec,
    *,
    owner_id: str,
    client_factory: Callable[[], DockerClient],
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT,
    poll_interval: float = 5.0,
    host_check: Callable[[DockerClient], HostCheck] | None = None,
) -> WorkerDefinition:
    """A ``WorkerDefinition`` the pool starts as a managed container.

    The pool's memory sampler skips it (there is no local process); the container's own cap, taken from the
    spec, is what limits it.
    """

    def runtime(definition, limits, host_calls, on_event, on_stderr):
        return OciDaemonRuntime(
            spec,
            client=client_factory(),
            owner_id=owner_id,
            host_check=host_check,
            poll_interval=poll_interval,
            on_event=on_event,
        )

    return WorkerDefinition(
        key=key,
        kind="service",
        runtime=runtime,
        memory_limit_bytes=spec.memory_bytes,
        writes_data=False,
        idle_timeout=idle_timeout,
        name=spec.plugin_id,
    )
