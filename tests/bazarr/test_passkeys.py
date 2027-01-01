# coding=utf-8
"""End-to-end cryptographic and schema tests for WebAuthn Passkeys."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import secrets
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select
from webauthn.helpers.encode_cbor import encode_cbor

REPO_ROOT = Path(__file__).resolve().parents[2]
BAZARR_DIR = REPO_ROOT / "bazarr"
if str(BAZARR_DIR) not in sys.path:
    sys.path.insert(0, str(BAZARR_DIR))

from app.auth import passkeys as passkey_service, store as auth_store  # noqa: E402
from app.auth.passkeys import b64url_encode  # noqa: E402
from app.database import TablePasskeyCredentials, TableRoles  # noqa: E402
from auth_test_helpers import seed_bootstrap_admin  # noqa: E402
from media_source_helpers import make_engine  # noqa: E402


class _VirtualAuthenticator:
    """Minimal software ES256 WebAuthn authenticator for cryptographic tests."""

    def __init__(
        self,
        *,
        rp_id: str,
        origin: str,
        aaguid: bytes = bytes.fromhex("ea9b8d664d011d213ce4b6b48cb575d4"),
    ) -> None:
        self.rp_id = rp_id
        self.origin = origin
        self.aaguid = aaguid
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = secrets.token_bytes(32)
        self.sign_count = 0

    def _cose_public_key(self) -> bytes:
        nums = self.private_key.public_key().public_numbers()
        x = nums.x.to_bytes(32, "big")
        y = nums.y.to_bytes(32, "big")
        cose = {
            1: 2,  # kty: EC2
            3: -7,  # alg: ES256
            -1: 1,  # crv: P-256
            -2: x,
            -3: y,
        }
        return encode_cbor(cose)

    def create(self, options: dict, *, user_verified: bool = False) -> dict:
        client_data = json.dumps(
            {
                "type": "webauthn.create",
                "challenge": options["challenge"],
                "origin": self.origin,
                "crossOrigin": False,
            }
        ).encode("utf-8")

        rp_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        flags = 0x01 | 0x40  # UP | AT
        if user_verified:
            flags |= 0x04  # UV
        cose_pub = self._cose_public_key()
        attested_cred_data = (
            self.aaguid + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose_pub
        )
        auth_data = (
            rp_hash
            + bytes([flags])
            + struct.pack(">I", self.sign_count)
            + attested_cred_data
        )
        attestation_obj = encode_cbor(
            {"fmt": "none", "attStmt": {}, "authData": auth_data}
        )
        cred_id_b64 = b64url_encode(self.cred_id)
        return {
            "id": cred_id_b64,
            "rawId": cred_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64url_encode(client_data),
                "attestationObject": b64url_encode(attestation_obj),
                "transports": ["internal"],
            },
        }

    def get(self, options: dict, *, user_verified: bool = False) -> dict:
        self.sign_count += 1
        client_data = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": options["challenge"],
                "origin": self.origin,
                "crossOrigin": False,
            }
        ).encode("utf-8")

        rp_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        flags = 0x01  # UP
        if user_verified:
            flags |= 0x04  # UV
        auth_data = rp_hash + bytes([flags]) + struct.pack(">I", self.sign_count)
        client_hash = hashlib.sha256(client_data).digest()
        signature = self.private_key.sign(
            auth_data + client_hash, ec.ECDSA(hashes.SHA256())
        )

        cred_id_b64 = b64url_encode(self.cred_id)
        return {
            "id": cred_id_b64,
            "rawId": cred_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64url_encode(client_data),
                "authenticatorData": b64url_encode(auth_data),
                "signature": b64url_encode(signature),
                "userHandle": "",
            },
        }


def _build_app(monkeypatch, tmp_path):
    from api import api_bp
    from app import app as app_module
    from app import config as config_module
    from app import host_allowlist, ui as ui_module
    from app.database import database as shared_database
    from compat import register as register_compat

    build_dir = tmp_path / "frontend_build"
    build_dir.mkdir(exist_ok=True)
    (build_dir / "index.html").write_text(
        '<script id="bazarr-server-inject" type="application/json">'
        "{{BAZARR_SERVER_INJECT | tojson | safe}}"
        "</script>",
        encoding="utf-8",
    )
    monkeypatch.setattr(ui_module, "frontend_build_path", str(build_dir))
    monkeypatch.setattr(ui_module.ui_bp, "template_folder", str(build_dir))

    socketio = app_module.socketio
    for name in ("server", "sockio_mw", "async_mode"):
        monkeypatch.setattr(
            socketio, name, getattr(socketio, name, None), raising=False
        )
    monkeypatch.setattr(socketio, "server_options", dict(socketio.server_options))
    monkeypatch.setattr(
        host_allowlist, "_refusals", host_allowlist.BoundedRefusalRecorder()
    )
    monkeypatch.setattr(
        host_allowlist, "_approval_code", host_allowlist._ApprovalCode()
    )
    monkeypatch.setattr(config_module, "write_config", lambda *a, **k: True)

    flask_app = app_module.create_app()
    flask_app.template_folder = str(build_dir)
    register_compat(flask_app, base_url="")
    flask_app.register_blueprint(
        api_bp, url_prefix=config_module.base_url.rstrip("/") + "/api"
    )
    flask_app.register_blueprint(
        ui_module.ui_bp, url_prefix=config_module.base_url.rstrip("/")
    )
    shared_database.close()
    TablePasskeyCredentials.__table__.create(
        auth_store.database.get_bind(), checkfirst=True
    )
    return flask_app


def _setup(monkeypatch, tmp_path):
    from app.config import settings
    from utilities import helper

    monkeypatch.setattr(helper, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setitem(settings.auth, "type", "form")
    monkeypatch.setitem(settings.auth, "username", "")
    monkeypatch.setitem(settings.auth, "password", "")
    monkeypatch.delenv("BAZARR_WEBAUTHN_RP_ID", raising=False)
    monkeypatch.delenv("BAZARR_WEBAUTHN_ORIGIN", raising=False)
    admin_id, admin_key = seed_bootstrap_admin(
        None,
        monkeypatch,
        api_key="admin-key-passkeys-0000000000001",
        username="admin",
        password_hash=helper.hash_password("admin-secret-pw"),
    )
    app = _build_app(monkeypatch, tmp_path)
    return app, app.test_client(), admin_id, admin_key


def test_rp_config_derived_from_server_and_rejects_raw_ip(monkeypatch):
    monkeypatch.delenv("BAZARR_WEBAUTHN_RP_ID", raising=False)
    monkeypatch.delenv("BAZARR_WEBAUTHN_ORIGIN", raising=False)

    req_local = SimpleNamespace(scheme="http", host="localhost:6767")
    rp_id, rp_name, origin = passkey_service.resolve_rp_config(req_local)
    assert rp_id == "localhost"
    assert rp_name
    assert origin == "http://localhost:6767"

    req_ip = SimpleNamespace(scheme="http", host="192.168.1.50:6767")
    with pytest.raises(passkey_service.ValidationServiceError):
        passkey_service.resolve_rp_config(req_ip)

    monkeypatch.setenv("BAZARR_WEBAUTHN_RP_ID", "example.com")
    monkeypatch.setenv("BAZARR_WEBAUTHN_ORIGIN", "https://bazarr.example.com")
    rp_id2, _name2, origin2 = passkey_service.resolve_rp_config(req_ip)
    assert rp_id2 == "example.com"
    assert origin2 == "https://bazarr.example.com"


def test_passkey_register_login_manage_stepup_and_404_unknown(monkeypatch, tmp_path):
    app, client, admin_id, admin_key = _setup(monkeypatch, tmp_path)
    base = "https://bazarr.example.test"
    auth = _VirtualAuthenticator(rp_id="bazarr.example.test", origin=base)

    # 0. API-key-only registration without password confirmation is refused with 403 confirm_password.
    unconfirmed_opts = client.post(
        "/api/system/passkeys/register/options",
        base_url=base,
        headers={"X-API-KEY": admin_key},
    )
    assert unconfirmed_opts.status_code == 403
    assert unconfirmed_opts.get_json()["code"] == "confirm_password"

    unconfirmed_verify = client.post(
        "/api/system/passkeys/register/verify",
        base_url=base,
        headers={"X-API-KEY": admin_key},
        json={"credential": {}, "nickname": "Blocked"},
    )
    assert unconfirmed_verify.status_code == 403
    assert unconfirmed_verify.get_json()["code"] == "confirm_password"

    # Sign in as admin and confirm password before registering a passkey.
    assert (
        client.post(
            "/api/system/account",
            base_url=base,
            data={
                "action": "login",
                "username": "admin",
                "password": "admin-secret-pw",
            },
        ).status_code
        == 204
    )
    assert (
        client.post(
            "/api/system/account/confirm",
            base_url=base,
            headers={"X-API-KEY": admin_key},
            data={"password": "admin-secret-pw"},
        ).status_code
        == 204
    )

    # 1. Begin registration (requires authenticated + confirmed principal).
    reg_opts_resp = client.post(
        "/api/system/passkeys/register/options",
        base_url=base,
        headers={"X-API-KEY": admin_key},
    )
    assert reg_opts_resp.status_code == 200
    assert reg_opts_resp.headers.get("Cache-Control") == "no-store"
    reg_opts = reg_opts_resp.get_json()
    assert reg_opts["rp"]["id"] == "bazarr.example.test"
    assert reg_opts["authenticatorSelection"]["residentKey"] == "required"
    assert reg_opts["authenticatorSelection"]["userVerification"] == "preferred"

    # 2. Verify registration WITHOUT user verification flag (allowed because UV=preferred).
    att = auth.create(reg_opts, user_verified=False)
    reg_verify = client.post(
        "/api/system/passkeys/register/verify",
        base_url=base,
        headers={"X-API-KEY": admin_key},
        json={"credential": att, "nickname": "Laptop Key"},
    )
    assert reg_verify.status_code == 201
    created = reg_verify.get_json()["data"]
    cred_id = created["id"]
    assert created["nickname"] == "Laptop Key"
    assert created["aaguid"] == "ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4"

    # 3. Second registration options include the existing credential in excludeCredentials.
    reg_opts_2 = client.post(
        "/api/system/passkeys/register/options",
        base_url=base,
        headers={"X-API-KEY": admin_key},
    ).get_json()
    assert any(
        item["id"] == cred_id for item in reg_opts_2.get("excludeCredentials", [])
    )

    # 4. List + rename passkey.
    listed = client.get(
        "/api/system/passkeys",
        base_url=base,
        headers={"X-API-KEY": admin_key},
    )
    assert listed.status_code == 200
    list_body = listed.get_json()
    assert list_body["rp_id"] == "bazarr.example.test"
    assert len(list_body["credentials"]) == 1

    renamed = client.patch(
        f"/api/system/passkeys/{cred_id}",
        base_url=base,
        headers={"X-API-KEY": admin_key},
        json={"nickname": "Work Laptop"},
    )
    assert renamed.status_code == 200
    assert renamed.get_json()["data"]["nickname"] == "Work Laptop"

    # 5. Fresh browser client signs in via passkey (public routes, no API key).
    anon = app.test_client()
    auth_opts_resp = anon.post(
        "/api/system/passkeys/authenticate/options",
        base_url=base,
    )
    assert auth_opts_resp.status_code == 200
    auth_opts = auth_opts_resp.get_json()
    assert auth_opts["rpId"] == "bazarr.example.test"

    assertion = auth.get(auth_opts, user_verified=False)
    auth_verify = anon.post(
        "/api/system/passkeys/authenticate/verify",
        base_url=base,
        json={"credential": assertion},
    )
    assert auth_verify.status_code == 200
    assert auth_verify.get_json()["authenticated"] is True
    assert auth_verify.get_json()["user"]["username"] == "admin"

    # Session cookie is now live for the UI shell.
    shell = anon.get("/", base_url=base)
    assert shell.status_code == 200
    assert '"username": "admin"' in shell.get_data(as_text=True)

    # 6. Step-up reauthentication via /api/system/passkeys/reauth/options + /api/system/account/confirm.
    reauth_opts_resp = anon.post(
        "/api/system/passkeys/reauth/options",
        base_url=base,
        headers={"X-API-KEY": admin_key},
    )
    assert reauth_opts_resp.status_code == 200
    reauth_opts = reauth_opts_resp.get_json()
    assert len(reauth_opts["allowCredentials"]) == 1
    assert reauth_opts["allowCredentials"][0]["id"] == cred_id

    reauth_assertion = auth.get(reauth_opts, user_verified=True)
    confirm_resp = anon.post(
        "/api/system/account/confirm",
        base_url=base,
        headers={"X-API-KEY": admin_key},
        json={"passkey_credential": reauth_assertion},
    )
    assert confirm_resp.status_code == 204

    # 7. Another user cannot rename or delete admin's passkey.
    viewer_role_id = int(
        auth_store.database.execute(
            select(TableRoles.id).where(TableRoles.slug == "viewer")
        ).scalar_one()
    )
    viewer_resp = client.post(
        "/api/system/users",
        base_url=base,
        headers={"X-API-KEY": admin_key},
        json={
            "username": "viewer",
            "role_id": viewer_role_id,
            "password": "ViewerPass#1",
        },
    )
    assert viewer_resp.status_code == 201
    viewer_key = viewer_resp.get_json()["api_key"]
    assert (
        client.delete(
            f"/api/system/passkeys/{cred_id}",
            base_url=base,
            headers={"X-API-KEY": viewer_key},
        ).status_code
        == 404
    )

    # 7b. Replay of a captured session cookie + assertion is refused server-side.
    replay_client = app.test_client()
    replay_opts = replay_client.post(
        "/api/system/passkeys/authenticate/options",
        base_url=base,
    )
    assert replay_opts.status_code == 200
    captured_cookie = replay_opts.headers.get("Set-Cookie", "").split(";", 1)[0]
    replay_assertion = auth.get(replay_opts.get_json(), user_verified=True)
    first_verify = replay_client.post(
        "/api/system/passkeys/authenticate/verify",
        base_url=base,
        json={"credential": replay_assertion},
    )
    assert first_verify.status_code == 200
    second_client = app.test_client()
    replayed_verify = second_client.post(
        "/api/system/passkeys/authenticate/verify",
        base_url=base,
        headers={"Cookie": captured_cookie},
        json={"credential": replay_assertion},
    )
    assert replayed_verify.status_code == 400

    # 7c. Cross-user step-up reauth with another user's form session cookie is refused.
    viewer_id = viewer_resp.get_json()["data"]["id"]
    viewer_browser = app.test_client()
    assert (
        viewer_browser.post(
            "/api/system/account",
            base_url=base,
            data={"action": "login", "username": "viewer", "password": "ViewerPass#1"},
        ).status_code
        == 204
    )
    cross_reauth = viewer_browser.post(
        "/api/system/passkeys/reauth/verify",
        base_url=base,
        headers={"X-API-KEY": admin_key},
        json={"credential": reauth_assertion},
    )
    assert cross_reauth.status_code == 403

    # 7d. Deleting a user cleans up their stored passkey credentials on SQLite too.
    assert (
        viewer_browser.post(
            "/api/system/account/confirm",
            base_url=base,
            headers={"X-API-KEY": viewer_key},
            data={"password": "ViewerPass#1"},
        ).status_code
        == 204
    )
    viewer_reg_opts = viewer_browser.post(
        "/api/system/passkeys/register/options",
        base_url=base,
        headers={"X-API-KEY": viewer_key},
    )
    assert viewer_reg_opts.status_code == 200
    viewer_auth = _VirtualAuthenticator(origin=base, rp_id="bazarr.example.test")
    viewer_att = viewer_auth.create(viewer_reg_opts.get_json(), user_verified=True)
    assert (
        viewer_browser.post(
            "/api/system/passkeys/register/verify",
            base_url=base,
            headers={"X-API-KEY": viewer_key},
            json={"credential": viewer_att, "nickname": "Viewer key"},
        ).status_code
        == 201
    )
    assert (
        client.delete(
            f"/api/system/users/{viewer_id}",
            base_url=base,
            headers={"X-API-KEY": admin_key},
        ).status_code
        == 204
    )
    remaining_viewer_creds = (
        auth_store.database.execute(
            select(TablePasskeyCredentials).where(
                TablePasskeyCredentials.user_id == viewer_id
            )
        )
        .scalars()
        .all()
    )
    assert remaining_viewer_creds == []

    # 8. Delete passkey, then attempt login with it -> explicit HTTP 404 unknown_credential.
    deleted = client.delete(
        f"/api/system/passkeys/{cred_id}",
        base_url=base,
        headers={"X-API-KEY": admin_key},
    )
    assert deleted.status_code == 204

    anon2 = app.test_client()
    auth_opts_unknown = anon2.post(
        "/api/system/passkeys/authenticate/options",
        base_url=base,
    ).get_json()
    stale_assertion = auth.get(auth_opts_unknown, user_verified=True)
    unknown_resp = anon2.post(
        "/api/system/passkeys/authenticate/verify",
        base_url=base,
        json={"credential": stale_assertion},
    )
    assert unknown_resp.status_code == 404
    unknown_body = unknown_resp.get_json()
    assert unknown_body["code"] == "unknown_credential"
    assert unknown_body["credential_id"] == cred_id
    assert unknown_body["rp_id"] == "bazarr.example.test"


def test_passkeys_migration_upgrade_and_downgrade_parity(backend, tmp_path):
    """Verify c7e4a9b12d53 creates and drops passkey_credentials on SQLite and PostgreSQL."""
    users_mig_path = (
        REPO_ROOT / "migrations" / "versions" / "d4f9a2c7e813_users_and_roles.py"
    )
    passkeys_mig_path = (
        REPO_ROOT / "migrations" / "versions" / "c7e4a9b12d53_passkey_credentials.py"
    )

    def _load(name: str, path: Path):
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    users_mig = _load("users_mig_pk", users_mig_path)
    passkeys_mig = _load("passkeys_mig_pk", passkeys_mig_path)

    engine, cleanup = make_engine(backend, tmp_path)
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                users_mig.upgrade()
                passkeys_mig.upgrade()
                # Re-running upgrade is idempotent.
                passkeys_mig.upgrade()

        insp = sa.inspect(engine)
        assert insp.has_table("passkey_credentials")
        cols = {c["name"] for c in insp.get_columns("passkey_credentials")}
        assert {
            "id",
            "user_id",
            "passkey_user_id",
            "credential_public_key",
            "credential_device_type",
            "credential_backed_up",
            "aaguid",
            "transports",
            "counter",
            "nickname",
            "registered_at",
            "last_used_at",
        }.issubset(cols)

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                passkeys_mig.downgrade()

        assert not sa.inspect(engine).has_table("passkey_credentials")
    finally:
        cleanup()
