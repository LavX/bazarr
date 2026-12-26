# coding=utf-8
"""Declarative ``service_spec`` for ``(oci, daemon)`` service plugins: allowlist, parity, consent, prepare."""

import copy
import threading
from typing import Any, cast

import pytest

from provider_hub import consent, managed_services
from provider_hub.manifest import ManifestValidationError
from provider_hub.plugin_manifest import parse_plugin_manifest
from provider_hub.runtime import front as front_server
from provider_hub.runtime import oci as oci_module
from provider_hub.runtime.docker_api import (
    DockerNotFound,
    check_create_body,
    is_valid_cache_volume_mount,
)
from provider_hub.runtime.oci import (
    MIB,
    HostCheck,
    build_declarative_container_spec,
    container_config,
)
from provider_hub.service_spec import (
    ServiceSpec,
    is_allowed_cache_volume_target,
    parse_service_spec,
)

OWNER = "0123456789abcdef"
IMAGE = "ghcr.io/acme/gpu-runner"
DIGEST = "sha256:" + "a" * 64
ACME = "acme_gpu_runner"

FLARESOLVERR_SPEC = {
    "port": 8191,
    "health_path": "/health",
    "gpu_profile": "none",
    "route_profile": "flaresolverr",
    "env": {"LOG_LEVEL": "warning", "LOG_HTML": "false", "CAPTCHA_SOLVER": "none"},
    "read_only_rootfs": False,
    "tmpfs": {"/tmp": "256m"},
    "memory_mb": 1536,
    "pids_limit": 512,
    "startup_timeout_seconds": 120,
    "idle_timeout_seconds": 600,
}
AI_HARNESS_SPEC = {
    "port": 8195,
    "health_path": "/health",
    "gpu_profile": "none",
    "route_profile": "ai_harness",
    "env": {
        "HARNESS_PORT": "8195",
        "DISABLE_AUTOUPDATER": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    },
    "read_only_rootfs": True,
    "tmpfs": {"/tmp": "512m"},
    "memory_mb": 1536,
    "pids_limit": 256,
    "shm_mb": 64,
    "startup_timeout_seconds": 300,
    "idle_timeout_seconds": 600,
}
CUDA_SPEC = {
    "port": 8000,
    "health_path": "/health",
    "gpu_profile": "cuda",
    "route_profile": "openai_audio",
    "env": {
        "UVICORN_HOST": "0.0.0.0",
        "UVICORN_PORT": "8000",
        "WHISPER__INFERENCE_DEVICE": "cuda",
    },
    "cache_volume": "/home/ubuntu/.cache/huggingface",
    "read_only_rootfs": False,
    "tmpfs": {"/tmp": "1024m"},
    "memory_mb": 8192,
    "pids_limit": 512,
    "startup_timeout_seconds": 3600,
    "idle_timeout_seconds": 600,
}
VULKAN_SPEC = {
    **CUDA_SPEC,
    "gpu_profile": "vulkan",
    "env": {
        "UVICORN_HOST": "0.0.0.0",
        "UVICORN_PORT": "8000",
        "TRANSCRIBE_BACKEND": "vulkan",
    },
    "memory_mb": 6144,
}


def _manifest(plugin_id=ACME, *, service_spec=None, provides=("acme_gpu.v1",)):
    manifest = {
        "schema_version": 2,
        "id": plugin_id,
        "kind": "service",
        "kind_api": "bazarr.service.v1",
        "name": "Acme GPU Runner",
        "version": "1.0.0",
        "min_host_version": "2.8.0",
        "platforms": ["linux-x86_64"],
        "runtime": {
            "artifact": "oci",
            "process": "daemon",
            "image": IMAGE,
            "index_digest": DIGEST,
        },
        "provides": list(provides),
        "requires": [],
        "permissions": ["docker", "network"],
        "endpoints": [],
    }
    if service_spec is not None:
        manifest["service_spec"] = copy.deepcopy(service_spec)
    return manifest


def _acme_spec(**overrides):
    spec = {
        "port": 9100,
        "health_path": "/healthz",
        "gpu_profile": "cuda",
        "route_profile": "openai_audio",
        "env": {"ACME_MODE": "fast"},
        "cache_volume": "/models/acme",
        "tmpfs": {"/tmp": "512m"},
        "memory_mb": 4096,
        "cpus": 2.5,
        "pids_limit": 256,
        "startup_timeout_seconds": 600,
        "idle_timeout_seconds": 900,
        "gpu_help": "Install the NVIDIA Container Toolkit on the Docker host.",
    }
    spec.update(overrides)
    return spec


# --------------------------------------------------------------------------- allowlist


def test_parse_resolves_defaults():
    spec = parse_service_spec({"port": 8080, "route_profile": "ai_harness"})
    assert spec.health_path == "/health"
    assert spec.gpu_profile == "none"
    assert spec.read_only_rootfs is True
    assert spec.tmpfs == (("/tmp", 256),)
    assert spec.memory_mb == 1536
    assert spec.cpus is None
    assert spec.shm_mb == 256
    assert spec.idle_timeout_seconds == 600
    assert (spec.pull_deadline_seconds, spec.pull_idle_timeout_seconds) == (900, 120)
    assert spec.health_start_period_seconds == 20


def test_gpu_profiles_resolve_gpu_defaults():
    cuda = parse_service_spec(
        {"port": 8000, "route_profile": "openai_audio", "gpu_profile": "cuda"}
    )
    vulkan = parse_service_spec(
        {"port": 8000, "route_profile": "openai_audio", "gpu_profile": "vulkan"}
    )
    assert cuda.shm_mb == 512 and vulkan.shm_mb == 256
    for spec in (cuda, vulkan):
        assert spec.pull_deadline_seconds == 3600
        assert spec.pull_idle_timeout_seconds == 300
        assert spec.health_start_period_seconds == 30


@pytest.mark.parametrize(
    "key",
    [
        "PATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "DOCKER_HOST",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "HOME",
        "TMPDIR",
        "NVIDIA_VISIBLE_DEVICES",
        "NVIDIA_DRIVER_CAPABILITIES",
        "AMD_VISIBLE_DEVICES",
        "BAZARR_FRONT_ROUTE_PROFILE",
        "DOCKER_TLS_VERIFY",
        "LD_AUDIT",
    ],
)
def test_rejects_reserved_env_keys(key):
    with pytest.raises(ManifestValidationError, match="reserved"):
        parse_service_spec(_acme_spec(env={key: "x"}))


@pytest.mark.parametrize(
    "env",
    [
        {"lower": "x"},
        {"A": "x"},
        {"1ABC": "x"},
        {"BAD-KEY": "x"},
        {"OK_KEY": "line\nbreak"},
        {"OK_KEY": "nul\x00"},
        {"OK_KEY": "x" * 513},
        {"OK_KEY": 5},
        {f"KEY_{i}": "v" for i in range(33)},
        ["NOT", "A", "MAP"],
    ],
)
def test_rejects_unsafe_env(env):
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(env=env))


@pytest.mark.parametrize(
    "path",
    [
        "/models/../etc",
        "/cache/./x",
        "/etc/passwd",
        "/",
        "relative/models",
        "/home/user",
        "/home",
        "/models//x",
        "/models/x/",
        "/models/a b",
        "/proc/self",
        "/var/run/docker.sock",
        "/models/" + "a" * 130,
        5,
    ],
)
def test_rejects_unsafe_cache_volume(path):
    assert not is_allowed_cache_volume_target(path)
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(cache_volume=path))


@pytest.mark.parametrize(
    "path",
    [
        "/home/ubuntu/.cache/huggingface",
        "/root/.cache/huggingface",
        "/cache",
        "/models",
        "/data/acme",
        "/tmp/cache/x",
        "/var/cache/acme",
    ],
)
def test_accepts_allowed_cache_volume(path):
    assert is_allowed_cache_volume_target(path)
    assert parse_service_spec(_acme_spec(cache_volume=path)).cache_volume == path


@pytest.mark.parametrize(
    "health_path",
    [
        "health",
        "/../admin",
        "/a/../b",
        "/health?x=1",
        "/health#frag",
        "/he alth",
        "/health'+__import__('os')+'",
        '/health"',
        "/" + "a" * 128,
        "//evil",
        None,
    ],
)
def test_rejects_unsafe_health_path(health_path):
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(health_path=health_path))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("gpu_profile", "rocm"),
        ("gpu_profile", "CUDA"),
        ("gpu_profile", None),
        ("route_profile", "raw_tcp"),
        ("route_profile", "whisper_gpu"),
        ("port", 80),
        ("port", 70000),
        ("port", "8000"),
        ("port", True),
        ("memory_mb", 64),
        ("memory_mb", 32768),
        ("cpus", 0.1),
        ("cpus", 17),
        ("cpus", float("nan")),
        ("cpus", True),
        ("pids_limit", 16),
        ("pids_limit", 5000),
        ("shm_mb", 32),
        ("shm_mb", 2048),
        ("startup_timeout_seconds", 4),
        ("startup_timeout_seconds", 3601),
        ("idle_timeout_seconds", 10),
        ("idle_timeout_seconds", 90000),
        ("pull_deadline_seconds", 30),
        ("pull_deadline_seconds", 7200),
        ("pull_idle_timeout_seconds", 10),
        ("pull_idle_timeout_seconds", 900),
        ("health_start_period_seconds", 0),
        ("health_start_period_seconds", 300),
        ("read_only_rootfs", "yes"),
        ("gpu_help", ""),
        ("gpu_help", "x" * 513),
    ],
)
def test_rejects_invalid_values(key, value):
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(**{key: value}))


@pytest.mark.parametrize(
    "tmpfs",
    [
        {"/etc": "64m"},
        {"/tmp/../etc": "64m"},
        {"/tmp": "64"},
        {"/tmp": "0m"},
        {"/tmp": "4096m"},
        {"/tmp": "1g"},
        {"/tmp": 64},
        {"/tmp,ro": "64m"},
        {
            "/tmp": "64m",
            "/run": "64m",
            "/var/tmp": "64m",
            "/var/run": "64m",
            "/tmp/x": "8m",
        },
        ["/tmp"],
    ],
)
def test_rejects_unsafe_tmpfs(tmpfs):
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(tmpfs=tmpfs))


def test_rejects_tmpfs_larger_than_memory_and_shm_larger_than_memory():
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(memory_mb=256, tmpfs={"/tmp": "512m"}))
    with pytest.raises(ManifestValidationError):
        parse_service_spec(_acme_spec(memory_mb=128, shm_mb=256, tmpfs={}))
    with pytest.raises(ManifestValidationError, match="cache_volume"):
        parse_service_spec(
            _acme_spec(cache_volume="/var/cache", tmpfs={"/var/cache": "64m"})
        )


@pytest.mark.parametrize(
    "extra",
    [
        {"devices": ["/dev/sda"]},
        {"privileged": True},
        {"cap_add": ["SYS_ADMIN"]},
        {"binds": ["/:/host"]},
        {"network_mode": "host"},
        {"healthcheck": ["CMD", "sh", "-c", "id"]},
        {"docker_args": ["--privileged"]},
        {"runtime": "nvidia"},
        {"user": "root"},
    ],
)
def test_rejects_unknown_keys(extra):
    with pytest.raises(ManifestValidationError, match="does not allow"):
        parse_service_spec({**_acme_spec(), **extra})


def test_requires_port_and_route_profile():
    spec = _acme_spec()
    for key in ("port", "route_profile"):
        broken = dict(spec)
        broken.pop(key)
        with pytest.raises(ManifestValidationError, match="required"):
            parse_service_spec(broken)


def test_manifest_hook_parses_and_restricts_service_spec():
    plugin = parse_plugin_manifest(_manifest(service_spec=_acme_spec()))
    assert isinstance(plugin.service_spec, ServiceSpec)
    assert plugin.service_spec.cpus == 2.5
    assert parse_plugin_manifest(_manifest()).service_spec is None

    with pytest.raises(ManifestValidationError, match="service_spec"):
        parse_plugin_manifest(_manifest(service_spec=_acme_spec(gpu_profile="tpu")))

    worker = _manifest(service_spec=_acme_spec())
    worker["runtime"] = {"artifact": "python", "process": "worker"}
    worker["permissions"] = ["network"]
    with pytest.raises(ManifestValidationError, match="only allowed"):
        parse_plugin_manifest(worker)

    not_service = _manifest(service_spec=_acme_spec())
    not_service["kind"] = "transcriber"
    not_service["kind_api"] = "bazarr.transcriber.v1"
    with pytest.raises(ManifestValidationError, match="only allowed"):
        parse_plugin_manifest(not_service)


# --------------------------------------------------------------------------- parity with the legacy specs


@pytest.mark.parametrize(
    ("raw", "legacy"),
    [
        (FLARESOLVERR_SPEC, oci_module.flaresolverr_spec),
        (AI_HARNESS_SPEC, oci_module.ai_harness_spec),
        (CUDA_SPEC, oci_module.whisper_gpu_cuda_spec),
        (VULKAN_SPEC, oci_module.whisper_gpu_vulkan_spec),
    ],
)
def test_declarative_spec_matches_legacy_builtin(raw, legacy):
    declared = build_declarative_container_spec("svc_under_test", IMAGE, DIGEST, raw)
    builtin = legacy("svc_under_test", IMAGE, DIGEST)
    assert declared == builtin
    assert container_config(declared, owner_id=OWNER) == container_config(
        builtin, owner_id=OWNER
    )


def test_flaresolverr_route_forces_warning_log_level():
    raw = dict(FLARESOLVERR_SPEC, env={"LOG_LEVEL": "info", "LOG_HTML": "true"})
    spec = build_declarative_container_spec("any_browser", IMAGE, DIGEST, raw)
    assert spec.env["LOG_LEVEL"] == "warning"
    other = build_declarative_container_spec(
        "any_api", IMAGE, DIGEST, dict(AI_HARNESS_SPEC, env={"LOG_LEVEL": "info"})
    )
    assert other.env["LOG_LEVEL"] == "info"


def test_ai_harness_route_defaults_harness_host_for_managed_bridge():
    spec = build_declarative_container_spec(
        "any_harness", IMAGE, DIGEST, AI_HARNESS_SPEC
    )
    assert spec.env["HARNESS_HOST"] == "0.0.0.0"

    explicit = build_declarative_container_spec(
        "any_harness",
        IMAGE,
        DIGEST,
        dict(
            AI_HARNESS_SPEC,
            env={**AI_HARNESS_SPEC["env"], "HARNESS_HOST": "127.0.0.1"},
        ),
    )
    assert explicit.env["HARNESS_HOST"] == "127.0.0.1"


def test_gpu_profile_alone_decides_devices():
    none = build_declarative_container_spec(
        ACME, IMAGE, DIGEST, _acme_spec(gpu_profile="none")
    )
    cuda = build_declarative_container_spec(
        ACME, IMAGE, DIGEST, _acme_spec(gpu_profile="cuda")
    )
    vulkan = build_declarative_container_spec(
        ACME, IMAGE, DIGEST, _acme_spec(gpu_profile="vulkan")
    )
    assert (none.nvidia_gpu, none.devices) == (False, ())
    assert (cuda.nvidia_gpu, cuda.devices) == (True, ())
    assert (vulkan.nvidia_gpu, vulkan.devices) == (False, ("/dev/dri",))
    body = container_config(none, owner_id=OWNER)
    assert "DeviceRequests" not in body["HostConfig"]
    assert "Devices" not in body["HostConfig"]
    assert "GroupAdd" not in body["HostConfig"]
    cuda_body = container_config(cuda, owner_id=OWNER)
    assert cuda_body["HostConfig"]["DeviceRequests"] == [
        {"Driver": "nvidia", "Count": -1, "Capabilities": [["gpu"]]}
    ]


def test_declarative_spec_cpus_cache_and_health_probe():
    spec = build_declarative_container_spec(ACME, IMAGE, DIGEST, _acme_spec())
    assert spec.nano_cpus == 2_500_000_000
    assert spec.memory_bytes == 4096 * MIB
    assert spec.start_timeout == 600.0
    assert spec.cache_volume_target == "/models/acme"
    assert spec.health is not None
    assert spec.health.test[:2] == ("python3", "-c")
    assert "http://127.0.0.1:9100/healthz" in spec.health.test[2]
    body = container_config(spec, owner_id=OWNER)
    host = body["HostConfig"]
    assert host["NanoCpus"] == 2_500_000_000
    assert [m["Target"] for m in host["Mounts"]] == ["/models/acme"]
    assert is_valid_cache_volume_mount(host["Mounts"][0])
    check_create_body(body)
    unset = build_declarative_container_spec(ACME, IMAGE, DIGEST, _acme_spec(cpus=None))
    assert "NanoCpus" not in container_config(unset, owner_id=OWNER)["HostConfig"]


def test_audit_verifies_nano_cpus_match():
    spec = build_declarative_container_spec(
        ACME, IMAGE, DIGEST, _acme_spec(gpu_profile="none", cache_volume=None, cpus=2.0)
    )
    net = oci_module.network_name(OWNER, ACME)
    body = container_config(spec, owner_id=OWNER, network=net, network_id="net1")
    info = {
        "Image": "img1",
        "Config": {"Labels": body["Labels"]},
        "HostConfig": {**body["HostConfig"], "NanoCpus": 2_000_000_000},
        "NetworkSettings": {"Networks": {net: {"NetworkID": "net1"}}},
        "Mounts": [],
    }
    assert oci_module._audit(info, spec, OWNER, net, "net1", "img1", None) is None

    mismatch = copy.deepcopy(info)
    mismatch["HostConfig"]["NanoCpus"] = 4_000_000_000
    assert (
        oci_module._audit(mismatch, spec, OWNER, net, "net1", "img1", None)
        == "its CPU cap differs"
    )
    missing = copy.deepcopy(info)
    missing["HostConfig"].pop("NanoCpus")
    assert (
        oci_module._audit(missing, spec, OWNER, net, "net1", "img1", None)
        == "its CPU cap differs"
    )


def test_declarative_builder_revalidates_raw_mappings():
    with pytest.raises(ManifestValidationError):
        build_declarative_container_spec(
            ACME, IMAGE, DIGEST, {**_acme_spec(), "devices": ["/dev/mem"]}
        )


# --------------------------------------------------------------------------- managed services, zero plugin ids


def test_brand_new_service_builds_routes_and_consents_from_manifest_alone():
    plugin = parse_plugin_manifest(_manifest(service_spec=_acme_spec()))
    spec = managed_services.build_service_spec(plugin)
    assert spec.plugin_id == ACME
    assert spec.port == 9100 and spec.nvidia_gpu is True
    assert managed_services.route_profile_for(plugin) == "openai_audio"
    assert managed_services.gpu_profile_for(plugin) == "cuda"
    assert managed_services.front_route_settings("openai_audio") == (
        front_server.ROUTE_PROFILE_WHISPER_GPU,
        512 * 1024 * 1024,
        3600.0,
    )
    assert consent._hardware_access(plugin) == ["NVIDIA GPU (CUDA)"]

    vulkan = parse_plugin_manifest(
        _manifest(service_spec=_acme_spec(gpu_profile="vulkan"))
    )
    assert consent._hardware_access(vulkan) == ["AMD or Intel GPU (/dev/dri Vulkan)"]
    plain = parse_plugin_manifest(
        _manifest(
            service_spec=_acme_spec(gpu_profile="none"),
            provides=("whisper_gpu_cuda.v1",),
        )
    )
    # A declared gpu_profile wins over any legacy capability name.
    assert consent._hardware_access(plain) == []
    assert managed_services.build_service_spec(plain).nvidia_gpu is False


def test_legacy_manifest_without_service_spec_keeps_builtin_fallback():
    legacy = parse_plugin_manifest(
        _manifest(
            "whisper_gpu_cuda", provides=("whisper_gpu.v1", "whisper_gpu_cuda.v1")
        )
    )
    assert legacy.service_spec is None
    assert managed_services.build_service_spec(
        legacy
    ) == oci_module.whisper_gpu_cuda_spec("whisper_gpu_cuda", IMAGE, DIGEST)
    assert managed_services.route_profile_for(legacy) == "openai_audio"
    assert consent._hardware_access(legacy) == ["NVIDIA GPU (CUDA)"]
    unknown = parse_plugin_manifest(_manifest("acme_unknown"))
    with pytest.raises(ValueError, match="unsupported"):
        managed_services.build_service_spec(unknown)


def test_managed_oci_service_uses_declared_route_profile(monkeypatch):
    registered = []

    class _Pool:
        def register(self, definition):
            registered.append(definition)

    svc = managed_services.ManagedOciService(
        ACME,
        frozenset({"acme_gpu.v1"}),
        build_declarative_container_spec(
            ACME, IMAGE, DIGEST, _acme_spec(route_profile="ai_harness")
        ),
        owner_id=OWNER,
        client_factory=lambda: None,  # type: ignore[arg-type]
        pool=_Pool(),  # type: ignore[arg-type]
        route_profile="ai_harness",
    )
    assert registered
    assert svc.route_profile == "ai_harness"
    with pytest.raises(ValueError):
        managed_services.ManagedOciService(
            ACME,
            frozenset(),
            build_declarative_container_spec(ACME, IMAGE, DIGEST, _acme_spec()),
            owner_id=OWNER,
            client_factory=lambda: None,  # type: ignore[arg-type]
            pool=_Pool(),  # type: ignore[arg-type]
            route_profile="raw_tcp",
        )


class _FakeClient:
    def __init__(self, *, present=False, pull_error=None):
        self.present = present
        self.pull_error = pull_error
        self.pulls = []

    def ping(self):
        return True

    def inspect_image(self, reference):
        if not self.present:
            raise DockerNotFound("no such image", status=404)
        return {"RepoDigests": [reference]}

    def pull_image(self, image, digest, *, deadline, idle_timeout, cancel, on_progress):
        self.pulls.append((image, digest, deadline, idle_timeout))
        if self.pull_error is not None:
            raise self.pull_error
        on_progress(
            {
                "id": "l1",
                "status": "Downloading",
                "progressDetail": {"current": 5, "total": 10},
            }
        )
        on_progress({"id": "l1", "status": "Pull complete"})
        self.present = True


class _FakeLease:
    def __init__(self, log):
        self.log = log

    def url(self):
        self.log.append("url")
        return "http://front.invalid/"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("closed")


class _FakeService:
    def __init__(self):
        self.log = []

    def ready(self):
        return True

    def open_lease(self):
        self.log.append("open")
        return _FakeLease(self.log)

    def stop(self):
        self.log.append("stop")


def _installations(spec=None, **row_overrides):
    row = {
        "provider_id": ACME,
        "kind": "service",
        "state": "active",
        "active_version": "1.0.0",
        "enabled": True,
        "manifest": _manifest(service_spec=spec or _acme_spec()),
    }
    row.update(row_overrides)
    return {ACME: row}


@pytest.fixture
def prepare_env(monkeypatch):
    monkeypatch.setattr(
        oci_module,
        "offer_status",
        lambda **_kw: HostCheck(True, None, container_id="ab" * 32),
    )
    fake = _FakeService()
    with managed_services._LOCK:
        managed_services._SERVICES[ACME] = fake  # type: ignore[assignment]
    yield fake
    managed_services.invalidate_managed_service_prepare(ACME, cancel=True)
    with managed_services._LOCK:
        managed_services._SERVICES.pop(ACME, None)


def _factory(client: "_FakeClient") -> Any:
    return cast(Any, lambda: client)


def _join_prepare(service_id):
    thread = managed_services._PREPARE_THREADS.get(service_id)
    if isinstance(thread, threading.Thread):
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_generic_prepare_pulls_and_starts_brand_new_service(prepare_env):
    installations = _installations()
    client = _FakeClient(present=False)
    before = managed_services.get_managed_service_status(
        ACME, installations=installations, client_factory=_factory(client)
    )
    assert before["installed"] and before["active"] and before["enabled"]
    assert before["image_present"] is False
    assert before["prepare"]["phase"] == "idle"
    assert before["gpu_profile"] == "cuda"
    assert before["route_profile"] == "openai_audio"
    assert before["gpu_help"].startswith("Install the NVIDIA")
    assert before["capabilities"] == ["acme_gpu.v1"]
    assert before["managed_containers_available"] is True

    started = managed_services.prepare_managed_service(
        ACME, installations=installations, client_factory=_factory(client)
    )
    assert started["prepare"]["phase"] in ("pulling", "starting", "ready")
    _join_prepare(ACME)

    assert client.pulls == [(IMAGE, DIGEST, 3600.0, 300.0)]
    assert prepare_env.log == ["open", "url", "closed"]
    after = managed_services.get_managed_service_status(
        ACME, installations=installations, client_factory=_factory(client)
    )
    assert after["prepare"]["phase"] == "ready"
    assert after["prepare"]["percent"] == 100
    assert after["image_present"] is True
    assert after["ready"] is True


def test_generic_prepare_reports_friendly_gpu_error_with_manifest_help(prepare_env):
    installations = _installations()
    client = _FakeClient(
        pull_error=RuntimeError(
            'could not select device driver "nvidia" with capabilities'
        )
    )
    managed_services.prepare_managed_service(
        ACME, installations=installations, client_factory=_factory(client)
    )
    _join_prepare(ACME)
    status = managed_services.get_managed_service_status(
        ACME, include_image_inspect=False, installations=installations
    )
    assert status["prepare"]["phase"] == "error"
    assert "NVIDIA Container Toolkit" in status["prepare"]["error"]
    assert status["prepare"]["error"].endswith(
        "Install the NVIDIA Container Toolkit on the Docker host."
    )
    managed_services.invalidate_managed_service_prepare(ACME)
    cleared = managed_services.get_managed_service_status(
        ACME, include_image_inspect=False, installations=installations
    )
    assert cleared["prepare"]["phase"] == "idle"


def test_mark_ready_and_inactive_rows_drop_prepare_state(prepare_env):
    installations = _installations()
    managed_services.mark_managed_service_ready(ACME)
    ready = managed_services.get_managed_service_status(
        ACME, include_image_inspect=False, installations=installations
    )
    assert ready["prepare"]["phase"] == "ready"
    disabled = _installations(enabled=False)
    off = managed_services.get_managed_service_status(
        ACME, include_image_inspect=False, installations=disabled
    )
    assert off["enabled"] is False and off["ready"] is False
    assert off["prepare"]["phase"] == "idle"


def test_prepare_refuses_unknown_inactive_and_unavailable(prepare_env, monkeypatch):
    with pytest.raises(managed_services.ManagedServiceError) as unknown:
        managed_services.prepare_managed_service("nope_service", installations={})
    assert (unknown.value.code, unknown.value.status_code) == ("invalid_config", 400)

    with pytest.raises(managed_services.ManagedServiceError) as inactive:
        managed_services.prepare_managed_service(
            ACME, installations=_installations(state="staged")
        )
    assert inactive.value.status_code == 503

    monkeypatch.setattr(
        oci_module,
        "offer_status",
        lambda **_kw: HostCheck(False, "no Docker socket is configured"),
    )
    with pytest.raises(managed_services.ManagedServiceError, match="no Docker socket"):
        managed_services.prepare_managed_service(ACME, installations=_installations())


def test_list_services_for_capability_is_manifest_driven(prepare_env):
    installations = {
        **_installations(),
        "other_service": {
            "state": "active",
            "active_version": "1.0.0",
            "manifest": _manifest(
                "other_service",
                service_spec=_acme_spec(gpu_profile="none"),
                provides=("other.v1",),
            ),
        },
        "gone_service": {
            "state": "removed",
            "manifest": _manifest("gone_service", service_spec=_acme_spec()),
        },
    }
    listed = managed_services.list_managed_services_for_capability(
        "acme_gpu.v1", installations=installations
    )
    assert listed["capability"] == "acme_gpu.v1"
    assert listed["managed_containers_available"] is True
    assert [row["id"] for row in listed["services"]] == [ACME]
    row = listed["services"][0]
    assert row["name"] == "Acme GPU Runner"
    assert set(row["prepare"]) >= {
        "service_id",
        "phase",
        "image_present",
        "downloaded_bytes",
        "total_bytes",
        "percent",
        "layers_done",
        "layers_total",
        "message",
        "error",
        "updated_at",
    }


def test_status_and_prepare_forward_client_factory_to_offer_status(monkeypatch):
    seen: list[object] = []

    def fake_offer_status(**kwargs):
        factory = kwargs.get("client_factory")
        seen.append(factory(None) if callable(factory) else None)
        return HostCheck(True, None, container_id="ab" * 32)

    monkeypatch.setattr(oci_module, "offer_status", fake_offer_status)
    fake_svc = _FakeService()
    with managed_services._LOCK:
        managed_services._SERVICES[ACME] = fake_svc  # type: ignore[assignment]
    try:
        client = _FakeClient(present=True)
        installations = _installations()
        managed_services.get_managed_service_status(
            ACME,
            include_image_inspect=False,
            installations=installations,
            client_factory=_factory(client),
        )
        managed_services.list_managed_services_for_capability(
            "acme_gpu.v1",
            include_image_inspect=False,
            installations=installations,
            client_factory=_factory(client),
        )
        managed_services.prepare_managed_service(
            ACME,
            installations=installations,
            client_factory=_factory(client),
        )
        _join_prepare(ACME)
        assert len(seen) >= 3
        assert all(item is client for item in seen)
    finally:
        managed_services.invalidate_managed_service_prepare(ACME, cancel=True)
        with managed_services._LOCK:
            managed_services._SERVICES.pop(ACME, None)


def test_low_memory_clamps_default_tmpfs_and_shm():
    minimal = {"port": 8080, "route_profile": "flaresolverr", "memory_mb": 128}
    parsed = parse_service_spec(minimal)
    assert parsed.tmpfs == (("/tmp", 128),)
    assert parsed.shm_mb == 128
    spec = build_declarative_container_spec(ACME, IMAGE, DIGEST, minimal)
    assert spec.memory_bytes == 128 * MIB
    assert spec.tmpfs == (("/tmp", 128 * MIB),)
    assert spec.shm_bytes == 128 * MIB
    check_create_body(container_config(spec, owner_id=OWNER))

    explicit_shm = {
        "port": 8080,
        "route_profile": "flaresolverr",
        "memory_mb": 128,
        "shm_mb": 64,
    }
    spec2 = build_declarative_container_spec(ACME, IMAGE, DIGEST, explicit_shm)
    assert spec2.tmpfs == (("/tmp", 128 * MIB),)
    assert spec2.shm_bytes == 64 * MIB


def test_core_modules_have_no_reference_to_the_synthetic_plugin():
    import inspect

    from provider_hub import service_spec

    for module in (managed_services, consent, oci_module, service_spec):
        assert ACME not in inspect.getsource(module)
