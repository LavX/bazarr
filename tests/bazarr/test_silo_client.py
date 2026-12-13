"""Native Silo connection contracts with synthetic credentials."""

import pytest

from test_media_server_http import http_fixture as http_fixture


HEALTH = {"server_id": "synthetic-server", "server_name": "Native Silo", "status": "ok"}
LIBRARY_ROWS = [
    {
        "id": "7",
        "name": "Movies",
        "type": "movies",
        "paths": ["/media/movies"],
        "enabled": True,
    },
    {
        "id": "8",
        "name": "Shows",
        "type": "series",
        "paths": ["/media/shows"],
        "enabled": True,
    },
    {
        "id": "9",
        "name": "Music",
        "type": "music",
        "paths": ["/media/music"],
        "enabled": True,
    },
    {
        "id": "10",
        "name": "Offline",
        "type": "movies",
        "paths": ["/offline"],
        "enabled": False,
    },
    # Silo has no sports kind: a Sports folder is a mixed library, because the
    # recordings are neither a movie nor a series library on their own.
    {
        "id": "11",
        "name": "Sports",
        "type": "mixed",
        "paths": ["/media/sports"],
        "enabled": True,
    },
]
LIBRARIES = {"items": LIBRARY_ROWS}


def test_native_test_requires_authenticated_libraries_and_omits_absent_version(
    http_fixture, monkeypatch
):
    from silo.operations import silo_test_connection

    base, records = http_fixture([(200, HEALTH, {}), (200, LIBRARIES, {})])
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    result = silo_test_connection(base + "/reverse/silo/", "synthetic-key")
    assert result == {
        "success": True,
        "server_id": "synthetic-server",
        "server_name": "Native Silo",
    }
    assert [record["path"] for record in records] == [
        "/reverse/silo/api/v1/health",
        "/reverse/silo/api/v2/libraries",
    ]
    assert records[1]["headers"]["Authorization"] == "Bearer synthetic-key"


@pytest.mark.parametrize(
    ("status", "code"), [(401, "unauthorized"), (403, "forbidden")]
)
def test_public_health_does_not_prove_key_or_admin_scope(http_fixture, status, code):
    from silo.operations import silo_test_connection

    base, records = http_fixture(
        [(200, HEALTH, {}), (status, b"synthetic-sensitive-detail", {})]
    )
    assert silo_test_connection(base, "synthetic-key") == {
        "success": False,
        "error_code": code,
    }
    assert len(records) == 2


def test_library_selector_uses_native_shapes_string_ids_and_enabled_media_types(
    http_fixture,
):
    from silo.operations import silo_get_libraries

    base, _records = http_fixture([(200, LIBRARIES, {})])
    assert silo_get_libraries(base, "synthetic-key") == {
        "data": [
            {"id": "7", "name": "Movies", "type": "movies", "paths": ["/media/movies"]},
            {"id": "8", "name": "Shows", "type": "series", "paths": ["/media/shows"]},
            {"id": "11", "name": "Sports", "type": "mixed", "paths": ["/media/sports"]},
        ],
        "error_code": None,
    }


@pytest.mark.parametrize(
    ("stored", "canonical"),
    [
        ("Mixed", "mixed"),
        (" MOVIES ", "movies"),
        ("movie", "movies"),
        ("TV", "series"),
        ("tvshows", "series"),
        # Silo's Unicode lowercasing reads these as mixed, and its TrimSpace set
        # includes NBSP and the ideographic space. The helper reproduces both, so
        # the row stays selectable.
        ("M\u0130XED", "mixed"),
        ("\u00a0mixed\u00a0", "mixed"),
        ("\u3000mixed", "mixed"),
    ],
    ids=[
        "mixed",
        "spaced-movies",
        "movie",
        "tv",
        "tvshows",
        "dotted-capital-i",
        "nbsp-padded",
        "ideographic-space",
    ],
)
def test_a_video_library_kind_is_normalised_the_way_silo_normalises_it(
    http_fixture, stored, canonical
):
    """Silo stores media_folders.type as free text and matches it case and
    space insensitively (internal/librarykind), so the selector has to apply
    the same rule rather than an exact string comparison."""
    from silo.operations import silo_get_libraries

    base, _records = http_fixture(
        [
            (
                200,
                {
                    "items": [
                        {
                            "id": "7",
                            "name": "Library",
                            "type": stored,
                            "paths": ["/media"],
                            "enabled": True,
                        }
                    ]
                },
                {},
            )
        ]
    )
    assert silo_get_libraries(base, "synthetic-key") == {
        "data": [
            {"id": "7", "name": "Library", "type": canonical, "paths": ["/media"]},
        ],
        "error_code": None,
    }


@pytest.mark.parametrize(
    "stored",
    [
        "\u001cmixed",
        "\u001fmixed",
        "mixed\u001c",
        "mixed\u0000",
        # U+200B is not in Go's TrimSpace set, so it must not be trimmed into a kind.
        "\u200bmixed",
    ],
    ids=[
        "unit-separator",
        "unit-separator-trailing",
        "suffix",
        "nul",
        "zero-width-space",
    ],
)
def test_a_control_character_does_not_become_a_video_kind(http_fixture, stored):
    """Python's strip() trims U+001C to U+001F and Go's TrimSpace does not, so
    a control character must not be trimmed into a kind Silo would refuse."""
    from silo.operations import silo_get_libraries

    base, _records = http_fixture(
        [
            (
                200,
                {
                    "items": [
                        {
                            "id": "7",
                            "name": "Library",
                            "type": stored,
                            "paths": ["/media"],
                            "enabled": True,
                        }
                    ]
                },
                {},
            )
        ]
    )
    assert silo_get_libraries(base, "synthetic-key") == {"data": [], "error_code": None}


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {**HEALTH, "status": "unhealthy"},
        {**HEALTH, "server_id": 7},
        {"status": "ok", "server_name": "Name"},
    ],
)
def test_invalid_health_is_rejected(http_fixture, body):
    from silo.operations import silo_test_connection

    base, _records = http_fixture([(200, body, {})])
    assert silo_test_connection(base, "synthetic-key") == {
        "success": False,
        "error_code": "invalid_response",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"libraries": LIBRARY_ROWS},
        LIBRARY_ROWS,
        None,
        {"items": [None]},
        {"items": [{**LIBRARY_ROWS[0], "id": 7}]},
        {"items": [{**LIBRARY_ROWS[0], "id": "0007"}]},
        {"items": [{**LIBRARY_ROWS[0], "id": True}]},
        {"items": [{**LIBRARY_ROWS[0], "paths": "/media"}]},
        {"items": [{**LIBRARY_ROWS[0], "paths": [3]}]},
        {"items": [{**LIBRARY_ROWS[0], "enabled": "true"}]},
        {"items": [{**LIBRARY_ROWS[0], "type": None}]},
        {"items": [LIBRARY_ROWS[0], LIBRARY_ROWS[0]]},
    ],
)
def test_invalid_native_libraries_are_not_success_or_partial_data(http_fixture, body):
    from silo.operations import silo_get_libraries, silo_test_connection

    body = b"null" if body is None else body
    base, _records = http_fixture([(200, body, {}), (200, HEALTH, {}), (200, body, {})])
    assert silo_get_libraries(base, "synthetic-key") == {
        "data": [],
        "error_code": "invalid_response",
    }
    assert silo_test_connection(base, "synthetic-key") == {
        "success": False,
        "error_code": "invalid_response",
    }


@pytest.mark.parametrize("apikey", [None, 123, "", " ", "synthetic\nkey"])
def test_invalid_credentials_are_sanitized(apikey):
    from silo.operations import silo_test_connection

    assert silo_test_connection("http://server", apikey) == {
        "success": False,
        "error_code": "missing_credentials",
    }


def test_library_errors_and_redirects_are_sanitized_without_following(http_fixture):
    from silo.operations import silo_get_libraries

    target, target_records = http_fixture([])
    base, _records = http_fixture(
        [
            (307, b"", {"Location": target + "/capture"}),
            (500, b"synthetic-private-response", {}),
        ]
    )
    assert silo_get_libraries(base, "synthetic-key") == {
        "data": [],
        "error_code": "redirect_denied",
    }
    assert silo_get_libraries(base, "synthetic-key") == {
        "data": [],
        "error_code": "server_error",
    }
    assert target_records == []


# ------------------------------------------------------------- library rung

ACCEPTED = {"status": "accepted", "mode": "library", "library_id": "7"}


def test_declared_rungs_stop_at_the_path_because_silo_publishes_no_identifiers():
    from media_servers import resolution
    from silo.client import SiloClient

    assert SiloClient.REFRESH_STEPS == (resolution.PATH, resolution.LIBRARY)
    assert resolution.PROVIDER_ID not in SiloClient.REFRESH_STEPS
    assert resolution.TITLE_YEAR not in SiloClient.REFRESH_STEPS


def test_library_rung_submits_one_whole_library_scan(http_fixture):
    import json
    from silo.client import SiloClient

    base, records = http_fixture([(202, ACCEPTED, {})])
    with SiloClient(base + "/silo", "synthetic-key") as client:
        assert client.refresh_library("0007") == {"status": "requested"}
    assert records[0]["method"] == "POST"
    assert records[0]["path"] == "/silo/api/v2/scan"
    assert json.loads(records[0]["body"]) == {"library_id": "7"}
    assert records[0]["headers"]["Authorization"] == "Bearer synthetic-key"


def test_a_library_already_scanned_in_this_pass_is_not_scanned_again(http_fixture):
    """Silo's library scan is the same broad request for every file in it."""
    from silo.client import SiloClient

    base, records = http_fixture(
        [(202, ACCEPTED, {}), (202, {**ACCEPTED, "library_id": "8"}, {})]
    )
    scanned = set()

    def coalesce(library):
        seen = library in scanned
        scanned.add(library)
        return seen

    with SiloClient(base, "synthetic-key") as client:
        assert client.refresh_library("0007", coalesce=coalesce) == {
            "status": "requested"
        }
        assert client.refresh_library("7", coalesce=coalesce) == {"status": "requested"}
        assert client.refresh_library("8", coalesce=coalesce) == {"status": "requested"}
    from json import loads

    assert [loads(record["body"]) for record in records] == [
        {"library_id": "7"},
        {"library_id": "8"},
    ]


@pytest.mark.parametrize(
    "body",
    [
        {**ACCEPTED, "status": "queued"},
        {**ACCEPTED, "mode": "file"},
        {**ACCEPTED, "library_id": "8"},
        {**ACCEPTED, "library_id": 7},
        [ACCEPTED],
    ],
    ids=["status", "mode", "other-library", "int-id", "shape"],
)
def test_a_scan_this_did_not_ask_for_is_never_accepted(http_fixture, body):
    from media_servers.http import MediaServerError
    from silo.client import SiloClient

    base, records = http_fixture([(202, body, {})])
    with (
        SiloClient(base, "synthetic-key") as client,
        pytest.raises(MediaServerError, match="invalid_response"),
    ):
        client.refresh_library("7")
    assert len(records) == 1


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (200, "request_rejected"),
        (400, "request_rejected"),
        (401, "unauthorized"),
        (404, "not_found"),
        (500, "server_error"),
        (307, "redirect_denied"),
    ],
)
def test_library_scan_rejections_are_sanitized_codes(http_fixture, status, code):
    from media_servers.http import MediaServerError
    from silo.client import SiloClient

    base, _records = http_fixture(
        [(status, b"synthetic-private-detail", {"Location": "http://elsewhere/"})]
    )
    with (
        SiloClient(base, "synthetic-key") as client,
        pytest.raises(MediaServerError, match=code),
    ):
        client.refresh_library("7")


@pytest.mark.parametrize(
    "library_id", ["", "0", "0000", "7a", " 7", "7.0", None, 7, "9" * 20]
)
def test_an_unusable_library_id_never_reaches_the_server(http_fixture, library_id):
    from media_servers.http import MediaServerError
    from silo.client import SiloClient

    base, records = http_fixture([])
    with (
        SiloClient(base, "synthetic-key") as client,
        pytest.raises(MediaServerError, match="library_invalid"),
    ):
        client.refresh_library(library_id)
    assert records == []


def test_library_scan_is_bracketed_by_the_revision_guard(http_fixture):
    from media_servers.http import MediaServerError
    from silo.client import SiloClient

    calls = []
    base, records = http_fixture([(202, ACCEPTED, {})])

    def guard():
        calls.append(len(records))
        if len(calls) > 1:
            raise MediaServerError("configuration_changed")

    with (
        SiloClient(base, "synthetic-key") as client,
        pytest.raises(MediaServerError, match="configuration_changed"),
    ):
        client.refresh_library("7", ensure_current=guard)
    assert calls == [0, 1]


def test_catalog_item_exists_checks_admin_catalog_items_and_rejects_errors(
    http_fixture,
):
    from media_servers.http import MediaServerError
    from silo.client import SiloClient

    base, records = http_fixture(
        [
            (200, {"items": [{"content_id": "movie-tmdb-1"}]}, {}),
            (200, {"items": []}, {}),
            (200, {"items": [{"content_id": "movie-tmdb-other"}]}, {}),
            (401, b"", {}),
            (200, {"items": "bad"}, {}),
        ]
    )
    with SiloClient(base, "synthetic-key") as client:
        assert client.catalog_item_exists("movie-tmdb-1") is True
        assert client.catalog_item_exists("movie-tmdb-2") is False
        assert client.catalog_item_exists("movie-tmdb-2") is False
        with pytest.raises(MediaServerError, match="unauthorized"):
            client.catalog_item_exists("movie-tmdb-3")
        with pytest.raises(MediaServerError, match="invalid_response"):
            client.catalog_item_exists("movie-tmdb-4")
    assert records[0]["path"] == "/api/v2/admin/catalog/items?content_ids=movie-tmdb-1"
    assert records[0]["headers"]["Authorization"] == "Bearer synthetic-key"


def test_locate_tries_silos_own_precedence_and_embeds_the_series_anchor(http_fixture):
    from media_servers.resolution import MediaMetadata
    from silo.client import SiloClient

    base, records = http_fixture(
        [
            (200, {"items": []}, {}),
            (200, {"items": [{"content_id": "movie-imdb-tt1"}]}, {}),
            (200, {"items": [{"content_id": "series-tvdb-78874"}]}, {}),
            (200, {"items": [{"content_id": "episode-tvdb-78874-1-1"}]}, {}),
        ]
    )
    with SiloClient(base, "synthetic-key") as client:
        assert (
            client.locate("movie", MediaMetadata(imdb_id="tt1", tmdb_id="19"))
            == "movie-imdb-tt1"
        )
        assert (
            client.locate("series", MediaMetadata(tvdb_id=78874, imdb_id="tt2"))
            == "series-tvdb-78874"
        )
        assert client.locate(
            "episode", MediaMetadata(tvdb_id=78874, season=1, episode=1)
        ) == ("episode-tvdb-78874-1-1")
    assert [record["path"] for record in records] == [
        "/api/v2/admin/catalog/items?content_ids=movie-tmdb-19",
        "/api/v2/admin/catalog/items?content_ids=movie-imdb-tt1",
        "/api/v2/admin/catalog/items?content_ids=series-tvdb-78874",
        "/api/v2/admin/catalog/items?content_ids=episode-tvdb-78874-1-1",
    ]


def test_locate_never_asks_with_an_id_that_could_change_the_path(http_fixture):
    from media_servers.resolution import MediaMetadata
    from silo.client import SiloClient

    base, records = http_fixture([])
    with SiloClient(base, "synthetic-key") as client:
        assert (
            client.locate("movie", MediaMetadata(imdb_id="tt1/../x", tmdb_id="1;2"))
            is None
        )
        assert client.locate("movie", MediaMetadata(title="No identifiers")) is None
        assert client.locate("episode", MediaMetadata(tvdb_id=1)) is None
    assert records == []
