# coding=utf-8
from __future__ import annotations

import errno
import io
import os
import shutil
import threading

import pytest
from dogpile.cache import make_region, register_backend
from dogpile.cache.api import NO_VALUE
from subzero.cache_backends.file import SZFileBackend, _TEMP_PREFIX


def _make_backend(tmp_path, **extra):
    args = {"appname": "sz_test", "app_cache_dir": str(tmp_path)}
    args.update(extra)
    return SZFileBackend(args)


def test_long_cache_keys_hash_to_fixed_length_filenames_and_roundtrip(tmp_path):
    # Exact key shape from issue #973 (139 chars -> 278 hex chars without hashing)
    # plus a 500-char Unicode key.
    issue_key = (
        "subliminal_patch.providers.subsource:query|{<Language: alpha3=fra>} "
        "<Movie [Pooh's Grand Adventure: The Search for Christopher Robin (1997)]>"
    )
    unicode_key = "provider:query|" + ("Árvíztűrő tükörfúrógép " * 25)

    backend = _make_backend(tmp_path)
    backend.set(issue_key, {"hits": [1, 2, 3]})
    backend.set(unicode_key, ["sub-a", "sub-b"])
    backend.sync()

    filenames = backend.all_filenames
    assert len(filenames) == 2
    for fn in filenames:
        base = os.path.basename(fn)
        assert len(base) == 128
        assert not base.startswith(_TEMP_PREFIX)

    # Reload from disk in a fresh backend instance to confirm persistence.
    reloaded = _make_backend(tmp_path)
    assert reloaded.get(issue_key) == {"hits": [1, 2, 3]}
    assert reloaded.get(unicode_key) == ["sub-a", "sub-b"]
    assert reloaded.get("missing-key") is NO_VALUE
    assert reloaded.get_multi([issue_key, "missing-key", unicode_key]) == [
        {"hits": [1, 2, 3]},
        NO_VALUE,
        ["sub-a", "sub-b"],
    ]


def test_bytes_keys_multi_ops_and_invalid_key_type(tmp_path):
    backend = _make_backend(tmp_path)
    backend.set_multi({"k1": "v1", b"k2": "v2"})
    backend.sync()

    assert backend.get(b"k1") == "v1"
    assert backend.get("k2") == "v2"

    backend.delete("k1")
    assert backend.get("k1") is NO_VALUE
    backend.delete_multi([b"k2", "never-existed"])
    assert backend.get("k2") is NO_VALUE

    with pytest.raises(TypeError):
        backend.set(12345, "bad")  # type: ignore[arg-type]


def test_delete_removes_corrupt_entry_without_unpickling(tmp_path):
    backend = _make_backend(tmp_path)
    backend.set("corrupt", "initial")
    backend.sync()

    (path,) = backend.all_filenames
    with open(path, "wb") as handle:
        handle.write(b"not-a-valid-pickle")

    backend.delete("corrupt")
    assert backend.all_filenames == []
    assert backend.get("corrupt") is NO_VALUE


def test_sync_skips_oversized_raw_buffer_entry_without_wedging_cache(tmp_path, caplog):
    backend = _make_backend(tmp_path)
    backend.set("before", "ok-before")
    # Simulate an unwritable oversized encoded key injected into fcache's buffer
    # (600 chars exceeds Linux NAME_MAX=255 -> ENAMETOOLONG).
    backend._cache._buffer["a" * 600] = "too-long"
    backend.set("after", "ok-after")

    with caplog.at_level("WARNING"):
        backend.sync()

    assert backend._cache._sync is False
    assert backend._cache._buffer == {}
    assert any("Skipping unwritable cache entry" in r.message for r in caplog.records)

    # No leftover temporary files in cache_dir.
    assert not [
        name
        for name in os.listdir(backend._cache.cache_dir)
        if name.startswith(_TEMP_PREFIX)
    ]

    # Valid entries persisted and subsequent writes + sync continue working.
    reloaded = _make_backend(tmp_path)
    assert reloaded.get("before") == "ok-before"
    assert reloaded.get("after") == "ok-after"

    backend.set("later", "still-persists")
    backend.sync()
    assert _make_backend(tmp_path).get("later") == "still-persists"


def test_sync_recovers_from_oserror_on_single_entry_and_resets_flag(
    tmp_path, monkeypatch
):
    backend = _make_backend(tmp_path)
    backend.set("good-1", 1)
    backend.set("bad", 2)
    backend.set("good-2", 3)

    real_write = backend._cache._write_to_file
    calls = []

    def flaky_write(filename, value):
        calls.append(value)
        if value == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(filename, value)

    monkeypatch.setattr(backend._cache, "_write_to_file", flaky_write)

    backend.sync()

    assert calls == [1, 2, 3]
    assert backend._cache._sync is False
    assert backend._cache._buffer == {}

    reloaded = _make_backend(tmp_path)
    assert reloaded.get("good-1") == 1
    assert reloaded.get("bad") is NO_VALUE
    assert reloaded.get("good-2") == 3


def test_clear_restores_buffer_after_rmtree_failure(tmp_path, monkeypatch):
    backend = _make_backend(tmp_path)
    backend.set("k", "v")

    monkeypatch.setattr(
        "fcache.cache.shutil.rmtree",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied")),
    )
    with pytest.raises(PermissionError):
        backend.clear()

    assert backend._cache._sync is False
    assert hasattr(backend._cache, "_buffer")
    backend.set("after-failed-clear", "ok")
    assert backend.get("after-failed-clear") == "ok"


def test_sync_mode_readonly_flags_temp_filtering_and_dir_recreation(tmp_path):
    # Sync mode (flag="cs") writes immediately and preserves _sync across clear().
    sync_backend = _make_backend(tmp_path, flag="cs")
    sync_backend.set("immediate", "val")
    sync_backend.sync()
    assert _make_backend(tmp_path).get("immediate") == "val"

    # Pre-existing temp files are hidden from all_filenames.
    stray_tmp = os.path.join(sync_backend._cache.cache_dir, f"{_TEMP_PREFIX}stray")
    with open(stray_tmp, "wb") as handle:
        handle.write(b"tmp")
    assert stray_tmp not in sync_backend.all_filenames

    # External cache_dir deletion is recreated transparently on next write.
    shutil.rmtree(sync_backend._cache.cache_dir)
    sync_backend.set("recreated", "yes")
    assert _make_backend(tmp_path).get("recreated") == "yes"

    sync_backend.clear()
    assert sync_backend._cache._sync is True
    assert sync_backend.all_filenames == []

    # Read-only flags raise io.UnsupportedOperation without creating temp files.
    ro_sync = _make_backend(tmp_path, flag="rs")
    with pytest.raises(io.UnsupportedOperation):
        ro_sync.set("k", "v")
    with pytest.raises(io.UnsupportedOperation):
        ro_sync.set_multi({"k": "v"})

    ro_buf = _make_backend(tmp_path, flag="r")
    ro_buf.set("k", "v")
    with pytest.raises(io.UnsupportedOperation):
        ro_buf.sync()
    assert ro_buf._cache._sync is False
    assert os.listdir(ro_buf._cache.cache_dir) == []


def test_clear_and_concurrent_set_sync_are_thread_safe(tmp_path):
    backend = _make_backend(tmp_path)
    errors: list[Exception] = []

    def writer(tid: int):
        try:
            for i in range(40):
                backend.set(f"worker-{tid}-title-{'x' * 150}-{i}", (tid, i))
                if i % 8 == 0:
                    backend.sync()
        except Exception as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    backend.sync()

    assert errors == []
    assert backend._cache._sync is False
    assert backend._cache._buffer == {}
    assert len(backend.all_filenames) == 160

    backend.clear()
    assert backend._cache._sync is False
    assert backend._cache._buffer == {}
    assert backend.all_filenames == []


def test_dogpile_region_integration_with_long_key(tmp_path):
    try:
        register_backend(
            "subzero.cache.file", "subzero.cache_backends.file", "SZFileBackend"
        )
    except Exception:
        pass

    region = make_region().configure(
        "subzero.cache.file",
        arguments={"appname": "sz_dogpile", "app_cache_dir": str(tmp_path)},
    )
    long_key = "subsource:query|" + ("Very Long Movie Title " * 20)
    region.set(long_key, ("cached-value", 42))
    region.backend.sync()

    assert region.get(long_key) == ("cached-value", 42)
    assert len(region.backend.all_filenames) == 1


def test_get_propagates_unsupported_pickle_protocol_and_handles_vanished_file(
    tmp_path, monkeypatch
):
    backend = _make_backend(tmp_path)
    backend.set("k", "v")
    backend.sync()

    # Simulate cache_maintenance deleting a file between _all_filenames() and open().
    monkeypatch.setattr(
        backend._cache,
        "_read_from_file",
        lambda _fn: (_ for _ in ()).throw(FileNotFoundError("gone")),
    )
    assert backend.get("k") is NO_VALUE

    # ValueError("unsupported pickle protocol") must still propagate so
    # get_providers.py can detect and wipe incompatible cache files.
    monkeypatch.setattr(
        backend._cache,
        "_read_from_file",
        lambda _fn: (_ for _ in ()).throw(
            ValueError("unsupported pickle protocol: 99")
        ),
    )
    with pytest.raises(ValueError, match="unsupported pickle protocol"):
        backend.get("k")
