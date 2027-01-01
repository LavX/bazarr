# coding=utf-8
"""Tests for generic OCI vpn_tunnel profile, secret-file upload, egress_proxy front, and companion isolation."""

from __future__ import annotations

import hashlib
import http.client
import http.server
import io
import json
import tarfile
import threading
from unittest import mock

import pytest

from provider_hub import capabilities, consent, host_ops, managed_services
from provider_hub.kinds import EGRESS_PROXY, EXTENSION
from provider_hub.manifest import ManifestValidationError
from provider_hub.plugin_manifest import parse_plugin_manifest
from provider_hub.runtime import docker_api, front, oci
from provider_hub.runtime.testing.fake_docker import FakeDocker, digest_of
from provider_hub.service_spec import (
    EGRESS_ROUTING_BYPASS,
    EGRESS_ROUTING_INHERIT,
    ROUTE_PROFILE_AI_HARNESS,
    ROUTE_PROFILE_EGRESS_PROXY,
    ROUTE_PROFILE_FLARESOLVERR,
    parse_service_spec,
)

_DIGEST = digest_of("example/vpn-daemon:1.0")
_OWNER = "0123456789abcdef"


def _vpn_service_manifest(*, include_permission: bool = True) -> dict:
    perms = ["docker", "network"]
    if include_permission:
        perms.append("vpn_tunnel")
    return {
        "schema_version": 2,
        "id": "vpn_daemon",
        "name": "VPN Tunnel Daemon",
        "version": "1.0.0",
        "kind": "service",
        "kind_api": "bazarr.service.v1",
        "platforms": ["any"],
        "permissions": perms,
        "provides": ["egress_daemon.example.v1"],
        "runtime": {
            "artifact": "oci",
            "process": "daemon",
            "image": "example/vpn-daemon",
            "index_digest": _DIGEST,
        },
        "service_spec": {
            "port": 8888,
            "control_port": 8000,
            "network_profile": "vpn_tunnel",
            "lifecycle": "persistent",
            "health_mode": "image_default",
            "route_profile": "egress_proxy",
            "egress_routing": "bypass",
            "read_only_rootfs": True,
            "state_volume": "/data",
            "tmpfs": {"/tmp": "64m"},
            "env": {"STORAGE_FILEPATH": "/data/servers.json"},
            "runtime_env_allowlist": ["VPN_PROVIDER", "SERVER_COUNTRIES"],
            "secret_file_allowlist": [
                "/data/secrets/auth.toml",
                "/data/secrets/wg_key",
            ],
            "memory_mb": 384,
            "pids_limit": 256,
            "shm_mb": 64,
        },
    }


def test_service_spec_vpn_tunnel_validation_and_consent_disclosure():
    parsed = parse_plugin_manifest(_vpn_service_manifest(include_permission=True))
    assert parsed.service_spec is not None
    assert parsed.service_spec.uses_vpn_tunnel is True
    assert parsed.service_spec.lifecycle == "persistent"
    assert parsed.service_spec.health_mode == "image_default"
    assert parsed.service_spec.state_volume == "/data"
    assert parsed.service_spec.control_port == 8000
    assert parsed.service_spec.route_profile == ROUTE_PROFILE_EGRESS_PROXY

    # Hardware access disclosure explicitly names NET_ADMIN and /dev/net/tun
    hw = consent._hardware_access(parsed)
    assert "VPN Tunnel (NET_ADMIN + /dev/net/tun)" in hw

    # Missing vpn_tunnel permission is rejected
    with pytest.raises(ManifestValidationError, match="vpn_tunnel"):
        parse_plugin_manifest(_vpn_service_manifest(include_permission=False))

    # tmpfs overlapping state_volume is rejected
    bad_spec = dict(_vpn_service_manifest()["service_spec"])
    bad_spec["tmpfs"] = {"/data/secrets": "16m"}
    with pytest.raises(ManifestValidationError):
        parse_service_spec(bad_spec)

    # Secret file outside /data/secrets/ is rejected
    bad_secret = dict(_vpn_service_manifest()["service_spec"])
    bad_secret["secret_file_allowlist"] = ["/etc/passwd"]
    with pytest.raises(ManifestValidationError):
        parse_service_spec(bad_secret)


def test_docker_api_check_create_body_enforces_strict_vpn_tunnel_boundaries():
    spec = oci.build_declarative_container_spec(
        "vpn_daemon",
        "example/vpn-daemon",
        _DIGEST,
        _vpn_service_manifest()["service_spec"],
        runtime_env={"VPN_PROVIDER": "custom"},
        secret_files={"/data/secrets/wg_key": "super-secret-private-key"},
    )
    body = oci.container_config(spec, owner_id=_OWNER, creator="a" * 64)
    # Valid vpn_tunnel body passes check_create_body
    docker_api.check_create_body(body)
    assert body["HostConfig"]["CapDrop"] == ["ALL"]
    assert body["HostConfig"]["CapAdd"] == ["NET_ADMIN"]
    assert body["HostConfig"]["Privileged"] is False
    assert body["HostConfig"]["ReadonlyRootfs"] is True
    assert body["HostConfig"]["Devices"] == [
        {
            "PathOnHost": "/dev/net/tun",
            "PathInContainer": "/dev/net/tun",
            "CgroupPermissions": "rw",
        }
    ]
    # Secret NEVER appears in Docker Env
    assert "super-secret-private-key" not in json.dumps(body["Env"])

    # Negative security tests: SYS_ADMIN, NET_RAW, Privileged, arbitrary devices, Binds all refused
    for bad_caps in (["SYS_ADMIN"], ["NET_RAW"], ["NET_ADMIN", "NET_RAW"], ["ALL"]):
        bad = json.loads(json.dumps(body))
        bad["HostConfig"]["CapAdd"] = bad_caps
        with pytest.raises(docker_api.DockerRefused):
            docker_api.check_create_body(bad)

    bad_no_tun = json.loads(json.dumps(body))
    bad_no_tun["HostConfig"]["Devices"] = []
    with pytest.raises(docker_api.DockerRefused):
        docker_api.check_create_body(bad_no_tun)

    bad_dev = json.loads(json.dumps(body))
    bad_dev["HostConfig"]["Devices"].append(
        {
            "PathOnHost": "/dev/sda",
            "PathInContainer": "/dev/sda",
            "CgroupPermissions": "rw",
        }
    )
    with pytest.raises(docker_api.DockerRefused):
        docker_api.check_create_body(bad_dev)

    bad_priv = json.loads(json.dumps(body))
    bad_priv["HostConfig"]["Privileged"] = True
    with pytest.raises(docker_api.DockerRefused):
        docker_api.check_create_body(bad_priv)

    bad_bind = json.loads(json.dumps(body))
    bad_bind["HostConfig"]["Binds"] = ["/etc:/etc:ro"]
    with pytest.raises(docker_api.DockerRefused):
        docker_api.check_create_body(bad_bind)


def test_build_declarative_spec_rejects_unallowlisted_env_and_secrets():
    raw_spec = _vpn_service_manifest()["service_spec"]
    with pytest.raises(ValueError, match="runtime_env_allowlist"):
        oci.build_declarative_container_spec(
            "vpn_daemon",
            "example/vpn-daemon",
            _DIGEST,
            raw_spec,
            runtime_env={"DOCKER_HOST": "tcp://1.2.3.4:2375"},
        )
    with pytest.raises(ValueError, match="secret_file_allowlist"):
        oci.build_declarative_container_spec(
            "vpn_daemon",
            "example/vpn-daemon",
            _DIGEST,
            raw_spec,
            secret_files={"/data/secrets/not_allowed": "x"},
        )


def test_oci_daemon_runtime_vpn_tunnel_uploads_0600_secrets_before_start():
    with FakeDocker() as docker:
        self_id = docker.add_self()
        docker.add_image_by_id(docker.containers[self_id]["Image"])
        docker.add_local_image("example/vpn-daemon", _DIGEST)
        client = docker.client()
        spec = oci.build_declarative_container_spec(
            "vpn_daemon",
            "example/vpn-daemon",
            _DIGEST,
            _vpn_service_manifest()["service_spec"],
            runtime_env={"VPN_PROVIDER": "custom"},
            secret_files={"/data/secrets/wg_key": "top-secret-key-value\n"},
        )
        runtime = oci.OciDaemonRuntime(
            spec,
            client=client,
            owner_id=_OWNER,
            host_check=lambda c: oci.check_daemon_host(
                c, in_container=True, container_id=self_id
            ),
            poll_interval=0.05,
            ready_interval=0.01,
        )
        try:
            runtime.start()
            cname = oci.container_name(_OWNER, "vpn_daemon")
            record = docker.container_named(cname)
            assert record is not None
            # health_mode == image_default leaves Config.Healthcheck None
            assert record["Config"]["Healthcheck"] is None
            # Secret never leaked into Env
            assert "top-secret-key-value" not in json.dumps(record["Config"]["Env"])
            # Archive uploaded BEFORE start with 0600 mode
            req_order = [f"{r['method']} {r['path']}" for r in docker.requests]
            archive_idx = next(
                i for i, x in enumerate(req_order) if x.endswith("/archive")
            )
            start_idx = next(i for i, x in enumerate(req_order) if x.endswith("/start"))
            assert archive_idx < start_idx

            archives = record.get("_archives") or []
            assert len(archives) == 1
            assert archives[0]["path"] == "/data"
            with tarfile.open(
                fileobj=io.BytesIO(archives[0]["tar_bytes"]), mode="r"
            ) as tf:
                member = tf.getmember("secrets/wg_key")
                assert member.mode == 0o600
                assert tf.extractfile(member).read() == b"top-secret-key-value\n"

            # Logs are readable and scrubbed
            record["_logs"] = "vpn started ok\n"
            assert client.container_logs(cname, tail=10) == ["vpn started ok"]
        finally:
            runtime.close(grace=0)

        # Uninstall with remove_volumes=True removes the named -state volume
        report = oci.remove_plugin(client, _OWNER, "vpn_daemon", self_id=self_id)
        assert report.volumes >= 1
        assert oci.state_volume_name(_OWNER, "vpn_daemon") not in docker.volumes


def test_front_egress_proxy_control_allowlist_and_flaresolverr_proxy_injection():
    # 1. FlareSolverr payload injection
    create_payload = json.dumps({"cmd": "sessions.create", "session": "s1"}).encode()
    injected = json.loads(
        front.inject_flaresolverr_proxy(create_payload, "http://egress-front:8080")
    )
    assert injected["proxy"] == {"url": "http://egress-front:8080"}

    req_payload = json.dumps(
        {"cmd": "request.get", "url": "https://example.com"}
    ).encode()
    injected_req = json.loads(
        front.inject_flaresolverr_proxy(req_payload, "http://egress-front:8080")
    )
    assert injected_req["proxy"] == {"url": "http://egress-front:8080"}

    # Explicit caller proxy is preserved
    explicit = json.dumps(
        {
            "cmd": "request.get",
            "url": "https://example.com",
            "proxy": {"url": "http://custom:1234"},
        }
    ).encode()
    preserved = json.loads(
        front.inject_flaresolverr_proxy(explicit, "http://egress-front:8080")
    )
    assert preserved["proxy"] == {"url": "http://custom:1234"}

    # Companion env injection: FlareSolverr gets PROXY_URL + HTTP_PROXY; AI Harness gets HTTP_PROXY only
    fs_env = managed_services.companion_egress_env_for(
        ROUTE_PROFILE_FLARESOLVERR, EGRESS_ROUTING_INHERIT, "http://egress-front:8080"
    )
    assert fs_env["PROXY_URL"] == "http://egress-front:8080"
    assert fs_env["HTTPS_PROXY"] == "http://egress-front:8080"

    ai_env = managed_services.companion_egress_env_for(
        ROUTE_PROFILE_AI_HARNESS, EGRESS_ROUTING_INHERIT, "http://egress-front:8080"
    )
    assert "PROXY_URL" not in ai_env
    assert ai_env["HTTPS_PROXY"] == "http://egress-front:8080"

    assert (
        managed_services.companion_egress_env_for(
            ROUTE_PROFILE_EGRESS_PROXY,
            EGRESS_ROUTING_BYPASS,
            "http://egress-front:8080",
        )
        == {}
    )

    # 2. FrontServer egress_proxy Control Server path allowlist + X-API-Key injection
    class _MockCtrl(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("X-API-Key") != "boot-secret-key":
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps({"status": "running", "path": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    ctrl_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockCtrl)
    ctrl_thread = threading.Thread(target=ctrl_srv.serve_forever, daemon=True)
    ctrl_thread.start()

    admin_secret = "admin-secret-token"
    admin_sha = hashlib.sha256(admin_secret.encode()).hexdigest()
    lease_token = "A" * 40
    cfg = front.FrontConfig(
        admin_sha256=admin_sha,
        upstream_host="127.0.0.1",
        upstream_port=8888,
        control_port=ctrl_srv.server_address[1],
        port=0,
        admin_port=0,
        route_profile=front.ROUTE_PROFILE_EGRESS_PROXY,
    )
    lease_set = front.LeaseSet()
    shared_state: dict = {}
    proxy_srv = front.FrontServer(
        ("127.0.0.1", 0),
        cfg,
        lease_set,
        role=front.ROLE_PROXY,
        upstream_state=shared_state,
    )
    admin_srv = front.FrontServer(
        ("127.0.0.1", 0),
        cfg,
        lease_set,
        role=front.ROLE_ADMIN,
        upstream_state=shared_state,
    )
    p_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    a_thread = threading.Thread(target=admin_srv.serve_forever, daemon=True)
    p_thread.start()
    a_thread.start()
    try:
        # Push lease + in-memory control_api_key via admin listener
        conn = http.client.HTTPConnection("127.0.0.1", admin_srv.server_port, timeout=5)
        payload = json.dumps(
            {
                "tokens": [hashlib.sha256(lease_token.encode()).hexdigest()],
                "control_api_key": "boot-secret-key",
            }
        ).encode()
        conn.request(
            "PUT",
            front.ADMIN_PATH,
            body=payload,
            headers={
                "Authorization": f"Bearer {admin_secret}",
                "Content-Type": "application/json",
            },
        )
        assert conn.getresponse().status == 200
        conn.close()

        # Allowlisted Control Server route succeeds with X-API-Key injected
        pconn = http.client.HTTPConnection(
            "127.0.0.1", proxy_srv.server_port, timeout=5
        )
        pconn.request("GET", f"/l/{lease_token}/v1/vpn/status")
        resp = pconn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read())["status"] == "running"
        pconn.close()

        # Non-allowlisted path is rejected with 404
        pconn2 = http.client.HTTPConnection(
            "127.0.0.1", proxy_srv.server_port, timeout=5
        )
        pconn2.request("GET", f"/l/{lease_token}/v1/system/exec")
        assert pconn2.getresponse().status == 404
        pconn2.close()

        # Missing/bad token is rejected with 401
        pconn3 = http.client.HTTPConnection(
            "127.0.0.1", proxy_srv.server_port, timeout=5
        )
        pconn3.request("GET", "/l/badtoken/v1/vpn/status")
        assert pconn3.getresponse().status == 401
        pconn3.close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        admin_srv.shutdown()
        admin_srv.server_close()
        ctrl_srv.shutdown()
        ctrl_srv.server_close()


def test_front_egress_http_proxy_preserves_target_host_header():
    import base64

    seen_hosts: list[str] = []

    class _MockUpstreamProxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_hosts.append(str(self.headers.get("Host") or ""))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamProxy)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()

    admin_secret = "a" * 32
    lease_token = "b" * 32
    cfg = front.FrontConfig(
        admin_sha256=hashlib.sha256(admin_secret.encode()).hexdigest(),
        upstream_host="127.0.0.1",
        upstream_port=up_srv.server_port,
        port=0,
        admin_port=0,
        route_profile=front.ROUTE_PROFILE_EGRESS_PROXY,
    )
    leases = front.LeaseSet()
    leases.replace([hashlib.sha256(lease_token.encode()).digest()])
    shared_state: dict[str, object] = {}
    proxy_srv = front.FrontServer(
        ("127.0.0.1", 0),
        cfg,
        leases,
        role=front.ROLE_PROXY,
        upstream_state=shared_state,
    )
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
    try:
        auth = base64.b64encode(f"front:{lease_token}".encode()).decode("ascii")
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request(
            "GET",
            "http://example.com/status",
            headers={"Proxy-Authorization": f"Basic {auth}"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert seen_hosts == ["example.com"]
        conn.close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        up_srv.shutdown()
        up_srv.server_close()


def test_host_managed_service_capability_scoped_to_egress_proxy_and_handlers():
    egress_row = {
        "provider_id": "vpn_ctrl",
        "kind": EGRESS_PROXY,
        "enabled": True,
        "state": "active",
        "active_version": "1.0.0",
        "manifest": {
            "schema_version": 2,
            "id": "vpn_ctrl",
            "kind": EGRESS_PROXY,
            "requires": ["host.managed_service.v1"],
        },
    }
    ext_row = {
        **egress_row,
        "provider_id": "other_ext",
        "kind": EXTENSION,
        "manifest": {
            "schema_version": 2,
            "id": "other_ext",
            "kind": EXTENSION,
            "requires": ["host.managed_service.v1"],
        },
    }
    assert (
        capabilities.resolve(capabilities.HOST_MANAGED_SERVICE, egress_row).ready
        is True
    )
    assert (
        capabilities.resolve(capabilities.HOST_MANAGED_SERVICE, ext_row).ready is False
    )

    with mock.patch("provider_hub.capabilities.live_row", return_value=egress_row):
        caps = host_ops.host_managed_service_call(
            {"op": "host_capabilities"}, 5.0, caller_id="vpn_ctrl"
        )
        assert "docker_available" in caps
        assert "tun_device_available" in caps
        assert "net_admin_supported" in caps

    with mock.patch("provider_hub.capabilities.live_row", return_value=ext_row):
        with pytest.raises(host_ops.HostCallError) as exc:
            host_ops.host_managed_service_call(
                {"op": "host_capabilities"}, 5.0, caller_id="other_ext"
            )
        assert exc.value.code == "denied"


def test_host_managed_service_rejects_non_egress_service_targets():
    egress_row = {
        "provider_id": "vpn_ctrl",
        "kind": EGRESS_PROXY,
        "enabled": True,
        "state": "active",
        "active_version": "1.0.0",
        "manifest": {
            "schema_version": 2,
            "id": "vpn_ctrl",
            "kind": EGRESS_PROXY,
            "requires": ["host.managed_service.v1"],
        },
    }
    flare_row = {
        "provider_id": "flaresolverr",
        "kind": "service",
        "enabled": True,
        "state": "active",
        "active_version": "1.0.0",
        "manifest": {
            "schema_version": 2,
            "id": "flaresolverr",
            "name": "FlareSolverr",
            "version": "1.0.0",
            "kind": "service",
            "kind_api": "bazarr.service.v1",
            "permissions": ["docker", "network"],
            "provides": ["cf_solver.flaresolverr.v1"],
            "runtime": {
                "artifact": "oci",
                "process": "daemon",
                "image": "ghcr.io/flaresolverr/flaresolverr",
                "index_digest": _DIGEST,
            },
            "service_spec": {
                "port": 8191,
                "health_path": "/health",
                "route_profile": "flaresolverr",
            },
        },
    }
    with (
        mock.patch("provider_hub.capabilities.live_row", return_value=egress_row),
        mock.patch(
            "provider_hub.managed_services._installations",
            return_value={"flaresolverr": flare_row},
        ),
    ):
        for op in ("reconcile", "restart", "stop", "logs", "status"):
            with pytest.raises(host_ops.HostCallError) as exc:
                host_ops.host_managed_service_call(
                    {"op": op, "plugin_id": "flaresolverr"},
                    5.0,
                    caller_id="vpn_ctrl",
                )
            assert exc.value.code == "denied", f"{op} should deny non-egress service"

        # Status on an uninstalled egress daemon returns not_installed cleanly
        st = host_ops.host_managed_service_call(
            {"op": "status", "plugin_id": "vpn_daemon"},
            5.0,
            caller_id="vpn_ctrl",
        )
        assert st["installed"] is False
        assert st["state"] == "not_installed"


def test_front_admin_validation_and_secret_tar_rejects_dot_segments():
    # Direct build_secret_files_tar callers cannot pass '.' or '..' basenames
    for bad_path in ("/data/secrets/..", "/data/secrets/.", "/data/secrets/../etc"):
        with pytest.raises(oci.OciError):
            oci.build_secret_files_tar({bad_path: b"x"}, [bad_path])

    admin_secret = "a" * 32
    cfg = front.FrontConfig(
        admin_sha256=hashlib.sha256(admin_secret.encode()).hexdigest(),
        upstream_host="127.0.0.1",
        upstream_port=8888,
        port=0,
        admin_port=0,
        route_profile=front.ROUTE_PROFILE_EGRESS_PROXY,
    )
    leases = front.LeaseSet()
    shared_state: dict[str, object] = {}
    admin_srv = front.FrontServer(
        ("127.0.0.1", 0),
        cfg,
        leases,
        role=front.ROLE_ADMIN,
        upstream_state=shared_state,
    )
    threading.Thread(target=admin_srv.serve_forever, daemon=True).start()
    try:

        def _put(doc: dict[str, object]) -> int:
            conn = http.client.HTTPConnection(
                "127.0.0.1", admin_srv.server_port, timeout=5
            )
            conn.request(
                "PUT",
                front.ADMIN_PATH,
                body=json.dumps(doc).encode(),
                headers={
                    "Authorization": f"Bearer {admin_secret}",
                    "Content-Type": "application/json",
                },
            )
            status = conn.getresponse().status
            conn.close()
            return status

        assert _put({"tokens": [], "control_api_key": "bad\r\nHeader: x"}) == 400
        assert _put({"tokens": [], "proxy_auth_header": "Basic abc\n"}) == 400
        assert _put({"tokens": [], "egress_proxy_url": "https://bad.host:8888"}) == 400
        assert _put({"tokens": [], "egress_proxy_url": "http://172.20.0.2:8080"}) == 200
        assert shared_state.get("egress_proxy_url") == "http://172.20.0.2:8080"
        assert _put({"tokens": [], "egress_proxy_url": ""}) == 200
        assert "egress_proxy_url" not in shared_state
    finally:
        admin_srv.shutdown()
        admin_srv.server_close()


def test_egress_front_runtime_egress_net_admin_push_companion_isolation_and_cleanup():
    from provider_hub.runtime.front_runtime import FrontRuntime, FrontSpec

    admin_pushes: list[dict[str, object]] = []

    class _FakeAdminConn:
        def __init__(self, _host: str, _port: int, _timeout: float):
            self._reply = b'{"count":0}'

        def set_debuglevel(self, _lvl: int) -> None:
            return

        def request(self, method: str, _path: str, body=None, headers=None) -> None:
            if method == "PUT" and body:
                doc = json.loads(body.decode("utf-8"))
                admin_pushes.append(doc)
                self._reply = json.dumps(
                    {"count": len(doc.get("tokens") or [])}
                ).encode()
            else:
                self._reply = b'{"count":0,"fingerprint":""}'

        def getresponse(self):
            reply = self._reply

            class _Resp:
                status = 200

                def read(self, _n: int = -1) -> bytes:
                    return reply

            return _Resp()

        def close(self) -> None:
            return

    with FakeDocker() as docker:
        self_id = docker.add_self()
        docker.add_image_by_id(docker.containers[self_id]["Image"])
        docker.add_local_image("example/vpn-daemon", _DIGEST)
        docker.add_local_image("ghcr.io/flaresolverr/flaresolverr", _DIGEST)
        client = docker.client()

        # 1. Start egress_proxy FrontRuntime -> creates Internal:true egress-net + ENV_ALLOW_EGRESS_NET
        front_spec = FrontSpec(
            plugin_id="vpn_daemon",
            upstream_port=8888,
            route_profile=front.ROUTE_PROFILE_EGRESS_PROXY,
            control_port=8000,
        )
        front_rt = FrontRuntime(
            front_spec,
            client=client,
            owner_id=_OWNER,
            host_check=lambda c: oci.check_daemon_host(
                c, in_container=True, container_id=self_id
            ),
            connect=_FakeAdminConn,
            poll_interval=0.05,
            ready_interval=0.01,
        )
        try:
            front_rt.start()
            egress_net_name = oci.egress_network_name(_OWNER)
            egress_net = client.inspect_network(egress_net_name)
            assert egress_net["Internal"] is True
            assert front_rt.front_subnet() is not None
            egress_url = front_rt.egress_proxy_url()
            assert egress_url is not None and egress_url.startswith("http://")

            front_record = docker.container_named(front_rt.names[0])
            assert front_record is not None
            front_env = dict(
                item.split("=", 1)
                for item in front_record["Config"]["Env"]
                if "=" in item
            )
            assert front_env.get(front.ENV_ALLOW_EGRESS_NET)

            # 2. Push per-boot control_api_key + proxy_auth_header over admin listener
            front_rt.set_upstream_state(
                control_api_key="per-boot-ctrl-key",
                proxy_auth_header="Basic dXNlcjpwYXNz",
            )
            assert admin_pushes[-1]["control_api_key"] == "per-boot-ctrl-key"
            assert admin_pushes[-1]["proxy_auth_header"] == "Basic dXNlcjpwYXNz"

            # 3. Companion with egress_isolated=True joins Internal:true private net + egress-net with PROXY_URL
            comp_env = managed_services.companion_egress_env_for(
                front.ROUTE_PROFILE_FLARESOLVERR, "inherit", egress_url
            )
            comp_spec = oci.ContainerSpec(
                plugin_id="flaresolverr",
                image="ghcr.io/flaresolverr/flaresolverr",
                index_digest=_DIGEST,
                port=8191,
                env={"LOG_LEVEL": "warning", **comp_env},
                egress_routing="inherit",
                egress_isolated=True,
            )
            comp_rt = oci.OciDaemonRuntime(
                comp_spec,
                client=client,
                owner_id=_OWNER,
                host_check=lambda c: oci.check_daemon_host(
                    c, in_container=True, container_id=self_id
                ),
                poll_interval=0.05,
                ready_interval=0.01,
            )
            try:
                comp_rt.start()
                comp_net = client.inspect_network(comp_rt.network)
                assert comp_net["Internal"] is True
                comp_record = docker.container_named(comp_rt.names[0])
                assert comp_record is not None
                attached = set(comp_record["NetworkSettings"]["Networks"].keys())
                assert attached == {comp_rt.network, egress_net_name}
                comp_env_map = dict(
                    item.split("=", 1)
                    for item in comp_record["Config"]["Env"]
                    if "=" in item
                )
                assert comp_env_map["PROXY_URL"] == egress_url
                assert comp_env_map["HTTP_PROXY"] == egress_url
            finally:
                comp_rt.close(grace=0)
        finally:
            front_rt.close(grace=0)

        # 4. Closing egress front removed egress-net cleanly
        with pytest.raises(docker_api.DockerNotFound):
            client.inspect_network(oci.egress_network_name(_OWNER))

        # 5. Stale egress-net is cleaned up by cleanup_orphans() at boot
        oci.ensure_egress_network(client, _OWNER, self_id=self_id)
        report = oci.cleanup_orphans(client, _OWNER, self_id=self_id)
        assert report.networks >= 1
        with pytest.raises(docker_api.DockerNotFound):
            client.inspect_network(oci.egress_network_name(_OWNER))


def test_host_managed_service_accepts_sdk_service_plugin_id():
    egress_row = {
        "provider_id": "vpn_ctrl",
        "kind": EGRESS_PROXY,
        "enabled": True,
        "state": "active",
        "active_version": "1.0.0",
        "manifest": {
            "schema_version": 2,
            "id": "vpn_ctrl",
            "kind": EGRESS_PROXY,
            "requires": ["host.managed_service.v1"],
        },
    }
    with (
        mock.patch("provider_hub.capabilities.live_row", return_value=egress_row),
        mock.patch("provider_hub.managed_services._installations", return_value={}),
    ):
        # SDK ManagedServiceClient always sends "service_plugin_id"
        res = host_ops.host_managed_service_call(
            {"op": "status", "service_plugin_id": "vpn_daemon"},
            5.0,
            caller_id="vpn_ctrl",
        )
        assert res["service_plugin_id"] == "vpn_daemon"
        assert res["state"] == "not_installed"


def test_front_egress_http_proxy_preserves_end_to_end_headers_and_strips_hop_by_hop():
    import base64

    seen_headers: list[dict[str, str]] = []

    class _MockUpstreamProxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(302)
            self.send_header("Location", "https://next.example/path")
            self.send_header("Set-Cookie", "sid=abc123; HttpOnly")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args):
            return

    up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamProxy)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()

    admin_secret = "a" * 32
    lease_token = "c" * 32
    cfg = front.FrontConfig(
        admin_sha256=hashlib.sha256(admin_secret.encode()).hexdigest(),
        upstream_host="127.0.0.1",
        upstream_port=up_srv.server_port,
        port=0,
        admin_port=0,
        route_profile=front.ROUTE_PROFILE_EGRESS_PROXY,
    )
    leases_set = front.LeaseSet()
    leases_set.replace([hashlib.sha256(lease_token.encode()).digest()])
    shared_state: dict[str, object] = {}
    proxy_srv = front.FrontServer(
        ("127.0.0.1", 0),
        cfg,
        leases_set,
        role=front.ROLE_PROXY,
        upstream_state=shared_state,
    )
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
    try:
        auth = base64.b64encode(f"front:{lease_token}".encode()).decode("ascii")
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request(
            "GET",
            "http://api.example.com/v1/items",
            headers={
                "Proxy-Authorization": f"Basic {auth}",
                "Authorization": "Bearer end-to-end-token",
                "X-Api-Key": "app-key-123",
                "Connection": "keep-alive, X-Custom-Hop",
                "X-Custom-Hop": "should-drop",
            },
        )
        resp = conn.getresponse()
        assert resp.status == 302
        assert resp.getheader("Location") == "https://next.example/path"
        assert resp.getheader("Set-Cookie") == "sid=abc123; HttpOnly"
        conn.close()
        assert len(seen_headers) == 1
        assert seen_headers[0]["host"] == "api.example.com"
        assert seen_headers[0]["authorization"] == "Bearer end-to-end-token"
        assert seen_headers[0]["x-api-key"] == "app-key-123"
        assert "proxy-authorization" not in seen_headers[0]
        assert "x-custom-hop" not in seen_headers[0]
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        up_srv.shutdown()
        up_srv.server_close()


def test_oci_image_default_health_waits_for_starting_to_become_healthy():
    with FakeDocker() as docker:
        self_id = docker.add_self()
        docker.add_local_image("example/vpn-daemon", _DIGEST)
        client = docker.client()
        spec = oci.build_declarative_container_spec(
            "vpn_daemon",
            "example/vpn-daemon",
            _DIGEST,
            _vpn_service_manifest()["service_spec"],
        )
        assert spec.health is None
        runtime = oci.OciDaemonRuntime(
            spec,
            client=client,
            owner_id=_OWNER,
            host_check=lambda c: oci.check_daemon_host(
                c, in_container=True, container_id=self_id
            ),
            poll_interval=0.05,
            ready_interval=0.01,
        )
        polls = {"n": 0}
        real_inspect = client.inspect_container

        def inspect_starting_then_healthy(ident: str):
            info = real_inspect(ident)
            if (info.get("State") or {}).get("Running"):
                polls["n"] += 1
                info = json.loads(json.dumps(info))
                info["State"]["Health"] = {
                    "Status": "starting" if polls["n"] < 3 else "healthy"
                }
            return info

        try:
            with mock.patch.object(
                client, "inspect_container", side_effect=inspect_starting_then_healthy
            ):
                runtime.start()
            assert polls["n"] >= 3
        finally:
            runtime.close(grace=0)


def test_reconcile_noop_preserves_lease_and_stop_reports_actual_wipe_outcome():
    class _FakeLease:
        def __init__(self, token: str):
            self.token = token
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _FakeFront:
        def __init__(self):
            self.alive = True
            self.state_pushes: list[dict[str, object]] = []

        def address(self) -> tuple[str, int]:
            return ("172.30.0.2", 8080)

        def front_subnet(self) -> str:
            return "172.30.0.0/24"

        def egress_proxy_url(self) -> str:
            return "http://172.31.0.2:8080"

        def set_upstream_state(self, **kwargs) -> None:
            self.state_pushes.append(kwargs)

    created_leases: list[_FakeLease] = []

    class _FakeSvc:
        def __init__(self, *args, **kwargs):
            self.spec = args[2]
            self.route_profile = kwargs.get("route_profile")
            self.owner_id = kwargs.get("owner_id", _OWNER)
            self._client_factory = kwargs.get("client_factory")
            self._front = _FakeFront()
            self._stopped = False

        def ready(self) -> bool:
            return not self._stopped

        def _ensure_started(self):
            return self._front

        def open_lease(self):
            lease = _FakeLease(f"tok-{len(created_leases) + 1}")
            created_leases.append(lease)
            return lease

        def stop(self) -> None:
            self._stopped = True

    row = {
        "provider_id": "vpn_daemon",
        "kind": "service",
        "enabled": True,
        "state": "active",
        "active_version": "1.0.0",
        "manifest": _vpn_service_manifest(),
    }
    installs = {"vpn_daemon": row}
    fake_pool = mock.MagicMock()

    with (
        mock.patch.object(managed_services, "_host_offer", return_value=(True, "")),
        mock.patch.object(
            managed_services, "_owner_id_path", return_value=mock.MagicMock()
        ),
        mock.patch.object(oci, "load_owner_id", return_value=_OWNER),
        mock.patch.object(managed_services, "_ensure_pool", return_value=fake_pool),
        mock.patch.object(managed_services, "ManagedOciService", new=_FakeSvc),
        mock.patch("provider_hub.managed_services.leases.register_managed") as reg_mock,
        mock.patch(
            "provider_hub.managed_services.leases.detach_service", return_value=[]
        ),
    ):
        try:
            res1 = managed_services.reconcile_managed_service(
                "vpn_daemon",
                env={"VPN_PROVIDER": "custom"},
                secret_files={"/data/secrets/wg_key": "k1\n"},
                installations=installs,
                client_factory=lambda: mock.MagicMock(),
            )
            assert res1["ok"] is True
            assert reg_mock.call_count == 1
            ep1 = managed_services.egress_proxy_endpoint_for("vpn_daemon")
            assert ep1 is not None and ep1["proxy_password"] == "tok-1"
            assert ep1["front_net_cidrs"] == ["172.30.0.0/24"]

            # Identical no-op reconciliation MUST reuse active lease without revoking tok-1
            res2 = managed_services.reconcile_managed_service(
                "vpn_daemon",
                env={"VPN_PROVIDER": "custom"},
                secret_files={"/data/secrets/wg_key": "k1\n"},
                installations=installs,
                client_factory=lambda: mock.MagicMock(),
            )
            assert res2["ok"] is True
            assert len(created_leases) == 1
            assert created_leases[0].closed is False
            assert (
                managed_services.egress_proxy_endpoint_for("vpn_daemon")[
                    "proxy_password"
                ]
                == "tok-1"
            )

            # Stop with wipe_secrets=True reports secrets_wiped=False when archive upload fails
            failing_client = mock.MagicMock()
            failing_client.put_container_archive.side_effect = OSError("boom")
            stop_fail = managed_services.stop_managed_service(
                "vpn_daemon",
                wipe_secrets=True,
                installations=installs,
                client_factory=lambda: failing_client,
            )
            assert stop_fail["secrets_wiped"] is False
            assert stop_fail["ok"] is False
            assert "error" in stop_fail
        finally:
            managed_services.stop_managed_service("vpn_daemon", wipe_secrets=False)
