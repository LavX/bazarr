# coding=utf-8
"""Per-user API key generation, keyed hashing, and at-rest encryption helpers.

Both hashing and encryption are keyed by the single secrets master key managed
by ``secret_store``, never ``flask_secret_key``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from secret_store import crypto as _secret_crypto


def normalize_username(username: str) -> str:
    """Case-insensitive canonical lookup key for a username."""
    return str(username or "").strip().casefold()


def generate_key() -> str:
    """Return a fresh 32-hex-char API key matching the legacy auth.apikey shape."""
    return secrets.token_hex(16)


def key_prefix(key: str) -> str:
    """Return the non-secret 8-character display prefix of an API key."""
    return str(key or "")[:8]


def hash_key(key: str, *, master_key: str | None = None) -> str:
    """Return the HMAC-SHA256 hex digest of ``key`` under the secrets master key.

    An empty key returns an empty string so it never matches a valid key hash.
    """
    if not key:
        return ""
    if master_key is None:
        master_key = _secret_crypto.get_master_key()
    return hmac.new(
        master_key.encode("utf-8"),
        str(key).encode("utf-8", "surrogatepass"),
        hashlib.sha256,
    ).hexdigest()


def encrypt_key(key: str, *, master_key: str | None = None) -> str:
    """Encrypt ``key`` for storage in ``users.api_key_enc``."""
    mk = _secret_crypto.get_master_key() if master_key is None else master_key
    return _secret_crypto.encrypt_secret(key, master_key=mk)


def decrypt_key(ciphertext: str, *, master_key: str | None = None) -> str:
    """Decrypt ``ciphertext`` from ``users.api_key_enc``."""
    mk = _secret_crypto.get_master_key() if master_key is None else master_key
    return _secret_crypto.decrypt_secret(ciphertext, master_key=mk)
