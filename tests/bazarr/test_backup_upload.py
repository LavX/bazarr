# coding=utf-8
"""Tests for uploading Bazarr+ backup archives via utilities.backup and POST /api/system/backups/upload."""

import io
import os
import sqlite3
import time
import zipfile

import pytest
from flask import Flask

from api import api_bp
from api.system import backups as backups_api
from app.auth.generation import current_generation
from app.config import settings
import utilities.backup as backup_module
from utilities.backup import BackupUploadError, save_uploaded_backup
from utilities.helper import hash_password

VALID_NAME = "bazarr_backup_v2.8.2_2026.01.01_00.00.00.zip"
UPLOAD_URL = "/api/system/backups/upload"
API_KEY = "backup-upload-test-api-key"
USERNAME = "admin"
PASSWORD_HASH = hash_password("hunter2")
PG_DUMP_BYTES = b"PGDMP\x01\x0e\x00\x04\x08\x01\x01\x01fake-pg-custom-dump"


def _sqlite_bytes(tmp_path) -> bytes:
    db_path = tmp_path / "source.db"
    db_path.unlink(missing_ok=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute("create table t (x integer)")
    return db_path.read_bytes()


def _make_archive(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _make_symlink_archive(base_members: dict[str, bytes], link_name: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in base_members.items():
            archive.writestr(name, data)
        info = zipfile.ZipInfo(link_name)
        info.create_system = 3
        info.external_attr = 0o120777 << 16
        archive.writestr(info, b"/etc/passwd")
    return buffer.getvalue()


def _leftover_temp_files(folder) -> list[str]:
    return [name for name in os.listdir(folder) if name.startswith(".upload_")]


@pytest.fixture
def backup_dir(tmp_path, monkeypatch):
    folder = tmp_path / "backup"
    folder.mkdir()
    monkeypatch.setattr(settings.backup, "folder", str(folder))
    monkeypatch.setattr(backup_module, "event_stream", lambda *_, **__: None)
    return folder


@pytest.fixture
def valid_sqlite_archive(tmp_path):
    return _make_archive(
        {"bazarr.db": _sqlite_bytes(tmp_path), "config.yaml": b"general: {}\n"}
    )


@pytest.fixture
def api_client(monkeypatch):
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key=API_KEY)
    monkeypatch.setitem(settings.auth, "type", None)
    monkeypatch.setitem(settings.auth, "username", USERNAME)
    monkeypatch.setitem(settings.auth, "password", PASSWORD_HASH)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-backup-upload-secret"
    app.config["TESTING"] = True
    app.register_blueprint(api_bp)
    return app.test_client()


# ---------------------------------------------------------------------------
# Archive acceptance: SQLite, PostgreSQL, whisper_settings, plugins
# ---------------------------------------------------------------------------


def test_valid_sqlite_archive_stored_listed_and_owner_only(
    backup_dir, valid_sqlite_archive
):
    stored = save_uploaded_backup(io.BytesIO(valid_sqlite_archive), VALID_NAME)

    assert stored == VALID_NAME
    stored_path = backup_dir / VALID_NAME
    assert stored_path.read_bytes() == valid_sqlite_archive
    assert _leftover_temp_files(backup_dir) == []
    assert [
        item["filename"] for item in backup_module.get_backup_files(fullpath=False)
    ] == [VALID_NAME]
    if os.name != "nt":
        assert stored_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("dump_name", ["bazarr_postgres.dump", "bazarr.dump"])
def test_valid_postgres_archive_with_whisper_and_plugins_accepted(
    backup_dir, dump_name
):
    archive = _make_archive(
        {
            "config.yaml": b"postgresql:\n  enabled: true\n",
            dump_name: PG_DUMP_BYTES,
            "whisper_settings.json": b'{"model": "base"}\n',
            "plugins/custom_provider/state.json": b'{"ok": true}\n',
            "plugin_settings/opensubtitles.json": b'{"token": "enc"}\n',
            "plugin_data/opensubtitles/0123456789abcdef0123456789abcdef/cache.bin": b"123",
            "plugin_data_omitted.json": b"[]\n",
            "plugin_manifest_history.json": b"{}\n",
        }
    )

    stored = save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert stored == VALID_NAME
    assert (backup_dir / VALID_NAME).read_bytes() == archive


def test_uploaded_alt_postgres_dump_stages_for_restore(
    backup_dir, tmp_path, monkeypatch
):
    archive = _make_archive(
        {
            "config.yaml": b"postgresql:\n  enabled: true\n",
            "bazarr.dump": PG_DUMP_BYTES,
        }
    )
    save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    config_dir = tmp_path / "appdata"
    (config_dir / "restore").mkdir(parents=True)
    monkeypatch.setattr(backup_module.args, "config_dir", str(config_dir))
    monkeypatch.setattr(backup_module, "_postgres_enabled", lambda: True)

    assert backup_module.prepare_restore(VALID_NAME) is True
    staged_dump = (
        config_dir
        / "restore"
        / backup_module._BACKUP_STAGE
        / "payload"
        / "bazarr_postgres.dump"
    )
    assert staged_dump.read_bytes() == PG_DUMP_BYTES


@pytest.mark.parametrize(
    "password",
    ["@hunter2", "@Secr3t!pass", "@ pass word", "@hunter2 extra"],
)
def test_archive_with_literal_at_password_is_accepted(backup_dir, password):
    config_bytes = f'postgresql:\n  enabled: true\n  password: "{password}"\n'.encode()
    archive = _make_archive(
        {"config.yaml": config_bytes, "bazarr_postgres.dump": PG_DUMP_BYTES}
    )

    assert save_uploaded_backup(io.BytesIO(archive), VALID_NAME) == VALID_NAME


# ---------------------------------------------------------------------------
# Archive rejection: filenames, Zip Slip, unexpected members, Dynaconf, size
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "backup.zip",
        "../bazarr_backup_v1.zip",
        "bazarr_backup_v1.tar",
        "sub/bazarr_backup_v1.zip",
        "bazarr_backup_v1.zip.exe",
    ],
)
def test_invalid_filenames_are_rejected(backup_dir, valid_sqlite_archive, name):
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(valid_sqlite_archive), name)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_non_zip_content_is_rejected(backup_dir):
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(b"not a zip archive"), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_archive_without_database_is_rejected(backup_dir):
    archive = _make_archive({"config.yaml": b"general: {}\n"})

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_archive_without_config_is_rejected(backup_dir, tmp_path):
    archive = _make_archive({"bazarr.db": _sqlite_bytes(tmp_path)})

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


@pytest.mark.parametrize(
    "config_bytes",
    [b"general: [unclosed\n", b"- just\n- a list\n", b""],
)
def test_archive_with_invalid_config_is_rejected(backup_dir, tmp_path, config_bytes):
    archive = _make_archive(
        {"bazarr.db": _sqlite_bytes(tmp_path), "config.yaml": config_bytes}
    )

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


@pytest.mark.parametrize(
    "config_bytes",
    [
        b'probe: "@read_file /etc/hosts"\n',
        b'postgresql:\n  password: "@get SECRET"\n',
        b'general:\n  items:\n    - "@format {this.X}"\n',
        b'probe: "  @read_file /etc/passwd"\n',
    ],
)
def test_archive_with_dynaconf_converters_is_rejected(
    backup_dir, tmp_path, config_bytes
):
    archive = _make_archive(
        {"bazarr.db": _sqlite_bytes(tmp_path), "config.yaml": config_bytes}
    )

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_invalid_database_and_whisper_payloads_rejected(backup_dir, tmp_path):
    bad_sqlite = _make_archive(
        {"bazarr.db": b"not sqlite", "config.yaml": b"general: {}\n"}
    )
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(bad_sqlite), VALID_NAME)
    assert error.value.status_code == 400

    bad_pg = _make_archive(
        {"bazarr.dump": b"not a pg dump", "config.yaml": b"general: {}\n"}
    )
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(bad_pg), VALID_NAME)
    assert error.value.status_code == 400

    bad_whisper = _make_archive(
        {
            "bazarr.db": _sqlite_bytes(tmp_path),
            "config.yaml": b"general: {}\n",
            "whisper_settings.json": b"[1, 2, 3]",
        }
    )
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(bad_whisper), VALID_NAME)
    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


@pytest.mark.parametrize(
    "member",
    [
        "../evil.yaml",
        "/etc/evil.yaml",
        "sub/../../evil.yaml",
        "plugins/../../evil.yaml",
        "C:evil.yaml",
        "dir\\..\\evil.yaml",
    ],
)
def test_zip_slip_members_are_rejected(backup_dir, tmp_path, member):
    archive = _make_archive(
        {
            "bazarr.db": _sqlite_bytes(tmp_path),
            "config.yaml": b"general: {}\n",
            member: b"x",
        }
    )

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


@pytest.mark.parametrize(
    "member",
    [
        "unexpected.txt",
        "scripts/exploit.sh",
        "plugin_data/.applied",
        "plugin_data/too_shallow.txt",
        "plugin_settings/bad name.json",
        "plugin_settings/nested/file.json",
    ],
)
def test_unexpected_archive_members_are_rejected(backup_dir, tmp_path, member):
    archive = _make_archive(
        {
            "bazarr.db": _sqlite_bytes(tmp_path),
            "config.yaml": b"general: {}\n",
            member: b"x",
        }
    )

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_symlink_member_in_archive_is_rejected(backup_dir, tmp_path):
    archive = _make_symlink_archive(
        {"bazarr.db": _sqlite_bytes(tmp_path), "config.yaml": b"general: {}\n"},
        "plugins/link",
    )

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_duplicate_file_member_is_rejected(backup_dir, tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("bazarr.db", _sqlite_bytes(tmp_path))
        archive.writestr("config.yaml", b"general: {}\n")
        archive.writestr("config.yaml", b'probe: "@read_file /etc/passwd"\n')

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(buffer.getvalue()), VALID_NAME)

    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


def test_existing_backup_is_never_overwritten(backup_dir, valid_sqlite_archive):
    original = b"existing backup bytes"
    (backup_dir / VALID_NAME).write_bytes(original)

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(valid_sqlite_archive), VALID_NAME)

    assert error.value.status_code == 409
    assert (backup_dir / VALID_NAME).read_bytes() == original
    assert _leftover_temp_files(backup_dir) == []


def test_oversized_upload_and_uncompressed_bomb_rejected(
    backup_dir, valid_sqlite_archive, monkeypatch
):
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(
            io.BytesIO(valid_sqlite_archive),
            VALID_NAME,
            max_bytes=len(valid_sqlite_archive) - 1,
        )
    assert error.value.status_code == 413
    assert os.listdir(backup_dir) == []

    monkeypatch.setattr(backup_module, "_BACKUP_UPLOAD_MAX_UNCOMPRESSED_BYTES", 10)
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(valid_sqlite_archive), VALID_NAME)
    assert error.value.status_code == 413
    assert os.listdir(backup_dir) == []


def test_zip_bomb_declared_size_rejected_before_decompression(
    backup_dir, valid_sqlite_archive, monkeypatch
):
    """Declared uncompressed size exceeding the limit fails with 413 before opening any member."""
    opened = []

    def fail_if_opened(*_args, **_kwargs):
        opened.append(True)
        raise AssertionError(
            "Member must not be decompressed when declared size exceeds cap"
        )

    monkeypatch.setattr(backup_module, "_BACKUP_UPLOAD_MAX_UNCOMPRESSED_BYTES", 10)
    monkeypatch.setattr(zipfile.ZipFile, "open", fail_if_opened)
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(valid_sqlite_archive), VALID_NAME)
    assert error.value.status_code == 413
    assert opened == []
    assert os.listdir(backup_dir) == []


def test_streaming_decompression_cap_enforced_on_real_bytes(
    backup_dir, tmp_path, monkeypatch
):
    """Even if central-directory file_size under-reports, streaming enforces the real cap with 413."""
    archive = _make_archive(
        {
            "config.yaml": b"general: {}\n",
            "bazarr.db": _sqlite_bytes(tmp_path) + (b"\x00" * 16384),
        }
    )
    real_infolist = zipfile.ZipFile.infolist
    real_open = zipfile.ZipFile.open
    chunks_read = 0

    def low_declared_infolist(self):
        infos = real_infolist(self)
        for info in infos:
            info.file_size = 1
        return infos

    def tracking_open(self, name, mode="r", *args, **kwargs):
        # Open via a fresh unmutated ZipInfo so zlib decompresses the full real stream.
        orig = zipfile.ZipFile(self.filename, "r")
        stream = real_open(
            orig,
            name.filename if isinstance(name, zipfile.ZipInfo) else name,
            mode,
            *args,
            **kwargs,
        )

        class _Tracked:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                stream.close()
                orig.close()

            def read(self_inner, size=-1):
                nonlocal chunks_read
                data = stream.read(size)
                if data:
                    chunks_read += 1
                return data

        return _Tracked()

    monkeypatch.setattr(backup_module, "_BACKUP_UPLOAD_MAX_UNCOMPRESSED_BYTES", 4096)
    monkeypatch.setattr(backup_module, "_BACKUP_UPLOAD_CHUNK_SIZE", 1024)
    monkeypatch.setattr(zipfile.ZipFile, "infolist", low_declared_infolist)
    monkeypatch.setattr(zipfile.ZipFile, "open", tracking_open)

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(archive), VALID_NAME)
    assert error.value.status_code == 413
    # Stopped as soon as decompressed bytes crossed 4096 (did not stream the full 16 KiB+).
    assert 0 < chunks_read <= 6
    assert os.listdir(backup_dir) == []


def test_forged_central_directory_file_size_is_rejected(
    backup_dir, tmp_path, monkeypatch
):
    """A real ZIP with a forged central-directory file_size is rejected without storing."""
    import struct

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("config.yaml", b"general: {}\n")
        archive.writestr("bazarr.db", _sqlite_bytes(tmp_path) + (b"\x00" * 65536))
    raw = bytearray(buffer.getvalue())

    cd_offset = raw.rfind(b"PK\x01\x02")
    assert cd_offset != -1
    struct.pack_into("<I", raw, cd_offset + 24, 1)

    monkeypatch.setattr(backup_module, "_BACKUP_UPLOAD_MAX_UNCOMPRESSED_BYTES", 4096)
    monkeypatch.setattr(backup_module, "_BACKUP_UPLOAD_CHUNK_SIZE", 1024)
    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(bytes(raw)), VALID_NAME)
    assert error.value.status_code in (400, 413)
    assert os.listdir(backup_dir) == []


def test_corrupt_crc_archive_is_rejected(backup_dir, tmp_path):
    """Streaming verification still catches corrupt member CRCs and returns 400."""
    import struct

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("config.yaml", b"general: {}\n")
        archive.writestr("bazarr.db", _sqlite_bytes(tmp_path))
    raw = bytearray(buffer.getvalue())

    # Corrupt the CRC-32 field of the first local file header and central directory entry.
    local_offset = raw.find(b"PK\x03\x04")
    cd_offset = raw.find(b"PK\x01\x02")
    assert local_offset != -1 and cd_offset != -1
    bad_crc = struct.unpack_from("<I", raw, local_offset + 14)[0] ^ 0xFFFFFFFF
    struct.pack_into("<I", raw, local_offset + 14, bad_crc)
    struct.pack_into("<I", raw, cd_offset + 16, bad_crc)

    with pytest.raises(BackupUploadError) as error:
        save_uploaded_backup(io.BytesIO(bytes(raw)), VALID_NAME)
    assert error.value.status_code == 400
    assert os.listdir(backup_dir) == []


# ---------------------------------------------------------------------------
# API endpoint tests: auth, password confirmation, size limit, conflict
# ---------------------------------------------------------------------------


def test_endpoint_rejects_missing_apikey(api_client, backup_dir, valid_sqlite_archive):
    response = api_client.post(
        UPLOAD_URL,
        data={"file": (io.BytesIO(valid_sqlite_archive), VALID_NAME)},
        content_type="multipart/form-data",
    )

    assert response.status_code == 401
    assert os.listdir(backup_dir) == []


def test_endpoint_enforces_password_confirmation_when_login_enabled(
    api_client, backup_dir, valid_sqlite_archive, monkeypatch
):
    monkeypatch.setitem(settings.auth, "type", "form")

    # API key alone without a confirmed session is refused with 403 confirm_password.
    refused = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={"file": (io.BytesIO(valid_sqlite_archive), VALID_NAME)},
        content_type="multipart/form-data",
    )
    assert refused.status_code == 403
    assert refused.get_json()["code"] == "confirm_password"
    assert os.listdir(backup_dir) == []

    # Signed-in session with a live password confirmation succeeds.
    with api_client.session_transaction() as sess:
        sess["logged_in"] = True
        sess["session_generation"] = current_generation()
        sess["password_confirmed_until"] = time.time() + 600

    accepted = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={"file": (io.BytesIO(valid_sqlite_archive), VALID_NAME)},
        content_type="multipart/form-data",
    )
    assert accepted.status_code == 204
    assert (backup_dir / VALID_NAME).read_bytes() == valid_sqlite_archive
    if os.name != "nt":
        assert (backup_dir / VALID_NAME).stat().st_mode & 0o777 == 0o600


def test_endpoint_stores_archive_when_no_login_configured(
    api_client, backup_dir, valid_sqlite_archive
):
    response = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={"file": (io.BytesIO(valid_sqlite_archive), VALID_NAME)},
        content_type="multipart/form-data",
    )

    assert response.status_code == 204
    assert (backup_dir / VALID_NAME).read_bytes() == valid_sqlite_archive


def test_endpoint_rejects_missing_file_invalid_archive_conflict_and_oversized(
    api_client, backup_dir, valid_sqlite_archive, monkeypatch
):
    missing = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={},
        content_type="multipart/form-data",
    )
    assert missing.status_code == 400

    bad = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={"file": (io.BytesIO(b"not a zip"), VALID_NAME)},
        content_type="multipart/form-data",
    )
    assert bad.status_code == 400
    assert os.listdir(backup_dir) == []

    (backup_dir / VALID_NAME).write_bytes(b"existing")
    conflict = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={"file": (io.BytesIO(valid_sqlite_archive), VALID_NAME)},
        content_type="multipart/form-data",
    )
    assert conflict.status_code == 409
    assert (backup_dir / VALID_NAME).read_bytes() == b"existing"

    monkeypatch.setattr(backups_api, "BACKUP_UPLOAD_MAX_BYTES", 0)
    oversized = api_client.post(
        UPLOAD_URL,
        headers={"X-API-KEY": API_KEY},
        data={"file": (io.BytesIO(os.urandom(256 * 1024)), VALID_NAME)},
        content_type="multipart/form-data",
    )
    assert oversized.status_code == 413


def test_hardlink_fallback_preserves_atomic_no_clobber_and_cleans_up_on_copy_error(
    tmp_path, backup_dir, valid_sqlite_archive, monkeypatch
):
    import errno
    import threading

    def unsupported_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    monkeypatch.setattr(os, "link", unsupported_link)

    # Single upload succeeds via O_CREAT | O_EXCL fallback.
    stored = save_uploaded_backup(io.BytesIO(valid_sqlite_archive), VALID_NAME)
    assert stored == VALID_NAME
    assert (backup_dir / VALID_NAME).read_bytes() == valid_sqlite_archive

    # Two concurrent uploads racing past the early final_path.exists() check
    # must still yield exactly one winner and one 409 conflict without clobbering.
    race_name = "bazarr_backup_v2.8.2_2026.12.16_01.02.03.zip"
    second_archive = _make_archive(
        {
            "config.yaml": b"general:\n  port: 6768\n",
            "bazarr.db": _sqlite_bytes(tmp_path),
        }
    )
    barrier = threading.Barrier(2)
    real_validate = backup_module._validate_backup_archive

    def synchronized_validate(path):
        real_validate(path)
        barrier.wait(timeout=5)

    monkeypatch.setattr(
        backup_module, "_validate_backup_archive", synchronized_validate
    )

    results = []
    errors = []

    def worker(payload):
        try:
            results.append(save_uploaded_backup(io.BytesIO(payload), race_name))
        except BackupUploadError as exc:
            errors.append(exc.status_code)

    threads = [
        threading.Thread(target=worker, args=(valid_sqlite_archive,)),
        threading.Thread(target=worker, args=(second_archive,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert results == [race_name]
    assert errors == [409]
    assert (backup_dir / race_name).read_bytes() in (
        valid_sqlite_archive,
        second_archive,
    )

    # A failure during atomic replace cleans up the reserved placeholder file.
    monkeypatch.setattr(backup_module, "_validate_backup_archive", real_validate)
    fail_name = "bazarr_backup_v2.8.2_2026.12.16_04.05.06.zip"

    def broken_replace(src, dst):
        raise OSError(errno.EXDEV, "replace failed")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        save_uploaded_backup(io.BytesIO(valid_sqlite_archive), fail_name)
    assert not (backup_dir / fail_name).exists()
