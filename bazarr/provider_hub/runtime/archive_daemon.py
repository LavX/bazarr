# coding=utf-8
"""The native archive daemon runtime and loopback authenticating front.

This is the runtime behind bare-metal ``(archive, daemon)`` service plugins
such as FlareSolverr on Linux x86_64 and Windows x86_64. Like ``OciDaemonRuntime``
it plugs into ``WorkerPool`` via ``WorkerRuntime`` and ``archive_worker_definition``
and sits behind a per-lease authenticating proxy (``LocalFrontRuntime``) bound on
``127.0.0.1`` so callers receive short-lived ``/l/<token>/v1`` lease URLs and
every secret token is registered with ``secret_store.scrub``.
"""

from __future__ import annotations

import ctypes
import http.client
import logging
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from secret_store.scrub import (
    add_runtime_secret_values,
    remove_runtime_secret_values,
    scrub_text,
)

from ..plugin_manifest import ArchiveAsset, PluginManifest
from ..sandbox import landlock
from ..sandbox.policy import Limits, RuntimeSpec, SandboxPolicy
from ..sandbox.spawn import spawn_worker
from . import archive_store, front as front_server
from .errors import RequestError, SessionClosed
from .frames import Codes
from .pool import WorkerDefinition
from .session import RequestResult

logger = logging.getLogger(__name__)

__all__ = [
    "ArchiveDaemonError",
    "ArchiveDaemonRuntime",
    "ArchivePrereqError",
    "DEFAULT_HEALTH_TIMEOUT",
    "DEFAULT_IDLE_TIMEOUT",
    "DEFAULT_START_TIMEOUT",
    "LocalFrontLease",
    "LocalFrontRuntime",
    "NativeDaemonSpec",
    "archive_worker_definition",
    "build_daemon_env",
    "check_flaresolverr_host_prereqs",
    "flaresolverr_native_spec",
]

DEFAULT_IDLE_TIMEOUT = 600.0
DEFAULT_START_TIMEOUT = 120.0
DEFAULT_HEALTH_TIMEOUT = 5.0

_FORWARDED_OPERATOR_ENV = (
    "PATH",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "TZ",
)
_WINDOWS_SYSTEM_ENV = ("SYSTEMROOT", "COMSPEC", "WINDIR")


class ArchiveDaemonError(RuntimeError):
    """Raised when a native archive daemon or its local front cannot start or answer."""


class ArchivePrereqError(ArchiveDaemonError):
    """Raised when a host prerequisite (such as Xvfb on Linux) is missing."""


@dataclass(frozen=True)
class NativeDaemonSpec:
    """Configuration for one ``(archive, daemon)`` service instance."""

    plugin_id: str
    version: str
    platform: str
    asset: ArchiveAsset
    health_path: str = "/health"
    fallback_health_path: str = "/"
    route_suffix: str = "/v1"
    start_timeout: float = DEFAULT_START_TIMEOUT
    stop_grace: float = 5.0
    memory_bytes: int | None = None
    requires_xvfb: bool = False


def flaresolverr_native_spec(plugin: PluginManifest, plat: str) -> NativeDaemonSpec:
    """Build a ``NativeDaemonSpec`` for the native FlareSolverr service manifest."""
    asset = plugin.archive_for(plat)
    if asset is None:
        raise ArchiveDaemonError(f"{plugin.plugin_id} has no archive build for {plat}")
    return NativeDaemonSpec(
        plugin_id=plugin.plugin_id,
        version=plugin.version,
        platform=plat,
        asset=asset,
        health_path="/health",
        fallback_health_path="/",
        route_suffix="/v1",
        start_timeout=DEFAULT_START_TIMEOUT,
        stop_grace=5.0,
        memory_bytes=plugin.memory_request,
        requires_xvfb=plat.startswith("linux"),
    )


def check_flaresolverr_host_prereqs(
    *,
    which: Callable[[str], str | None] = shutil.which,
    platform_name: str | None = None,
) -> None:
    """Verify host OS prerequisites for running native FlareSolverr."""
    target = sys.platform if platform_name is None else platform_name
    if target.startswith("linux") and not which("Xvfb"):
        raise ArchivePrereqError(
            "Xvfb is required to run FlareSolverr natively on Linux. Install the xvfb package and try again."
        )


def _pick_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_daemon_env(
    host: str,
    port: int,
    scratch_dir: Path,
    *,
    environ: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> dict[str, str]:
    """Construct a clean child environment for FlareSolverr without leaking host secrets."""
    source = os.environ if environ is None else environ
    target = sys.platform if platform_name is None else platform_name
    scratch = str(scratch_dir)
    env: dict[str, str] = {
        "HOST": host,
        "PORT": str(int(port)),
        "HEADLESS": "true",
        # Keep FlareSolverr at warning level so session cookies are never logged at info.
        "LOG_LEVEL": "warning",
        "LOG_HTML": "false",
        "CAPTCHA_SOLVER": "none",
        "HOME": scratch,
        "XDG_CONFIG_HOME": scratch,
        "XDG_DATA_HOME": scratch,
        "XDG_CACHE_HOME": scratch,
        "TMPDIR": scratch,
        "TEMP": scratch,
        "TMP": scratch,
    }
    if target == "win32":
        env["USERPROFILE"] = scratch
        env["LOCALAPPDATA"] = scratch
        env["APPDATA"] = scratch
        for key in _WINDOWS_SYSTEM_ENV:
            val = source.get(key)
            if isinstance(val, str) and val:
                env[key] = val
    for key in _FORWARDED_OPERATOR_ENV:
        val = source.get(key)
        if isinstance(val, str) and val and "\x00" not in val:
            env[key] = val
    return env


class _DoneHandle:
    """Immediate request result handle matching ``WorkerSession.submit``."""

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


def _win_kernel32() -> Any:
    """Return kernel32 with explicit 64-bit pointer/handle ctypes signatures."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    handle_t = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = handle_t
    kernel32.SetInformationJobObject.argtypes = [
        handle_t,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = handle_t
    kernel32.AssignProcessToJobObject.argtypes = [handle_t, handle_t]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [handle_t]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


class _WindowsJobObject:
    """Bind a child process tree to a Windows Job Object with KILL_ON_JOB_CLOSE."""

    def __init__(self, pid: int) -> None:
        self._handle = None
        self._kernel32 = None
        if os.name != "nt":
            return
        kernel32 = _win_kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError("CreateJobObjectW failed")
        try:

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _BASIC_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _EXTENDED_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMIT),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _EXTENDED_LIMIT()
            info.BasicLimitInformation.LimitFlags = (
                0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            if not kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise OSError("SetInformationJobObject failed")
            proc_handle = kernel32.OpenProcess(
                0x1F0FFF, False, int(pid)
            )  # PROCESS_ALL_ACCESS
            if not proc_handle:
                raise OSError("OpenProcess failed")
            try:
                if not kernel32.AssignProcessToJobObject(job, proc_handle):
                    raise OSError("AssignProcessToJobObject failed")
            finally:
                kernel32.CloseHandle(proc_handle)
            self._kernel32 = kernel32
            self._handle = job
        except BaseException:
            kernel32.CloseHandle(job)
            raise

    def close(self) -> None:
        handle = self._handle
        kernel32 = self._kernel32
        self._handle = None
        self._kernel32 = None
        if handle and kernel32 is not None and os.name == "nt":
            kernel32.CloseHandle(handle)


class _NativeProcess:
    """Supervise the native executable with whole-tree cleanup on Linux and Windows."""

    def __init__(
        self,
        entrypoint: Path,
        env: Mapping[str, str],
        scratch_dir: Path,
        *,
        stop_grace: float = 5.0,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._stop_grace = stop_grace
        self._on_log = on_log
        self._job: _WindowsJobObject | None = None
        self._logs: deque[str] = deque(maxlen=50)
        self._log_thread: threading.Thread | None = None
        self._proc: Any

        if landlock.is_supported_platform():
            spec = RuntimeSpec(
                interpreter=str(entrypoint),
                args=(),
                cwd=str(entrypoint.parent),
                env=env,
                policy=SandboxPolicy(read_only=(), read_write=(str(scratch_dir),)),
                limits=Limits(nofile=4096, fsize=None, oom_score_adj=800),
                term_grace=stop_grace,
                seccomp=False,
                require_capabilities=False,
                allow_proxy_env=True,
            )
            self._proc = spawn_worker(
                spec,
                enforce_sandbox=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        elif os.name == "nt":
            self._proc = subprocess.Popen(
                [str(entrypoint)],
                cwd=str(entrypoint.parent),
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            try:
                self._job = _WindowsJobObject(self._proc.pid)
            except Exception as error:
                logger.debug(
                    "Could not bind native process %s to Job Object (%s)",
                    self._proc.pid,
                    type(error).__name__,
                )
        else:
            self._proc = subprocess.Popen(
                [str(entrypoint)],
                cwd=str(entrypoint.parent),
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        if getattr(self._proc, "stdout", None) is not None:
            self._log_thread = threading.Thread(
                target=self._drain_output,
                name=f"archive-log-{entrypoint.name}",
                daemon=True,
            )
            self._log_thread.start()

    @property
    def pid(self) -> int | None:
        return getattr(self._proc, "pid", None)

    @property
    def returncode(self) -> int | None:
        return self._proc.poll()

    def poll(self) -> int | None:
        return self._proc.poll()

    def recent_logs(self) -> tuple[str, ...]:
        return tuple(self._logs)

    def _drain_output(self) -> None:
        stream = getattr(self._proc, "stdout", None)
        if stream is None:
            return
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                text = scrub_text(line.decode("utf-8", errors="replace").rstrip())
                if text:
                    self._logs.append(text[:300])
                    if self._on_log is not None:
                        self._on_log(text)
                    else:
                        logger.debug("native daemon: %s", text[:300])
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def stop(self, grace: float | None = None) -> bool:
        timeout = self._stop_grace if grace is None else max(0.0, grace)
        try:
            if hasattr(self._proc, "stop") and not isinstance(
                self._proc, subprocess.Popen
            ):
                self._proc.stop(timeout)
            else:
                self._stop_plain(timeout)
        finally:
            if self._job is not None:
                self._job.close()
                self._job = None
            if (
                self._log_thread is not None
                and self._log_thread is not threading.current_thread()
            ):
                self._log_thread.join(timeout=1.0)
        return self._proc.poll() is not None

    def _stop_plain(self, grace: float) -> None:
        if self._proc.poll() is not None:
            return
        if os.name == "nt":
            if self._job is not None:
                self._job.close()
                self._job = None
            else:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(self._proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=max(5.0, grace),
                        check=False,
                    )
                except OSError:
                    self._proc.kill()
        else:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
            except OSError:
                self._proc.terminate()
            try:
                self._proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except OSError:
                    self._proc.kill()
        try:
            self._proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass


def _probe_http(
    host: str, port: int, path: str, timeout: float = 2.0
) -> tuple[bool, int | None]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        resp.read(4096)
        return 200 <= resp.status < 300, int(resp.status)
    except (OSError, http.client.HTTPException):
        return False, None
    finally:
        conn.close()


class ArchiveDaemonRuntime:
    """Supervise a verified native ``(archive, daemon)`` binary behind ``WorkerPool``."""

    process = None
    recycle_needed = False
    answers_prove_health = False

    def __init__(
        self,
        spec: NativeDaemonSpec,
        *,
        root_dir: Path,
        environ: Mapping[str, str] | None = None,
        poll_interval: float = 5.0,
        ready_interval: float = 0.25,
        which: Callable[[str], str | None] = shutil.which,
        platform_name: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        on_stderr: Callable[[str], None] | None = None,
    ) -> None:
        self.spec = spec
        self._root_dir = Path(root_dir)
        self._environ = os.environ if environ is None else environ
        self._poll = poll_interval
        self._ready_interval = ready_interval
        self._which = which
        self._platform_name = platform_name
        self._clock = clock
        self._sleep = sleep
        self._on_stderr = on_stderr

        self.exit_code: int | None = None
        self.last_error: str | None = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self._proc: _NativeProcess | None = None
        self._scratch_dir: Path | None = None
        self._port: int | None = None
        self._next_id = 1
        self._started = False
        self._ready = False
        self._healthy = False
        self._closing = False
        self._gone = False
        self._failures = 0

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
    def port(self) -> int | None:
        return self._port

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._closing:
                raise SessionClosed("the archive daemon runtime is closed")
            if self._started:
                raise RuntimeError("archive daemon runtime already started")
            self._started = True
        try:
            if self.spec.requires_xvfb:
                check_flaresolverr_host_prereqs(
                    which=self._which, platform_name=self._platform_name or sys.platform
                )
            entrypoint = archive_store.verify_extracted(
                self._root_dir,
                self.spec.plugin_id,
                self.spec.version,
                self.spec.platform,
                self.spec.asset,
            )
            scratch = (
                archive_store.runtime_dir(self._root_dir, self.spec.plugin_id)
                / f"run-{os.getpid()}"
            )
            scratch.mkdir(parents=True, exist_ok=True)
            self._scratch_dir = scratch

            last_exc: Exception | None = None
            for attempt in range(2):
                port = _pick_loopback_port()
                env = build_daemon_env(
                    "127.0.0.1",
                    port,
                    scratch,
                    environ=self._environ,
                    platform_name=self._platform_name,
                )
                proc = _NativeProcess(
                    entrypoint,
                    env,
                    scratch,
                    stop_grace=self.spec.stop_grace,
                    on_log=self._on_stderr,
                )
                with self._lock:
                    self._proc = proc
                    self._port = port
                try:
                    self._wait_ready(proc, port)
                    last_exc = None
                    break
                except ArchiveDaemonError as error:
                    last_exc = error
                    proc.stop(grace=1.0)
                    with self._lock:
                        self._proc = None
                        self._port = None
                    if (
                        attempt == 0
                        and proc.poll() is not None
                        and not self._stop.is_set()
                    ):
                        # Retry once on a fresh ephemeral loopback port in case the previous port raced.
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
        except BaseException:
            self.close(grace=1.0)
            raise

        with self._lock:
            self._ready = True
            self._healthy = True
        self._monitor = threading.Thread(
            target=self._watch,
            name=f"archive-monitor-{self.spec.plugin_id}",
            daemon=True,
        )
        self._monitor.start()
        return {"host": "127.0.0.1", "port": self._port}

    def _wait_ready(self, proc: _NativeProcess, port: int) -> None:
        deadline = self._clock() + max(1.0, self.spec.start_timeout)
        health_path = self.spec.health_path
        fallback = self.spec.fallback_health_path
        while self._clock() < deadline:
            if self._stop.is_set():
                raise ArchiveDaemonError("start was cancelled")
            code = proc.poll()
            if code is not None:
                self.exit_code = code
                tail = "; ".join(proc.recent_logs())[-200:]
                detail = f": {tail}" if tail else ""
                raise ArchiveDaemonError(
                    f"{self.spec.plugin_id} exited with code {code}{detail}"
                )
            ok, _status = _probe_http("127.0.0.1", port, health_path, timeout=2.0)
            if ok:
                return
            if fallback and fallback != health_path:
                ok_fb, _ = _probe_http("127.0.0.1", port, fallback, timeout=2.0)
                if ok_fb:
                    return
            self._sleep(self._ready_interval)
        raise ArchiveDaemonError(
            f"{self.spec.plugin_id} did not become ready within {self.spec.start_timeout}s"
        )

    def _watch(self) -> None:
        while not self._stop.wait(self._poll):
            with self._lock:
                if self._closing:
                    return
                proc = self._proc
                port = self._port
            if proc is None or port is None:
                return
            code = proc.poll()
            if code is not None:
                with self._lock:
                    self.exit_code = code
                    self._healthy = False
                    self.last_error = f"exited with code {code}"
                return
            ok, _ = _probe_http(
                "127.0.0.1", port, self.spec.health_path, timeout=DEFAULT_HEALTH_TIMEOUT
            )
            if not ok and self.spec.fallback_health_path != self.spec.health_path:
                ok, _ = _probe_http(
                    "127.0.0.1",
                    port,
                    self.spec.fallback_health_path,
                    timeout=DEFAULT_HEALTH_TIMEOUT,
                )
            with self._lock:
                if ok:
                    self._failures = 0
                    self._healthy = True
                    self.last_error = None
                else:
                    self._failures += 1
                    if self._failures >= 3:
                        self._healthy = False
                        self.last_error = "health check failed"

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
            raise ValueError("a managed native daemon takes no per-request secrets")
        if not self.alive or self._closing:
            raise SessionClosed("the archive daemon is not running")
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            port = self._port
        if op == "endpoint":
            if port is None:
                return _DoneHandle(
                    request_id,
                    error=RequestError(
                        "daemon port is unavailable", code=Codes.HOST_CALL_FAILED
                    ),
                )
            return _DoneHandle(
                request_id, RequestResult(result={"host": "127.0.0.1", "port": port})
            )
        if op == "status":
            return _DoneHandle(request_id, RequestResult(result=self.status()))
        return _DoneHandle(
            request_id, error=RequestError("unknown operation", code=Codes.UNKNOWN_OP)
        )

    def request(self, op, params=None, *, timeout=None, **kwargs):
        return self.submit(op, params, timeout=timeout, **kwargs).wait()

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._gone:
                state = "removed"
            elif self._ready and self._healthy:
                state = "running"
            elif self._ready:
                state = "unhealthy"
            else:
                state = "starting"
            return {
                "state": state,
                "host": "127.0.0.1",
                "port": self._port,
                "error": self.last_error,
            }

    def close(self, grace: float | None = None) -> None:
        with self._lock:
            self._closing = True
            proc = self._proc
            scratch = self._scratch_dir
        self._stop.set()
        gone = True
        if proc is not None:
            gone = proc.stop(self.spec.stop_grace if grace is None else grace)
        if not gone:
            # Keep _proc/_scratch_dir intact so WorkerPool retries close(grace=0)
            # instead of falsely seeing an exited process while children are alive.
            with self._lock:
                self._port = None
                self._gone = False
            return
        monitor = self._monitor
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=2.0)
        if scratch is not None and scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
        with self._lock:
            self._proc = None
            self._port = None
            self._scratch_dir = None
            self._gone = True


class LocalFrontLease:
    """One lease on a local loopback authenticating front."""

    __slots__ = ("_front", "token", "lease_id", "_closed", "_guard")

    def __init__(self, front: "LocalFrontRuntime", token: str, lease_id: str) -> None:
        self._front = front
        self.token = token
        self.lease_id = lease_id
        self._closed = False
        self._guard = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._closed or self._front.closed

    def url(self) -> str:
        if self.closed:
            raise ArchiveDaemonError("the lease is closed")
        port = self._front.port
        if port is None:
            raise ArchiveDaemonError("the front is not running")
        return f"http://127.0.0.1:{port}/l/{self.token}{self._front.route_suffix}"

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
        self._front._revoke(self.token)

    def __enter__(self) -> "LocalFrontLease":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<LocalFrontLease {self.lease_id} closed={self.closed}>"

    def __reduce__(self):
        raise TypeError("a lease is not copied or pickled")


class LocalFrontRuntime:
    """In-process loopback authenticating front for ``(archive, daemon)`` services."""

    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        *,
        route_suffix: str = "/v1",
        upstream_timeout: float = 180.0,
    ) -> None:
        self._upstream_host = str(upstream_host)
        self._upstream_port = int(upstream_port)
        self.route_suffix = route_suffix
        self._upstream_timeout = upstream_timeout
        self._lock = threading.Lock()
        self._leases = front_server.LeaseSet()
        self._digests: dict[str, bytes] = {}
        self._server: front_server.FrontServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None
        self._closed = False

    @property
    def upstream(self) -> tuple[str, int]:
        return (self._upstream_host, self._upstream_port)

    @property
    def alive(self) -> bool:
        with self._lock:
            return (
                not self._closed and self._server is not None and self._port is not None
            )

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def port(self) -> int | None:
        with self._lock:
            return self._port

    def start(self) -> int:
        with self._lock:
            if self._closed:
                raise ArchiveDaemonError("the front is closed")
            if self._server is not None and self._port is not None:
                return self._port
            cfg = front_server.FrontConfig(
                admin_sha256="0" * 64,
                upstream_host=self._upstream_host,
                upstream_port=self._upstream_port,
                port=0,
                admin_port=0,
                allow_net=None,
                max_body=front_server.DEFAULT_MAX_BODY,
                max_response=front_server.DEFAULT_MAX_RESPONSE,
                upstream_timeout=self._upstream_timeout,
            )
            server = front_server.FrontServer(
                ("127.0.0.1", 0), cfg, self._leases, role=front_server.ROLE_PROXY
            )
            port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                name=f"local-front-{port}",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            self._port = port
            thread.start()
            return port

    def open_lease(self) -> LocalFrontLease:
        token = secrets.token_urlsafe(32)
        digest = front_server.token_digest(token)
        add_runtime_secret_values([token])
        with self._lock:
            if self._closed or self._server is None:
                remove_runtime_secret_values([token])
                raise ArchiveDaemonError("the front is not running")
            self._digests[token] = digest
            self._leases.replace(self._digests.values())
        return LocalFrontLease(self, token, digest.hex()[:12])

    def _revoke(self, token: str) -> None:
        with self._lock:
            self._digests.pop(token, None)
            self._leases.replace(self._digests.values())
        remove_runtime_secret_values([token])

    def close(self, grace: float = 0.0) -> None:
        with self._lock:
            if self._closed and self._server is None:
                return
            self._closed = True
            tokens = list(self._digests)
            self._digests.clear()
            self._leases.replace(())
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._port = None
        if tokens:
            remove_runtime_secret_values(tokens)
        if server is not None:
            try:
                server.shutdown()
            except OSError:
                pass
            try:
                server.server_close()
            except OSError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, grace))


def archive_worker_definition(
    key: str,
    spec: NativeDaemonSpec,
    *,
    root_dir: Path,
    environ: Mapping[str, str] | None = None,
    idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT,
    poll_interval: float = 5.0,
    which: Callable[[str], str | None] = shutil.which,
    platform_name: str | None = None,
) -> WorkerDefinition:
    """Build the ``WorkerDefinition`` that runs an ``(archive, daemon)`` binary in ``WorkerPool``."""

    def runtime(definition, limits, host_calls, on_event, on_stderr):
        return ArchiveDaemonRuntime(
            spec,
            root_dir=root_dir,
            environ=environ,
            poll_interval=poll_interval,
            which=which,
            platform_name=platform_name,
            on_stderr=on_stderr,
        )

    return WorkerDefinition(
        key=key,
        kind="service",
        runtime=runtime,
        memory_limit_bytes=spec.memory_bytes or 1536 * 1024 * 1024,
        writes_data=False,
        idle_timeout=idle_timeout,
        name=spec.plugin_id,
    )
