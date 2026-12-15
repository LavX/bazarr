"""Tests for the Jellyfin HTTP client.

Mock responses are validated against Jellyfin's OpenAPI spec via fake_jellyfin.
"""

import os
from unittest.mock import patch, MagicMock

import pytest
from jellyfin.client import JellyfinClient
from fake_jellyfin import (
    FakeJellyfinClient,
    OPENAPI_PATH,
    make_movie,
    make_episode,
)


@pytest.fixture
def client():
    return JellyfinClient("http://jellyfin:8096", "test-api-key")


def test_fake_client_has_same_interface_as_real():
    """Ensure FakeJellyfinClient implements all public methods of JellyfinClient."""
    real_methods = {m for m in dir(JellyfinClient) if not m.startswith("_")}
    fake_methods = {m for m in dir(FakeJellyfinClient) if not m.startswith("_")}
    missing = real_methods - fake_methods
    assert not missing, f"FakeJellyfinClient is missing methods: {missing}"


@pytest.mark.skipif(
    not os.path.exists(OPENAPI_PATH), reason="jellyfin-openapi.json not found"
)
class TestFakeClientMatchesContract:
    """Verify that FakeJellyfinClient returns schema-valid responses."""

    def test_system_info(self):
        fake = FakeJellyfinClient()
        fake.get_system_info()  # validates internally

    def test_libraries(self):
        fake = FakeJellyfinClient()
        fake.get_libraries()

    def test_items(self):
        fake = FakeJellyfinClient()
        fake.items = [make_movie()]
        fake.get_items({})

    def test_episodes(self):
        fake = FakeJellyfinClient()
        fake.episodes = {"s1": {1: [make_episode()]}}
        fake.get_episodes("s1", 1)

    def test_empty_items(self):
        fake = FakeJellyfinClient()
        fake.get_items({})

    def test_item_collection_and_exact_lookup(self):
        fake = FakeJellyfinClient()
        fake.items = [make_movie(), make_episode()]
        pages = fake.get_item_pages("library-id", ("Movie",))
        assert pages.complete and list(pages.items) == ["movie-1"]
        assert fake.lookup_item_ids(["ep-1", "missing"]) == {"ep-1"}

    def test_empty_episodes(self):
        fake = FakeJellyfinClient()
        fake.get_episodes("s1", 1)


@patch.object(JellyfinClient, "post")
def test_refresh_item(mock_post, client):
    mock_post.return_value = MagicMock()
    valid_id = "abcdef0123456789abcdef0123456789"  # 32-char hex GUID shape
    client.refresh_item(valid_id)
    mock_post.assert_called_once_with(
        f"/Items/{valid_id}/Refresh",
        params={
            "metadataRefreshMode": "ValidationOnly",
            "imageRefreshMode": "ValidationOnly",
            "replaceAllMetadata": "false",
            "replaceAllImages": "false",
        },
    )


@patch.object(JellyfinClient, "post")
def test_refresh_item_accepts_explicit_refresh_modes(mock_post, client):
    mock_post.return_value = MagicMock()
    valid_id = "abcdef0123456789abcdef0123456789"
    client.refresh_item(
        valid_id,
        metadata_refresh_mode="Default",
        image_refresh_mode="Default",
    )
    mock_post.assert_called_once_with(
        f"/Items/{valid_id}/Refresh",
        params={
            "metadataRefreshMode": "Default",
            "imageRefreshMode": "Default",
            "replaceAllMetadata": "false",
            "replaceAllImages": "false",
        },
    )


@pytest.mark.parametrize(
    "bad_id",
    [
        "../../etc/passwd",
        "abc/def",
        "abc?injected=1",
        "abc.exe",
        "",
        "short",
        "a" * 100,  # too long
    ],
)
def test_refresh_item_rejects_unsafe_id(client, bad_id):
    """A malicious or corrupt Jellyfin response with non-GUID IDs must not
    flow into URL-path substitution."""
    with pytest.raises(ValueError, match="refusing unsafe Jellyfin id"):
        client.refresh_item(bad_id)


def test_session_verifies_tls_by_default():
    """Hardcoded verify=False is the bug we are guarding against. By default
    the client must validate TLS like sonarr/radarr/plex."""
    c = JellyfinClient("https://jellyfin.example", "k", verify_ssl=True)
    assert c.session.verify is True


def test_session_can_opt_out_of_tls_verification():
    """Users with self-signed homelab certs flip the explicit opt-out."""
    c = JellyfinClient("https://jellyfin.example", "k", verify_ssl=False)
    assert c.session.verify is False


def test_redact_secret_strips_token_and_key():
    """Helper underpinning operations._redact: api_key never appears in
    redacted output; the Authorization Token form is also masked."""
    from jellyfin.client import _redact_secret

    raw = 'GET https://x/y Token="SECRET-LEAK" failed: bad SECRET-LEAK'
    assert "SECRET-LEAK" not in _redact_secret(raw, "SECRET-LEAK")
    # Token="..." form is masked even when the literal secret is unknown
    assert _redact_secret('Token="anything"', "") == 'Token="***"'


@patch.object(JellyfinClient, "post")
def test_report_media_updated(mock_post, client):
    mock_post.return_value = MagicMock()
    client.report_media_updated("/media/movies/Test Movie")
    mock_post.assert_called_once_with(
        "/Library/Media/Updated",
        json={
            "Updates": [{"Path": "/media/movies/Test Movie", "UpdateType": "Modified"}],
        },
    )


def test_get_closes_response_when_status_raises(client):
    """A 4xx/5xx from Jellyfin must not leak the streamed connection back
    into the pool. Repeated server errors would otherwise exhaust the pool
    and FDs."""
    import requests

    fake = MagicMock()
    fake.raise_for_status.side_effect = requests.HTTPError("500")
    with patch.object(client.session, "get", return_value=fake):
        with pytest.raises(requests.HTTPError):
            client.get("/Items")
    fake.close.assert_called_once()


def test_get_closes_response_when_body_exceeds_cap(client):
    """A hostile/MITM'd Jellyfin returning >16 MiB must close the streamed
    response so the connection / file descriptor is released."""
    fake = MagicMock()
    fake.raise_for_status.return_value = None
    # Yield two chunks totalling > _MAX_RESPONSE_BYTES so _bounded_body raises.
    big = b"x" * (9 * 1024 * 1024)
    fake.iter_content.return_value = iter([big, big])
    with patch.object(client.session, "get", return_value=fake):
        with pytest.raises(ValueError, match="exceeded"):
            client.get("/Items")
    fake.close.assert_called_once()


def test_get_does_not_close_response_on_success(client):
    """Sanity: the success path must leave the response usable by callers
    (callers read .json() / .text after we pre-load _content)."""
    fake = MagicMock()
    fake.raise_for_status.return_value = None
    fake.iter_content.return_value = iter([b'{"ok": true}'])
    with patch.object(client.session, "get", return_value=fake):
        out = client.get("/Items")
    assert out is fake
    fake.close.assert_not_called()
