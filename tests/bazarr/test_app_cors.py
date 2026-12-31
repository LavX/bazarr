"""
Tests for the CORS allowlist policy in create_app.
"""

from types import SimpleNamespace

from flask import Flask
from flask_cors import CORS


def _app_with_cors_setting(enabled, allowed_origins=""):
    from app import app as app_module

    settings = SimpleNamespace(
        cors=SimpleNamespace(enabled=enabled, allowed_origins=allowed_origins)
    )
    flask_app = Flask(__name__)

    origins = app_module.cors_allowed_origins(settings)
    if origins:
        CORS(flask_app, origins=origins, supports_credentials=False)

    @flask_app.route("/probe")
    def probe():
        return "ok"

    return flask_app


def test_cors_disabled_emits_no_allow_origin():
    client = _app_with_cors_setting(False, "https://dash.example").test_client()
    response = client.get("/probe", headers={"Origin": "https://dash.example"})
    assert "Access-Control-Allow-Origin" not in response.headers


def test_cors_enabled_without_allowlist_does_not_emit_wildcard():
    client = _app_with_cors_setting(True, "").test_client()
    response = client.get("/probe", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in response.headers


def test_cors_enabled_with_explicit_allowlist_permits_only_listed_origins():
    client = _app_with_cors_setting(
        True, "https://dash.example, http://localhost:3000"
    ).test_client()

    allowed = client.get("/probe", headers={"Origin": "https://dash.example"})
    assert allowed.headers.get("Access-Control-Allow-Origin") == "https://dash.example"
    assert allowed.headers.get("Access-Control-Allow-Credentials") is None

    blocked = client.get("/probe", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in blocked.headers


def test_the_predicate_reads_the_flag_not_the_section():
    """A truthy section must not be mistaken for a truthy flag."""
    from app.app import cors_allowed_origins, cors_is_enabled

    assert (
        cors_is_enabled(SimpleNamespace(cors=SimpleNamespace(enabled=False))) is False
    )
    assert cors_is_enabled(SimpleNamespace(cors=SimpleNamespace(enabled=True))) is True
    assert (
        cors_allowed_origins(
            SimpleNamespace(cors=SimpleNamespace(enabled=True, allowed_origins="*"))
        )
        == []
    )
