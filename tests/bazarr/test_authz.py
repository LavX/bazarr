# coding=utf-8
"""Unit tests for the permission catalogue and implication closure (pure, Flask-free)."""

from __future__ import annotations

import pytest


def test_permissions_catalogue_has_exact_six_names():
    from app.authz import DESCRIPTIONS, PERMISSIONS

    assert PERMISSIONS == (
        "discover.search",
        "library.read",
        "subtitles.write",
        "subtitles.translate",
        "library.manage",
        "admin",
    )
    assert set(DESCRIPTIONS) == set(PERMISSIONS)
    for perm, text in DESCRIPTIONS.items():
        assert isinstance(text, str) and text.strip(), perm
        assert text.endswith("."), perm
        # Plain vocabulary: never use "tier".
        assert "tier" not in text.lower()


def test_close_under_implication_expands_transitively():
    from app.authz import PERMISSIONS, close_under_implication

    assert close_under_implication([]) == frozenset()
    assert close_under_implication({"discover.search"}) == frozenset(
        {"discover.search"}
    )
    assert close_under_implication({"library.read"}) == frozenset({"library.read"})
    assert close_under_implication({"subtitles.write"}) == frozenset(
        {"library.read", "subtitles.write"}
    )
    assert close_under_implication({"subtitles.translate"}) == frozenset(
        {"library.read", "subtitles.write", "subtitles.translate"}
    )
    assert close_under_implication({"library.manage"}) == frozenset(
        {"library.read", "subtitles.write", "library.manage"}
    )
    assert close_under_implication({"admin"}) == frozenset(PERMISSIONS)


def test_close_under_implication_rejects_unknown_permission():
    from app.authz import close_under_implication

    with pytest.raises(ValueError, match="Unknown permission"):
        close_under_implication({"bogus.perm"})


def test_is_allowed_and_missing_permission():
    from app.authz import AUTHENTICATED, PUBLIC, is_allowed, missing_permission

    assert is_allowed([], PUBLIC) is True
    assert is_allowed([], AUTHENTICATED) is True
    assert is_allowed(["admin"], frozenset({"library.read"})) is True
    assert is_allowed(["subtitles.write"], frozenset({"library.read"})) is True
    assert is_allowed(["discover.search"], frozenset({"library.read"})) is False
    assert is_allowed(["admin"], None) is False

    assert missing_permission(["discover.search"], frozenset({"library.read"})) == (
        "library.read"
    )
    assert missing_permission(["admin"], frozenset({"library.read"})) is None


def test_normalize_rule_handles_leading_slashless_base_url():
    from app.authz import normalize_rule

    assert normalize_rule("/bazarr/api/system/status", base_url="bazarr") == (
        "system/status"
    )
    assert normalize_rule("/bazarr/api/system/status", base_url="/bazarr/") == (
        "system/status"
    )
    assert normalize_rule("/bazarr", base_url="bazarr") == "/"
