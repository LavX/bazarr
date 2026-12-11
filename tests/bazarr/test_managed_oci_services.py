# coding=utf-8
"""Managed OCI service runtime wiring (H3): boot sweep, on-demand leases, idle shutdown, and uninstall."""

import http.client
import math
import os
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import pytest

from provider_hub import capabilities, endpoints, leases, managed_services, state
from provider_hub.kinds import SERVICE, get_kind
from provider_hub.runtime import front as front_server
from provider_hub.runtime import oci as oci_module
from provider_hub.runtime.front_runtime import (
    FRONT_ADMIN_PORT,
    front_container_name,
    front_network_name,
)
from provider_hub.runtime.oci import (
    MANAGED_LABEL,
    OWNER_LABEL,
    PLUGIN_LABEL,
    HostCheck,
    container_name,
    network_name,
)
from provider_hub.runtime.pool import PoolLimits, WorkerPool
from provider_hub.runtime.testing.fake_docker import (
    FakeDocker,
    digest_of,
    forbid_real_sockets,
)

OWNER = "0123456789abcdef"
PLUGIN = "flaresolverr"
REPO = "ghcr.io/flaresolverr/flaresolverr"
DIGEST = digest_of("flaresolverr-index")
SELF_ID = "ab" * 32
SELF_IMAGE = digest_of("bazarr-image")
FRONT_NAME = front_container_name(OWNER, PLUGIN)
NET_A = front_network_name(OWNER, PLUGIN)
NET_B = network_name(OWNER, PLUGIN)


def _oci_manifest(*, plugin_id=PLUGIN, provides=("flaresolverr.v1",)):
    return {
        "schema_version": 2,
        "id": plugin_id,
        "kind": "service",
        "kind_api": "bazarr.service.v1",
        "name": "FlareSolverr",
        "version": "3.5.2",
        "min_host_version": "2.8.0",
        "platforms": ["linux-x86_64"],
        "runtime": {
            "artifact": "oci",
            "process": "daemon",
            "image": REPO,
            "index_digest": DIGEST,
        },
        "provides": list(provides),
        "requires": [],
        "permissions": ["docker", "network"],
        "endpoints": [],
        "dependencies": {"requirements": []},
        "files": {"README.md": "a" * 64},
        "bundle_sha256": "b" * 64,
        "source": {
            "type": "github",
            "repo": "LavX/bazarr-provider-catalog",
            "ref": "main",
            "commit": "0" * 40,
            "path": f"plugins/{plugin_id}",
            "trusted": True,
        },
    }


def _host_ok(_client=None):
    return HostCheck(
        True,
        None,
        container_id=SELF_ID,
        image_id=SELF_IMAGE,
        networks=("bridge",),
        api_version="1.44",
    )


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    forbid_real_sockets(monkeypatch)
    oci_module.reset_offer_cache()
    monkeypatch.delenv(endpoints.FLARESOLVERR_ENV, raising=False)
    monkeypatch.setenv("BAZARR_MANAGED_CONTAINERS", "true")
    monkeypatch.setattr(state, "provider_hub_dir", lambda: tmp_path)
    monkeypatch.setattr(managed_services, "provider_hub_dir", lambda: tmp_path)
    yield
    managed_services.stop_all_managed_services()
    for lease in leases._LEDGER.select():
        lease.close()
    with leases._MANAGED_LOCK:
        leases._MANAGED.clear()
    oci_module.reset_offer_cache()


@pytest.fixture
def fake_docker(monkeypatch):
    with FakeDocker() as fake:
        fake.add_registry_image(REPO, DIGEST)
        fake.add_self(SELF_ID, networks=("bridge",))
        fake.add_image_by_id(SELF_IMAGE)

        # Serve a lightweight loopback front admin/proxy bound from the created front container env.
        state_box = {
            "server": None,
            "admin": None,
            "admin_port": None,
            "proxy_port": None,
            "cid": None,
        }

        def stop_servers():
            for key in ("server", "admin"):
                srv = state_box.get(key)
                if srv is not None:
                    srv.shutdown()
                    srv.server_close()
                    state_box[key] = None

        def ensure_servers():
            rec = fake.container_named(FRONT_NAME)
            assert rec is not None
            if rec["Id"] == state_box["cid"] and state_box["admin"] is not None:
                return
            stop_servers()
            env = dict(item.split("=", 1) for item in rec["Config"]["Env"])
            env[front_server.ENV_PORT] = "0"
            env[front_server.ENV_ADMIN_PORT] = "0"
            env.pop(front_server.ENV_ALLOW_NET, None)
            cfg = front_server.FrontConfig.from_env(env)
            proxy = front_server.FrontServer(
                ("127.0.0.1", 0), cfg, role=front_server.ROLE_PROXY
            )
            admin = front_server.FrontServer(
                ("127.0.0.1", 0), cfg, proxy.leases, role=front_server.ROLE_ADMIN
            )
            state_box.update(
                server=proxy,
                admin=admin,
                proxy_port=proxy.server_address[1],
                admin_port=admin.server_address[1],
                cid=rec["Id"],
            )
            for srv in (proxy, admin):
                threading.Thread(
                    target=srv.serve_forever,
                    kwargs={"poll_interval": 0.05},
                    daemon=True,
                ).start()

        def connect(host, port, timeout):
            assert port == FRONT_ADMIN_PORT
            ensure_servers()
            return http.client.HTTPConnection(
                "127.0.0.1", state_box["admin_port"], timeout=timeout
            )

        orig_front = managed_services.FrontRuntime

        def patched_front(*args, **kwargs):
            kwargs.setdefault("connect", connect)
            kwargs.setdefault("poll_interval", 0.05)
            kwargs.setdefault("ready_interval", 0.01)
            return orig_front(*args, **kwargs)

        monkeypatch.setattr(managed_services, "FrontRuntime", patched_front)
        fake._front_state = state_box
        try:
            yield fake
        finally:
            stop_servers()


def test_start_managed_services_skips_when_disabled(monkeypatch, tmp_path):
    monkeypatch.delenv("BAZARR_MANAGED_CONTAINERS", raising=False)
    monkeypatch.setattr(state, "load_state", lambda: {"installations": {}})
    assert managed_services.start_managed_services(environ={}) == []


def test_boot_cleans_orphans_and_registers_active_service(
    monkeypatch, fake_docker, tmp_path
):
    client = fake_docker.client()
    client.pull_image(REPO, DIGEST)
    orphan_net = client.create_network(
        NET_B,
        labels={MANAGED_LABEL: "true", OWNER_LABEL: OWNER, PLUGIN_LABEL: PLUGIN},
    )
    orphan_cid, _ = client.create_container(
        container_name(OWNER, PLUGIN),
        oci_module.container_config(
            oci_module.flaresolverr_spec(PLUGIN, REPO, DIGEST),
            owner_id=OWNER,
            network=NET_B,
            network_id=orphan_net,
        ),
    )
    assert orphan_cid in fake_docker.containers
    assert orphan_net in fake_docker.networks

    # Save owner_id matching OWNER.
    (tmp_path / "oci_owner_id").write_text(OWNER + "\n", encoding="ascii")

    manifest = _oci_manifest()
    row = {
        "provider_id": PLUGIN,
        "kind": "service",
        "state": "active",
        "active_version": "3.5.2",
        "enabled": True,
        "trusted": True,
        "manifest": manifest,
    }
    monkeypatch.setattr(
        managed_services, "load_state", lambda: {"installations": {PLUGIN: row}}
    )
    monkeypatch.setattr(oci_module, "offer_status", lambda **_kw: _host_ok())

    pool = WorkerPool(PoolLimits(), config_dir=tmp_path)
    try:
        started = managed_services.start_managed_services(
            client_factory=fake_docker.client,
            pool=pool,
            host_check=_host_ok,
        )
        assert started == [PLUGIN]
        # Orphan container and network were swept before registration.
        assert orphan_cid not in fake_docker.containers
        assert orphan_net not in fake_docker.networks
        assert leases.has_managed("flaresolverr.v1") is True
    finally:
        managed_services.stop_all_managed_services()
        pool.close()


def test_on_demand_lease_starts_daemon_and_front_revokes_and_idle_stops(
    monkeypatch, fake_docker, tmp_path
):
    (tmp_path / "oci_owner_id").write_text(OWNER + "\n", encoding="ascii")
    manifest = _oci_manifest()
    consumer = {
        "provider_id": "alpha",
        "trusted": True,
        "manifest": {"id": "alpha", "requires": ["flaresolverr.v1"]},
    }
    service_row = {
        "provider_id": PLUGIN,
        "kind": "service",
        "state": "active",
        "active_version": "3.5.2",
        "enabled": True,
        "trusted": True,
        "manifest": manifest,
    }
    monkeypatch.setattr(
        state,
        "load_state",
        lambda: {"installations": {"alpha": consumer, PLUGIN: service_row}},
    )
    monkeypatch.setattr(oci_module, "offer_status", lambda **_kw: _host_ok())

    pool = WorkerPool(PoolLimits(), config_dir=tmp_path)
    assert managed_services.register_active_service(
        PLUGIN,
        manifest,
        owner_id=OWNER,
        client_factory=fake_docker.client,
        pool=pool,
        host_check=_host_ok,
        idle_timeout=0.12,
    )

    # No container running yet before first lease.
    assert fake_docker.container_named(container_name(OWNER, PLUGIN)) is None
    assert fake_docker.container_named(FRONT_NAME) is None

    # First lease brings up daemon + front on demand and resolves via capabilities.
    lease = capabilities.open_lease(
        "flaresolverr.v1", consumer, settings={}, owner="alpha#1"
    )
    assert lease is not None and not lease.external
    url = lease.url()
    assert f"/l/{lease._front.token}/v1" in url
    assert fake_docker.container_named(container_name(OWNER, PLUGIN)) is not None
    assert fake_docker.container_named(FRONT_NAME) is not None

    # Front accepts active lease token and rejects unknown token cleanly (upstream 502 confirms auth passed).
    parsed = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(
        "127.0.0.1", fake_docker._front_state["proxy_port"], timeout=5
    )
    try:
        conn.request(
            "POST",
            parsed.path,
            b'{"cmd":"request.get"}',
            {"Content-Type": "application/json", "Content-Length": "21"},
        )
        resp = conn.getresponse()
        resp.read()
        assert (
            resp.status == 502
        )  # passed front token verification; no live daemon on FakeDocker alias

        conn.request(
            "POST",
            "/l/bad-token/v1",
            b'{"cmd":"request.get"}',
            {"Content-Type": "application/json", "Content-Length": "21"},
        )
        bad = conn.getresponse()
        bad.read()
        assert bad.status == 401
    finally:
        conn.close()

    # Closing lease revokes token immediately, then triggers idle stop of front + daemon.
    lease.close()
    conn = http.client.HTTPConnection(
        "127.0.0.1", fake_docker._front_state["proxy_port"], timeout=5
    )
    try:
        conn.request(
            "POST",
            parsed.path,
            b'{"cmd":"request.get"}',
            {"Content-Type": "application/json", "Content-Length": "21"},
        )
        revoked = conn.getresponse()
        revoked.read()
        assert revoked.status in (
            401,
        )  # before idle timer fires, front rejects revoked token
    except OSError:
        pass
    finally:
        conn.close()

    assert _wait_for(
        lambda: (
            fake_docker.container_named(FRONT_NAME) is None
            and fake_docker.container_named(container_name(OWNER, PLUGIN)) is None
        ),
        timeout=5.0,
    )

    # Next lease restarts both transparently!
    lease2 = capabilities.open_lease(
        "flaresolverr.v1", consumer, settings={}, owner="alpha#2"
    )
    assert lease2 is not None
    assert fake_docker.container_named(container_name(OWNER, PLUGIN)) is not None
    assert fake_docker.container_named(FRONT_NAME) is not None

    # External URL still overrides managed service whenever configured.
    ext = capabilities.open_lease(
        "flaresolverr.v1",
        consumer,
        settings={
            "endpoints": {endpoints.FLARESOLVERR_SETTING_KEY: "http://external:8191"}
        },
        owner="alpha#3",
    )
    assert ext is not None and ext.external is True
    ext.close()

    # Uninstall hook removes containers AND networks A & B cleanly.
    report = managed_services.remove_managed_service(
        PLUGIN, client_factory=fake_docker.client
    )
    assert report is not None and not report.errors
    assert fake_docker.container_named(container_name(OWNER, PLUGIN)) is None
    assert fake_docker.container_named(FRONT_NAME) is None
    net_names = {net.get("Name") for net in fake_docker.client().list_networks()}
    assert NET_A not in net_names and NET_B not in net_names
    assert leases.has_managed("flaresolverr.v1") is False


def test_service_kind_smoke_test_and_hooks(monkeypatch, tmp_path):
    kind = get_kind(SERVICE)
    bad = _oci_manifest(plugin_id="unknown_service", provides=("other.v1",))
    validated_bad = kind.validate_manifest(bad, True)
    with pytest.raises(ValueError, match="unsupported managed OCI service"):
        kind.smoke_test(validated_bad, tmp_path, None)

    good = _oci_manifest()
    validated_good = kind.validate_manifest(good, True)
    kind.smoke_test(validated_good, tmp_path, None)

    monkeypatch.setattr(
        oci_module, "offer_status", lambda **_kw: HostCheck(False, "off")
    )
    assert kind.on_activated(PLUGIN, None, good) is None
    assert kind.after_removed(PLUGIN, keep_data=False) is True


def test_default_docker_client_factory_reads_docker_host(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker-proxy:2375")
    client = managed_services._docker_client_factory()()
    assert client.endpoint.describe() == "tcp://docker-proxy:2375"

    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    with pytest.raises(oci_module.OciUnavailable):
        managed_services._docker_client_factory({})()


def test_reregister_and_ready_and_idle_timeout_and_concurrent_cold_start(
    monkeypatch, fake_docker, tmp_path
):
    (tmp_path / "oci_owner_id").write_text(OWNER + "\n", encoding="ascii")
    manifest = _oci_manifest()
    pool = WorkerPool(PoolLimits(), config_dir=tmp_path)
    monkeypatch.setattr(oci_module, "offer_status", lambda **_kw: _host_ok())

    try:
        assert managed_services.register_active_service(
            PLUGIN,
            manifest,
            client_factory=fake_docker.client,
            pool=pool,
            host_check=_host_ok,
        )
        # Re-registering the same active service must detach/stop previous cleanly without ValueError.
        assert managed_services.register_active_service(
            PLUGIN,
            manifest,
            client_factory=fake_docker.client,
            pool=pool,
            host_check=_host_ok,
        )

        svc = managed_services._SERVICES[PLUGIN]
        # Daemon worker definition must use math.inf so WorkerPool never kills it before ManagedOciService.
        with pool._cond:
            entry = pool._entries["service:" + PLUGIN]
            assert math.isinf(entry.definition.idle_timeout)

        # Concurrent cold-start open_lease() creates only one front instance.
        starts = []
        gate = threading.Event()

        class _FakeLease:
            def __init__(self, idx):
                self.token = f"tok-{idx}"
                self.closed = False

            def url(self):
                return f"http://127.0.0.1:8080/l/{self.token}/v1"

            def close(self):
                self.closed = True

        class _FakeFront:
            def __init__(self):
                self.alive = False
                self._count = 0

            def start(self):
                gate.wait(timeout=2.0)
                self.alive = True

            def open_lease(self):
                self._count += 1
                return _FakeLease(self._count)

            def close(self, grace=0):
                self.alive = False

        monkeypatch.setattr(
            pool, "run", lambda *_a, **_kw: {"host": "127.0.0.1", "port": 8191}
        )

        def _make_front():
            front = _FakeFront()
            starts.append(front)
            return front

        svc._front_factory = _make_front
        with ThreadPoolExecutor(max_workers=2) as executor:
            f1 = executor.submit(svc.open_lease)
            f2 = executor.submit(svc.open_lease)
            time.sleep(0.05)
            gate.set()
            l1 = f1.result(timeout=5.0)
            l2 = f2.result(timeout=5.0)

        assert len(starts) == 1
        l1.close()
        l2.close()

        # ready() handles UnknownWorker (unregistered) and PoolClosed cleanly without raising.
        assert svc.ready() is True
        pool.unregister("service:" + PLUGIN)
        assert svc.ready() is False
        pool.close()
        assert svc.ready() is False
    finally:
        managed_services.stop_all_managed_services()
        pool.close()


def test_whisper_gpu_front_spec_uses_512_mib_and_3600s_timeout(
    monkeypatch, fake_docker, tmp_path
):
    (tmp_path / "oci_owner_id").write_text(OWNER + "\n", encoding="ascii")
    manifest = _oci_manifest(
        plugin_id="whisper_gpu_cuda",
        provides=("whisper_gpu.v1", "whisper_gpu_cuda.v1"),
    )
    pool = WorkerPool(PoolLimits(), config_dir=tmp_path)
    monkeypatch.setattr(oci_module, "offer_status", lambda **_kw: _host_ok())
    try:
        assert managed_services.register_active_service(
            "whisper_gpu_cuda",
            manifest,
            owner_id=OWNER,
            client_factory=fake_docker.client,
            pool=pool,
            host_check=_host_ok,
        )
        svc = managed_services._SERVICES["whisper_gpu_cuda"]
        front = svc._default_front_factory()
        assert front.spec.route_profile == front_server.ROUTE_PROFILE_WHISPER_GPU
        assert front.spec.max_body_bytes == 512 * 1024 * 1024
        assert front.spec.upstream_timeout == 3600.0
    finally:
        managed_services.stop_all_managed_services()
        pool.close()


def test_service_kind_emits_settings_event_for_whisper_gpu_lifecycle(monkeypatch):
    events = []
    monkeypatch.setattr(
        "app.event_handler.event_stream",
        lambda **kwargs: events.append(kwargs),
    )
    monkeypatch.setattr(
        managed_services, "register_active_service", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(
        managed_services, "remove_managed_service", lambda *_a, **_kw: None
    )

    kind = get_kind(SERVICE)
    manifest = _oci_manifest(
        plugin_id="whisper_gpu_cuda",
        provides=("whisper_gpu.v1", "whisper_gpu_cuda.v1"),
    )

    kind.on_installed("whisper_gpu_cuda")
    kind.on_activated("whisper_gpu_cuda", None, manifest)
    kind.on_attached_live("whisper_gpu_cuda", None, manifest)
    kind.set_enabled({"provider_id": "whisper_gpu_cuda", "enabled": False}, True)
    kind.set_enabled({"provider_id": "whisper_gpu_cuda", "enabled": True}, False)
    kind.on_removed("whisper_gpu_cuda")
    kind.after_removed("whisper_gpu_cuda", keep_data=False)
    assert len(events) == 7
    assert all(ev == {"type": "settings"} for ev in events)

    # Non-Whisper services do not emit Whisper settings refresh events.
    events.clear()
    kind.on_installed("flaresolverr")
    kind.set_enabled({"provider_id": "flaresolverr", "enabled": True}, False)
    kind.after_removed("flaresolverr", keep_data=False)
    assert events == []


def test_transcriber_kind_validates_entry_fields_and_cleans_run_dir(
    monkeypatch, tmp_path
):
    from provider_hub.kinds import TRANSCRIBER
    from provider_hub.manifest import ManifestValidationError

    kind = get_kind(TRANSCRIBER)
    base = {
        "schema_version": 2,
        "id": "whisper",
        "kind": "transcriber",
        "kind_api": "bazarr.transcriber.v1",
        "name": "WhisperAI",
        "version": "1.0.0",
        "entry_module": "whisper",
        "entry_class": "WhisperPlugin",
        "files": {"whisper.py": "a" * 64},
        "bundle_sha256": "b" * 64,
        "dependencies": {"requirements": []},
        "permissions": ["media_read"],
        "platforms": ["any"],
        "python_tags": ["py3"],
        "runtime": {"artifact": "python", "process": "worker"},
        "source": {
            "type": "github",
            "repo": "LavX/bazarr-plugin-catalog",
            "ref": "main",
            "commit": "0" * 40,
            "path": "plugins/whisper",
            "trusted": True,
        },
    }
    validated = kind.validate_manifest(base, True)
    assert validated.entry_module == "whisper"
    assert validated.entry_class == "WhisperPlugin"

    for bad_patch in (
        {"entry_module": ""},
        {"entry_module": "bad.mod"},
        {"entry_module": "../escape"},
        {"entry_class": ""},
        {"entry_class": "Bad Class"},
        {"files": {"other.py": "a" * 64}},
    ):
        with pytest.raises(ManifestValidationError):
            kind.validate_manifest({**base, **bad_patch}, True)

    run_dir = tmp_path / "run" / "whisper"
    (run_dir / "data").mkdir(parents=True)
    (run_dir / "data" / "model.bin").write_bytes(b"weights")
    monkeypatch.setattr(state, "provider_hub_dir", lambda: tmp_path)
    monkeypatch.setattr("app.event_handler.event_stream", lambda **_kw: None)

    assert kind.after_removed("whisper", keep_data=False) is True
    assert not run_dir.exists()

    # Re-create and confirm removal_finished also cleans up idempotently.
    (run_dir / "temp").mkdir(parents=True)
    kind.removal_finished("whisper")
    assert not run_dir.exists()
