# coding=utf-8
"""Tests for the native ``(archive, daemon)`` runtime, loopback front, and managed service wiring."""

from __future__ import annotations

import hashlib
import http.client
import http.server
import io
import json
import pickle
import sys
import tarfile
import threading
import time
import urllib.parse

import pytest

from provider_hub import capabilities, endpoints, leases, managed_services, state
from provider_hub.kinds import SERVICE, get_kind
from provider_hub.runtime import archive_daemon, archive_store
from provider_hub.runtime.archive_daemon import ArchivePrereqError, LocalFrontRuntime
from provider_hub.runtime.pool import PoolLimits, WorkerPool, WorkerState
from secret_store.scrub import scrub_text


def _stub_script() -> bytes:
    return (
        f"#!{sys.executable}\n"
        "import http.server, json, os, signal, sys\n"
        "host = os.environ.get('HOST', '127.0.0.1')\n"
        "port = int(os.environ.get('PORT', '0'))\n"
        "env_dump = {k: v for k, v in os.environ.items() if 'SECRET' in k or 'APIKEY' in k}\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        code = 404 if self.path == '/health' and os.environ.get('STUB_NO_HEALTH') else 200\n"
        "        body = json.dumps({'status': 'ok'}).encode()\n"
        "        self.send_response(code)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def do_POST(self):\n"
        "        n = int(self.headers.get('Content-Length', '0'))\n"
        "        req = json.loads(self.rfile.read(n).decode() or '{}')\n"
        "        body = json.dumps({'status': 'ok', 'echo': req, 'leaked': env_dump}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "srv = http.server.ThreadingHTTPServer((host, port), H)\n"
        "signal.signal(signal.SIGTERM, lambda *_: threading_stop())\n"
        "def threading_stop():\n"
        "    import threading; threading.Thread(target=srv.shutdown, daemon=True).start()\n"
        "srv.serve_forever()\n"
    ).encode("utf-8")


def _stage_stub_archive(
    hub_dir, plugin_id="flaresolverr_native", version="3.5.2", plat="linux-x86_64"
):
    script = _stub_script()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="flaresolverr/flaresolverr")
        info.size = len(script)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(script))
    payload = buf.getvalue()
    asset_info = {
        "url": "https://downloads.example.org/flaresolverr.tar.gz",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
        "format": "tar.gz",
        "entrypoint": "flaresolverr/flaresolverr",
    }
    manifest = {
        "schema_version": 2,
        "id": plugin_id,
        "kind": "service",
        "kind_api": "bazarr.service.v1",
        "name": "FlareSolverr (Native)",
        "version": version,
        "min_host_version": "2.8.0-rc1",
        "platforms": [plat],
        "runtime": {
            "artifact": "archive",
            "process": "daemon",
            "memory_request": 1073741824,
            "archives": {plat: asset_info},
        },
        "provides": ["flaresolverr.v1"],
        "requires": [],
        "permissions": ["binaries", "network"],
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
    from provider_hub.plugin_manifest import parse_plugin_manifest

    parsed = parse_plugin_manifest(manifest)
    asset = parsed.archive_for(plat)
    assert asset is not None

    class _MemResp:
        def __init__(self, data: bytes):
            self._buf = io.BytesIO(data)

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    class _MemOpener:
        def open(self, _req, timeout=None):
            return _MemResp(payload)

    archive_store.download_and_extract(
        hub_dir, plugin_id, version, plat, asset, opener=_MemOpener()
    )
    return manifest, parsed, payload


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.delenv(endpoints.FLARESOLVERR_ENV, raising=False)
    monkeypatch.setattr(state, "provider_hub_dir", lambda: tmp_path)
    monkeypatch.setattr(managed_services, "provider_hub_dir", lambda: tmp_path)
    yield
    managed_services.stop_all_managed_services()
    for lease in leases._LEDGER.select():
        lease.close()
    with leases._MANAGED_LOCK:
        leases._MANAGED.clear()


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_host_prereqs_and_clean_env(tmp_path):
    archive_daemon.check_flaresolverr_host_prereqs(
        which=lambda n: "/usr/bin/Xvfb" if n == "Xvfb" else None, platform_name="linux"
    )
    archive_daemon.check_flaresolverr_host_prereqs(
        which=lambda _n: None, platform_name="win32"
    )
    with pytest.raises(ArchivePrereqError, match="Xvfb is required"):
        archive_daemon.check_flaresolverr_host_prereqs(
            which=lambda _n: None, platform_name="linux"
        )

    env = archive_daemon.build_daemon_env(
        "127.0.0.1",
        18191,
        tmp_path,
        environ={
            "PATH": "/usr/bin",
            "HTTP_PROXY": "http://proxy.internal:3128",
            "SSL_CERT_FILE": "/etc/ssl/custom.pem",
            "TZ": "Europe/Budapest",
            "BAZARR_APIKEY": "top-secret-apikey",  # pragma: allowlist secret
            "AWS_SECRET_ACCESS_KEY": "secret-leak",  # pragma: allowlist secret
        },
        platform_name="linux",
    )
    assert env["HOST"] == "127.0.0.1" and env["PORT"] == "18191"
    assert env["LOG_LEVEL"] == "warning" and env["LOG_HTML"] == "false"
    assert env["HOME"] == str(tmp_path) and env["TMPDIR"] == str(tmp_path)
    assert env["HTTP_PROXY"] == "http://proxy.internal:3128"
    assert env["TZ"] == "Europe/Budapest"
    assert "BAZARR_APIKEY" not in env and "AWS_SECRET_ACCESS_KEY" not in env


def test_local_front_enforces_tokens_revokes_and_scrubs():
    received = []

    class _Upstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            received.append((self.path, self.rfile.read(n)))
            body = b'{"solution":{"status":200}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    up_port = upstream.server_address[1]
    threading.Thread(
        target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    front = LocalFrontRuntime("127.0.0.1", up_port)
    front.start()
    try:
        lease = front.open_lease()
        url = lease.url()
        assert lease.token not in repr(lease)
        with pytest.raises(TypeError):
            pickle.dumps(lease)
        assert lease.token not in scrub_text(f"posting to {url}")

        parsed = urllib.parse.urlsplit(url)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request(
            "POST",
            parsed.path,
            body=b'{"cmd":"request.get"}',
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read()) == {"solution": {"status": 200}}
        assert received == [("/v1", b'{"cmd":"request.get"}')]

        # Wrong token and non-proxy paths are refused with 401.
        for bad_method, bad_path in (
            ("POST", "/v1"),
            ("POST", "/l/" + "x" * 43 + "/v1"),
            ("GET", "/health"),
        ):
            conn.request(bad_method, bad_path)
            r = conn.getresponse()
            r.read()
            assert r.status == 401

        # Closing the lease revokes the token immediately.
        lease.close()
        conn.request(
            "POST",
            parsed.path,
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        revoked = conn.getresponse()
        revoked.read()
        assert revoked.status == 401
        conn.close()
    finally:
        front.close()
        upstream.shutdown()
        upstream.server_close()


def test_managed_archive_service_end_to_end_leases_env_and_idle_stop(
    tmp_path, monkeypatch
):
    manifest, _parsed, _payload = _stage_stub_archive(tmp_path)
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "catalog_sources": {
                    "official": {"id": "official", "enabled": True, "trusted": True}
                },
                "catalog_entries": {},
                "installations": {
                    "flaresolverr_native": {
                        "provider_id": "flaresolverr_native",
                        "kind": SERVICE,
                        "name": "FlareSolverr (Native)",
                        "active_version": "3.5.2",
                        "state": "active",
                        "trusted": True,
                        "enabled": True,
                        "manifest": manifest,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(state_path))
    monkeypatch.setenv(
        "BAZARR_TEST_SECRET", "do-not-leak-to-daemon"
    )  # pragma: allowlist secret

    pool = WorkerPool(PoolLimits())
    try:
        started = managed_services.start_managed_services(
            pool=pool,
            in_container=False,
            which=lambda name: "/usr/bin/Xvfb" if name == "Xvfb" else None,
            platform_name="linux",
            archive_platform="linux-x86_64",
        )
        assert started == ["flaresolverr_native"]
        assert leases.has_managed(capabilities.FLARESOLVERR)

        # Configure short idle timeout and verify lease -> request -> revoke -> idle stop.
        assert managed_services.register_active_service(
            "flaresolverr_native",
            manifest,
            pool=pool,
            idle_timeout=0.15,
            in_container=False,
            which=lambda name: "/usr/bin/Xvfb" if name == "Xvfb" else None,
            platform_name="linux",
            archive_platform="linux-x86_64",
        )
        with leases.open_managed(
            capabilities.FLARESOLVERR, owner="opensubtitles_org"
        ) as lease:
            url = lease.url()
            parsed = urllib.parse.urlsplit(url)
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
            conn.request(
                "POST",
                parsed.path,
                body=json.dumps(
                    {"cmd": "request.get", "url": "https://example.org"}
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read())
            conn.close()
            assert resp.status == 200
            assert body["echo"]["cmd"] == "request.get"
            assert body["leaked"] == {}

        assert _wait_for(
            lambda: pool.state("service:flaresolverr_native") is WorkerState.STOPPED,
            timeout=5.0,
        )

        # Uninstall cleans up archive tree too.
        managed_services.remove_managed_service("flaresolverr_native")
        assert not (tmp_path / "archives" / "flaresolverr_native").exists()
        assert not leases.has_managed(capabilities.FLARESOLVERR)
    finally:
        managed_services.stop_all_managed_services()
        pool.close()


def test_service_kind_smoke_test_downloads_verifies_and_checks_prereqs(
    tmp_path, monkeypatch
):
    manifest, _parsed, payload = _stage_stub_archive(tmp_path)
    # Remove staged archive so smoke_test performs a real download_and_extract pass.
    archive_store.remove_plugin_archives(tmp_path, "flaresolverr_native")

    monkeypatch.setattr(
        "provider_hub.compatibility.host_platform", lambda: "linux-x86_64"
    )
    monkeypatch.setattr(
        archive_daemon, "check_flaresolverr_host_prereqs", lambda **kw: None
    )

    calls = []

    class _MemResp:
        def __init__(self, data: bytes):
            self._buf = io.BytesIO(data)

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    class _MemOpener:
        def open(self, req, timeout=None):
            calls.append(req.full_url)
            return _MemResp(payload)

    monkeypatch.setattr(archive_store, "_default_opener", lambda: _MemOpener())

    class _Validated:
        raw = manifest

    kind = get_kind(SERVICE)
    kind.smoke_test(_Validated(), tmp_path, None)
    assert len(calls) == 1
    assert archive_store.archive_dir(
        tmp_path, "flaresolverr_native", "3.5.2", "linux-x86_64"
    ).is_dir()

    # Missing Xvfb refuses smoke_test before downloading.
    def fail_prereqs(**kw):
        raise ArchivePrereqError("Xvfb missing")

    monkeypatch.setattr(archive_daemon, "check_flaresolverr_host_prereqs", fail_prereqs)
    with pytest.raises(ArchivePrereqError, match="Xvfb missing"):
        kind.smoke_test(_Validated(), tmp_path, None)


def test_archive_daemon_runtime_close_keeps_proc_until_stopped(tmp_path):
    _manifest, parsed, _payload = _stage_stub_archive(tmp_path)
    spec = archive_daemon.flaresolverr_native_spec(parsed, "linux-x86_64")
    rt = archive_daemon.ArchiveDaemonRuntime(spec, root_dir=tmp_path)

    scratch = tmp_path / "runtime" / "flaresolverr_native" / "run-test"
    scratch.mkdir(parents=True)
    stop_calls: list[float] = []

    class _SlowProc:
        def stop(self, grace=None):
            stop_calls.append(float(grace))
            return len(stop_calls) >= 2

    rt._proc = _SlowProc()
    rt._scratch_dir = scratch
    rt._port = 43210
    rt._ready = True
    rt._healthy = True

    rt.close(grace=1.0)
    assert rt.alive is True
    assert rt._proc is not None
    assert scratch.exists()

    rt.close(grace=0.0)
    assert stop_calls == [1.0, 0.0]
    assert rt.alive is False
    assert rt._proc is None
    assert not scratch.exists()
