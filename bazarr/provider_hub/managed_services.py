# coding=utf-8
"""Managed OCI and native archive service plugins: boot cleanup, on-demand leases, idle stop, and uninstall cleanup."""

from __future__ import annotations

import atexit
import logging
import math
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import closure, leases
from .compatibility import host_platform, running_in_container
from .kinds import SERVICE, kind_of
from .plugin_manifest import ARCHIVE, OCI, PluginManifest, parse_plugin_manifest
from .service_spec import (
    EGRESS_ROUTING_INHERIT,
    GPU_PROFILE_CUDA,
    GPU_PROFILE_NONE,
    GPU_PROFILE_VULKAN,
    LIFECYCLE_PERSISTENT,
    ROUTE_PROFILE_AI_HARNESS,
    ROUTE_PROFILE_EGRESS_PROXY,
    ROUTE_PROFILE_FLARESOLVERR,
    ROUTE_PROFILE_OPENAI_AUDIO,
)
from .runtime import archive_daemon, archive_store, front as front_server, oci
from .runtime.docker_api import DockerClient, DockerNotFound, endpoint_from_env
from .runtime.front_runtime import FrontRuntime, FrontSpec
from .runtime.pool import PoolClosed, PoolLimits, UnknownWorker, WorkerPool, WorkerState
from .state import load_state, provider_hub_dir

logger = logging.getLogger(__name__)

_FLARESOLVERR_CAPABILITY = "flaresolverr.v1"
_AI_HARNESS_CAPABILITY = "ai_harness.v1"
_WHISPER_GPU_CAPABILITY = "whisper_gpu.v1"
_WHISPER_GPU_CUDA_CAPABILITY = "whisper_gpu_cuda.v1"
_WHISPER_GPU_VULKAN_CAPABILITY = "whisper_gpu_vulkan.v1"
_OWNER_ID_FILENAME = "oci_owner_id"


def _owner_id_path() -> os.PathLike | str:
    return provider_hub_dir() / _OWNER_ID_FILENAME


_LOCK = threading.RLock()
_REG_LOCK = threading.Lock()
_SERVICES: dict[str, "_ManagedFrontService"] = {}
_POOL: WorkerPool | None = None
_ATEXIT_REGISTERED = False


def _ensure_pool() -> WorkerPool:
    from app.get_args import args

    global _POOL, _ATEXIT_REGISTERED
    with _LOCK:
        if _POOL is None:
            _POOL = WorkerPool(
                PoolLimits(), config_dir=getattr(args, "config_dir", None)
            )
        if not _ATEXIT_REGISTERED:
            atexit.register(stop_all_managed_services)
            _ATEXIT_REGISTERED = True
        return _POOL


def _docker_client_factory(
    environ: Mapping[str, str] | None = None,
) -> Callable[[], DockerClient]:
    def factory() -> DockerClient:
        env = os.environ if environ is None else environ
        endpoint = endpoint_from_env(env)
        if endpoint is None:
            raise oci.OciUnavailable("no Docker socket or DOCKER_HOST is configured")
        return DockerClient(endpoint)

    return factory


# The authenticating front's route table, body cap and upstream timeout per declared ``route_profile``. The
# front's own names stay as they are; ``openai_audio`` is served by the front's OpenAI audio route table.
_FRONT_ROUTES: dict[str, tuple[str, int, float]] = {
    ROUTE_PROFILE_FLARESOLVERR: (
        front_server.ROUTE_PROFILE_FLARESOLVERR,
        front_server.DEFAULT_MAX_BODY,
        front_server.DEFAULT_UPSTREAM_TIMEOUT,
    ),
    ROUTE_PROFILE_AI_HARNESS: (
        front_server.ROUTE_PROFILE_AI_HARNESS,
        4 * 1024 * 1024,
        300.0,
    ),
    ROUTE_PROFILE_OPENAI_AUDIO: (
        front_server.ROUTE_PROFILE_WHISPER_GPU,
        512 * 1024 * 1024,
        3600.0,
    ),
    ROUTE_PROFILE_EGRESS_PROXY: (
        front_server.ROUTE_PROFILE_EGRESS_PROXY,
        4 * 1024 * 1024,
        60.0,
    ),
}


def front_route_settings(route_profile: str) -> tuple[str, int, float]:
    """``(front route profile, max body bytes, upstream timeout)`` for a declared ``route_profile``."""
    try:
        return _FRONT_ROUTES[route_profile]
    except KeyError:
        raise ValueError(f"unknown route profile {route_profile!r}") from None


def legacy_route_profile(
    plugin_id: str, capabilities: frozenset[str] | tuple[str, ...]
) -> str:
    """The route profile of a pre-``service_spec`` manifest, judged by its capability or its id (legacy only)."""
    caps = frozenset(capabilities)
    if caps & {
        _WHISPER_GPU_CAPABILITY,
        _WHISPER_GPU_CUDA_CAPABILITY,
        _WHISPER_GPU_VULKAN_CAPABILITY,
    } or plugin_id in ("whisper_gpu_cuda", "whisper_gpu_vulkan"):
        return ROUTE_PROFILE_OPENAI_AUDIO
    if _AI_HARNESS_CAPABILITY in caps or plugin_id == "ai_harness":
        return ROUTE_PROFILE_AI_HARNESS
    return ROUTE_PROFILE_FLARESOLVERR


def _legacy_gpu_profile(plugin: PluginManifest) -> str:
    if plugin.artifact != OCI:
        return GPU_PROFILE_NONE
    if (
        _WHISPER_GPU_CUDA_CAPABILITY in plugin.provides
        or plugin.plugin_id == "whisper_gpu_cuda"
    ):
        return GPU_PROFILE_CUDA
    if (
        _WHISPER_GPU_VULKAN_CAPABILITY in plugin.provides
        or plugin.plugin_id == "whisper_gpu_vulkan"
    ):
        return GPU_PROFILE_VULKAN
    return GPU_PROFILE_NONE


def route_profile_for(plugin: PluginManifest) -> str:
    """The declared ``route_profile``, or the legacy one for a manifest without ``service_spec``."""
    if plugin.service_spec is not None:
        return plugin.service_spec.route_profile
    return legacy_route_profile(plugin.plugin_id, plugin.provides)


def gpu_profile_for(plugin: PluginManifest) -> str:
    """The declared ``gpu_profile``, or the legacy one for a manifest without ``service_spec``."""
    if plugin.service_spec is not None:
        return plugin.service_spec.gpu_profile
    return _legacy_gpu_profile(plugin)


def build_service_spec(plugin: PluginManifest) -> oci.ContainerSpec:
    """Build the validated container specification for an ``(oci, daemon)`` service plugin.

    A manifest with ``service_spec`` is built from it alone. The capability and id checks below serve only
    an installed manifest written before ``service_spec`` existed.
    """
    if (
        plugin.artifact != OCI
        or plugin.process != "daemon"
        or not plugin.oci_image
        or not plugin.oci_index_digest
    ):
        raise ValueError("the manifest does not declare an (oci, daemon) runtime")
    if plugin.service_spec is not None:
        return oci.build_declarative_container_spec(
            plugin.plugin_id,
            plugin.oci_image,
            plugin.oci_index_digest,
            plugin.service_spec,
        )
    if _AI_HARNESS_CAPABILITY in plugin.provides or plugin.plugin_id == "ai_harness":
        return oci.ai_harness_spec(
            plugin.plugin_id, plugin.oci_image, plugin.oci_index_digest
        )
    if (
        _WHISPER_GPU_CUDA_CAPABILITY in plugin.provides
        or plugin.plugin_id == "whisper_gpu_cuda"
    ):
        return oci.whisper_gpu_cuda_spec(
            plugin.plugin_id, plugin.oci_image, plugin.oci_index_digest
        )
    if (
        _WHISPER_GPU_VULKAN_CAPABILITY in plugin.provides
        or plugin.plugin_id == "whisper_gpu_vulkan"
    ):
        return oci.whisper_gpu_vulkan_spec(
            plugin.plugin_id, plugin.oci_image, plugin.oci_index_digest
        )
    if (
        _FLARESOLVERR_CAPABILITY in plugin.provides
        or plugin.plugin_id == "flaresolverr"
    ):
        return oci.flaresolverr_spec(
            plugin.plugin_id, plugin.oci_image, plugin.oci_index_digest
        )
    raise ValueError(f"unsupported managed OCI service {plugin.plugin_id!r}")


def build_archive_service_spec(
    plugin: PluginManifest, plat: str | None = None
) -> archive_daemon.NativeDaemonSpec:
    """Build the validated native daemon specification for an ``(archive, daemon)`` service plugin."""
    if plugin.artifact != ARCHIVE or plugin.process != "daemon":
        raise ValueError("the manifest does not declare an (archive, daemon) runtime")
    resolved_plat = plat or host_platform()
    if (
        _FLARESOLVERR_CAPABILITY in plugin.provides
        or plugin.plugin_id == "flaresolverr_native"
    ):
        return archive_daemon.flaresolverr_native_spec(plugin, resolved_plat)
    raise ValueError(f"unsupported managed archive service {plugin.plugin_id!r}")


class _TrackedFrontLease:
    """Wrap a front lease so releasing the last lease schedules idle shutdown."""

    __slots__ = ("_service", "_inner", "_closed", "_guard")

    def __init__(self, service: "_ManagedFrontService", inner: Any) -> None:
        self._service = service
        self._inner = inner
        self._closed = False
        self._guard = threading.Lock()

    @property
    def token(self) -> str:
        return self._inner.token

    @property
    def closed(self) -> bool:
        return self._closed or self._inner.closed

    def url(self) -> str:
        return self._inner.url()

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
        try:
            self._inner.close()
        finally:
            self._service._on_lease_closed()

    def __enter__(self) -> "_TrackedFrontLease":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self) -> str:
        return repr(self._inner)

    def __reduce__(self):
        raise TypeError("a lease is not copied or pickled")


class _ManagedFrontService:
    """Shared lifecycle coordinator for a pooled daemon worker and its authenticating front."""

    def __init__(
        self,
        plugin_id: str,
        capabilities: frozenset[str],
        *,
        pool: WorkerPool,
        idle_timeout: float | None,
    ) -> None:
        self.plugin_id = plugin_id
        self.capabilities = capabilities
        self._pool = pool
        self._pool_key = f"service:{plugin_id}"
        self._idle_timeout = idle_timeout
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._front: Any = None
        self._idle_timer: threading.Timer | None = None
        self._active_leases = 0
        self._opening = 0
        self._stopped = False

    def _cancel_idle_timer(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_idle_stop(self) -> None:
        with self._lock:
            self._cancel_idle_timer()
            if self._stopped or self._idle_timeout is None or self._idle_timeout <= 0:
                return
            if (
                self._opening > 0
                or self._active_leases > 0
                or leases.open_count(service_id=self.plugin_id) > 0
            ):
                return
            timer = threading.Timer(self._idle_timeout, self._stop_if_idle)
            timer.daemon = True
            self._idle_timer = timer
            timer.start()

    def _stop_if_idle(self) -> None:
        if not self._start_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                self._idle_timer = None
                if self._stopped:
                    return
                if (
                    self._opening > 0
                    or self._active_leases > 0
                    or leases.open_count(service_id=self.plugin_id) > 0
                ):
                    return
                front = self._front
                self._front = None
            if front is not None:
                try:
                    front.close(grace=0)
                except Exception as error:
                    logger.warning(
                        "Closing idle front for %s failed (%s)",
                        self.plugin_id,
                        type(error).__name__,
                    )
            try:
                self._pool.stop(self._pool_key)
            except Exception as error:
                logger.warning(
                    "Stopping idle daemon for %s failed (%s)",
                    self.plugin_id,
                    type(error).__name__,
                )
        finally:
            self._start_lock.release()

    def _ensure_started(self) -> Any:
        raise NotImplementedError

    def ready(self) -> bool:
        with self._lock:
            if self._stopped:
                return False
        try:
            return self._pool.state(self._pool_key) is not WorkerState.BROKEN
        except (KeyError, UnknownWorker, PoolClosed):
            return False

    def open_lease(self) -> _TrackedFrontLease:
        with self._lock:
            if self._stopped:
                raise RuntimeError(f"service {self.plugin_id} is stopped")
            self._cancel_idle_timer()
            self._opening += 1
        try:
            front = self._ensure_started()
            inner = front.open_lease()
        except Exception:
            should_schedule = False
            with self._lock:
                if self._opening > 0:
                    self._opening -= 1
                if (
                    not self._stopped
                    and self._opening == 0
                    and self._active_leases == 0
                    and leases.open_count(service_id=self.plugin_id) == 0
                    and self._front is not None
                ):
                    should_schedule = True
            if should_schedule:
                self._schedule_idle_stop()
            raise
        with self._lock:
            if self._opening > 0:
                self._opening -= 1
            if self._stopped:
                inner.close()
                raise RuntimeError(f"service {self.plugin_id} is stopped")
            self._cancel_idle_timer()
            self._active_leases += 1
        return _TrackedFrontLease(self, inner)

    def _on_lease_closed(self) -> None:
        with self._lock:
            if self._active_leases > 0:
                self._active_leases -= 1
            should_schedule = (
                not self._stopped
                and self._opening == 0
                and self._active_leases == 0
                and leases.open_count(service_id=self.plugin_id) == 0
            )
        if should_schedule:
            self._schedule_idle_stop()

    def stop(self) -> None:
        invalidate_managed_service_prepare(self.plugin_id, cancel=True)
        with self._lock:
            self._stopped = True
            self._cancel_idle_timer()
            front = self._front
            self._front = None
        if front is not None:
            try:
                front.close(grace=0)
            except Exception as error:
                logger.warning(
                    "Closing front for %s failed (%s)",
                    self.plugin_id,
                    type(error).__name__,
                )
        try:
            self._pool.unregister(self._pool_key)
        except (UnknownWorker, PoolClosed):
            pass
        except Exception as error:
            logger.warning(
                "Unregistering daemon worker for %s failed (%s)",
                self.plugin_id,
                type(error).__name__,
            )


class ManagedOciService(_ManagedFrontService):
    """Coordinates an OCI daemon container (via ``WorkerPool``) and its authenticating front."""

    def __init__(
        self,
        plugin_id: str,
        capabilities: frozenset[str],
        spec: oci.ContainerSpec,
        *,
        owner_id: str,
        client_factory: Callable[[], DockerClient],
        pool: WorkerPool,
        idle_timeout: float | None = oci.DEFAULT_IDLE_TIMEOUT,
        poll_interval: float = 5.0,
        host_check: Callable[[DockerClient], oci.HostCheck] | None = None,
        front_factory: Callable[[], FrontRuntime] | None = None,
        route_profile: str | None = None,
    ) -> None:
        effective_idle = (
            None if spec.lifecycle == LIFECYCLE_PERSISTENT else idle_timeout
        )
        super().__init__(
            plugin_id, capabilities, pool=pool, idle_timeout=effective_idle
        )
        self.spec = spec
        self._base_spec = spec
        self.route_profile = (
            route_profile
            if route_profile is not None
            else legacy_route_profile(plugin_id, capabilities)
        )
        front_route_settings(self.route_profile)
        self.owner_id = owner_id
        self._client_factory = client_factory
        self._poll_interval = poll_interval
        self._host_check = host_check
        self._front_factory = front_factory or self._default_front_factory

        active_egress = _active_egress_net_proxy_url()
        if (
            active_egress
            and self.route_profile != ROUTE_PROFILE_EGRESS_PROXY
            and self.spec.egress_routing == EGRESS_ROUTING_INHERIT
        ):
            self.spec = _with_companion_egress_spec(
                self._base_spec, self.route_profile, active_egress
            )
            with _LOCK:
                _ISOLATED_COMPANIONS.add(plugin_id)

        self._pool.register(
            oci.oci_worker_definition(
                self._pool_key,
                self.spec,
                owner_id=owner_id,
                client_factory=client_factory,
                idle_timeout=math.inf,
                poll_interval=poll_interval,
                host_check=host_check,
            )
        )

    def _default_front_factory(self) -> FrontRuntime:
        route_profile, max_body_bytes, upstream_timeout = front_route_settings(
            self.route_profile
        )
        active_egress = (
            _active_egress_net_proxy_url()
            if route_profile == ROUTE_PROFILE_FLARESOLVERR
            else None
        )
        front_spec = FrontSpec.for_daemon(
            self.spec,
            route_profile=route_profile,
            max_body_bytes=max_body_bytes,
            upstream_timeout=upstream_timeout,
            control_port=self.spec.control_port,
            egress_proxy_url=active_egress,
        )
        return FrontRuntime(
            front_spec,
            client=self._client_factory(),
            owner_id=self.owner_id,
            poll_interval=self._poll_interval,
            host_check=self._host_check,
        )

    def _ensure_started(self) -> FrontRuntime:
        with self._start_lock:
            with self._lock:
                if self._stopped:
                    raise RuntimeError(f"service {self.plugin_id} is stopped")
                self._cancel_idle_timer()
                stale_front = (
                    self._front
                    if (self._front is not None and not self._front.alive)
                    else None
                )
                if stale_front is not None:
                    self._front = None
            if stale_front is not None:
                try:
                    stale_front.close(grace=0)
                except Exception:
                    pass
            # Ensure daemon is started and healthy via WorkerPool before starting/reusing front.
            self._pool.run(self._pool_key, "endpoint", timeout=self.spec.start_timeout)
            with self._lock:
                if self._stopped:
                    raise RuntimeError(f"service {self.plugin_id} is stopped")
                if self._front is not None and self._front.alive:
                    return self._front
                front = self._front_factory()
            try:
                front.start()
            except Exception:
                try:
                    front.close(grace=0)
                except Exception:
                    pass
                raise
            with self._lock:
                if self._stopped:
                    try:
                        front.close(grace=0)
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"service {self.plugin_id} was stopped during startup"
                    )
                self._front = front
                return front


class ManagedArchiveService(_ManagedFrontService):
    """Coordinates a native ``(archive, daemon)`` binary (via ``WorkerPool``) and a loopback front."""

    def __init__(
        self,
        plugin_id: str,
        capabilities: frozenset[str],
        spec: archive_daemon.NativeDaemonSpec,
        *,
        root_dir: Path,
        environ: Mapping[str, str] | None = None,
        pool: WorkerPool,
        idle_timeout: float | None = archive_daemon.DEFAULT_IDLE_TIMEOUT,
        poll_interval: float = 5.0,
        which: Callable[[str], str | None] = shutil.which,
        platform_name: str | None = None,
        front_factory: Callable[[str, int], archive_daemon.LocalFrontRuntime]
        | None = None,
    ) -> None:
        super().__init__(plugin_id, capabilities, pool=pool, idle_timeout=idle_timeout)
        self.spec = spec
        self._root_dir = Path(root_dir)
        self._environ = os.environ if environ is None else environ
        self._front_factory = front_factory or (
            lambda host, port: archive_daemon.LocalFrontRuntime(
                host, port, route_suffix=self.spec.route_suffix
            )
        )

        self._pool.register(
            archive_daemon.archive_worker_definition(
                self._pool_key,
                spec,
                root_dir=self._root_dir,
                environ=self._environ,
                idle_timeout=math.inf,
                poll_interval=poll_interval,
                which=which,
                platform_name=platform_name,
            )
        )

    def _ensure_started(self) -> archive_daemon.LocalFrontRuntime:
        with self._start_lock:
            result = self._pool.run(
                self._pool_key, "endpoint", timeout=self.spec.start_timeout
            )
            payload = result.result if hasattr(result, "result") else result
            host = str((payload or {}).get("host") or "127.0.0.1")
            port = int((payload or {})["port"])
            with self._lock:
                if self._stopped:
                    raise RuntimeError(f"service {self.plugin_id} is stopped")
                self._cancel_idle_timer()
                existing = self._front
                if (
                    existing is not None
                    and existing.alive
                    and existing.upstream == (host, port)
                ):
                    return existing
                self._front = None
            if existing is not None:
                try:
                    existing.close(grace=0)
                except Exception:
                    pass
            front = self._front_factory(host, port)
            try:
                front.start()
            except Exception:
                try:
                    front.close(grace=0)
                except Exception:
                    pass
                raise
            with self._lock:
                if self._stopped:
                    try:
                        front.close(grace=0)
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"service {self.plugin_id} was stopped during startup"
                    )
                self._front = front
                return front


def _parsed_service(manifest: Mapping[str, Any]) -> PluginManifest | None:
    try:
        plugin = parse_plugin_manifest(manifest)
    except Exception:
        return None
    if plugin.kind != SERVICE or plugin.process != "daemon":
        return None
    if plugin.artifact not in (OCI, ARCHIVE):
        return None
    return plugin


def _swap_registered_service(
    plugin_id: str,
    capabilities: frozenset[str],
    pool: WorkerPool,
    builder: Callable[[], _ManagedFrontService],
) -> None:
    invalidate_managed_service_prepare(plugin_id, cancel=True)
    with _REG_LOCK:
        # Detach and stop any existing worker BEFORE registering the new WorkerDefinition key.
        threads = leases.detach_service(plugin_id)
        for thread in threads:
            thread.join(timeout=15.0)
        with _LOCK:
            previous = _SERVICES.pop(plugin_id, None)
        if previous is not None:
            previous.stop()
        try:
            pool.unregister(f"service:{plugin_id}")
        except (UnknownWorker, PoolClosed):
            pass

        svc = builder()
        with _LOCK:
            _SERVICES[plugin_id] = svc
        leases.register_managed(
            plugin_id,
            capabilities,
            svc.open_lease,
            ready=svc.ready,
            stop=svc.stop,
        )


def register_active_service(
    plugin_id: str,
    manifest: Mapping[str, Any],
    *,
    owner_id: str | None = None,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
    pool: WorkerPool | None = None,
    host_check: Callable[[DockerClient], oci.HostCheck] | None = None,
    idle_timeout: float | None = None,
    in_container: bool | None = None,
    which: Callable[[str], str | None] = shutil.which,
    platform_name: str | None = None,
    archive_platform: str | None = None,
) -> bool:
    """Register an active, trusted ``(oci, daemon)`` or ``(archive, daemon)`` service into the lease registry."""
    plugin = _parsed_service(manifest)
    if plugin is None:
        return False
    if plugin.plugin_id != plugin_id:
        raise ValueError(
            f"manifest plugin id {plugin.plugin_id!r} does not match {plugin_id!r}"
        )

    env = os.environ if environ is None else environ
    resolved_pool = pool or _ensure_pool()

    if plugin.artifact == ARCHIVE:
        inside_container = (
            running_in_container() if in_container is None else bool(in_container)
        )
        if inside_container:
            return False
        plat = archive_platform or host_platform()
        if plugin.archive_for(plat) is None:
            return False
        spec = build_archive_service_spec(plugin, plat=plat)
        timeout = (
            archive_daemon.DEFAULT_IDLE_TIMEOUT
            if idle_timeout is None
            else idle_timeout
        )
        hub_root = provider_hub_dir()
        _swap_registered_service(
            plugin_id,
            frozenset(plugin.provides),
            resolved_pool,
            lambda: ManagedArchiveService(
                plugin_id,
                frozenset(plugin.provides),
                spec,
                root_dir=hub_root,
                environ=env,
                pool=resolved_pool,
                idle_timeout=timeout,
                which=which,
                platform_name=platform_name,
            ),
        )
        return True

    probe_factory = (
        (lambda _ep: client_factory()) if client_factory is not None else None
    )
    check = (
        oci.offer_status(environ=env, client_factory=probe_factory)
        if host_check is None
        else host_check((client_factory or _docker_client_factory(env))())
    )
    if not check.available or not check.container_id:
        return False
    oci_spec = build_service_spec(plugin)
    resolved_owner = owner_id or oci.load_owner_id(_owner_id_path())
    resolved_factory = client_factory or _docker_client_factory(env)
    if idle_timeout is not None:
        timeout = idle_timeout
    elif plugin.service_spec is not None:
        timeout = float(plugin.service_spec.idle_timeout_seconds)
    else:
        timeout = oci.DEFAULT_IDLE_TIMEOUT
    route_profile = route_profile_for(plugin)
    _swap_registered_service(
        plugin_id,
        frozenset(plugin.provides),
        resolved_pool,
        lambda: ManagedOciService(
            plugin_id,
            frozenset(plugin.provides),
            oci_spec,
            owner_id=resolved_owner,
            client_factory=resolved_factory,
            pool=resolved_pool,
            idle_timeout=timeout,
            host_check=host_check,
            route_profile=route_profile,
        ),
    )
    return True


def start_managed_services(
    *,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
    pool: WorkerPool | None = None,
    host_check: Callable[[DockerClient], oci.HostCheck] | None = None,
    in_container: bool | None = None,
    which: Callable[[str], str | None] = shutil.which,
    platform_name: str | None = None,
    archive_platform: str | None = None,
) -> list[str]:
    """At boot: sweep orphan managed containers (when Docker is active) and register active managed services."""
    env = os.environ if environ is None else environ
    probe_factory = (
        (lambda _ep: client_factory()) if client_factory is not None else None
    )
    check = oci.offer_status(
        environ=env, in_container=in_container, client_factory=probe_factory
    )

    resolved_factory = None
    owner_id = None
    if check.available and check.container_id:
        resolved_factory = client_factory or _docker_client_factory(env)
        owner_id = oci.load_owner_id(_owner_id_path())
        report = oci.cleanup_orphans(
            resolved_factory(), owner_id, self_id=check.container_id
        )
        if report.containers or report.networks or report.errors:
            logger.info(
                "Managed OCI boot sweep: removed %d orphan container(s) and %d network(s) (errors=%d)",
                report.containers,
                report.networks,
                len(report.errors),
            )
            for err in report.errors:
                logger.warning("Managed OCI boot sweep warning: %s", err)

    state = load_state()
    started: list[str] = []
    for plugin_id, row in sorted((state.get("installations") or {}).items()):
        if not isinstance(row, dict) or kind_of(row) != SERVICE:
            continue
        if row.get("state") != "active" or not row.get("active_version"):
            continue
        if row.get("revoked") or row.get("blocked"):
            continue
        if not closure.is_on(row):
            continue
        manifest = row.get("manifest")
        if not isinstance(manifest, dict):
            continue
        try:
            if register_active_service(
                plugin_id,
                manifest,
                owner_id=owner_id,
                environ=env,
                client_factory=resolved_factory,
                pool=pool,
                host_check=host_check,
                in_container=in_container,
                which=which,
                platform_name=platform_name,
                archive_platform=archive_platform,
            ):
                started.append(plugin_id)
        except Exception as error:
            logger.warning(
                "Could not register managed service %s (%s)",
                plugin_id,
                type(error).__name__,
            )
    return started


def remove_managed_service(
    plugin_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> oci.CleanupReport | None:
    """Live uninstall cleanup: detach leases/worker and remove managed containers and/or extracted archives."""
    invalidate_managed_service_prepare(plugin_id, cancel=True)
    with _REG_LOCK:
        threads = leases.detach_service(plugin_id)
        for thread in threads:
            thread.join(timeout=15.0)
        with _LOCK:
            svc = _SERVICES.pop(plugin_id, None)
        if svc is not None:
            svc.stop()

    try:
        archive_store.remove_plugin_archives(provider_hub_dir(), plugin_id)
    except Exception as error:
        logger.warning("Managed archive removal warning for %s: %s", plugin_id, error)

    env = os.environ if environ is None else environ
    probe_factory = (
        (lambda _ep: client_factory()) if client_factory is not None else None
    )
    check = oci.offer_status(environ=env, client_factory=probe_factory)
    if not check.available or not check.container_id:
        return None

    resolved_factory = client_factory or _docker_client_factory(env)
    owner_id = oci.load_owner_id(_owner_id_path())
    report = oci.remove_plugin(
        resolved_factory(), owner_id, plugin_id, self_id=check.container_id
    )
    for err in report.errors:
        logger.warning("Managed OCI removal warning for %s: %s", plugin_id, err)
    return report


def stop_all_managed_services() -> None:
    """Stop every managed service and close the shared service pool."""
    global _POOL
    with _REG_LOCK:
        with _LOCK:
            names = sorted(_SERVICES)
        for plugin_id in names:
            threads = leases.detach_service(plugin_id)
            for thread in threads:
                thread.join(timeout=10.0)
            with _LOCK:
                svc = _SERVICES.pop(plugin_id, None)
            if svc is not None:
                svc.stop()
        with _LOCK:
            pool = _POOL
            _POOL = None
    with _PREPARE_LOCK:
        for event in _PREPARE_CANCEL.values():
            event.set()
        _PREPARE_CANCEL.clear()
        _PREPARE_STATE.clear()
        _PREPARE_THREADS.clear()
    if pool is not None:
        pool.close()


# --------------------------------------------------------------------------- generic status and prepare
#
# Status rows and an asynchronous image pull + start job for ANY managed service plugin, keyed only by the
# service id and the capabilities its manifest provides. Nothing here knows a plugin by name.


class ManagedServiceError(RuntimeError):
    """A managed service cannot be prepared: unknown, inactive, or the host cannot run it. Text is fit to show."""

    def __init__(
        self, message: str, *, code: str = "unavailable", status_code: int = 503
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


_PREPARE_LOCK = threading.Lock()
_PREPARE_STATE: dict[str, dict[str, Any]] = {}
_PREPARE_CANCEL: dict[str, threading.Event] = {}
_PREPARE_THREADS: dict[str, threading.Thread] = {}
_ACTIVE_PHASES = frozenset({"pulling", "starting"})


def _installations(
    installations: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    if installations is not None:
        return installations
    try:
        rows = load_state().get("installations")
    except Exception:
        return {}
    return rows if isinstance(rows, dict) else {}


def _installed(row: Any) -> bool:
    return isinstance(row, Mapping) and row.get("state") != "removed"


def _enabled(row: Any) -> bool:
    return isinstance(row, Mapping) and bool(row.get("enabled", True))


def _live(row: Any) -> bool:
    return bool(
        _installed(row)
        and row.get("active_version")
        and row.get("state") == "active"
        and not row.get("revoked")
        and not row.get("blocked")
    )


def _row_plugin(row: Any) -> PluginManifest | None:
    if not isinstance(row, Mapping):
        return None
    manifest = row.get("manifest")
    if not isinstance(manifest, dict):
        return None
    return _parsed_service(manifest)


def _host_offer(
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> tuple[bool, str]:
    probe_factory = (
        (lambda _ep: client_factory()) if client_factory is not None else None
    )
    try:
        check = oci.offer_status(
            environ=os.environ if environ is None else environ,
            client_factory=probe_factory,
        )
    except Exception:
        return False, "Managed containers are unavailable on this host."
    return bool(check.available), str(check.reason or "")


def _image_present(plugin: PluginManifest | None, client: Any) -> bool | None:
    if plugin is None or client is None or plugin.oci_reference is None:
        return None
    try:
        client.inspect_image(plugin.oci_reference)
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


def _set_prepare_state(
    service_id: str, *, owner: threading.Event | None = None, **updates: Any
) -> dict[str, Any]:
    with _PREPARE_LOCK:
        if owner is not None and _PREPARE_CANCEL.get(service_id) is not owner:
            return dict(_PREPARE_STATE.get(service_id) or {})
        current = dict(
            _PREPARE_STATE.get(service_id) or _default_prepare_entry(service_id, None)
        )
        current.update(updates)
        if current.get("phase") == "error" and "percent" not in updates:
            current["percent"] = None
        current["updated_at"] = time.time()
        _PREPARE_STATE[service_id] = current
        return dict(current)


def _invalidate_prepare(
    service_id: str, *, cancel: bool = False, owner: threading.Event | None = None
) -> None:
    with _PREPARE_LOCK:
        if owner is not None and _PREPARE_CANCEL.get(service_id) is not owner:
            return
        if cancel or owner is not None:
            event = _PREPARE_CANCEL.pop(service_id, None)
            if cancel and event is not None:
                event.set()
        _PREPARE_STATE.pop(service_id, None)


def invalidate_managed_service_prepare(
    service_id: str, *, cancel: bool = False
) -> None:
    """Forget the prepare progress of ``service_id``; with ``cancel`` also stop a pull or start in flight."""
    _invalidate_prepare(service_id, cancel=cancel)


def mark_managed_service_ready(service_id: str) -> dict[str, Any]:
    """Record that ``service_id`` answered through a lease (after a successful test, for example)."""
    return _set_prepare_state(
        service_id,
        phase="ready",
        image_present=True,
        percent=100,
        message="Container is running and healthy.",
        error="",
    )


def _format_bytes(num: int) -> str:
    if num >= 1024 * 1024 * 1024:
        return f"{num / (1024 * 1024 * 1024):.2f} GB"
    if num >= 1024 * 1024:
        return f"{num / (1024 * 1024):.0f} MB"
    if num >= 1024:
        return f"{num / 1024:.0f} KB"
    return f"{num} B"


def _service_row(
    service_id: str,
    row: Any,
    *,
    containers_available: bool,
    client: Any,
    include_image_inspect: bool,
) -> dict[str, Any]:
    plugin = _row_plugin(row)
    installed = _installed(row)
    enabled = _enabled(row) if installed else False
    active = _live(row)
    with _LOCK:
        svc = _SERVICES.get(service_id)
    try:
        ready = bool(active and enabled and svc is not None and svc.ready())
    except Exception:
        ready = False
    is_oci = plugin is not None and plugin.artifact == OCI
    image_present = (
        _image_present(plugin, client)
        if include_image_inspect and installed and is_oci and containers_available
        else None
    )
    with _PREPARE_LOCK:
        if not installed or not enabled or not active:
            event = _PREPARE_CANCEL.pop(service_id, None)
            if event is not None:
                event.set()
            _PREPARE_STATE.pop(service_id, None)
            cached = None
        else:
            cached = _PREPARE_STATE.get(service_id)
            if (
                image_present is False
                and cached is not None
                and cached.get("phase") != "pulling"
            ):
                _PREPARE_STATE.pop(service_id, None)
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
    version = (
        (row.get("active_version") or row.get("staged_version"))
        if isinstance(row, Mapping)
        else None
    )
    spec = plugin.service_spec if plugin is not None else None
    gpu_profile = gpu_profile_for(plugin) if plugin is not None else None
    name = (
        plugin.name
        if plugin is not None
        else (str(row.get("name") or "") if isinstance(row, Mapping) else "")
    )
    raw_gpu_help = spec.gpu_help if spec is not None else None
    if gpu_profile == GPU_PROFILE_CUDA:
        nvidia_cmds = (
            "`sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` "
            '`docker info | grep -i -E "runtimes|nvidia"`'
        )
        if not raw_gpu_help:
            gpu_help = (
                "Install nvidia-container-toolkit on the Docker host, register the nvidia runtime, "
                f"and restart Docker: {nvidia_cmds}"
            )
        elif "`" not in raw_gpu_help:
            gpu_help = f"{raw_gpu_help} {nvidia_cmds}"
        else:
            gpu_help = raw_gpu_help
    elif gpu_profile == GPU_PROFILE_VULKAN:
        dri_cmds = "`ls -l /dev/dri`"
        if not raw_gpu_help:
            gpu_help = (
                "Verify /dev/dri render nodes and host Mesa Vulkan drivers are available on the "
                f"Docker host: {dri_cmds}"
            )
        elif "`" not in raw_gpu_help:
            gpu_help = f"{raw_gpu_help} {dri_cmds}"
        else:
            gpu_help = raw_gpu_help
    else:
        gpu_help = raw_gpu_help

    help_url = spec.help_url if spec is not None and spec.help_url else None
    if help_url is None and plugin is not None and plugin.artifact == OCI:
        if gpu_profile == GPU_PROFILE_CUDA:
            help_url = "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu-nvidia"
        elif gpu_profile == GPU_PROFILE_VULKAN:
            help_url = "https://lavx.github.io/bazarr/guides/managed-services.html#whisper-gpu-vulkan"
        else:
            help_url = "https://lavx.github.io/bazarr/guides/managed-services.html"

    return {
        "id": service_id,
        "name": name or service_id,
        "version": version,
        "artifact": plugin.artifact if plugin is not None else None,
        "capabilities": list(plugin.provides) if plugin is not None else [],
        "installed": installed,
        "enabled": enabled,
        "active": active,
        "ready": ready,
        "image_present": image_present,
        "prepare": prepare,
        "gpu_profile": gpu_profile,
        "route_profile": (
            route_profile_for(plugin)
            if plugin is not None and plugin.artifact == OCI
            else None
        ),
        "gpu_help": gpu_help,
        "help_url": help_url,
    }


def _status_client(
    containers_available: bool,
    include_image_inspect: bool,
    environ: Mapping[str, str] | None,
    client_factory: Callable[[], DockerClient] | None,
) -> Any:
    if not (include_image_inspect and containers_available):
        return None
    try:
        return (client_factory or _docker_client_factory(environ))()
    except Exception:
        return None


def get_managed_service_status(
    service_id: str,
    *,
    include_image_inspect: bool = True,
    installations: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> dict[str, Any]:
    """Install, runtime and image-pull state of one managed service, plus whether this host runs containers."""
    rows = _installations(installations)
    available, reason = _host_offer(environ, client_factory)
    client = _status_client(available, include_image_inspect, environ, client_factory)
    entry = _service_row(
        service_id,
        rows.get(service_id),
        containers_available=available,
        client=client,
        include_image_inspect=include_image_inspect,
    )
    entry["managed_containers_available"] = available
    entry["managed_containers_reason"] = reason
    return entry


def list_managed_services_for_capability(
    capability: str,
    *,
    include_image_inspect: bool = False,
    installations: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> dict[str, Any]:
    """Every installed managed daemon service whose manifest provides ``capability``, with its status row."""
    rows = _installations(installations)
    available, reason = _host_offer(environ, client_factory)
    client = _status_client(available, include_image_inspect, environ, client_factory)
    services: list[dict[str, Any]] = []
    for service_id in sorted(rows):
        row = rows[service_id]
        if not _installed(row):
            continue
        plugin = _row_plugin(row)
        if plugin is None or capability not in plugin.provides:
            continue
        services.append(
            _service_row(
                service_id,
                row,
                containers_available=available,
                client=client,
                include_image_inspect=include_image_inspect,
            )
        )
    return {
        "capability": capability,
        "managed_containers_available": available,
        "managed_containers_reason": reason,
        "services": services,
    }


def _friendly_error(exc: Exception, plugin: PluginManifest) -> str:
    raw = str(exc) or type(exc).__name__
    lower = raw.lower()
    message = raw
    gpu_profile = gpu_profile_for(plugin)
    if gpu_profile == GPU_PROFILE_CUDA and (
        "could not select device driver" in lower
        or ("nvidia" in lower and ("driver" in lower or "runtime" in lower))
    ):
        message = (
            "Docker on this host does not have the NVIDIA Container Toolkit runtime enabled. "
            "Configure nvidia-container-toolkit on the Docker host."
        )
    elif (
        gpu_profile == GPU_PROFILE_VULKAN
        and "/dev/dri" in lower
        and ("no such file" in lower or "not found" in lower)
    ):
        message = (
            "Host GPU render device /dev/dri was not found. Verify AMD or Intel GPU drivers "
            "are loaded on the host."
        )
    else:
        return message
    spec = plugin.service_spec
    if spec is not None and spec.gpu_help:
        message = f"{message} {spec.gpu_help}"
    return message


def _pull_progress_handler(
    service_id: str, cancel_event: threading.Event
) -> Callable[[dict[str, Any]], None]:
    layers_cur: dict[str, int] = {}
    layers_tot: dict[str, int] = {}
    layers_done: set[str] = set()
    all_layers: set[str] = set()

    def on_event(event: dict[str, Any]) -> None:
        if cancel_event.is_set():
            return
        layer_id = str(event.get("id") or "").strip()
        status = str(event.get("status") or "").strip()
        detail = event.get("progressDetail")
        if layer_id:
            all_layers.add(layer_id)
        if status in ("Pull complete", "Already exists", "Download complete"):
            if layer_id:
                layers_done.add(layer_id)
                if layer_id in layers_tot:
                    layers_cur[layer_id] = layers_tot[layer_id]
        elif status == "Downloading" and isinstance(detail, Mapping):
            try:
                cur = int(detail.get("current") or 0)
                tot = int(detail.get("total") or 0)
            except (TypeError, ValueError):
                cur = tot = 0
            if layer_id and tot > 0:
                layers_cur[layer_id] = max(layers_cur.get(layer_id, 0), cur)
                layers_tot[layer_id] = max(layers_tot.get(layer_id, 0), tot)
        downloaded = sum(layers_cur.values())
        total = sum(layers_tot.values())
        if total > 0:
            percent = min(99, int((downloaded * 100) / total))
            message = (
                f"Pulling container image: {_format_bytes(downloaded)} / "
                f"{_format_bytes(total)} ({percent}%)"
            )
        elif all_layers:
            percent = min(99, int((len(layers_done) * 100) / max(1, len(all_layers))))
            message = f"{status or 'Pulling layers'} ({len(layers_done)}/{len(all_layers)} layers)..."
        else:
            percent = 0
            message = status or "Pulling container image..."
        _set_prepare_state(
            service_id,
            owner=cancel_event,
            phase="pulling",
            image_present=False,
            downloaded_bytes=downloaded,
            total_bytes=total,
            percent=percent,
            layers_done=len(layers_done),
            layers_total=len(all_layers),
            message=message,
            error="",
        )

    return on_event


def _still_live(service_id: str, installations: Mapping[str, Any] | None) -> bool:
    if installations is not None:
        return _live(installations.get(service_id))
    return _live(_installations().get(service_id))


def _run_prepare(
    service_id: str,
    plugin: PluginManifest,
    cancel_event: threading.Event,
    *,
    installations: Mapping[str, Any] | None,
    environ: Mapping[str, str] | None,
    client_factory: Callable[[], DockerClient] | None,
) -> None:
    from .runtime.docker_api import DockerCancelled

    try:
        if cancel_event.is_set():
            return
        if plugin.artifact == OCI:
            spec = build_service_spec(plugin)
            client = (client_factory or _docker_client_factory(environ))()
            client.ping()
            if cancel_event.is_set():
                return
            if not _image_present(plugin, client):
                _set_prepare_state(
                    service_id,
                    owner=cancel_event,
                    phase="pulling",
                    image_present=False,
                    percent=0,
                    message=(
                        f"Pulling {spec.image} (a first download can take several minutes)..."
                    ),
                    error="",
                )
                client.pull_image(
                    spec.image,
                    spec.index_digest,
                    deadline=spec.pull_deadline,
                    idle_timeout=spec.pull_idle_timeout,
                    cancel=cancel_event,
                    on_progress=_pull_progress_handler(service_id, cancel_event),
                )
        if cancel_event.is_set() or not _still_live(service_id, installations):
            _invalidate_prepare(service_id, owner=cancel_event)
            return
        _set_prepare_state(
            service_id,
            owner=cancel_event,
            phase="starting",
            image_present=True if plugin.artifact == OCI else None,
            percent=99,
            message="Starting the isolated service and waiting for its health check...",
            error="",
        )
        with _LOCK:
            svc = _SERVICES.get(service_id)
        if svc is None:
            raise ManagedServiceError(
                f"Service plugin '{service_id}' is not running in this Bazarr+ session. "
                "Enable it in Plugin Hub, or check that managed containers are available."
            )
        with svc.open_lease() as lease:
            lease.url()
        if cancel_event.is_set() or not _still_live(service_id, installations):
            _invalidate_prepare(service_id, owner=cancel_event)
            return
        _set_prepare_state(
            service_id,
            owner=cancel_event,
            phase="ready",
            image_present=True if plugin.artifact == OCI else None,
            percent=100,
            message="Container is running and healthy."
            if plugin.artifact == OCI
            else "Service is running and healthy.",
            error="",
        )
    except Exception as exc:
        if cancel_event.is_set() or isinstance(exc, DockerCancelled):
            logger.info("Managed service prepare cancelled for %s", service_id)
            _invalidate_prepare(service_id, owner=cancel_event)
            return
        friendly = (
            exc.message
            if isinstance(exc, ManagedServiceError)
            else _friendly_error(exc, plugin)
        )
        logger.warning(
            "Managed service prepare failed for %s: %s", service_id, friendly
        )
        _set_prepare_state(
            service_id,
            owner=cancel_event,
            phase="error",
            percent=None,
            message="Service setup failed.",
            error=friendly,
        )
    finally:
        current = threading.current_thread()
        with _PREPARE_LOCK:
            if _PREPARE_CANCEL.get(service_id) is cancel_event:
                _PREPARE_CANCEL.pop(service_id, None)
            if _PREPARE_THREADS.get(service_id) is current:
                _PREPARE_THREADS.pop(service_id, None)


def prepare_managed_service(
    service_id: str,
    *,
    installations: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> dict[str, Any]:
    """Start an asynchronous image pull (for an OCI service) and service start, and return its status row.

    A prepare already pulling or starting is left to finish. Raises ``ManagedServiceError`` when the id is
    not an installed managed service, when it is not active, or when this host cannot run containers.
    """
    sid = str(service_id or "").strip().lower()
    rows = _installations(installations)
    row = rows.get(sid)
    plugin = _row_plugin(row) if _installed(row) else None
    if plugin is None:
        raise ManagedServiceError(
            f"Unknown managed service plugin: {sid or '(none)'}",
            code="invalid_config",
            status_code=400,
        )
    if not _live(row) or not _enabled(row):
        raise ManagedServiceError(
            f"Service plugin '{sid}' is not installed and active in Plugin Hub."
        )
    if plugin.artifact == OCI:
        available, reason = _host_offer(environ, client_factory)
        if not available:
            raise ManagedServiceError(
                "Managed containers are not available on this host: "
                + (
                    reason
                    or "enable BAZARR_MANAGED_CONTAINERS=true with Docker access."
                )
            )

    cancel_event = threading.Event()
    with _PREPARE_LOCK:
        existing = _PREPARE_STATE.get(sid)
        running = bool(existing and existing.get("phase") in _ACTIVE_PHASES)
        if not running:
            previous = _PREPARE_CANCEL.get(sid)
            if previous is not None:
                previous.set()
            _PREPARE_CANCEL[sid] = cancel_event
            entry = _default_prepare_entry(
                sid, False if plugin.artifact == OCI else None
            )
            entry.update(
                phase="pulling" if plugin.artifact == OCI else "starting",
                percent=0,
                message=f"Checking the service image for {sid}...",
                updated_at=time.time(),
            )
            _PREPARE_STATE[sid] = entry
    if not running:
        thread = threading.Thread(
            target=_run_prepare,
            args=(sid, plugin, cancel_event),
            kwargs={
                "installations": installations,
                "environ": environ,
                "client_factory": client_factory,
            },
            name=f"managed-service-prepare-{sid}",
            daemon=True,
        )
        with _PREPARE_LOCK:
            _PREPARE_THREADS[sid] = thread
        thread.start()
    return get_managed_service_status(
        sid,
        include_image_inspect=False,
        installations=installations,
        environ=environ,
        client_factory=client_factory,
    )


# --------------------------------------------------------------------------- companion egress isolation & host.managed_service.v1


_EGRESS_ENDPOINTS: dict[str, dict[str, Any]] = {}
_EGRESS_LEASES: dict[str, Any] = {}
_EGRESS_RECONCILE_INPUTS: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
_ISOLATED_COMPANIONS: set[str] = set()
_COMPANION_PROXY_ENV_KEYS = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "NO_PROXY",
        "no_proxy",
        "PROXY_URL",
    }
)


def _active_egress_net_proxy_url() -> str | None:
    with _LOCK:
        for ep in _EGRESS_ENDPOINTS.values():
            url = ep.get("egress_net_proxy_url")
            if isinstance(url, str) and url:
                return url
    return None


def _with_companion_egress_spec(
    base_spec: oci.ContainerSpec,
    route_profile: str,
    egress_proxy_url: str | None,
) -> oci.ContainerSpec:
    from dataclasses import replace as _dc_replace

    cleaned_env = {
        k: v
        for k, v in dict(base_spec.env).items()
        if k not in _COMPANION_PROXY_ENV_KEYS
    }
    if egress_proxy_url and base_spec.egress_routing == EGRESS_ROUTING_INHERIT:
        cleaned_env.update(
            companion_egress_env_for(
                route_profile, base_spec.egress_routing, egress_proxy_url
            )
        )
        return _dc_replace(base_spec, env=cleaned_env, egress_isolated=True)
    return _dc_replace(base_spec, env=cleaned_env, egress_isolated=False)


def _sync_companion_egress_isolation(egress_proxy_url: str | None) -> None:
    """Reconcile all registered ``egress_routing == 'inherit'`` OCI companions with ``egress-net``."""
    with _LOCK:
        companions = [
            (pid, svc)
            for pid, svc in _SERVICES.items()
            if isinstance(svc, ManagedOciService)
            and svc.route_profile != ROUTE_PROFILE_EGRESS_PROXY
            and svc._base_spec.egress_routing == EGRESS_ROUTING_INHERIT
        ]
    for pid, svc in companions:
        was_running = bool(svc.ready())
        desired = _with_companion_egress_spec(
            svc._base_spec, svc.route_profile, egress_proxy_url
        )
        front = getattr(svc, "_front", None)
        if (
            front is not None
            and front.alive
            and svc.route_profile == ROUTE_PROFILE_FLARESOLVERR
        ):
            try:
                front.set_upstream_state(egress_proxy_url=egress_proxy_url or "")
            except Exception:
                logger.debug(
                    "Could not push companion egress proxy URL to %s front",
                    pid,
                    exc_info=True,
                )
        if svc.spec != desired:
            try:
                svc._pool.stop(svc._pool_key)
                svc._pool.unregister(svc._pool_key)
            except (UnknownWorker, PoolClosed):
                pass
            svc.spec = desired
            svc._pool.register(
                oci.oci_worker_definition(
                    svc._pool_key,
                    desired,
                    owner_id=svc.owner_id,
                    client_factory=svc._client_factory,
                    idle_timeout=math.inf,
                    poll_interval=svc._poll_interval,
                    host_check=svc._host_check,
                )
            )
            if was_running:
                try:
                    svc._ensure_started()
                except Exception:
                    logger.warning(
                        "Could not restart companion %s after egress isolation change",
                        pid,
                        exc_info=True,
                    )
        with _LOCK:
            if egress_proxy_url and svc.spec.egress_isolated:
                _ISOLATED_COMPANIONS.add(pid)
            else:
                _ISOLATED_COMPANIONS.discard(pid)


def _provision_egress_boot_credentials(
    service_spec: Any,
    runtime_env: Mapping[str, str],
    secret_files: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, str], str | None, str | None]:
    """Generate per-boot in-memory control and proxy credentials when allowlisted by ``service_spec``."""
    import base64 as _b64
    import secrets as _secrets

    next_env = dict(runtime_env)
    next_secrets = dict(secret_files)
    allow_files = set(getattr(service_spec, "secret_file_allowlist", ()) or ())
    allow_env = set(getattr(service_spec, "runtime_env_allowlist", ()) or ())
    control_api_key: str | None = None
    proxy_auth_header: str | None = None

    if (
        getattr(service_spec, "control_port", None) is not None
        and "/data/secrets/auth.toml" in allow_files
        and "/data/secrets/auth.toml" not in next_secrets
    ):
        control_api_key = _secrets.token_urlsafe(32)
        next_secrets["/data/secrets/auth.toml"] = (
            "[[roles]]\n"
            'name = "bazarr"\n'
            'routes = ["GET /v1/vpn/status", "PUT /v1/vpn/status", '
            '"GET /v1/publicip/ip", "GET /v1/vpn/settings", '
            '"GET /v1/portforward", "GET /v1/dns/status"]\n'
            'auth = "apikey"\n'
            f'apikey = "{control_api_key}"\n'
        )

    if (
        "/data/secrets/httpproxy_user" in allow_files
        and "/data/secrets/httpproxy_password" in allow_files
    ):
        if (
            "/data/secrets/httpproxy_user" in next_secrets
            and "/data/secrets/httpproxy_password" in next_secrets
        ):
            p_user = next_secrets["/data/secrets/httpproxy_user"].strip()
            p_pass = next_secrets["/data/secrets/httpproxy_password"].strip()
        else:
            p_user = "bp_" + _secrets.token_hex(8)
            p_pass = _secrets.token_urlsafe(24)
            next_secrets["/data/secrets/httpproxy_user"] = p_user + "\n"
            next_secrets["/data/secrets/httpproxy_password"] = p_pass + "\n"
        if p_user or p_pass:
            if "HTTPPROXY_USER_SECRETFILE" in allow_env:
                next_env["HTTPPROXY_USER_SECRETFILE"] = "/data/secrets/httpproxy_user"
            if "HTTPPROXY_PASSWORD_SECRETFILE" in allow_env:
                next_env["HTTPPROXY_PASSWORD_SECRETFILE"] = (
                    "/data/secrets/httpproxy_password"
                )
            token = _b64.b64encode(f"{p_user}:{p_pass}".encode("utf-8")).decode("ascii")
            proxy_auth_header = f"Basic {token}"

    return next_env, next_secrets, control_api_key, proxy_auth_header


def is_egress_managed_service_target(
    plugin_id: str,
    *,
    allow_uninstalled: bool = False,
    installations: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only when ``plugin_id`` is an ``egress_proxy`` OCI service (or uninstalled if allowed)."""
    sid = str(plugin_id or "").strip()
    if not sid:
        return False
    rows = _installations(installations)
    row = rows.get(sid)
    if not _installed(row):
        return bool(allow_uninstalled)
    plugin = _row_plugin(row)
    if plugin is None or plugin.artifact != OCI or plugin.service_spec is None:
        return False
    return plugin.service_spec.route_profile == ROUTE_PROFILE_EGRESS_PROXY


def companion_egress_env_for(
    route_profile: str,
    egress_routing: str,
    egress_proxy_url: str | None,
) -> dict[str, str]:
    """Build proxy environment variables for a companion container isolated on ``egress-net``.

    ``egress_routing == "inherit"`` companions receive standard HTTP/HTTPS proxy vars,
    and ``flaresolverr`` companions additionally receive ``PROXY_URL`` so headless Chromium
    defaults to the isolated egress proxy.
    """
    if not egress_proxy_url or egress_routing != EGRESS_ROUTING_INHERIT:
        return {}
    no_proxy = "127.0.0.1,localhost,::1"
    env = {
        "HTTP_PROXY": egress_proxy_url,
        "HTTPS_PROXY": egress_proxy_url,
        "http_proxy": egress_proxy_url,
        "https_proxy": egress_proxy_url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }
    if route_profile == ROUTE_PROFILE_FLARESOLVERR:
        env["PROXY_URL"] = egress_proxy_url
    return env


def list_egress_companions() -> list[dict[str, Any]]:
    """Return a safe list of managed services and whether each inherits egress isolation."""
    out: list[dict[str, Any]] = []
    with _LOCK:
        items = list(_SERVICES.items())
        isolated = set(_ISOLATED_COMPANIONS)
    for plugin_id, svc in items:
        spec = getattr(svc, "spec", None)
        routing = getattr(spec, "egress_routing", EGRESS_ROUTING_INHERIT)
        out.append(
            {
                "plugin_id": plugin_id,
                "egress_routing": routing,
                "egress_isolated": plugin_id in isolated,
                "ready": bool(svc.ready()) if hasattr(svc, "ready") else False,
            }
        )
    return out


def egress_proxy_endpoint_for(service_plugin_id: str) -> dict[str, Any] | None:
    """Return the active loopback/front proxy endpoint metadata for ``service_plugin_id``."""
    with _LOCK:
        ep = _EGRESS_ENDPOINTS.get(service_plugin_id)
        return dict(ep) if ep is not None else None


def managed_service_host_capabilities(
    *,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
    tun_path: str = "/dev/net/tun",
) -> dict[str, Any]:
    """Probe host managed-container and ``/dev/net/tun`` readiness for ``host.managed_service.v1``."""
    env = os.environ if environ is None else environ
    enabled = oci.managed_containers_enabled(env)
    docker_ok, reason = _host_offer(env, client_factory)
    tun_available = False
    try:
        import stat as _stat

        st = os.stat(tun_path)
        tun_available = _stat.S_ISCHR(st.st_mode)
    except OSError:
        tun_available = False
    return {
        "managed_containers_enabled": bool(enabled),
        "docker_available": bool(docker_ok),
        "tun_device_available": bool(tun_available),
        "net_admin_supported": bool(docker_ok and tun_available),
        "reason": "" if docker_ok else reason,
    }


def reconcile_managed_service(
    plugin_id: str,
    *,
    env: Mapping[str, str] | None = None,
    secret_files: Mapping[str, str] | None = None,
    start: bool = True,
    force_recreate: bool = False,
    installations: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> dict[str, Any]:
    """Validate allowlists and reconcile an installed OCI service plugin."""
    sid = str(plugin_id or "").strip()
    rows = _installations(installations)
    row = rows.get(sid)
    plugin = _row_plugin(row) if _installed(row) else None
    if plugin is None or plugin.artifact != OCI or plugin.service_spec is None:
        raise ManagedServiceError(
            f"Managed OCI service '{sid}' is not installed.",
            code="not_found",
            status_code=404,
        )
    if not _live(row) or not _enabled(row):
        raise ManagedServiceError(
            f"Managed OCI service '{sid}' is not active.",
            code="unavailable",
            status_code=503,
        )

    # Strictly validate raw caller env overrides and secret files first.
    raw_env_map = {str(k): str(v) for k, v in (env or {}).items()}
    raw_secrets_map = {str(k): str(v) for k, v in (secret_files or {}).items()}
    try:
        oci.build_declarative_container_spec(
            plugin.plugin_id,
            plugin.oci_image or "",
            plugin.oci_index_digest or "",
            plugin.service_spec,
            runtime_env=raw_env_map,
            secret_files=raw_secrets_map,
        )
    except ValueError as exc:
        raise ManagedServiceError(
            str(exc), code="invalid_config", status_code=400
        ) from None

    if not start:
        return {
            "ok": True,
            "plugin_id": sid,
            "service_plugin_id": sid,
            "state": "configured",
            "running": False,
        }

    available, reason = _host_offer(environ, client_factory)
    if not available:
        raise ManagedServiceError(
            reason or "Managed containers are not available on this host.",
            code="unavailable",
            status_code=503,
        )

    # Preserve active daemon, front, and proxy lease on a no-op reconciliation so
    # EgressProxyRouter never sees its active proxy credentials rotated out from under it.
    with _LOCK:
        current_svc = _SERVICES.get(sid)
        current_lease = _EGRESS_LEASES.get(sid)
        current_ep = _EGRESS_ENDPOINTS.get(sid)
        current_inputs = _EGRESS_RECONCILE_INPUTS.get(sid)
    if (
        not force_recreate
        and current_svc is not None
        and current_svc.ready()
        and current_lease is not None
        and not getattr(current_lease, "closed", False)
        and isinstance(current_ep, Mapping)
        and current_inputs == (raw_env_map, raw_secrets_map)
    ):
        return {
            "ok": True,
            "plugin_id": sid,
            "service_plugin_id": sid,
            "installed": True,
            "running": True,
            "state": "running",
            "proxy_endpoint": current_ep.get("proxy_url"),
            "control_endpoint": current_ep.get("control_endpoint"),
        }

    provisioned_env, provisioned_secrets, control_api_key, proxy_auth_header = (
        _provision_egress_boot_credentials(
            plugin.service_spec, raw_env_map, raw_secrets_map
        )
    )
    try:
        spec = oci.build_declarative_container_spec(
            plugin.plugin_id,
            plugin.oci_image or "",
            plugin.oci_index_digest or "",
            plugin.service_spec,
            runtime_env=provisioned_env,
            secret_files=provisioned_secrets,
        )
    except ValueError as exc:
        raise ManagedServiceError(
            str(exc), code="invalid_config", status_code=400
        ) from None

    owner_id = oci.load_owner_id(_owner_id_path())
    factory = client_factory or _docker_client_factory(environ)
    pool = _ensure_pool()

    with _LOCK:
        existing = _SERVICES.pop(sid, None)
        prior_lease = _EGRESS_LEASES.pop(sid, None)
        _EGRESS_RECONCILE_INPUTS.pop(sid, None)
    if prior_lease is not None:
        try:
            prior_lease.close()
        except Exception:
            pass
    if existing is not None:
        threads = leases.detach_service(sid)
        for thread in threads:
            thread.join(timeout=15.0)
        existing.stop()
        try:
            pool.unregister(f"service:{sid}")
        except (UnknownWorker, PoolClosed):
            pass

    svc = ManagedOciService(
        sid,
        frozenset(plugin.provides),
        spec,
        owner_id=owner_id,
        client_factory=factory,
        pool=pool,
        route_profile=plugin.service_spec.route_profile,
    )
    with _LOCK:
        _SERVICES[sid] = svc
    leases.register_managed(
        sid,
        frozenset(plugin.provides),
        svc.open_lease,
        ready=svc.ready,
        stop=svc.stop,
    )

    front = svc._ensure_started()
    if control_api_key is not None or proxy_auth_header is not None:
        front.set_upstream_state(
            control_api_key=control_api_key,
            proxy_auth_header=proxy_auth_header,
        )
    host_ip, front_port = front.address()
    lease = svc.open_lease()
    proxy_url = f"http://{host_ip}:{front_port}"
    control_endpoint = (
        f"http://{host_ip}:{front_port}/l/{lease.token}"
        if spec.control_port is not None
        else None
    )
    front_subnet = front.front_subnet() if hasattr(front, "front_subnet") else None
    egress_net_proxy_url = (
        front.egress_proxy_url() if hasattr(front, "egress_proxy_url") else None
    )
    with _LOCK:
        _EGRESS_LEASES[sid] = lease
        _EGRESS_RECONCILE_INPUTS[sid] = (raw_env_map, raw_secrets_map)
        _EGRESS_ENDPOINTS[sid] = {
            "proxy_url": proxy_url,
            "proxy_username": "front",
            "proxy_password": lease.token,
            "control_endpoint": control_endpoint,
            "front_net_cidrs": [front_subnet] if front_subnet else [],
            "egress_net_proxy_url": egress_net_proxy_url,
        }
    if egress_net_proxy_url:
        _sync_companion_egress_isolation(egress_net_proxy_url)
    return {
        "ok": True,
        "plugin_id": sid,
        "service_plugin_id": sid,
        "installed": True,
        "running": True,
        "state": "running",
        "proxy_endpoint": proxy_url,
        "control_endpoint": control_endpoint,
    }


def managed_service_status(
    plugin_id: str,
    *,
    installations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    sid = str(plugin_id or "").strip()
    rows = _installations(installations)
    row = rows.get(sid)
    installed = _installed(row)
    with _LOCK:
        svc = _SERVICES.get(sid)
        ep = _EGRESS_ENDPOINTS.get(sid)
    running = bool(svc is not None and svc.ready())
    return {
        "plugin_id": sid,
        "service_plugin_id": sid,
        "installed": installed,
        "running": running,
        "state": "running"
        if running
        else ("stopped" if installed else "not_installed"),
        "control_endpoint": ep.get("control_endpoint")
        if isinstance(ep, Mapping)
        else None,
        "proxy_endpoint": ep.get("proxy_url") if isinstance(ep, Mapping) else None,
    }


def restart_managed_service(plugin_id: str) -> dict[str, Any]:
    sid = str(plugin_id or "").strip()
    with _LOCK:
        svc = _SERVICES.get(sid)
    if svc is None:
        return {
            "ok": False,
            "plugin_id": sid,
            "service_plugin_id": sid,
            "state": "stopped",
        }
    try:
        pool = getattr(svc, "_pool", None)
        if pool is not None:
            pool.stop(svc._pool_key)
        svc._ensure_started()
        return {
            "ok": True,
            "plugin_id": sid,
            "service_plugin_id": sid,
            "state": "running",
        }
    except Exception as exc:
        raise ManagedServiceError(
            f"Could not restart managed service '{sid}': {type(exc).__name__}",
            code="unavailable",
            status_code=503,
        ) from None


def stop_managed_service(
    plugin_id: str,
    *,
    wipe_secrets: bool = False,
    installations: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> dict[str, Any]:
    sid = str(plugin_id or "").strip()
    with _LOCK:
        svc = _SERVICES.pop(sid, None)
        had_egress = _EGRESS_ENDPOINTS.pop(sid, None) is not None
        prior_lease = _EGRESS_LEASES.pop(sid, None)
        _EGRESS_RECONCILE_INPUTS.pop(sid, None)
    if prior_lease is not None:
        try:
            prior_lease.close()
        except Exception:
            pass
    if had_egress and not _active_egress_net_proxy_url():
        _sync_companion_egress_isolation(None)

    secrets_wiped = False
    wipe_error: str | None = None
    if wipe_secrets:
        allowlist: tuple[str, ...] = ()
        owner_id: str | None = None
        factory: Callable[[], DockerClient] | None = client_factory
        if isinstance(svc, ManagedOciService):
            allowlist = svc.spec.secret_file_allowlist
            owner_id = svc.owner_id
            factory = factory or svc._client_factory
        else:
            row = _installations(installations).get(sid)
            plugin = _row_plugin(row) if _installed(row) else None
            if (
                plugin is not None
                and plugin.artifact == OCI
                and plugin.service_spec is not None
            ):
                allowlist = plugin.service_spec.secret_file_allowlist
        if not allowlist:
            secrets_wiped = True
        else:
            try:
                resolved_owner = owner_id or oci.load_owner_id(_owner_id_path())
                resolved_factory = factory or _docker_client_factory(environ)
                client = resolved_factory()
                cname = oci.container_name(resolved_owner, sid)
                empty_tar = oci.build_secret_files_tar(
                    {p: b"" for p in allowlist},
                    allowlist,
                )
                client.put_container_archive(cname, path="/data", tar_bytes=empty_tar)
                secrets_wiped = True
            except Exception as exc:
                wipe_error = f"Could not wipe secret files ({type(exc).__name__})."
                logger.warning("Failed wiping secret files for %s: %s", sid, wipe_error)

    if svc is not None:
        threads = leases.detach_service(sid)
        for thread in threads:
            thread.join(timeout=15.0)
        svc.stop()

    result: dict[str, Any] = {
        "ok": (not wipe_secrets) or secrets_wiped,
        "plugin_id": sid,
        "service_plugin_id": sid,
        "state": "stopped",
        "secrets_wiped": secrets_wiped,
    }
    if wipe_error:
        result["error"] = wipe_error
    return result


def managed_service_logs(
    plugin_id: str,
    *,
    tail: int = 120,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], DockerClient] | None = None,
) -> dict[str, Any]:
    sid = str(plugin_id or "").strip()
    clamped = max(1, min(int(tail), 500))
    with _LOCK:
        svc = _SERVICES.get(sid)
    if svc is None:
        return {
            "plugin_id": sid,
            "service_plugin_id": sid,
            "lines": [],
            "message": "Service is not running.",
        }
    try:
        owner_id = getattr(svc, "owner_id", None) or oci.load_owner_id(_owner_id_path())
        factory = (
            client_factory
            or getattr(svc, "_client_factory", None)
            or _docker_client_factory(environ)
        )
        client = factory()
        lines = client.container_logs(oci.container_name(owner_id, sid), tail=clamped)
        return {"plugin_id": sid, "service_plugin_id": sid, "lines": lines}
    except Exception as exc:
        return {
            "plugin_id": sid,
            "service_plugin_id": sid,
            "lines": [],
            "message": f"Could not read container logs ({type(exc).__name__}).",
        }
