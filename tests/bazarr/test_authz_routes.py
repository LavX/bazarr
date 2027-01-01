# coding=utf-8
"""Unit tests for the default-deny route table and rule normalisation."""

from __future__ import annotations


def test_classify_core_routes_and_normalisation():
    from app.authz import AUTHENTICATED, PUBLIC, classify

    assert classify("GET", "api.System Ping_system_ping", "system/ping") is PUBLIC
    assert classify("GET", None, "/api/system/ping") is PUBLIC
    assert classify("GET", None, "/api//system/compat/health") is PUBLIC
    assert classify("GET", None, "/system/compat/health") is PUBLIC
    assert classify("HEAD", None, "/api/system/ping") is PUBLIC
    assert classify("OPTIONS", None, "/api/system/ping") is PUBLIC

    assert classify("GET", None, "system/languages") is AUTHENTICATED
    assert classify("GET", None, "system/languages/profiles") is AUTHENTICATED

    assert classify("GET", None, "series") == frozenset({"library.read"})
    assert classify("POST", None, "series") == frozenset({"library.manage"})
    assert classify("PATCH", None, "series") == frozenset({"library.manage"})
    assert classify("GET", None, "discover/copies") == frozenset({"library.read"})
    assert classify("GET", None, "discover/metadata/status") == frozenset(
        {"discover.search"}
    )
    assert classify("GET", None, "system/settings") == frozenset({"admin"})
    assert classify("POST", None, "system/settings") == frozenset({"admin"})


def test_classify_ui_and_swagger_routes():
    from app.authz import PUBLIC, classify

    assert classify("GET", "api.doc", "/api/") == frozenset({"admin"})
    assert classify("GET", "api.specs", "/api/swagger.json") == frozenset({"admin"})
    assert classify("GET", None, "/images/series/<path:url>") == frozenset(
        {"library.read"}
    )
    assert classify("GET", None, "/images/movies/<path:url>") == frozenset(
        {"library.read"}
    )
    assert classify("GET", None, "/bazarr.log") == frozenset({"admin"})
    assert classify(
        "GET", None, "/system/backup/download/<path:filename>"
    ) == frozenset({"admin"})
    assert classify("GET", None, "/test/<service>") == frozenset({"admin"})
    assert classify("GET", None, "/test/<protocol>/<path:url>") == frozenset({"admin"})
    assert classify("GET", None, "/system/backdrops") is PUBLIC
    assert classify("GET", None, "/assets/<path:filename>") is PUBLIC


def test_classify_base_url_prefix_and_unknown_routes():
    from app.authz import classify

    assert classify("GET", None, "/bazarr/api/series", base_url="/bazarr") == frozenset(
        {"library.read"}
    )
    assert classify("GET", None, "/bazarr/bazarr.log", base_url="/bazarr") == frozenset(
        {"admin"}
    )
    assert classify("GET", None, "/api/does/not/exist") is None
    assert classify("DELETE", None, "/api/system/ping") is None
