# coding=utf-8
"""Tests for egress_proxy plugin kind, host.egress.v1, worker proxy env, and Landlock narrowing."""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from provider_hub import capabilities, host_ops, plugin_host, plugin_manifest
from provider_hub.kinds import (
    EGRESS_PROXY,
    EXTENSION,
    SUBTITLE_PROVIDER,
    get_kind,
    known_kinds,
)
from provider_hub.kinds import egress_proxy as egress_kind_mod
from provider_hub.runtime.environment import worker_environment
from provider_hub.runtime.pool import WorkerPool
from provider_hub.sandbox.policy import PolicyError, RuntimeSpec


def _egress_installation(
    plugin_id: str = "vpn_proxy_a", *, kind: str = EGRESS_PROXY, requires=None
):
    return {
        "provider_id": plugin_id,
        "kind": kind,
        "enabled": True,
        "state": "active",
        "active_version": "1.0.0",
        "manifest": {
            "schema_version": 2,
            "id": plugin_id,
            "name": f"Test {plugin_id}",
            "version": "1.0.0",
            "kind": kind,
            "kind_api": "bazarr.egress_proxy.v1"
            if kind == EGRESS_PROXY
            else "bazarr.extension.v1",
            "permissions": ["network", "data_dir"],
            "requires": list(requires if requires is not None else ["host.egress.v1"]),
            "runtime": {"artifact": "python", "process": "worker"},
        },
    }


def test_egress_proxy_kind_and_vpn_tunnel_permission_registered():
    assert EGRESS_PROXY in known_kinds()
    assert "vpn_tunnel" in plugin_manifest.PERMISSIONS
    kind = get_kind(EGRESS_PROXY)
    assert kind.name == EGRESS_PROXY
    assert "bazarr.egress_proxy.v1" in kind.kind_apis
    assert kind.attach_policy == "live"
    assert kind.detach_policy == "live"


def test_host_egress_capability_restricted_strictly_to_egress_proxy_kind():
    egress_row = _egress_installation("vpn_a", kind=EGRESS_PROXY)
    ext_row = _egress_installation("ext_a", kind=EXTENSION)
    sub_row = _egress_installation("sub_a", kind=SUBTITLE_PROVIDER)

    assert capabilities.resolve(capabilities.HOST_EGRESS, egress_row).ready is True
    assert capabilities.resolve(capabilities.HOST_EGRESS, ext_row).ready is False
    assert capabilities.resolve(capabilities.HOST_EGRESS, sub_row).ready is False

    assert capabilities.HOST_EGRESS in capabilities.host_call_handlers(egress_row)
    assert capabilities.HOST_EGRESS not in capabilities.host_call_handlers(ext_row)
    assert capabilities.HOST_EGRESS not in capabilities.host_call_handlers(sub_row)


def test_worker_environment_egress_proxy_url_injection_and_extra_rejection(tmp_path):
    home = tmp_path / "home"
    tmp = tmp_path / "tmp"
    home.mkdir()
    tmp.mkdir()

    # Plugin-supplied proxy keys in extra MUST still be rejected.
    with pytest.raises(PolicyError):
        worker_environment(
            "extension",
            home=home,
            tmpdir=tmp,
            extra={"HTTPS_PROXY": "http://127.0.0.1:8888"},
        )

    # Host-owned egress_proxy_url must point strictly to http://127.0.0.1:<port>.
    with pytest.raises(PolicyError):
        worker_environment(
            "extension",
            home=home,
            tmpdir=tmp,
            egress_proxy_url="http://evil.example:8888",
        )

    proxy_url = "http://w_test:secret_tok@127.0.0.1:43210"
    env = worker_environment(
        "extension",
        home=home,
        tmpdir=tmp,
        egress_proxy_url=proxy_url,
    )
    assert env["HTTP_PROXY"] == proxy_url
    assert env["HTTPS_PROXY"] == proxy_url
    assert env["http_proxy"] == proxy_url
    assert env["https_proxy"] == proxy_url
    assert env["NO_PROXY"] == "127.0.0.1,localhost,::1"
    assert env["no_proxy"] == "127.0.0.1,localhost,::1"


def test_worker_egress_binding_excludes_egress_proxy_kind():
    fake_router = mock.MagicMock()
    fake_router.is_routing_active.return_value = True
    fake_router.port = 41234
    fake_router.kill_switch = True
    fake_router.issue_worker_token.return_value = "http://w_x:tok@127.0.0.1:41234"

    # Non-egress worker gets a token and Kill-Switch flag
    url, port, ks = egress_kind_mod.worker_egress_binding(
        "worker-1", kind=EXTENSION, router=fake_router
    )
    assert url == "http://w_x:tok@127.0.0.1:41234"
    assert port == 41234
    assert ks is True

    # egress_proxy plugin itself is excluded to avoid control-server deadlock
    url2, port2, ks2 = egress_kind_mod.worker_egress_binding(
        "worker-2", kind=EGRESS_PROXY, router=fake_router
    )
    assert (url2, port2, ks2) == (None, None, False)


def test_worker_spec_landlock_kill_switch_narrows_connect_ports(tmp_path):
    bundle = tmp_path / "bundle"
    data = tmp_path / "data"
    temp = tmp_path / "tmp"
    cfg_dir = tmp_path / "cfg"
    for d in (bundle, data, temp, cfg_dir):
        d.mkdir(parents=True, exist_ok=True)

    resolved = plugin_host.ResolvedWorker(
        plugin_id="ext_net",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="mod:Plugin",
        manifest={"id": "ext_net", "kind": EXTENSION, "permissions": ["network"]},
        kind=EXTENSION,
    )
    proxy_url = "http://w_ext:tok@127.0.0.1:45123"
    fake_args = SimpleNamespace(config_dir=str(cfg_dir))
    fake_get_args = types.ModuleType("app.get_args")
    fake_get_args.args = fake_args

    with (
        mock.patch.dict(sys.modules, {"app.get_args": fake_get_args}),
        mock.patch("provider_hub.plugin_host._reserved_ports", return_value={6767}),
        mock.patch(
            "provider_hub.state.provider_hub_dir", return_value=tmp_path / "hub"
        ),
        mock.patch("provider_hub.provider_roots.backup_folders", return_value=[]),
        mock.patch("provider_hub.provider_roots.binary_folders", return_value=[]),
    ):
        # Kill-Switch ON: connect_ports physically narrowed to {router_port, leased_front}, NO 80/443/53
        spec_ks: RuntimeSpec = plugin_host.worker_spec(
            resolved,
            data,
            temp,
            frozenset({80, 443}),
            egress_proxy_url=proxy_url,
            egress_router_port=45123,
            egress_kill_switch=True,
            leased_ports=(49001,),
        )
        assert spec_ks.allow_proxy_env is True
        assert spec_ks.env["HTTPS_PROXY"] == proxy_url
        assert spec_ks.policy.connect_ports == frozenset({45123, 49001})
        assert 80 not in spec_ks.policy.connect_ports
        assert 443 not in spec_ks.policy.connect_ports
        assert 53 not in spec_ks.policy.connect_ports

        # Kill-Switch OFF: router_port added alongside normal ports
        spec_open: RuntimeSpec = plugin_host.worker_spec(
            resolved,
            data,
            temp,
            frozenset({80, 443}),
            egress_proxy_url=proxy_url,
            egress_router_port=45123,
            egress_kill_switch=False,
        )
        assert spec_open.allow_proxy_env is True
        assert {80, 443, 45123}.issubset(spec_open.policy.connect_ports)

        # Offline call (empty ports): no proxy injection, stays offline
        spec_offline: RuntimeSpec = plugin_host.worker_spec(
            resolved,
            data,
            temp,
            frozenset(),
            egress_proxy_url=proxy_url,
            egress_router_port=45123,
            egress_kill_switch=True,
        )
        assert spec_offline.allow_proxy_env is False
        assert "HTTPS_PROXY" not in spec_offline.env
        assert spec_offline.policy.connect_ports == frozenset()


def test_singleton_guard_and_detach_restores_routing():
    installations = {
        "vpn_a": _egress_installation("vpn_a", kind=EGRESS_PROXY),
        "vpn_b": {**_egress_installation("vpn_b", kind=EGRESS_PROXY), "enabled": False},
    }
    kind = get_kind(EGRESS_PROXY)
    with (
        mock.patch(
            "provider_hub.state.load_state",
            return_value={"installations": installations},
        ),
        mock.patch("provider_hub.kinds.live._emit_settings_update"),
        mock.patch("provider_hub.kinds.live._refresh_contributions"),
    ):
        # Enabling a second egress_proxy while vpn_a is enabled is refused
        assert kind.set_enabled(installations["vpn_b"], True) is False
        # Disabling vpn_a succeeds
        assert kind.set_enabled(installations["vpn_a"], False) is True

    fake_router = mock.MagicMock()
    fake_router.route = SimpleNamespace(plugin_id="vpn_a")
    fake_router.kill_switch = True
    state_box = {"active": True}
    fake_router.is_routing_active.side_effect = lambda: state_box["active"]

    def _disable():
        state_box["active"] = False

    fake_router.disable.side_effect = _disable

    with (
        mock.patch.object(
            egress_kind_mod, "_get_egress_router", return_value=fake_router
        ),
        mock.patch.object(
            egress_kind_mod, "restart_network_workers_after_drain"
        ) as restart_mock,
        mock.patch("provider_hub.plugin_host.plugin_detached", return_value=[]),
        mock.patch("provider_hub.kinds.live._refresh_contributions"),
        mock.patch(
            "provider_hub.state.load_state",
            return_value={"installations": installations},
        ),
    ):
        kind.detach("vpn_a", withdraw=True)
        fake_router.disable.assert_called_once()
        restart_mock.assert_called_once()


def test_boot_hold_engages_connecting_when_enabled_with_kill_switch(tmp_path):
    cfg_dir = tmp_path / "cfg"
    settings_dir = cfg_dir / "plugin_settings"
    settings_dir.mkdir(parents=True)
    (settings_dir / "vpn_a.json").write_text(
        json.dumps(
            {
                "mode": "managed_service",
                "kill_switch": True,
                "bypass_rules": ["10.99.0.0/16"],
                "bypass_local_targets": True,
                "route_remote_arr": False,
            }
        ),
        encoding="utf-8",
    )
    installations = {"vpn_a": _egress_installation("vpn_a", kind=EGRESS_PROXY)}
    fake_router = mock.MagicMock()
    fake_args = SimpleNamespace(config_dir=str(cfg_dir))
    fake_get_args = types.ModuleType("app.get_args")
    fake_get_args.args = fake_args

    with (
        mock.patch.dict(sys.modules, {"app.get_args": fake_get_args}),
        mock.patch(
            "provider_hub.state.load_state",
            return_value={"installations": installations},
        ),
        mock.patch.object(
            egress_kind_mod, "_get_egress_router", return_value=fake_router
        ),
    ):
        held = egress_kind_mod.boot_hold_if_configured()
        assert held == "vpn_a"
        fake_router.activate_boot_hold.assert_called_once()
        args_call, kwargs_call = fake_router.activate_boot_hold.call_args
        assert args_call[0] == "vpn_a"
        assert kwargs_call["kill_switch"] is True
        assert kwargs_call["bypass_rules"] == ["10.99.0.0/16"]


def test_pool_restart_all_after_drain():
    pool = WorkerPool()
    assert pool.restart_all_after_drain() == 0
    pool.close()


def test_host_egress_call_apply_route_triggers_restart_only_on_ks_transition():
    egress_router_mod = pytest.importorskip("provider_hub.egress_router")
    router = egress_router_mod.EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        installations = {
            "vpn_a": _egress_installation("vpn_a", kind=EGRESS_PROXY),
            "vpn_b": _egress_installation("vpn_b", kind=EGRESS_PROXY),
        }
        with (
            mock.patch.object(
                egress_router_mod, "get_egress_router", return_value=router
            ),
            mock.patch(
                "provider_hub.capabilities.live_row",
                side_effect=lambda pid: installations.get(pid),
            ),
            mock.patch("provider_hub.capabilities.live_active", return_value=True),
            mock.patch.object(
                egress_kind_mod, "restart_network_workers_after_drain"
            ) as restart_mock,
        ):
            # 1. OFF -> ON (Kill-Switch True): triggers exactly 1 restart_after_drain
            snap1 = host_ops.host_egress_call(
                {
                    "op": "apply_route",
                    "route": {
                        "mode": "external_proxy",
                        "proxy_url": "http://127.0.0.1:8888",
                        "kill_switch": True,
                    },
                },
                10.0,
                caller_id="vpn_a",
            )
            assert snap1["state"] == "active"
            assert snap1["kill_switch"] is True
            assert restart_mock.call_count == 1

            # 2. Upstream server swap while Kill-Switch remains ON: ZERO worker restarts
            snap2 = host_ops.host_egress_call(
                {
                    "op": "apply_route",
                    "route": {
                        "mode": "external_proxy",
                        "proxy_url": "http://127.0.0.1:8889",
                        "kill_switch": True,
                    },
                },
                10.0,
                caller_id="vpn_a",
            )
            assert snap2["state"] == "active"
            assert restart_mock.call_count == 1

            # 3. Another egress_proxy plugin cannot hijack active route
            with pytest.raises(host_ops.HostCallError) as exc_info:
                host_ops.host_egress_call(
                    {
                        "op": "apply_route",
                        "route": {
                            "mode": "external_proxy",
                            "proxy_url": "http://127.0.0.1:9999",
                            "kill_switch": True,
                        },
                    },
                    10.0,
                    caller_id="vpn_b",
                )
            assert exc_info.value.code == "conflict"

            # 3b. Another egress_proxy plugin also cannot disable vpn_a's active route
            with pytest.raises(host_ops.HostCallError) as disable_exc:
                host_ops.host_egress_call(
                    {
                        "op": "apply_route",
                        "route": {"mode": "disabled", "kill_switch": False},
                    },
                    10.0,
                    caller_id="vpn_b",
                )
            assert disable_exc.value.code == "conflict"

            # 4. Kill-Switch ON -> OFF: triggers 1 restart_after_drain
            snap3 = host_ops.host_egress_call(
                {
                    "op": "apply_route",
                    "route": {
                        "mode": "external_proxy",
                        "proxy_url": "http://127.0.0.1:8889",
                        "kill_switch": False,
                    },
                },
                10.0,
                caller_id="vpn_a",
            )
            assert snap3["kill_switch"] is False
            assert restart_mock.call_count == 2

            # 5. Probe refuses private/loopback URLs
            with pytest.raises(host_ops.HostCallError) as probe_exc:
                host_ops.host_egress_call(
                    {
                        "op": "probe_through_proxy",
                        "url": "http://127.0.0.1:8080/secret",
                    },
                    10.0,
                    caller_id="vpn_a",
                )
            assert probe_exc.value.code == "denied"
    finally:
        router.shutdown()


def test_host_egress_probe_through_proxy_end_to_end():
    egress_router_mod = pytest.importorskip("provider_hub.egress_router")

    class _MockUpstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"ip": "1.1.1.1", "country": "NL"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()
    router = egress_router_mod.EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            egress_router_mod.EgressRoute(
                plugin_id="vpn_a",
                mode="external_proxy",
                upstream_proxy_url=f"http://127.0.0.1:{upstream.server_address[1]}",
                kill_switch=True,
            )
        )
        with (
            mock.patch.object(
                egress_router_mod, "get_egress_router", return_value=router
            ),
            mock.patch(
                "provider_hub.capabilities.live_row",
                return_value=_egress_installation("vpn_a"),
            ),
        ):
            with mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
                res = host_ops.host_egress_call(
                    {
                        "op": "probe_through_proxy",
                        "url": "http://1.1.1.1/json",
                        "timeout_seconds": 5,
                    },
                    10.0,
                    caller_id="vpn_a",
                )
            assert res["ok"] is True
            assert res["status_code"] == 200
            assert res["json"] == {"ip": "1.1.1.1", "country": "NL"}
    finally:
        router.shutdown()
        upstream.shutdown()
        upstream.server_close()


def test_worker_egress_binding_sanitizes_colons_and_authenticates_live():
    import base64
    import socket
    from urllib.parse import urlsplit

    egress_router_mod = pytest.importorskip("provider_hub.egress_router")

    class _MockUpstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok-worker"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    router = egress_router_mod.EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            egress_router_mod.EgressRoute(
                plugin_id="vpn_a",
                mode="external_proxy",
                upstream_proxy_url=f"http://127.0.0.1:{upstream.server_address[1]}",
                kill_switch=True,
            )
        )
        proxy_url, port, ks = egress_kind_mod.worker_egress_binding(
            "provider:demo:123", kind="subtitle_provider", router=router
        )
        assert proxy_url is not None and port == router.port and ks is True
        parsed = urlsplit(proxy_url)
        assert parsed.username is not None and ":" not in parsed.username
        auth = base64.b64encode(
            f"{parsed.username}:{parsed.password}".encode("utf-8")
        ).decode("ascii")
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
            s.sendall(
                (
                    f"GET http://1.1.1.1/ping HTTP/1.1\r\n"
                    f"Host: 1.1.1.1\r\n"
                    f"Proxy-Authorization: Basic {auth}\r\n\r\n"
                ).encode("latin-1")
            )
            resp = s.recv(4096)
        assert b" 200 " in resp.split(b"\r\n", 1)[0]
    finally:
        router.shutdown()
        upstream.shutdown()
        upstream.server_close()


def test_overlapping_plain_provider_clients_keep_distinct_tokens_and_survive_deregister():
    import base64
    from urllib.parse import urlsplit

    from provider_hub import worker as hub_worker

    egress_router_mod = pytest.importorskip("provider_hub.egress_router")
    router = egress_router_mod.EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            egress_router_mod.EgressRoute(
                plugin_id="vpn_a",
                mode="external_proxy",
                upstream_proxy_url="http://127.0.0.1:8888",
                kill_switch=True,
            )
        )
        c1 = hub_worker.ProviderWorkerClient(
            ["python3", "-c", "pass"], provider_id="demo_prov"
        )
        c2 = hub_worker.ProviderWorkerClient(
            ["python3", "-c", "pass"], provider_id="demo_prov"
        )
        captured_envs: list[dict[str, str]] = []

        def fake_popen(_cmd, **kwargs):
            captured_envs.append(dict(kwargs["env"]))
            proc = mock.MagicMock()
            proc.poll.return_value = None
            return proc

        with (
            mock.patch.object(
                egress_router_mod, "get_egress_router", return_value=router
            ),
            mock.patch.object(c1, "_sandbox_profile", return_value=None),
            mock.patch.object(c2, "_sandbox_profile", return_value=None),
            mock.patch("subprocess.Popen", side_effect=fake_popen),
        ):
            c1.process = c1._spawn({})
            c2.process = c2._spawn({})
            assert c1._egress_worker_id is not None
            assert c2._egress_worker_id is not None
            assert c1._egress_worker_id != c2._egress_worker_id
            assert ":" not in c1._egress_worker_id
            assert ":" not in c2._egress_worker_id

            # Deregister c1 (e.g. finished draining) -> c2's token must remain valid
            c1._deregister()
            p2 = urlsplit(captured_envs[1]["HTTP_PROXY"])
            auth2 = "Basic " + base64.b64encode(
                f"{p2.username}:{p2.password}".encode("utf-8")
            ).decode("ascii")
            assert router._authenticate(auth2) is not None
            p1 = urlsplit(captured_envs[0]["HTTP_PROXY"])
            auth1 = "Basic " + base64.b64encode(
                f"{p1.username}:{p1.password}".encode("utf-8")
            ).decode("ascii")
            assert router._authenticate(auth1) is None
            c2._deregister()
    finally:
        router.shutdown()


def test_detach_replaced_release_preserves_active_egress_route():
    egress_router_mod = pytest.importorskip("provider_hub.egress_router")
    router = egress_router_mod.EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        router.apply_route(
            egress_router_mod.EgressRoute(
                plugin_id="vpn_a",
                mode="external_proxy",
                upstream_proxy_url="http://127.0.0.1:8888",
                kill_switch=True,
            )
        )
        with (
            mock.patch.object(
                egress_router_mod, "get_egress_router", return_value=router
            ),
            mock.patch(
                "provider_hub.kinds.live.LiveWorkerKind.detach", return_value=[]
            ),
            mock.patch.object(
                egress_kind_mod, "restart_network_workers_after_drain"
            ) as restart_mock,
        ):
            # Draining an old release key during live upgrade must NOT disable the route
            egress_kind_mod.EGRESS_PROXY_KIND.detach(
                "vpn_a", withdraw=False, release_key="rel-v1"
            )
            assert router.is_routing_active() is True
            assert restart_mock.call_count == 0

            # Disabling / withdrawing DOES disable the route and rebind workers
            egress_kind_mod.EGRESS_PROXY_KIND.detach("vpn_a", withdraw=True)
            assert router.is_routing_active() is False
            assert restart_mock.call_count == 1
    finally:
        router.shutdown()


def test_apply_route_rebinds_workers_when_activating_or_disabling_without_kill_switch():
    egress_router_mod = pytest.importorskip("provider_hub.egress_router")
    router = egress_router_mod.EgressProxyRouter(local_targets_provider=lambda: [])
    try:
        with (
            mock.patch.object(
                egress_router_mod, "get_egress_router", return_value=router
            ),
            mock.patch(
                "provider_hub.capabilities.live_row",
                return_value=_egress_installation("vpn_a"),
            ),
            mock.patch("provider_hub.capabilities.live_active", return_value=True),
            mock.patch.object(
                egress_kind_mod, "restart_network_workers_after_drain"
            ) as restart_mock,
        ):
            # OFF -> ON with kill_switch=False must still rebind existing resident workers
            host_ops.host_egress_call(
                {
                    "op": "apply_route",
                    "route": {
                        "mode": "external_proxy",
                        "proxy_url": "http://127.0.0.1:8888",
                        "kill_switch": False,
                    },
                },
                10.0,
                caller_id="vpn_a",
            )
            assert restart_mock.call_count == 1

            # Swapping upstream server while active + kill_switch=False triggers ZERO restarts
            host_ops.host_egress_call(
                {
                    "op": "apply_route",
                    "route": {
                        "mode": "external_proxy",
                        "proxy_url": "http://127.0.0.1:8889",
                        "kill_switch": False,
                    },
                },
                10.0,
                caller_id="vpn_a",
            )
            assert restart_mock.call_count == 1

            # ON (kill_switch=False) -> OFF rebinds workers back to direct
            host_ops.host_egress_call(
                {
                    "op": "apply_route",
                    "route": {"mode": "disabled", "kill_switch": False},
                },
                10.0,
                caller_id="vpn_a",
            )
            assert restart_mock.call_count == 2
    finally:
        router.shutdown()
