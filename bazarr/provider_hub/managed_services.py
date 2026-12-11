# coding=utf-8
"""Managed OCI and native archive service plugins: boot cleanup, on-demand leases, idle stop, and uninstall cleanup."""

from __future__ import annotations

import atexit
import logging
import math
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from . import closure, leases
from .compatibility import host_platform, running_in_container
from .kinds import SERVICE, kind_of
from .plugin_manifest import ARCHIVE, OCI, PluginManifest, parse_plugin_manifest
from .runtime import archive_daemon, archive_store, front as front_server, oci
from .runtime.docker_api import DockerClient, endpoint_from_env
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


def build_service_spec(plugin: PluginManifest) -> oci.ContainerSpec:
    """Build the validated container specification for an ``(oci, daemon)`` service plugin."""
    if (
        plugin.artifact != OCI
        or plugin.process != "daemon"
        or not plugin.oci_image
        or not plugin.oci_index_digest
    ):
        raise ValueError("the manifest does not declare an (oci, daemon) runtime")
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
    ) -> None:
        super().__init__(plugin_id, capabilities, pool=pool, idle_timeout=idle_timeout)
        self.spec = spec
        self.owner_id = owner_id
        self._client_factory = client_factory
        self._poll_interval = poll_interval
        self._host_check = host_check
        self._front_factory = front_factory or self._default_front_factory

        self._pool.register(
            oci.oci_worker_definition(
                self._pool_key,
                spec,
                owner_id=owner_id,
                client_factory=client_factory,
                idle_timeout=math.inf,
                poll_interval=poll_interval,
                host_check=host_check,
            )
        )

    def _default_front_factory(self) -> FrontRuntime:
        is_harness = (
            _AI_HARNESS_CAPABILITY in self.capabilities
            or self.plugin_id == "ai_harness"
        )
        is_whisper_gpu = (
            _WHISPER_GPU_CAPABILITY in self.capabilities
            or _WHISPER_GPU_CUDA_CAPABILITY in self.capabilities
            or _WHISPER_GPU_VULKAN_CAPABILITY in self.capabilities
            or self.plugin_id in ("whisper_gpu_cuda", "whisper_gpu_vulkan")
        )
        if is_whisper_gpu:
            route_profile = front_server.ROUTE_PROFILE_WHISPER_GPU
            max_body_bytes = 128 * 1024 * 1024
            upstream_timeout = 1800.0
        elif is_harness:
            route_profile = front_server.ROUTE_PROFILE_AI_HARNESS
            max_body_bytes = 4 * 1024 * 1024
            upstream_timeout = 300.0
        else:
            route_profile = front_server.ROUTE_PROFILE_FLARESOLVERR
            max_body_bytes = front_server.DEFAULT_MAX_BODY
            upstream_timeout = front_server.DEFAULT_UPSTREAM_TIMEOUT
        front_spec = FrontSpec.for_daemon(
            self.spec,
            route_profile=route_profile,
            max_body_bytes=max_body_bytes,
            upstream_timeout=upstream_timeout,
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
    timeout = oci.DEFAULT_IDLE_TIMEOUT if idle_timeout is None else idle_timeout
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
    if pool is not None:
        pool.close()
