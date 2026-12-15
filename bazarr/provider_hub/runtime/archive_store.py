# coding=utf-8
"""Verified prebuilt archive storage for ``(archive, daemon)`` plugins.

Downloads are streamed directly to a temporary staging directory with:
- HTTPS-only requests and HTTPS-only redirect validation,
- exact byte count and SHA-256 verification before any archive extraction,
- safe path-traversal, symlink, special-file, member-count, and uncompressed-byte limits,
- a tamper-evident file tree stamp verified before every daemon start.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import ntpath
import os
import posixpath
import shutil
import stat
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile

from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from ..plugin_manifest import ARCHIVE_SHA256_RE, PLATFORMS, PLUGIN_ID_RE, ArchiveAsset

__all__ = [
    "ARCHIVE_DIR",
    "ArchiveStoreError",
    "DOWNLOAD_CHUNK_BYTES",
    "MAX_MEMBERS",
    "MAX_UNCOMPRESSED_BYTES",
    "MIN_FREE_FLOOR_BYTES",
    "MIN_FREE_MULTIPLIER",
    "RUNTIME_DIR",
    "STAMP_FILENAME",
    "archive_dir",
    "download_and_extract",
    "remove_plugin_archives",
    "runtime_dir",
    "verify_extracted",
]

ARCHIVE_DIR = "archives"
RUNTIME_DIR = "runtime"
STAMP_FILENAME = ".bazarr-archive-stamp.json"

MAX_MEMBERS = 25_000
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
DOWNLOAD_CHUNK_BYTES = 256 * 1024
MIN_FREE_MULTIPLIER = 3
MIN_FREE_FLOOR_BYTES = 1024 * 1024 * 1024  # 1 GiB


class ArchiveStoreError(RuntimeError):
    """Raised when downloading, extracting, or verifying a plugin archive fails."""


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse any redirect that leaves HTTPS or embeds credentials."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is None:
            return None
        parsed = urlsplit(next_req.full_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ArchiveStoreError(
                "archive download redirected to a non-HTTPS or unsafe URL"
            )
        return next_req


def _default_opener():
    return urllib.request.build_opener(_HttpsOnlyRedirectHandler())


def _validate_version_segment(version: str) -> str:
    if (
        not isinstance(version, str)
        or not version
        or version in (".", "..")
        or "/" in version
        or "\\" in version
        or "\x00" in version
    ):
        raise ValueError(f"unsafe version path segment: {version!r}")
    return version


def archive_dir(root: Path, plugin_id: str, version: str, plat: str) -> Path:
    """Return the verified archive destination directory under ``root``."""
    if not PLUGIN_ID_RE.fullmatch(str(plugin_id)):
        raise ValueError(f"unsafe plugin id: {plugin_id!r}")
    _validate_version_segment(version)
    if plat not in PLATFORMS or plat == "any":
        raise ValueError(f"unsupported archive platform: {plat!r}")
    resolved_root = Path(root).resolve()
    target = (resolved_root / ARCHIVE_DIR / plugin_id / version / plat).resolve()
    if resolved_root not in target.parents:
        raise ValueError("archive path escapes root")
    return target


def runtime_dir(root: Path, plugin_id: str) -> Path:
    """Return the runtime scratch directory for ``plugin_id`` under ``root``."""
    if not PLUGIN_ID_RE.fullmatch(str(plugin_id)):
        raise ValueError(f"unsafe plugin id: {plugin_id!r}")
    resolved_root = Path(root).resolve()
    target = (resolved_root / RUNTIME_DIR / plugin_id).resolve()
    if resolved_root not in target.parents:
        raise ValueError("runtime path escapes root")
    return target


def _safe_member_parts(raw_name: str) -> tuple[str, ...]:
    if not isinstance(raw_name, str) or "\x00" in raw_name or "\\" in raw_name:
        raise ArchiveStoreError(f"archive member name is invalid: {raw_name!r}")
    if raw_name.startswith("/") or ntpath.splitdrive(raw_name)[0]:
        raise ArchiveStoreError(f"archive member uses an absolute path: {raw_name!r}")
    parts = [part for part in raw_name.split("/") if part not in ("", ".")]
    if any(part == ".." or ":" in part for part in parts):
        raise ArchiveStoreError(f"archive member escapes destination: {raw_name!r}")
    return tuple(parts)


def _assert_within_dest(dest_root_resolved: Path, target: Path, raw_name: str) -> None:
    resolved = target.resolve()
    if resolved == dest_root_resolved or dest_root_resolved not in resolved.parents:
        raise ArchiveStoreError(f"archive member escapes destination: {raw_name!r}")


def _ensure_parent_dirs_real(base: Path, target: Path) -> None:
    rel = target.relative_to(base)
    cursor = base
    for part in rel.parts[:-1]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ArchiveStoreError(
                f"archive contains symlinked parent directory: {part}"
            )
        cursor.mkdir(exist_ok=True)


def _check_symlink_target(dest_root: Path, link_path: Path, link_target: str) -> None:
    if (
        not link_target
        or "\x00" in link_target
        or "\\" in link_target
        or link_target.startswith("/")
    ):
        raise ArchiveStoreError(
            f"archive symlink target escapes destination: {link_target!r}"
        )
    rel_parent = link_path.parent.relative_to(dest_root).as_posix()
    joined = posixpath.normpath(
        link_target if rel_parent == "." else posixpath.join(rel_parent, link_target)
    )
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        raise ArchiveStoreError(
            f"archive symlink target escapes destination: {link_target!r}"
        )
    candidate = (link_path.parent / link_target).resolve()
    if candidate != dest_root and dest_root not in candidate.parents:
        raise ArchiveStoreError(
            f"archive symlink target escapes destination: {link_target!r}"
        )


def _extract_tar_gz(archive_path: Path, dest_root: Path) -> None:
    members = 0
    total_bytes = 0
    symlinks: list[tuple[Path, str]] = []
    dest_root_resolved = dest_root.resolve()
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            for info in tar:
                members += 1
                if members > MAX_MEMBERS:
                    raise ArchiveStoreError(
                        f"archive exceeds maximum member count ({MAX_MEMBERS})"
                    )
                parts = _safe_member_parts(info.name)
                if not parts:
                    continue
                target = dest_root.joinpath(*parts)
                _assert_within_dest(dest_root_resolved, target, info.name)
                if info.issym():
                    if info.name.endswith("/"):
                        raise ArchiveStoreError(
                            "invalid symlink directory entry in archive"
                        )
                    _ensure_parent_dirs_real(dest_root, target)
                    symlinks.append((target, info.linkname))
                    continue
                if (
                    info.islnk()
                    or info.ischr()
                    or info.isblk()
                    or info.isfifo()
                    or info.isdev()
                ):
                    raise ArchiveStoreError(
                        f"archive contains unsupported special entry: {info.name}"
                    )
                if info.isdir():
                    _ensure_parent_dirs_real(dest_root, target)
                    if target.is_symlink():
                        raise ArchiveStoreError(
                            f"archive directory collides with symlink: {info.name}"
                        )
                    target.mkdir(exist_ok=True)
                    continue
                if not info.isreg():
                    raise ArchiveStoreError(
                        f"archive contains unsupported entry type: {info.name}"
                    )
                _ensure_parent_dirs_real(dest_root, target)
                if target.is_symlink():
                    raise ArchiveStoreError(
                        f"archive file collides with symlink: {info.name}"
                    )
                src = tar.extractfile(info)
                if src is None:
                    raise ArchiveStoreError(
                        f"could not read archive member: {info.name}"
                    )
                with src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_UNCOMPRESSED_BYTES:
                            raise ArchiveStoreError(
                                f"archive exceeds uncompressed limit ({MAX_UNCOMPRESSED_BYTES} bytes)"
                            )
                        dst.write(chunk)
                if os.name != "nt":
                    mode = 0o755 if (info.mode & stat.S_IXUSR) else 0o644
                    os.chmod(target, mode)
        for link_path, link_target in symlinks:
            _check_symlink_target(dest_root, link_path, link_target)
            os.symlink(link_target, link_path)
    except (tarfile.TarError, EOFError, OSError) as error:
        if isinstance(error, ArchiveStoreError):
            raise
        raise ArchiveStoreError(f"failed to extract tar.gz archive: {error}") from error


def _extract_zip(archive_path: Path, dest_root: Path) -> None:
    members = 0
    total_bytes = 0
    dest_root_resolved = dest_root.resolve()
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                members += 1
                if members > MAX_MEMBERS:
                    raise ArchiveStoreError(
                        f"archive exceeds maximum member count ({MAX_MEMBERS})"
                    )
                mode_bits = (info.external_attr >> 16) & 0o170000
                if mode_bits == 0o120000:
                    raise ArchiveStoreError(
                        f"zip archive contains disallowed symlink: {info.filename}"
                    )
                parts = _safe_member_parts(info.filename)
                if not parts:
                    continue
                target = dest_root.joinpath(*parts)
                _assert_within_dest(dest_root_resolved, target, info.filename)
                if info.is_dir():
                    _ensure_parent_dirs_real(dest_root, target)
                    target.mkdir(exist_ok=True)
                    continue
                _ensure_parent_dirs_real(dest_root, target)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_UNCOMPRESSED_BYTES:
                            raise ArchiveStoreError(
                                f"archive exceeds uncompressed limit ({MAX_UNCOMPRESSED_BYTES} bytes)"
                            )
                        dst.write(chunk)
                if os.name != "nt":
                    unix_mode = (info.external_attr >> 16) & 0o777
                    mode = 0o755 if (unix_mode & stat.S_IXUSR) else 0o644
                    os.chmod(target, mode)
    except (zipfile.BadZipFile, RuntimeError, EOFError, OSError) as error:
        if isinstance(error, ArchiveStoreError):
            raise
        raise ArchiveStoreError(f"failed to extract zip archive: {error}") from error


def _hash_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _snapshot_tree(extracted_root: Path) -> dict[str, list[Any]]:
    files: dict[str, list[Any]] = {}
    for current_root, dirnames, filenames in os.walk(extracted_root, followlinks=False):
        dirnames[:] = sorted(
            name for name in dirnames if not (Path(current_root) / name).is_symlink()
        )
        cur = Path(current_root)
        for name in sorted(filenames):
            if cur == extracted_root and name == STAMP_FILENAME:
                continue
            path = cur / name
            if path.is_symlink():
                _check_symlink_target(extracted_root, path, os.readlink(path))
                continue
            if not path.is_file():
                raise ArchiveStoreError(
                    f"unexpected non-regular file in archive tree: {name}"
                )
            rel = path.relative_to(extracted_root).as_posix()
            size, sha = _hash_file(path)
            files[rel] = [size, sha]
    return files


def _write_stamp(extracted_root: Path, plat: str, asset: ArchiveAsset) -> None:
    entry = extracted_root / PurePosixPath(asset.entrypoint)
    if entry.is_symlink() or not entry.is_file():
        raise ArchiveStoreError(
            f"archive entrypoint is missing or invalid: {asset.entrypoint}"
        )
    if extracted_root not in entry.resolve().parents:
        raise ArchiveStoreError(
            f"archive entrypoint escapes archive directory: {asset.entrypoint}"
        )
    if os.name != "nt":
        os.chmod(entry, 0o750)
    files = _snapshot_tree(extracted_root)
    if asset.entrypoint not in files:
        raise ArchiveStoreError(
            f"archive entrypoint is not recorded as a regular file: {asset.entrypoint}"
        )
    stamp = {
        "schema_version": 1,
        "archive_sha256": asset.sha256,
        "platform": plat,
        "entrypoint": asset.entrypoint,
        "entrypoint_sha256": files[asset.entrypoint][1],
        "file_count": len(files),
        "files": files,
    }
    (extracted_root / STAMP_FILENAME).write_text(
        json.dumps(stamp, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )


def _download_verified(
    asset: ArchiveAsset, dest_file: Path, *, opener, timeout: float
) -> None:
    parsed = urlsplit(asset.url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ArchiveStoreError(
            "archive URL must be HTTPS without embedded credentials"
        )
    request = urllib.request.Request(
        asset.url, headers={"User-Agent": "Bazarr+-Provider-Hub/2"}
    )
    resolved_opener = opener or _default_opener()
    hasher = hashlib.sha256()
    received = 0
    try:
        with (
            resolved_opener.open(request, timeout=timeout) as response,
            open(dest_file, "wb") as out,
        ):
            while True:
                chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                received += len(chunk)
                if received > asset.size:
                    raise ArchiveStoreError(
                        f"downloaded archive exceeded declared size ({asset.size} bytes)"
                    )
                hasher.update(chunk)
                out.write(chunk)
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        TimeoutError,
    ) as error:
        if isinstance(error, ArchiveStoreError):
            raise
        raise ArchiveStoreError(f"archive download failed: {error}") from error
    if received != asset.size:
        raise ArchiveStoreError(
            f"downloaded archive size mismatch: expected {asset.size}, got {received}"
        )
    digest = hasher.hexdigest()
    if digest != asset.sha256:
        raise ArchiveStoreError("downloaded archive SHA-256 verification failed")


def download_and_extract(
    root: Path,
    plugin_id: str,
    version: str,
    plat: str,
    asset: ArchiveAsset,
    *,
    opener=None,
    timeout: float = 300.0,
) -> Path:
    """Download, verify, and extract ``asset`` into its immutable destination directory."""
    target = archive_dir(root, plugin_id, version, plat)
    if target.exists():
        try:
            verify_extracted(root, plugin_id, version, plat, asset)
            return target
        except ArchiveStoreError:
            shutil.rmtree(target, ignore_errors=True)

    target.parent.mkdir(parents=True, exist_ok=True)
    archives_root = Path(root).resolve() / ARCHIVE_DIR
    archives_root.mkdir(parents=True, exist_ok=True)
    required_free = max(asset.size * MIN_FREE_MULTIPLIER, MIN_FREE_FLOOR_BYTES)
    free_bytes = shutil.disk_usage(archives_root).free
    if free_bytes < required_free:
        raise ArchiveStoreError(
            f"insufficient disk space for archive install ({free_bytes} bytes free, need {required_free})"
        )

    stage_root = Path(
        tempfile.mkdtemp(prefix=f".stage-{plugin_id}-", dir=str(archives_root))
    )
    try:
        ext = ".tar.gz" if asset.format == "tar.gz" else ".zip"
        archive_file = stage_root / f"download{ext}"
        extracted_root = stage_root / "extracted"
        extracted_root.mkdir(parents=True, exist_ok=True)
        _download_verified(asset, archive_file, opener=opener, timeout=timeout)
        if asset.format == "tar.gz":
            _extract_tar_gz(archive_file, extracted_root)
        elif asset.format == "zip":
            _extract_zip(archive_file, extracted_root)
        else:
            raise ArchiveStoreError(f"unsupported archive format: {asset.format}")
        _write_stamp(extracted_root, plat, asset)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        shutil.move(str(extracted_root), str(target))
        verify_extracted(root, plugin_id, version, plat, asset)
        return target
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def verify_extracted(
    root: Path, plugin_id: str, version: str, plat: str, asset: ArchiveAsset
) -> Path:
    """Verify extracted archive integrity before starting the native daemon. Returns entrypoint path."""
    target = archive_dir(root, plugin_id, version, plat)
    if not target.is_dir():
        raise ArchiveStoreError("archive directory is missing")
    stamp_path = target / STAMP_FILENAME
    if stamp_path.is_symlink() or not stamp_path.is_file():
        raise ArchiveStoreError("archive integrity stamp is missing")
    try:
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ArchiveStoreError("archive integrity stamp is unreadable") from error
    if not isinstance(stamp, dict):
        raise ArchiveStoreError("archive integrity stamp is malformed")
    if (
        stamp.get("archive_sha256") != asset.sha256
        or stamp.get("platform") != plat
        or stamp.get("entrypoint") != asset.entrypoint
        or not ARCHIVE_SHA256_RE.fullmatch(str(stamp.get("entrypoint_sha256") or ""))
    ):
        raise ArchiveStoreError("archive integrity stamp does not match manifest pin")
    recorded = stamp.get("files")
    if not isinstance(recorded, dict) or stamp.get("file_count") != len(recorded):
        raise ArchiveStoreError("archive integrity stamp file list is malformed")

    entry = target / PurePosixPath(asset.entrypoint)
    if entry.is_symlink() or not entry.is_file():
        raise ArchiveStoreError("archive entrypoint is missing")
    if target not in entry.resolve().parents:
        raise ArchiveStoreError("archive entrypoint escapes archive directory")

    actual = _snapshot_tree(target)
    if actual != recorded:
        raise ArchiveStoreError("archive contents changed on disk; refusing to start")
    if os.name != "nt" and not os.access(entry, os.X_OK):
        os.chmod(entry, 0o750)
    return entry


def remove_plugin_archives(root: Path, plugin_id: str) -> None:
    """Remove all staged/extracted archive directories and runtime scratch dirs for ``plugin_id``."""
    if not PLUGIN_ID_RE.fullmatch(str(plugin_id)):
        raise ValueError(f"unsafe plugin id: {plugin_id!r}")
    resolved_root = Path(root).resolve()
    for folder in (ARCHIVE_DIR, RUNTIME_DIR):
        base = resolved_root / folder
        target = (base / plugin_id).resolve()
        if target.parent == base and target.exists():
            shutil.rmtree(target, ignore_errors=True)
