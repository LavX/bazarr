"""Unit tests verifying core HTTP User-Agent branding uses Bazarr+."""

from __future__ import annotations

import io
from pathlib import Path
import zipfile

import pytest

from provider_hub.runtime import archive_store
from subliminal_patch.refiners import omdb as omdb_refiner
from subtitles.refiners import anilist as anilist_refiner


def test_init_sets_bazarr_plus_sz_user_agent():
    repo_root = Path(__file__).resolve().parents[2]
    init_source = (repo_root / "bazarr" / "init.py").read_text(encoding="utf-8")

    assert (
        'os.environ["SZ_USER_AGENT"] = f"Bazarr+/{os.environ[\'BAZARR_VERSION\']}"'
        in init_source
    )
    assert 'f"Bazarr/{' not in init_source


def test_anilist_client_uses_bazarr_plus_user_agent(monkeypatch):
    monkeypatch.setenv("SZ_USER_AGENT", "Bazarr+/2.8.2")
    client = anilist_refiner.AniListClient()
    assert client.session.headers["User-Agent"] == "Bazarr+/2.8.2"

    monkeypatch.delenv("SZ_USER_AGENT", raising=False)
    monkeypatch.setenv("BAZARR_VERSION", "2.8.2")
    fallback_client = anilist_refiner.AniListClient()
    assert fallback_client.session.headers["User-Agent"] == "Bazarr+/2.8.2"

    monkeypatch.delenv("BAZARR_VERSION", raising=False)
    bare_client = anilist_refiner.AniListClient()
    assert bare_client.session.headers["User-Agent"] == "Bazarr+"
    assert "Subliminal/" not in bare_client.session.headers["User-Agent"]


def test_omdb_refiner_uses_bazarr_plus_user_agent(monkeypatch):
    assert "Subliminal/" not in omdb_refiner.omdb_client.session.headers["User-Agent"]

    monkeypatch.setenv("SZ_USER_AGENT", "Bazarr+/2.8.2")
    assert omdb_refiner._default_user_agent() == "Bazarr+/2.8.2"

    monkeypatch.delenv("SZ_USER_AGENT", raising=False)
    monkeypatch.setenv("BAZARR_VERSION", "2.8.2")
    assert omdb_refiner._default_user_agent() == "Bazarr+/2.8.2"

    monkeypatch.delenv("BAZARR_VERSION", raising=False)
    assert omdb_refiner._default_user_agent() == "Bazarr+"


def test_archive_store_uses_bazarr_plus_user_agent(tmp_path):
    seen_headers = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("run.sh", b"#!/bin/sh\n")
    payload = buf.getvalue()

    class CapturingOpener:
        def open(self, request, timeout=None):
            seen_headers.append(dict(request.header_items()))
            return io.BytesIO(payload)

    asset = archive_store.ArchiveAsset(
        url="https://example.test/archive.zip",
        sha256="0" * 64,
        size=len(payload),
        format="zip",
        entrypoint="run.sh",
    )
    with pytest.raises(archive_store.ArchiveStoreError):
        archive_store._download_verified(
            asset, tmp_path / "out.zip", opener=CapturingOpener(), timeout=5
        )

    assert seen_headers
    assert seen_headers[0]["User-agent"] == "Bazarr+-Provider-Hub/2"
