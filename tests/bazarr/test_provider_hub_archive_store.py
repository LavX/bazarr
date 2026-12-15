# coding=utf-8
"""Tests for verified ``(archive, daemon)`` binary storage, bounds, and tamper checks."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import tarfile
import zipfile

from collections import namedtuple
from pathlib import Path

import pytest

from provider_hub.plugin_manifest import ArchiveAsset
from provider_hub.runtime import archive_store
from provider_hub.runtime.archive_store import ArchiveStoreError


def _make_tar_gz(
    dest: Path, entries: dict[str, bytes], *, exec_names=("app/app",)
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel, data in entries.items():
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mode = 0o755 if rel in exec_names else 0o644
            tar.addfile(info, io.BytesIO(data))
    payload = buf.getvalue()
    dest.write_bytes(payload)
    return payload


def _make_zip(
    dest: Path, entries: dict[str, bytes], *, exec_names=("app/app.exe",)
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in entries.items():
            info = zipfile.ZipInfo(rel)
            unix_mode = 0o755 if rel in exec_names else 0o644
            info.external_attr = (stat.S_IFREG | unix_mode) << 16
            zf.writestr(info, data)
    payload = buf.getvalue()
    dest.write_bytes(payload)
    return payload


class _FakeOpener:
    def __init__(
        self, payload: bytes, *, chunk_size: int = 17, error: Exception | None = None
    ):
        self.payload = payload
        self.chunk_size = chunk_size
        self.error = error
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return _FakeResponse(self.payload, chunk_size=self.chunk_size)


class _FakeResponse:
    def __init__(self, data: bytes, *, chunk_size: int):
        self._buf = io.BytesIO(data)
        self._chunk = chunk_size

    def read(self, n=-1):
        return self._buf.read(min(n, self._chunk) if n > 0 else self._chunk)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def _asset(
    payload: bytes, *, fmt: str = "tar.gz", entrypoint: str = "app/app", **overrides
) -> ArchiveAsset:
    values = {
        "url": "https://downloads.example.org/release/app.bin",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
        "format": fmt,
        "entrypoint": entrypoint,
    }
    values.update(overrides)
    return ArchiveAsset(**values)


def test_download_extract_and_verify_tar_gz_is_idempotent_and_detects_tampering(
    tmp_path,
):
    hub = tmp_path / "hub"
    hub.mkdir()
    src = tmp_path / "app.tar.gz"
    payload = _make_tar_gz(
        src, {"app/app": b"#!/bin/sh\necho hi\n", "app/data.txt": b"v1"}
    )
    asset = _asset(payload)
    opener = _FakeOpener(payload)

    dest = archive_store.download_and_extract(
        hub, "demo_svc", "1.0.0", "linux-x86_64", asset, opener=opener
    )
    assert opener.calls == 1
    assert dest == archive_store.archive_dir(hub, "demo_svc", "1.0.0", "linux-x86_64")

    entry = archive_store.verify_extracted(
        hub, "demo_svc", "1.0.0", "linux-x86_64", asset
    )
    assert entry == (dest / "app" / "app").resolve()
    if os.name != "nt":
        assert os.access(entry, os.X_OK)

    # Re-calling with verified tree on disk skips download.
    archive_store.download_and_extract(
        hub, "demo_svc", "1.0.0", "linux-x86_64", asset, opener=opener
    )
    assert opener.calls == 1

    # Tampering with an extracted file refuses verification.
    (dest / "app" / "data.txt").write_bytes(b"tampered")
    with pytest.raises(ArchiveStoreError, match="changed on disk"):
        archive_store.verify_extracted(hub, "demo_svc", "1.0.0", "linux-x86_64", asset)

    # Dropping an unexpected file refuses verification too.
    (dest / "app" / "data.txt").write_bytes(b"v1")
    (dest / "app" / "injected.so").write_bytes(b"\x7fELF")
    with pytest.raises(ArchiveStoreError, match="changed on disk"):
        archive_store.verify_extracted(hub, "demo_svc", "1.0.0", "linux-x86_64", asset)

    archive_store.remove_plugin_archives(hub, "demo_svc")
    assert not (hub / "archives" / "demo_svc").exists()


def test_download_extract_and_verify_zip(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    payload = _make_zip(
        tmp_path / "app.zip", {"app/app.exe": b"MZ", "app/sub/cfg.json": b"{}"}
    )
    asset = _asset(payload, fmt="zip", entrypoint="app/app.exe")
    opener = _FakeOpener(payload)

    dest = archive_store.download_and_extract(
        hub, "demo_svc", "1.0.0", "windows-x86_64", asset, opener=opener
    )
    entry = archive_store.verify_extracted(
        hub, "demo_svc", "1.0.0", "windows-x86_64", asset
    )
    assert entry == dest / "app" / "app.exe"
    assert (dest / "app" / "sub" / "cfg.json").read_bytes() == b"{}"


def test_size_and_hash_mismatches_fail_before_extraction(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    payload = _make_tar_gz(tmp_path / "app.tar.gz", {"app/app": b"binary"})

    # Oversized stream aborts.
    small_asset = _asset(payload, size=len(payload) - 2)
    with pytest.raises(ArchiveStoreError, match="exceeded declared size"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            small_asset,
            opener=_FakeOpener(payload),
        )

    # Truncated stream fails.
    large_asset = _asset(payload, size=len(payload) + 10)
    with pytest.raises(ArchiveStoreError, match="size mismatch"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            large_asset,
            opener=_FakeOpener(payload),
        )

    # Wrong SHA-256 fails.
    bad_hash = _asset(payload, sha256="0" * 64)
    with pytest.raises(ArchiveStoreError, match="SHA-256 verification failed"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            bad_hash,
            opener=_FakeOpener(payload),
        )

    assert not archive_store.archive_dir(
        hub, "demo_svc", "1.0.0", "linux-x86_64"
    ).exists()


def test_https_redirect_handler_rejects_downgrade_or_credentials():
    import urllib.request

    handler = archive_store._HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://downloads.example.org/file.tar.gz")
    headers = {}

    with pytest.raises(ArchiveStoreError, match="non-HTTPS"):
        handler.redirect_request(
            req, None, 302, "Found", headers, "http://mirror.example.org/file.tar.gz"
        )
    with pytest.raises(ArchiveStoreError, match="non-HTTPS"):
        handler.redirect_request(
            req,
            None,
            302,
            "Found",
            headers,
            "https://user:pass@mirror.example.org/file.tar.gz",
        )
    allowed = handler.redirect_request(
        req, None, 302, "Found", headers, "https://cdn.example.org/file.tar.gz"
    )
    assert (
        allowed is not None
        and allowed.full_url == "https://cdn.example.org/file.tar.gz"
    )


def test_tar_traversal_symlink_escape_and_limits_are_refused(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()

    # Traversal entry
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="../escape")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"bad"))
    payload = buf.getvalue()
    with pytest.raises(ArchiveStoreError, match="escapes destination"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            _asset(payload),
            opener=_FakeOpener(payload),
        )

    # Symlink escaping destination
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        app_info = tarfile.TarInfo(name="app/app")
        app_info.size = 2
        tar.addfile(app_info, io.BytesIO(b"ok"))
        sym = tarfile.TarInfo(name="app/link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../../etc/passwd"
        tar.addfile(sym)
    payload = buf.getvalue()
    with pytest.raises(ArchiveStoreError, match="symlink target escapes"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            _asset(payload),
            opener=_FakeOpener(payload),
        )

    # Zip symlink refused
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zinfo = zipfile.ZipInfo("app/sym")
        zinfo.external_attr = 0o120777 << 16
        zf.writestr(zinfo, b"../target")
    zpayload = zbuf.getvalue()
    with pytest.raises(ArchiveStoreError, match="symlink"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            _asset(zpayload, fmt="zip", entrypoint="app/sym"),
            opener=_FakeOpener(zpayload),
        )

    # Member count limit & uncompressed size cap
    payload = _make_tar_gz(
        tmp_path / "many.tar.gz", {"app/app": b"12345", "app/extra": b"67890"}
    )
    monkeypatch.setattr(archive_store, "MAX_MEMBERS", 1)
    with pytest.raises(ArchiveStoreError, match="maximum member count"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            _asset(payload),
            opener=_FakeOpener(payload),
        )

    monkeypatch.setattr(archive_store, "MAX_MEMBERS", 100)
    monkeypatch.setattr(archive_store, "MAX_UNCOMPRESSED_BYTES", 6)
    with pytest.raises(ArchiveStoreError, match="uncompressed limit"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            _asset(payload),
            opener=_FakeOpener(payload),
        )


def test_disk_space_guard_refuses_install(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(
        archive_store.shutil, "disk_usage", lambda _p: Usage(1000, 900, 100)
    )
    payload = b"dummy"
    with pytest.raises(ArchiveStoreError, match="insufficient disk space"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "linux-x86_64",
            _asset(payload),
            opener=_FakeOpener(payload),
        )


def test_rejects_windows_drive_letter_members(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("D:evil.exe", b"mz")
    zpayload = zbuf.getvalue()
    with pytest.raises(ArchiveStoreError, match="(absolute|escapes)"):
        archive_store.download_and_extract(
            hub,
            "demo_svc",
            "1.0.0",
            "windows-x86_64",
            _asset(zpayload, fmt="zip", entrypoint="app/app.exe"),
            opener=_FakeOpener(zpayload),
        )


def test_extracted_entrypoint_has_no_world_permissions(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permissions only")
    hub = tmp_path / "hub"
    hub.mkdir()
    payload = _make_tar_gz(
        tmp_path / "pkg.tar.gz",
        {"bin/run": b"#!/bin/sh\necho ok\n"},
        exec_names=("bin/run",),
    )
    asset = _asset(payload, fmt="tar.gz", entrypoint="bin/run")
    archive_store.download_and_extract(
        hub, "demo_svc", "1.0.0", "linux-x86_64", asset, opener=_FakeOpener(payload)
    )
    entry = archive_store.verify_extracted(
        hub, "demo_svc", "1.0.0", "linux-x86_64", asset
    )
    assert (entry.stat().st_mode & 0o007) == 0
    assert (entry.stat().st_mode & 0o700) == 0o700
