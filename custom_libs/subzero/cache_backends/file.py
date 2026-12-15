# coding=utf-8
from __future__ import annotations

import hashlib
import io
import logging
import os
import tempfile
import threading

from dogpile.cache.api import CacheBackend, NO_VALUE
from fcache.cache import FileCache

logger = logging.getLogger(__name__)

_TEMP_PREFIX = ".szcache-tmp-"


def _hash_key(key: str | bytes) -> str:
    """Hash cache keys to fixed-length SHA-256 hex strings.

    fcache hex-encodes keys to build filenames, which doubles key length and
    exceeds the 255-byte POSIX filename limit when media titles are long.
    A 64-character ASCII SHA-256 hex digest encodes to a fixed 128-byte
    filename while staying valid UTF-8 for fcache key decoding.
    """
    if isinstance(key, str):
        raw = key.encode("utf-8")
    elif isinstance(key, bytes):
        raw = key
    else:
        raise TypeError(f"cache key must be bytes or str, got {type(key).__name__}")
    return hashlib.sha256(raw).hexdigest()


class _AtomicFileCache(FileCache):
    """FileCache with same-directory atomic writes and temp-file cleanup."""

    def _all_filenames(self):
        try:
            return [
                os.path.join(self.cache_dir, filename)
                for filename in os.listdir(self.cache_dir)
                if not filename.startswith(_TEMP_PREFIX)
            ]
        except OSError:
            return []

    def _write_to_file(self, filename, bytesvalue):
        if self._flag == "rb":
            raise io.UnsupportedOperation("not writable")
        os.makedirs(self.cache_dir, exist_ok=True)
        fh, tmp = tempfile.mkstemp(prefix=_TEMP_PREFIX, dir=self.cache_dir)
        closed = False
        try:
            with os.fdopen(fh, self._flag) as handle:
                closed = True
                handle.write(self._dumps(bytesvalue))
            if self._mode:
                os.chmod(tmp, self._mode)
            os.replace(tmp, filename)
        except BaseException:
            if not closed:
                try:
                    os.close(fh)
                except OSError:
                    pass
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


class SZFileBackend(CacheBackend):
    def __init__(self, arguments):
        args = dict(arguments)
        flag = args.pop("flag", "c")
        self._sync_mode = isinstance(flag, str) and len(flag) > 1 and flag[1] == "s"
        self._lock = threading.RLock()
        self._cache = _AtomicFileCache(
            args.pop("appname", None),
            flag=flag,
            serialize=args.pop("serialize", True),
            app_cache_dir=args.pop("app_cache_dir", None),
            mode=False,
        )

    def get(self, key):
        hashed = _hash_key(key)
        with self._lock:
            try:
                return self._cache.get(hashed, NO_VALUE)
            except FileNotFoundError:
                return NO_VALUE

    def get_multi(self, keys):
        hashed_keys = [_hash_key(key) for key in keys]
        with self._lock:
            results = []
            for hashed in hashed_keys:
                try:
                    results.append(self._cache.get(hashed, NO_VALUE))
                except FileNotFoundError:
                    results.append(NO_VALUE)
            return results

    def set(self, key, value):
        hashed = _hash_key(key)
        with self._lock:
            try:
                self._cache[hashed] = value
            except io.UnsupportedOperation:
                raise
            except OSError as exc:
                logger.warning("Skipping unwritable cache entry %s: %s", hashed, exc)

    def set_multi(self, mapping):
        hashed_items = [(_hash_key(key), value) for key, value in mapping.items()]
        with self._lock:
            for hashed, value in hashed_items:
                try:
                    self._cache[hashed] = value
                except io.UnsupportedOperation:
                    raise
                except OSError as exc:
                    logger.warning(
                        "Skipping unwritable cache entry %s: %s", hashed, exc
                    )

    def delete(self, key):
        hashed = _hash_key(key)
        with self._lock:
            try:
                del self._cache[hashed]
            except (KeyError, FileNotFoundError):
                pass

    def delete_multi(self, keys):
        hashed_keys = [_hash_key(key) for key in keys]
        with self._lock:
            for hashed in hashed_keys:
                try:
                    del self._cache[hashed]
                except (KeyError, FileNotFoundError):
                    pass

    @property
    def all_filenames(self):
        with self._lock:
            return self._cache._all_filenames()

    def sync(self, force=False):
        with self._lock:
            if self._sync_mode:
                return
            buf = getattr(self._cache, "_buffer", None)
            if buf is None or (not buf and not force):
                return

            pending = list(buf.items())
            buf.clear()
            self._cache._sync = True
            try:
                for ekey, value in pending:
                    filename = self._cache._key_to_filename(ekey)
                    try:
                        self._cache._write_to_file(filename, value)
                    except io.UnsupportedOperation:
                        raise
                    except OSError as exc:
                        logger.warning(
                            "Skipping unwritable cache entry %s: %s",
                            os.path.basename(filename),
                            exc,
                        )
            finally:
                self._cache._sync = False

    def clear(self):
        with self._lock:
            try:
                self._cache.clear()
            finally:
                if self._sync_mode:
                    self._cache._sync = True
                else:
                    self._cache._sync = False
                    if not hasattr(self._cache, "_buffer"):
                        self._cache._buffer = {}
