"""Safe JSON spillover helpers for payloads larger than the inline control cap.

When a host call or request payload exceeds :data:`SPILLOVER_INLINE_LIMIT`,
large fields are written as compact finite JSON inside the call's private temp
directory (``BAZARR_PLUGIN_TEMP_DIR``), opened with ``O_NOFOLLOW`` and
``dir_fd`` relative descriptors so symlinks and path traversal are refused.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import stat
import uuid

from pathlib import Path
from typing import Any, Mapping

SPILLOVER_INLINE_LIMIT = 512 * 1024
SPILLOVER_MAX_BYTES = 16 * 1024 * 1024
_INLINE_HEADROOM_BYTES = 128
_DEFAULT_KEYS = ("content_b64", "srt_b64", "content", "lines")
_DEFAULT_FILE_KEYS = ("content_file", "payload_file", "result_file")
_PREFIX_RE = re.compile(r"[^A-Za-z0-9_-]+")


class SpilloverError(ValueError):
    """Raised when a spillover filename, directory, or payload is invalid or cannot be written."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _size_label(max_bytes: int) -> str:
    if max_bytes == SPILLOVER_MAX_BYTES:
        return "16 MiB"
    return f"{max_bytes} bytes"


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token}")


def validate_filename(name: Any, field: str = "content_file") -> str:
    """Validate a single-segment relative filename with no separators, traversal, or NUL."""
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 128
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or name in (".", "..")
        or ".." in name
    ):
        raise SpilloverError("invalid", f"{field} must be a relative filename.")
    return name


def read_json(
    temp_dir: str | os.PathLike[str],
    filename: str,
    *,
    field: str = "content_file",
    max_bytes: int = SPILLOVER_MAX_BYTES,
) -> Any:
    """Read and decode a bounded finite JSON spillover file from ``temp_dir``.

    Returns the parsed JSON value (preserving list or dict payloads for callers
    that accept either). Use :func:`unpack_fields` to require a JSON object.
    """
    if temp_dir is None:
        raise SpilloverError("invalid", "Spillover temp directory is unavailable.")
    safe_name = validate_filename(filename, field)
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        dir_fd = os.open(os.fspath(temp_dir), dir_flags)
    except OSError:
        raise SpilloverError("invalid", "Spillover temp directory is invalid.") from None
    file_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        try:
            fd = os.open(safe_name, file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SpilloverError("invalid", "Spillover payload must be a regular file.") from None
            raise SpilloverError("invalid", "Spillover payload file was not found.") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SpilloverError("invalid", "Spillover payload must be a regular file.")
            if st.st_size > max_bytes:
                raise SpilloverError("invalid", f"Spillover payload exceeds {_size_label(max_bytes)}.")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                raw = handle.read(max_bytes + 1)
        finally:
            if fd >= 0:
                os.close(fd)
    finally:
        os.close(dir_fd)
    if len(raw) > max_bytes:
        raise SpilloverError("invalid", f"Spillover payload exceeds {_size_label(max_bytes)}.")
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError):
        raise SpilloverError("invalid", "Spillover payload is not valid JSON.") from None


def write_json(
    temp_dir: str | os.PathLike[str],
    filename: str,
    data: Any,
    *,
    field: str = "content_file",
    max_bytes: int = SPILLOVER_MAX_BYTES,
) -> str:
    """Atomically write ``data`` as compact finite JSON inside ``temp_dir`` and return ``filename``."""
    if temp_dir is None:
        raise SpilloverError("failed", "Spillover temp directory is unavailable.")
    safe_name = validate_filename(filename, field)
    try:
        raw = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise SpilloverError("failed", "Spillover result is not valid finite JSON.") from None
    if len(raw) > max_bytes:
        raise SpilloverError("failed", f"Spillover result exceeds {_size_label(max_bytes)}.")
    root = Path(temp_dir)
    if root.is_symlink():
        raise SpilloverError("failed", "Spillover temp directory is invalid.")
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        raise SpilloverError("failed", "Spillover temp directory is invalid.") from None
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    wflags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    tmp_name = f".{safe_name}.{uuid.uuid4().hex}.tmp"
    try:
        dir_fd = os.open(os.fspath(root), dir_flags)
    except OSError:
        raise SpilloverError("failed", "Spillover temp directory is invalid.") from None
    try:
        fd = -1
        created = False
        try:
            fd = os.open(tmp_name, wflags, 0o600, dir_fd=dir_fd)
            created = True
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(raw)
            os.replace(tmp_name, safe_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            created = False
        except OSError:
            if fd >= 0:
                os.close(fd)
            if created:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
            raise SpilloverError("failed", "Could not write spillover result.") from None
        except BaseException:
            if fd >= 0:
                os.close(fd)
            if created:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)
    return safe_name


def pack_fields(
    temp_dir: str | os.PathLike[str] | None,
    payload: Mapping[str, Any],
    *,
    file_key: str = "content_file",
    keys: tuple[str, ...] = _DEFAULT_KEYS,
    prefix: str = "spill",
    inline_limit: int = SPILLOVER_INLINE_LIMIT,
    max_bytes: int = SPILLOVER_MAX_BYTES,
) -> dict[str, Any]:
    """Return a shallow copy of ``payload``, spilling present ``keys`` when they exceed ``inline_limit``.

    Never mutates ``payload``. If ``file_key`` is already present and not ``None``,
    its filename is validated and inline ``keys`` are rejected as conflicting.
    When ``temp_dir`` is ``None``, combined serialized bytes are enforced to fit
    within ``max_bytes - 128`` and returned inline.
    """
    out = dict(payload)
    existing_file = out.get(file_key)
    if existing_file is not None:
        validate_filename(existing_file, file_key)
        for key in keys:
            if key in out and out[key] is not None:
                raise SpilloverError("invalid", f"Cannot specify both {file_key} and inline field '{key}'.")
        return out

    bundle = {key: out[key] for key in keys if key in out and out[key] is not None}
    if not bundle:
        return out

    try:
        raw_bundle = json.dumps(bundle, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise SpilloverError("invalid", "Spillover payload is not valid finite JSON.") from None

    if temp_dir is None:
        inline_cap = max_bytes - _INLINE_HEADROOM_BYTES if max_bytes > _INLINE_HEADROOM_BYTES else max_bytes
        if len(raw_bundle) > inline_cap:
            raise SpilloverError("invalid", f"Payload exceeds {_size_label(max_bytes)}.")
        return out

    if len(raw_bundle) > max_bytes:
        raise SpilloverError("invalid", f"Spillover payload exceeds {_size_label(max_bytes)}.")
    if len(raw_bundle) <= inline_limit:
        return out

    safe_prefix = _PREFIX_RE.sub("_", str(prefix or "spill")).strip(".")[:48] or "spill"
    if ".." in safe_prefix:
        safe_prefix = "spill"
    filename = f"{safe_prefix}-{uuid.uuid4().hex}.json"
    write_json(temp_dir, filename, bundle, field=file_key, max_bytes=max_bytes)
    for key in bundle:
        out.pop(key, None)
    out[file_key] = filename
    return out


def unpack_fields(
    temp_dir: str | os.PathLike[str] | None,
    payload: Mapping[str, Any],
    *,
    file_keys: tuple[str, ...] = _DEFAULT_FILE_KEYS,
    allowed_keys: tuple[str, ...] = _DEFAULT_KEYS,
    max_bytes: int = SPILLOVER_MAX_BYTES,
) -> dict[str, Any]:
    """Return a shallow copy of ``payload`` with any referenced spillover JSON objects merged in.

    Rejects missing ``temp_dir``, non-object JSON files, keys outside
    ``allowed_keys``, and conflicts with non-``None`` inline values.
    """
    out = dict(payload)
    allowed = set(allowed_keys)
    for fk in file_keys:
        if fk not in out or out[fk] is None:
            continue
        if temp_dir is None:
            raise SpilloverError("invalid", "Spillover temp directory is unavailable.")
        filename = validate_filename(out[fk], fk)
        spilled = read_json(temp_dir, filename, field=fk, max_bytes=max_bytes)
        if not isinstance(spilled, dict):
            raise SpilloverError("invalid", f"Spillover file {fk} must contain a JSON object.")
        for key in spilled:
            if key not in allowed:
                raise SpilloverError("invalid", f"Spillover file {fk} contains unexpected key '{key}'.")
            if key in out and out[key] is not None:
                raise SpilloverError("invalid", f"Spillover file {fk} conflicts with inline field '{key}'.")
        out.update(spilled)
        out.pop(fk, None)
    return out


__all__ = [
    "SPILLOVER_INLINE_LIMIT",
    "SPILLOVER_MAX_BYTES",
    "SpilloverError",
    "pack_fields",
    "read_json",
    "unpack_fields",
    "validate_filename",
    "write_json",
]
