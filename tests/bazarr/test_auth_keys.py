# coding=utf-8
"""Unit tests for per-user API key helpers and the Principal value object."""

from __future__ import annotations

import re

import pytest


def test_generate_key_is_32_hex_chars_and_unique():
    from app.auth.keys import generate_key

    first = generate_key()
    second = generate_key()
    assert re.fullmatch(r"[0-9a-f]{32}", first)
    assert re.fullmatch(r"[0-9a-f]{32}", second)
    assert first != second


def test_hash_key_uses_master_key_and_is_deterministic():
    from app.auth.keys import hash_key

    key = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    digest_a1 = hash_key(key, master_key="master-one")
    digest_a2 = hash_key(key, master_key="master-one")
    digest_b = hash_key(key, master_key="master-two")

    assert re.fullmatch(r"[0-9a-f]{64}", digest_a1)
    assert digest_a1 == digest_a2
    assert digest_a1 != digest_b
    assert hash_key("", master_key="master-one") == ""


def test_hash_key_defaults_to_secret_store_master_key(monkeypatch):
    from app.auth import keys as keys_mod
    from secret_store import crypto as secret_crypto

    monkeypatch.setattr(
        secret_crypto, "get_master_key", lambda settings_obj=None: "default-master-key"
    )
    assert keys_mod.hash_key("abc") == keys_mod.hash_key(
        "abc", master_key="default-master-key"
    )


def test_key_prefix_and_encrypt_decrypt_round_trip():
    from app.auth.keys import decrypt_key, encrypt_key, generate_key, key_prefix

    raw = generate_key()
    assert key_prefix(raw) == raw[:8]
    assert len(key_prefix(raw)) == 8

    ct = encrypt_key(raw, master_key="round-trip-master")
    assert ct.startswith("enc:v1:")
    assert raw not in ct
    assert decrypt_key(ct, master_key="round-trip-master") == raw

    with pytest.raises(ValueError):
        decrypt_key(ct, master_key="wrong-master")


def test_principal_is_frozen_value_object():
    from app.auth.principal import Principal

    principal = Principal(
        user_id=1,
        username="admin",
        role_slug="administrator",
        permissions=frozenset({"admin"}),
        auth_epoch=1,
        is_bootstrap=True,
        via="apikey",
    )
    assert principal.user_id == 1
    assert principal.is_bootstrap is True
    with pytest.raises(AttributeError):
        principal.username = "other"  # type: ignore[misc]
