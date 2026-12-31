"""Complete native file reconciliation with colliding owners on both engines."""

import copy
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from test_sportarr_kind_migration import migration_engine  # noqa: F401


@pytest.fixture
def library(migration_engine, monkeypatch):  # noqa: F811
    from app.database import Base, TableArrInstances, TableSportsLeagues
    from sportarr.sync import events

    Base.metadata.create_all(migration_engine)
    session = sessionmaker(bind=migration_engine, expire_on_commit=False)()
    with migration_engine.connect() as connection:
        connection.execute(
            sa.insert(TableArrInstances),
            [
                dict(
                    kind="sportarr",
                    name=str(i),
                    stable_key=str(i),
                    port=1867,
                    path_mappings=json.dumps([["/sports", f"/owner-{i}"]]),
                )
                for i in (1, 2)
            ],
        )
        connection.execute(
            sa.insert(TableSportsLeagues),
            [
                dict(id=50 + i, arr_instance_id=i, sportarrLeagueId=7, title="League")
                for i in (1, 2)
            ],
        )
    monkeypatch.setattr(events, "database", session)
    monkeypatch.setattr(events, "notify", lambda *args: None)
    # Subtitle discovery has its own real-media/ownership integration suite.
    monkeypatch.setattr(events, "refresh_event_files", lambda *args, **kwargs: None)
    yield session, events
    session.close()


def file(file_id=9, part=1, **kwargs):
    return (
        dict(
            id=file_id,
            eventId=8,
            filePath=f"/sports/part-{file_id}.mkv",
            size=100000,
            partNumber=part,
            partName="Main" if part else None,
            exists=True,
            releaseTitle=None,
            quality="WEBDL-1080p",
            codec="H.264",
            audioCodec="AAC",
            languages=["French"],
        )
        | kwargs
    )


def event(files=None, **kwargs):
    return (
        dict(
            id=8,
            leagueId=7,
            title="Card",
            monitored=True,
            eventDate="2026-09-01T12:00:00Z",
            broadcastDate="2026-09-01T00:00:00",
            seasonNumber=None,
            episodeNumber=None,
            hasFile=True,
            files=[file()] if files is None else files,
        )
        | kwargs
    )


def remote(monkeypatch, module, data, *, page_size=1000, change=None):
    calls = []

    def get(path):
        from urllib.parse import parse_qs, urlsplit

        calls.append(path)
        if path == "/api/events":
            return SimpleNamespace(status_code=200, json=lambda: data)
        if path.startswith("/api/events/"):
            found = next(
                (item for item in data if item["id"] == int(path.rsplit("/", 1)[-1])),
                None,
            )
            return SimpleNamespace(
                status_code=200 if found else 404, json=lambda: found
            )
        query = parse_qs(urlsplit(path).query)
        assert query["showAll"] == ["true"]
        page = int(query["page"][0])
        if change:
            change()
        size = min(page_size, int(query["pageSize"][0]))
        payload = dict(
            page=page,
            pageSize=size,
            totalRecords=len(data),
            totalPages=(len(data) + size - 1) // size,
            records=data[(page - 1) * size : page * size],
        )
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(
        module.ArrClientFactory, "from_row", lambda *args: SimpleNamespace(get=get)
    )
    return calls


def rows(session):
    from app.database import TableSportsEvents

    session.expire_all()
    return (
        session.execute(sa.select(TableSportsEvents).order_by(TableSportsEvents.id))
        .scalars()
        .all()
    )


def test_file_identity_swaps_replacements_and_owned_pruning(library, monkeypatch):
    from app.database import TableHistorySports, TableSportsEvents

    session, sync = library
    remote(monkeypatch, sync, [event([file(9, 1), file(10, 2)])])
    a = sync.sync_events(51, 1)
    b = sync.sync_events(52, 2)
    assert len(a) == len(b) == 2 and set(a).isdisjoint(b)
    for row in rows(session):
        session.execute(
            sa.insert(TableHistorySports).values(
                arr_instance_id=row.arr_instance_id,
                league_id=row.league_id,
                event_id=row.id,
            )
        )
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id.in_(a))
        .values(subtitles="[['fr', '/old.fr.srt', 123]]", ffprobe_cache=b"cached")
    )
    remote(monkeypatch, sync, [event([file(9, 2), file(10, 1)])])
    assert set(sync.sync_events(51, 1)) == set(a)
    current = {row.file_id: row for row in rows(session) if row.arr_instance_id == 1}
    assert current[9].id == a[0] and current[9].partNumber == 2
    assert current[10].id == a[1] and current[10].partNumber == 1
    assert current[9].ffprobe_cache == b"cached"
    remote(monkeypatch, sync, [event([file(11, 2), file(10, 1)])])
    assert set(sync.sync_events(51, 1)) == set(a)
    current = {row.file_id: row for row in rows(session) if row.arr_instance_id == 1}
    assert current[11].id == a[0] and current[11].ffprobe_cache is None
    assert current[11].subtitles == "[]" and current[11].sceneName is None
    assert (
        session.execute(
            sa.select(sa.func.count()).select_from(TableHistorySports)
        ).scalar()
        == 4
    )
    remote(monkeypatch, sync, [])
    assert sync.sync_events(51, 1) == []
    assert [row.id for row in rows(session)] == b


def test_stable_sync_retains_all_rows_but_searches_only_changed_recordings(
    library, monkeypatch
):
    from app.database import TableSportsEvents

    session, sync = library
    monkeypatch.setattr(sync.settings.general, "parse_embedded_audio_track", False)
    refreshes = []
    monkeypatch.setattr(
        sync,
        "refresh_event_files",
        lambda ids, owner, **kwargs: refreshes.append(
            (list(ids), owner, kwargs.get("search_event_ids"))
        ),
    )
    data = [event([file(9, 1), file(10, 2)])]
    remote(monkeypatch, sync, data)
    owned = sync.sync_events(51, 1)
    other = sync.sync_events(52, 2)
    assert refreshes == [(owned, 1, owned), (other, 2, other)]
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id.in_(owned))
        .values(missing_subtitles="['en']", failedAttempts="[['en', 2]]")
    )
    session.commit()
    refreshes.clear()
    assert sync.sync_events(51, 1) == owned
    assert refreshes == [(owned, 1, [])]
    assert {row.id for row in rows(session)} == set(owned + other)
    assert all(
        row.failedAttempts == "[['en', 2]]" for row in rows(session) if row.id in owned
    )

    data[0]["files"][0]["quality"] = "WEBDL-2160p"
    data[0]["files"].append(file(11, 3))
    refreshes.clear()
    changed = sync.sync_events(51, 1)
    assert changed[:2] == owned
    assert refreshes == [(changed, 1, [owned[0], changed[2]])]
    assert all(row.resolution == "1080p" for row in rows(session) if row.id in other)


def test_recording_refresh_searches_only_explicit_changed_ids(monkeypatch):
    from sportarr import hash_index, workflows
    from sportarr.sync.events import refresh_event_files
    from subtitles.indexer import sports

    calls = []
    monkeypatch.setattr(
        hash_index,
        "refresh_recording_index",
        lambda owner, ids, **kwargs: calls.append(("recordings", list(ids), owner)),
    )
    monkeypatch.setattr(
        sports,
        "refresh_sports_files",
        lambda ids, owner, **kwargs: calls.append(("subtitles", list(ids), owner)),
    )
    monkeypatch.setattr(
        workflows,
        "search_after_sync",
        lambda session, ids, owner, **kwargs: calls.append(
            ("search", list(ids), owner)
        ),
    )
    refresh_event_files([61, 62], 1, search_event_ids=[62])
    assert calls == [
        ("recordings", [61, 62], 1),
        ("subtitles", [61, 62], 1),
        ("search", [62], 1),
    ]
    calls.clear()
    refresh_event_files([61, 62], 1, search_event_ids=[])
    assert calls == [("recordings", [61, 62], 1), ("subtitles", [61, 62], 1)]


@pytest.mark.parametrize("enabled", [False, True])
def test_strm_pointer_support_preserves_owned_sync_rows(library, monkeypatch, enabled):
    session, sync = library
    monkeypatch.setattr(sync.settings.general, "enable_strm_support", enabled)
    remote(
        monkeypatch,
        sync,
        [
            event(
                [
                    file(9, 1, filePath="/sports/card.STRM", size=80),
                    file(10, 2, filePath="/sports/missing.strm", size=80, exists=False),
                    file(11, 3, size=80),
                ]
            )
        ],
    )
    owned = sync.sync_events(51, 1)
    other = sync.sync_events(52, 2)
    assert len(owned) == len(other) == int(enabled)
    assert set(owned).isdisjoint(other)
    assert sync.sync_events(51, 1) == owned
    assert {row.id for row in rows(session)} == set(owned + other)
    if enabled:
        assert all(
            row.path == "/sports/card.STRM" and row.file_size == 80
            for row in rows(session)
        )
        monkeypatch.setattr(sync.settings.general, "enable_strm_support", False)
        assert sync.sync_events(51, 1) == []
        assert [row.id for row in rows(session)] == other


def test_complete_pages_null_numbers_and_playable_files(library, monkeypatch):
    session, sync = library
    data = [
        event([file(9, None), file(10, 2, exists=False)]),
        event([file(11, None, eventId=12)], id=12, title="Other"),
        event([file(13, 1, eventId=13, size=20480)], id=13),
    ]
    calls = remote(monkeypatch, sync, data, page_size=1)
    ids = sync.sync_events(51, 1, page_size=1)
    assert len(ids) == 2 and len(calls) == 3
    assert all(
        row.partNumber == 0 and row.season is None and row.episode is None
        for row in rows(session)
    )
    assert rows(session)[0].audio_language == "['French']"


@pytest.mark.parametrize(
    "defect",
    [
        "duplicate-event",
        "duplicate-file",
        "duplicate-part",
        "duplicate-path",
        "wrong-owner",
        "bad-files",
        "bad-size",
        "bad-page",
        "missing-page",
        "changed-total",
        "short-page",
    ],
)
def test_invalid_or_partial_response_cannot_change_rows(library, monkeypatch, defect):
    session, sync = library
    remote(monkeypatch, sync, [event()])
    ids = sync.sync_events(51, 1)
    data = [event(title="Must not save"), event([], id=12)]
    if defect == "duplicate-event":
        data[1] = copy.deepcopy(data[0])
    if defect == "duplicate-file":
        data[0]["files"].append(file(9, 2))
    if defect == "duplicate-part":
        data[0]["files"].append(file(10, 1))
    if defect == "duplicate-path":
        data[0]["files"].append(file(10, 2, filePath="/sports/part-9.mkv"))
    if defect == "wrong-owner":
        data[0]["leagueId"] = 99
    if defect == "bad-files":
        data[0]["files"] = None
    if defect == "bad-size":
        data[0]["files"][0]["size"] = "huge"
    calls = remote(monkeypatch, sync, data, page_size=1)
    factory = sync.ArrClientFactory.from_row

    def wrapped(*args):
        client = factory(*args)
        get = client.get

        def fail(path):
            response = get(path)
            payload = response.json()
            if defect == "bad-page":
                payload["page"] = 0
            if defect == "missing-page" and len(calls) == 2:
                response.status_code = 503
            if defect == "changed-total" and len(calls) == 2:
                payload["totalRecords"] = 3
            if defect == "short-page":
                payload["records"] = []
            return response

        client.get = fail
        return client

    monkeypatch.setattr(sync.ArrClientFactory, "from_row", wrapped)
    with pytest.raises(ValueError):
        sync.sync_events(51, 1, page_size=1)
    assert [row.id for row in rows(session)] == ids
    assert rows(session)[0].title == "Card"


@pytest.mark.parametrize(
    "change", [{"enabled": 0}, {"ip": "changed"}, {"path_mappings": "[]"}]
)
def test_owner_change_during_fetch_rejects_write(library, monkeypatch, change):
    from app.database import TableArrInstances

    session, sync = library
    remote(monkeypatch, sync, [event()])
    ids = sync.sync_events(51, 1)
    remote(
        monkeypatch,
        sync,
        [],
        change=lambda: session.execute(
            sa.update(TableArrInstances)
            .where(TableArrInstances.id == 1)
            .values(**change)
        ),
    )
    with pytest.raises(ValueError):
        sync.sync_events(51, 1)
    assert [row.id for row in rows(session)] == ids


def test_mutation_failure_rolls_back_swaps_and_history(library, monkeypatch):
    session, sync = library
    remote(monkeypatch, sync, [event([file(9, 1), file(10, 2)])])
    ids = sync.sync_events(51, 1)
    remote(monkeypatch, sync, [event([file(9, 2), file(10, 1)])])

    def fail(*args):
        raise RuntimeError("injected")

    monkeypatch.setattr(sync, "_prune_events", fail)
    with pytest.raises(RuntimeError):
        sync.sync_events(51, 1)
    assert [(row.id, row.partNumber) for row in rows(session)] == list(zip(ids, [1, 2]))


def test_local_identity_and_mapping_are_explicit(library, monkeypatch):
    from sportarr import identity
    from utilities import path_mappings as mapping
    from app.database import TableArrInstances

    session, sync = library
    monkeypatch.setattr(identity, "database", session)
    remote(monkeypatch, sync, [event()])
    a, b = sync.sync_events(51, 1)[0], sync.sync_events(52, 2)[0]
    context = identity.resolve_event(a, 1)
    assert (
        context.event_id,
        context.league_id,
        context.arr_instance_id,
        context.upstream_event_id,
        context.upstream_league_id,
        context.file_id,
    ) == (a, 51, 1, 8, 7, 9)
    assert (
        context.original_path == "/sports/part-9.mkv"
        and context.mapped_path == "/owner-1/part-9.mkv"
    )
    for local, owner in [(a, 2), (b, 1), (8, 1), (True, 1)]:
        with pytest.raises(ValueError):
            identity.resolve_event(local, owner)
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 1).values(enabled=0)
    )
    with pytest.raises(ValueError):
        identity.resolve_event(a)
    assert identity.resolve_event(a, enabled_only=False).arr_instance_id == 1
    assert (
        mapping.apply_sports_mapping("/sports-other/file.mkv", [["/sports", "/local"]])
        == "/sports-other/file.mkv"
    )
    assert (
        mapping.apply_sports_mapping("/other/sports/file.mkv", [["/sports", "/local"]])
        == "/other/sports/file.mkv"
    )
    assert mapping.apply_sports_mapping("/sports/file.mkv", []) == "/sports/file.mkv"


def test_mapping_service_roundtrip_validation_and_legacy_behavior(schema_session):
    from arr_instances import service
    from arr_instances.repository import ArrInstanceRepository

    mapping = [["/sports", "/local"]]
    result, status = service.create_instance(
        schema_session, dict(kind="sportarr", name="Sports", path_mappings=mapping)
    )
    assert status == 201 and result["path_mappings"] == mapping
    owner = result["id"]
    assert (
        json.loads(ArrInstanceRepository(schema_session).get(owner).path_mappings)
        == mapping
    )
    assert (
        service.update_instance(schema_session, owner, {"name": "Changed"})[0][
            "path_mappings"
        ]
        == mapping
    )
    for invalid in [
        "",
        {},
        [["", "/local"]],
        [["/a"]],
        [["/a", "/b", "/c"]],
        [[True, "/b"]],
    ]:
        assert (
            service.update_instance(schema_session, owner, {"path_mappings": invalid})[
                1
            ]
            == 400
        )
    assert (
        service.update_instance(schema_session, owner, {"path_mappings": []})[0][
            "path_mappings"
        ]
        == []
    )
    assert (
        service.create_instance(
            schema_session, dict(kind="sonarr", name="TV", path_mappings=mapping)
        )[1]
        == 400
    )


def test_rootfolders_are_complete_owned_and_mapped(library, monkeypatch, tmp_path):
    from app.database import TableArrInstances, TableSportsLeaguesRootfolder
    from sportarr import rootfolder

    session, _ = library
    monkeypatch.setattr(rootfolder, "database", session)
    monkeypatch.setattr(rootfolder, "notify", lambda *args: None)
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(tmp_path)]]))
    )
    payload = [dict(id=1, path="/sports")]

    def get(path):
        assert path == "/api/rootfolder"
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(
        rootfolder.ArrClientFactory, "from_row", lambda *a: SimpleNamespace(get=get)
    )
    rootfolder.sync_rootfolders(1)
    rootfolder.sync_rootfolders(2)
    roots = (
        session.execute(
            sa.select(TableSportsLeaguesRootfolder).order_by(
                TableSportsLeaguesRootfolder.id
            )
        )
        .scalars()
        .all()
    )
    assert [(r.arr_instance_id, r.rootfolder_id, r.accessible) for r in roots] == [
        (1, 1, 1),
        (2, 1, 0),
    ]
    payload.append(dict(id=1, path="/bad"))
    with pytest.raises(ValueError):
        rootfolder.sync_rootfolders(1)
    payload.clear()
    rootfolder.sync_rootfolders(1)
    assert session.execute(
        sa.select(TableSportsLeaguesRootfolder.arr_instance_id)
    ).scalars().all() == [2]


def test_event_library_local_ids_pagination_and_disabled_admin_view(
    library, monkeypatch
):
    from app.database import TableArrInstances
    from sportarr.library import list_events, get_event

    session, sync = library
    remote(monkeypatch, sync, [event([file(9, None)])])
    a, b = sync.sync_events(51, 1)[0], sync.sync_events(52, 2)[0]
    response = list_events(session, 51, 1)
    assert response["total"] == 1 and response["data"][0]["id"] == a
    item = response["data"][0]
    assert item["partNumber"] is None and item["hasFile"] is True
    assert item["mapped_path"] == "/owner-1/part-9.mkv" and "ffprobe_cache" not in item
    assert get_event(session, b, 1) is None and get_event(session, 8, 1) is None
    with pytest.raises(ValueError):
        list_events(session, 51, 2)
    assert list_events(session, 51, 1, start=1)["data"] == []
    session.execute(
        sa.update(TableArrInstances).where(TableArrInstances.id == 1).values(enabled=0)
    )
    assert get_event(session, a) is None
    assert get_event(session, a, 1, enabled_only=False)["id"] == a


def test_authenticated_event_and_rootfolder_http_scope(library, monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys
    from types import ModuleType
    from flask import Flask
    from flask_restx import Api
    from app.config import settings

    session, sync = library
    remote(monkeypatch, sync, [event()])
    a, b = sync.sync_events(51, 1)[0], sync.sync_events(52, 2)[0]
    root = Path(__file__).resolve().parents[2] / "bazarr" / "api"
    for name in ("_sports_files_api", "_sports_files_api.sports"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    for name, path in [
        ("_sports_files_api.utils", root / "utils.py"),
        ("_sports_files_api.sports.leagues", root / "sports/leagues.py"),
        ("_sports_files_api.sports.events", root / "sports/events.py"),
    ]:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "database", session)
    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(module.api_ns_sports_events, path="/")
    client = app.test_client()
    headers = {"X-API-KEY": settings.auth.apikey}
    for url in [
        f"/sports/events/{a}",
        "/sports/leagues/51/events",
        "/sports/rootfolders",
    ]:
        assert client.get(url).status_code == 401
    assert (
        client.get(f"/sports/events/{a}?arr_instance_id=1", headers=headers).json["id"]
        == a
    )
    assert (
        client.get(f"/sports/events/{a}?arr_instance_id=2", headers=headers).status_code
        == 404
    )
    assert (
        client.get("/sports/events/8?arr_instance_id=1", headers=headers).status_code
        == 404
    )
    result = client.get("/sports/leagues/51/events?arr_instance_id=1", headers=headers)
    assert result.status_code == 200 and result.json["data"][0]["id"] == a
    assert b not in [r["id"] for r in result.json["data"]]
    # A league this owner does not have is NOT FOUND, matching the series and
    # movies equivalents; it used to be reported as a malformed request
    # because every sports helper raised a bare ValueError.
    assert (
        client.get(
            "/sports/leagues/51/events?arr_instance_id=2", headers=headers
        ).status_code
        == 404
    )
    # A malformed owner or page window stays a bad request.
    for query in ["arr_instance_id=0", "length=0", "start=-1"]:
        assert (
            client.get(
                "/sports/leagues/51/events?" + query, headers=headers
            ).status_code
            == 400
        )
    assert client.get("/sports/rootfolders", headers=headers).status_code == 400
    assert client.get(
        "/sports/rootfolders?arr_instance_id=1", headers=headers
    ).json == {"data": []}


def test_sync_monitoring_policy_validates_before_filtering(library, monkeypatch):
    from app.database import TableArrInstances

    session, sync = library
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(
            options=json.dumps(
                {"sports_settings": {"sync_only_monitored_events": True}}
            )
        )
    )
    remote(monkeypatch, sync, [event(monitored=False)])
    assert sync.sync_events(51, 1) == []


def test_file_identity_conflict_with_other_league_cannot_mutate(library, monkeypatch):
    from app.database import TableSportsLeagues, TableSportsEvents

    session, sync = library
    session.execute(
        sa.insert(TableSportsLeagues).values(
            id=53, arr_instance_id=1, sportarrLeagueId=10, title="Other"
        )
    )
    session.execute(
        sa.insert(TableSportsEvents).values(
            id=71,
            league_id=53,
            arr_instance_id=1,
            sportarrEventId=18,
            file_id=19,
            title="Other",
            path="/sports/part-9.mkv",
        )
    )
    remote(monkeypatch, sync, [event()])
    with pytest.raises(ValueError):
        sync.sync_events(51, 1)
    assert [r.id for r in rows(session)] == [71]


def test_sports_mapping_boundaries_reverse_and_ambiguous_prefixes():
    from utilities.path_mappings import apply_sports_mapping, validate_sports_mappings

    pairs = [["/sports", "C:\\"], ["/sports/league", "D:\\League"]]
    assert apply_sports_mapping("/sports/file.mkv", pairs) == "C:\\file.mkv"
    assert (
        apply_sports_mapping("/sports/league/main.mkv", pairs) == "D:\\League\\main.mkv"
    )
    assert (
        apply_sports_mapping("D:\\League\\main.mkv", pairs, reverse=True)
        == "/sports/league/main.mkv"
    )
    assert (
        apply_sports_mapping("/anything.mkv", [["/", "/media"]])
        == "/media/anything.mkv"
    )
    for invalid in [[["/a", "/same"], ["/b", "/same/"]], [["/a/", "/x"], ["/a", "/y"]]]:
        with pytest.raises(ValueError):
            validate_sports_mappings(invalid)


def test_large_paged_library_uses_bounded_sql_parameters(library, monkeypatch):
    session, sync = library
    if session.get_bind().dialect.name == "sqlite":
        import sqlite3

        def limit(connection, record):
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

        sa.event.listen(session.get_bind(), "connect", limit)
    data = [
        event([file(1000 + i, None, eventId=100 + i)], id=100 + i) for i in range(1001)
    ]
    remote(monkeypatch, sync, data)
    ids = sync.sync_events(51, 1)
    assert len(ids) == 1001
    remote(monkeypatch, sync, data[:1])
    assert sync.sync_events(51, 1) == [ids[0]]
    assert len(rows(session)) == 1


@pytest.mark.parametrize("operation", ["events", "roots"])
def test_owner_lock_covers_checked_mutations(library, monkeypatch, operation):
    import threading
    from app.database import TableArrInstances
    from sportarr import rootfolder
    from sportarr.sync import leagues

    session, sync = library
    engine = session.get_bind()
    attempted, release = threading.Event(), threading.Event()
    outcome, errors, threads = {}, [], []
    remote(monkeypatch, sync, [event()])
    original = leagues.require_sportarr

    def competing_edit():
        try:
            with engine.connect() as connection:
                if engine.dialect.name == "sqlite":
                    connection.exec_driver_sql("PRAGMA busy_timeout=0")
                else:
                    connection.exec_driver_sql("SET lock_timeout='100ms'")
                statement = (
                    sa.update(TableArrInstances)
                    .where(TableArrInstances.id == 1)
                    .values(enabled=0)
                )
                try:
                    connection.execute(statement)
                    outcome["first"] = "committed"
                except sa.exc.OperationalError:
                    connection.rollback()
                    outcome["first"] = "blocked"
                attempted.set()
                if not release.wait(5):
                    raise TimeoutError("competing_edit was not released")
                connection.execute(statement)
                outcome["second"] = "committed"
        except BaseException as exc:
            errors.append(exc)
            attempted.set()

    def checked(transaction, owner):
        row = original(transaction, owner)
        if transaction is not session:
            if engine.dialect.name == "sqlite":
                assert (
                    transaction.connection().connection.driver_connection.in_transaction
                )
            thread = threading.Thread(target=competing_edit)
            threads.append(thread)
            thread.start()
            assert attempted.wait(5)
        return row

    monkeypatch.setattr(leagues, "require_sportarr", checked)
    if operation == "roots":
        monkeypatch.setattr(rootfolder, "database", session)
        monkeypatch.setattr(rootfolder, "notify", lambda *args: None)
        monkeypatch.setattr(
            rootfolder.ArrClientFactory,
            "from_row",
            lambda *args: SimpleNamespace(
                get=lambda path: SimpleNamespace(
                    status_code=200, json=lambda: [dict(id=1, path="/sports")]
                )
            ),
        )
    try:
        if operation == "events":
            sync.sync_events(51, 1)
        else:
            rootfolder.sync_rootfolders(1)
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
    assert not errors
    assert outcome == {"first": "blocked", "second": "committed"}


def test_same_path_metadata_upgrade_invalidates_probe_cache(library, monkeypatch):
    from app.database import TableSportsEvents

    session, sync = library
    remote(monkeypatch, sync, [event()])
    local = sync.sync_events(51, 1)[0]
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id == local)
        .values(ffprobe_cache=b"old")
    )
    remote(monkeypatch, sync, [event([file(quality="WEBDL-2160p")])])
    assert sync.sync_events(51, 1) == [local]
    assert rows(session)[0].ffprobe_cache is None


@pytest.mark.parametrize("field", ["eventDate", "broadcastDate", "externalId"])
def test_parser_rejects_malformed_metadata_before_mutation(field):
    from sportarr.parser import parse_events

    with pytest.raises(ValueError):
        parse_events([event(**{field: {"invalid": "metadata"}})], 7)


def test_path_mapping_http_contract_preserves_and_rejects_null(
    schema_session, monkeypatch
):
    from flask import Flask
    from flask_restx import Api
    from app.config import settings
    from arr_instances import service
    import secret_store
    from test_sportarr_instances import _load_endpoints

    endpoints = _load_endpoints(monkeypatch)
    monkeypatch.setattr(endpoints, "database", schema_session)
    monkeypatch.setattr(service, "refresh_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(secret_store, "persist_master_key", lambda: None)
    app = Flask(__name__)
    api = Api(app)
    api.add_namespace(endpoints.api_ns_system_arr_instances, path="/")
    client = app.test_client()
    headers = {"X-API-KEY": settings.auth.apikey}
    result = client.post(
        "/system/arr-instances",
        headers=headers,
        json=dict(
            kind="sportarr", name="Sports", path_mappings=[["/sports", "/local"]]
        ),
    )
    assert result.status_code == 201 and result.json["path_mappings"] == [
        ["/sports", "/local"]
    ]
    url = "/system/arr-instances/" + str(result.json["id"])
    result = client.patch(url, headers=headers, json={"name": "Changed"})
    assert result.status_code == 200 and result.json["path_mappings"] == [
        ["/sports", "/local"]
    ]
    for invalid in [None, {}, "bad", [["", "/local"]]]:
        response = client.patch(url, headers=headers, json={"path_mappings": invalid})
        assert response.status_code == 400
    assert (
        client.patch(url, headers=headers, json={"path_mappings": []}).json[
            "path_mappings"
        ]
        == []
    )


def test_replacement_and_renumbering_reserves_stable_paths_and_history(
    library, monkeypatch
):
    from app.database import TableHistorySports

    session, sync = library
    remote(monkeypatch, sync, [event([file(9, 1), file(10, 2)])])
    a, b = sync.sync_events(51, 1), sync.sync_events(52, 2)
    for owner, league, ids in [(1, 51, a), (2, 52, b)]:
        for local in ids:
            session.execute(
                sa.insert(TableHistorySports).values(
                    arr_instance_id=owner, league_id=league, event_id=local
                )
            )
    before = session.execute(
        sa.select(
            TableHistorySports.arr_instance_id, TableHistorySports.event_id
        ).order_by(TableHistorySports.id)
    ).all()
    remote(
        monkeypatch,
        sync,
        [
            event(
                [
                    file(11, 2, filePath="/sports/part-9.mkv"),
                    file(12, 1, filePath="/sports/part-10.mkv"),
                ]
            )
        ],
    )
    assert sync.sync_events(51, 1) == a
    current = [row for row in rows(session) if row.arr_instance_id == 1]
    assert [(row.id, row.file_id, row.partNumber) for row in current] == [
        (a[0], 11, 2),
        (a[1], 12, 1),
    ]
    assert (
        session.execute(
            sa.select(
                TableHistorySports.arr_instance_id, TableHistorySports.event_id
            ).order_by(TableHistorySports.id)
        ).all()
        == before
    )
    assert [row.id for row in rows(session) if row.arr_instance_id == 2] == b


def test_stable_path_reservation_precedes_positional_replacement(library, monkeypatch):
    session, sync = library
    remote(monkeypatch, sync, [event([file(9, 1), file(10, 2)])])
    previous = sync.sync_events(51, 1)
    # The first row must not steal the second row's unique stable path match.
    remote(
        monkeypatch,
        sync,
        [event([file(11, 1), file(12, 2, filePath="/sports/part-9.mkv")])],
    )
    current = sync.sync_events(51, 1)
    assert current[1] == previous[0]
    assert current[0] not in previous


def test_ambiguous_stored_paths_are_rejected_before_mutation(library, monkeypatch):
    from app.database import TableSportsEvents

    session, sync = library
    remote(monkeypatch, sync, [event([file(9, 1), file(10, 2)])])
    previous = sync.sync_events(51, 1)
    session.execute(
        sa.update(TableSportsEvents)
        .where(TableSportsEvents.id.in_(previous))
        .values(path="/sports/shared.mkv")
    )
    remote(monkeypatch, sync, [event([file(11, 3, filePath="/sports/shared.mkv")])])
    with pytest.raises(ValueError):
        sync.sync_events(51, 1)
    assert [(row.id, row.partNumber) for row in rows(session)] == list(
        zip(previous, [1, 2])
    )


@pytest.mark.parametrize(
    "source,target",
    [("/sports", "/"), ("/sports", "C:\\"), ("/", "/sports"), ("C:\\", "/sports")],
)
def test_exact_root_mapping_preserves_absolute_root(source, target):
    from utilities.path_mappings import apply_sports_mapping

    assert apply_sports_mapping(source, [[source, target]]) == target
    assert apply_sports_mapping(target, [[source, target]], reverse=True) == source


def test_rootfolder_exact_mapping_checks_the_actual_root(library, monkeypatch):
    from app.database import TableArrInstances, TableSportsLeaguesRootfolder
    from sportarr import rootfolder

    session, _ = library
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", "/"]]))
    )
    monkeypatch.setattr(rootfolder, "database", session)
    monkeypatch.setattr(rootfolder, "notify", lambda *args: None)
    monkeypatch.setattr(
        rootfolder.ArrClientFactory,
        "from_row",
        lambda *args: SimpleNamespace(
            get=lambda path: SimpleNamespace(
                status_code=200, json=lambda: [dict(id=1, path="/sports")]
            )
        ),
    )
    rootfolder.sync_rootfolders(1)
    row = session.execute(sa.select(TableSportsLeaguesRootfolder)).scalar_one()
    import os

    assert row.accessible == int(os.path.isdir("/") and os.access("/", os.W_OK))
    assert rootfolder.list_rootfolders(session, 1)["data"][0]["mapped_path"] == "/"


def test_listing_batches_owned_sync_state_with_bounded_queries(
    library, monkeypatch, tmp_path
):
    from datetime import datetime
    from app.database import TableArrInstances, TableSportsEvents, TableHistorySports
    from app.config import settings
    from sportarr import library as views, sync_status

    session, _ = library
    monkeypatch.setattr(settings.general, "subfolder", "current")
    owner_folder = tmp_path / "owner"
    owner_folder.mkdir()
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(owner_folder)]]))
    )
    session.execute(
        sa.insert(TableSportsEvents),
        [
            dict(
                id=i,
                arr_instance_id=1 if i < 100 else 2,
                league_id=51 if i < 100 else 52,
                sportarrEventId=i,
                file_id=i,
                path=f"/sports/event-{i}.mkv",
                title=f"Event {i}",
                subtitles=str(
                    [
                        ["en", f"/sports/event-{i}.en.srt"],
                        ["fr:hi", f"/sports/event-{i}.fr.hi.srt"],
                    ]
                ),
            )
            for i in range(1, 1100)
        ],
    )
    for i in range(1, 100):
        for language in ["en", "fr.hi"]:
            path = owner_folder / f"event-{i}.{language}.srt"
            path.write_text("subtitle")
            import os

            os.utime(path, (100, 100))
    session.execute(
        sa.insert(TableHistorySports),
        [
            dict(
                arr_instance_id=owner,
                league_id=51 if owner == 1 else 52,
                event_id=event_id,
                action=5,
                subtitles_path=path,
                timestamp=datetime.fromtimestamp(timestamp),
            )
            for owner, event_id, path, timestamp in [
                (1, 1, "/sports/event-1.en.srt", 110),
                (1, 2, "/sports/event-2.en.srt", 90),
                (2, 100, "/sports/event-3.en.srt", 110),
            ]
        ],
    )

    class CountedQueue(list):
        reads = 0

        def __iter__(self):
            self.reads += 1
            return super().__iter__()

    running = CountedQueue(
        [
            SimpleNamespace(
                status="running",
                job_id=9,
                kwargs={
                    "arr_instance_id": 1,
                    "sports_event_id": 1,
                    "srt_path": str(owner_folder / "event-1.fr.hi.srt"),
                },
            )
        ]
    )
    pending = CountedQueue()
    monkeypatch.setattr(
        sync_status,
        "jobs_queue",
        SimpleNamespace(jobs_running_queue=running, jobs_pending_queue=pending),
    )
    statements = []

    def count(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    sa.event.listen(session.get_bind(), "before_cursor_execute", count)
    try:
        result = views.list_events(session, 51, 1, length=-1)
    finally:
        sa.event.remove(session.get_bind(), "before_cursor_execute", count)
    data = {row["id"]: row for row in result["data"]}
    assert len(data) == 99
    assert data[1]["sync_status"]["en"]["confirmed"] is True
    assert data[1]["sync_status"]["fr:hi"]["jobStatus"] == "running"
    assert data[2]["sync_status"]["en"]["editedAfterSync"] is True
    assert data[3]["sync_status"]["en"]["synced"] is False
    assert (running.reads, pending.reads) == (1, 1)
    assert len(statements) <= 8
    # One batched lookup each for sync status and current manual scores.
    assert sum("table_history_sports" in statement for statement in statements) == 2


def test_populated_event_listing_attaches_sync_status(library, monkeypatch, tmp_path):
    """A populated events listing answered 400 once its row gained a fourth
    column: add_sync_status unpacked the row positionally. It reads the row's
    fields by name now, so this drives the real listing and then adds one
    more column to prove the next one cannot break it again."""
    from app.config import settings
    from app.database import TableArrInstances, TableSportsEvents, TableSportsLeagues
    from sportarr import library as views, sync_status

    session, _ = library
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(
        sync_status,
        "jobs_queue",
        SimpleNamespace(jobs_running_queue=[], jobs_pending_queue=[]),
    )
    owner_folder = tmp_path / "owner"
    owner_folder.mkdir()
    (owner_folder / "event-1.en.srt").write_text("subtitle")
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(owner_folder)]]))
    )
    session.execute(
        sa.insert(TableSportsEvents).values(
            id=901,
            arr_instance_id=1,
            league_id=51,
            sportarrEventId=901,
            file_id=901,
            path="/sports/event-1.mkv",
            title="Event",
            subtitles=str([["en", "/sports/event-1.en.srt"]]),
        )
    )

    listing = views.list_events(session, 51, 1)
    assert listing["total"] == 1
    state = listing["data"][0]["sync_status"]["en"]
    assert state["synced"] is False
    assert state["lastSyncTimestamp"] is None

    # One column beyond what the query selects today: the event and its path
    # mappings are read by name, so the row's arity is none of this
    # consumer's business.
    rows = session.execute(
        sa.select(
            TableSportsEvents,
            TableSportsLeagues.profileId,
            TableArrInstances.path_mappings,
            TableSportsLeagues.tags.label("league_tags"),
            sa.literal("later").label("column_added_after_the_tags"),
        )
        .join(
            TableSportsLeagues,
            (TableSportsEvents.league_id == TableSportsLeagues.id)
            & (TableSportsEvents.arr_instance_id == TableSportsLeagues.arr_instance_id),
        )
        .join(
            TableArrInstances, TableSportsEvents.arr_instance_id == TableArrInstances.id
        )
        .where(TableArrInstances.kind == "sportarr")
    ).all()
    data = [
        {
            "subtitles": [["en", "/sports/event-1.en.srt"]],
            "mapped_path": str(owner_folder / "event-1.mkv"),
        }
    ]
    sync_status.add_sync_status(session, rows, data)
    assert data[0]["sync_status"]["en"]["synced"] is False


@pytest.mark.parametrize("first", [51, 53])
def test_cross_league_move_preserves_owned_event_history(library, monkeypatch, first):
    from app.database import (
        TableSportsLeagues,
        TableHistorySports,
        TableBlacklistSports,
    )

    session, sync = library
    remote(monkeypatch, sync, [event()])
    original = sync.sync_events(51, 1)[0]
    other_owner = sync.sync_events(52, 2)[0]
    session.execute(
        sa.insert(TableSportsLeagues).values(
            id=53, arr_instance_id=1, sportarrLeagueId=9, title="Destination"
        )
    )
    session.execute(
        sa.insert(TableHistorySports).values(
            id=900,
            event_id=original,
            arr_instance_id=1,
            league_id=51,
            artifact="stale proof",
        )
    )
    session.execute(
        sa.insert(TableBlacklistSports).values(
            event_id=original, arr_instance_id=1, league_id=51
        )
    )
    calls = []
    moved = event(leagueId=9)

    def get(path):
        calls.append(path)
        if path == "/api/events/8":
            return SimpleNamespace(status_code=200, json=lambda: moved)
        if path == "/api/events":
            return SimpleNamespace(status_code=200, json=lambda: [moved])
        data = [moved] if "/leagues/9/" in path else []
        return SimpleNamespace(
            status_code=200,
            json=lambda: dict(
                page=1,
                pageSize=1000,
                totalRecords=len(data),
                totalPages=len(data),
                records=data,
            ),
        )

    monkeypatch.setattr(
        sync.ArrClientFactory, "from_row", lambda *a: SimpleNamespace(get=get)
    )
    sync.sync_events(first, 1)
    session.expire_all()
    owned = [row for row in rows(session) if row.arr_instance_id == 1]
    assert [(row.id, row.league_id, row.file_id) for row in owned] == [
        (original, 53, 9)
    ]
    for table in (TableHistorySports, TableBlacklistSports):
        row = session.execute(sa.select(table)).scalar_one()
        assert (row.event_id, row.league_id, row.arr_instance_id) == (original, 53, 1)
    assert session.get(TableHistorySports, 900).artifact == "stale proof"
    assert [row.id for row in rows(session) if row.arr_instance_id == 2] == [
        other_owner
    ]
    assert len(calls) <= 3
    calls.clear()
    assert sync.sync_events(53, 1) == [original]
    assert len(calls) == 1


def test_the_event_pass_reports_per_league_progress(library, monkeypatch):
    """The fetch pass of a queued library sync ran silently, so its running
    card had no live per-league line, unlike the Sonarr and Radarr syncs. A
    sync with a job id reports each league as it is fetched; the direct live
    paths bring no job id and stay silent."""
    from app.database import TableSportsLeagues

    session, sync = library
    session.execute(
        sa.insert(TableSportsLeagues).values(
            id=53, arr_instance_id=1, sportarrLeagueId=9, title="Second"
        )
    )
    calls = []
    monkeypatch.setattr(
        sync.jobs_queue,
        "update_job_progress",
        lambda job_id, **kwargs: calls.append(kwargs),
    )

    def get(path):
        return SimpleNamespace(
            status_code=200,
            json=lambda: dict(
                page=1, pageSize=1000, totalRecords=0, totalPages=0, records=[]
            ),
        )

    monkeypatch.setattr(
        sync.ArrClientFactory, "from_row", lambda *a: SimpleNamespace(get=get)
    )

    sync.sync_event_leagues([51, 53], 1, job_id=77, complete=True)
    assert calls == [
        dict(progress_value=1, progress_message="League"),
        dict(progress_value=2, progress_message="Second"),
    ]
    calls.clear()
    sync.sync_event_leagues([51, 53], 1, complete=True)
    assert calls == []


def _move_remote(monkeypatch, sync, snapshots, *, failure=None, cancel=None):
    calls = []

    def get(path):
        calls.append(path)
        if cancel is not None and "/leagues/9/" in path:
            cancel.set()
        if failure == "partial" and "/leagues/7/" in path:
            return SimpleNamespace(status_code=500, json=lambda: {})
        if path == "/api/events":
            payload = [item for items in snapshots.values() for item in items]
            if failure == "owner-contradiction":
                payload = []
            return SimpleNamespace(status_code=200, json=lambda: payload)
        if path.startswith("/api/events/"):
            upstream = int(path.rsplit("/", 1)[-1])
            found = next(
                (
                    item
                    for items in snapshots.values()
                    for item in items
                    if item["id"] == upstream
                ),
                None,
            )
            if failure == "locator-contradiction" and upstream == 8:
                found = event(files=[], hasFile=False, leagueId=9)
            return SimpleNamespace(
                status_code=200 if found else 404, json=lambda: found
            )
        league = int(path.split("/")[3])
        data = snapshots[league]
        return SimpleNamespace(
            status_code=200,
            json=lambda: dict(
                page=1,
                pageSize=1000,
                totalRecords=len(data),
                totalPages=1 if data else 0,
                records=data,
            ),
        )

    monkeypatch.setattr(
        sync.ArrClientFactory, "from_row", lambda *a: SimpleNamespace(get=get)
    )
    return calls


@pytest.mark.parametrize(
    "scenario",
    [
        "source",
        "destination",
        "full",
        "swap",
        "reassign",
        "partial",
        "contradiction",
        "empty-source-claim",
        "owner-contradiction",
        "cancel",
        "cancel-write",
        "locator-contradiction",
    ],
)
def test_migrated_cross_league_reconciliation_preserves_artifact_proofs(
    library, monkeypatch, tmp_path, scenario
):
    from threading import Event
    from app.database import (
        TableArrInstances,
        TableSportsLeagues,
        TableSportsEvents,
        TableHistorySports,
        TableBlacklistSports,
    )
    from app.config import settings
    from sportarr.artifacts import capture_artifact
    from sportarr.identity import resolve_event_in_session
    from sportarr.subtitles import candidate_signature
    from test_sportarr_kind_migration import _run

    session, sync = library
    engine = session.get_bind()
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "subfolder_custom", "")
    folder = tmp_path / "media"
    folder.mkdir()
    for number in (9, 10):
        (folder / f"part-{number}.mkv").write_bytes(b"\0" * 131072)
        (folder / f"part-{number}.en.srt").write_text(
            f"1\n00:00:00,000 --> 00:00:01,000\nRecording {number}\n"
        )
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(folder)]]))
    )
    session.execute(
        sa.insert(TableSportsLeagues).values(
            id=53, arr_instance_id=1, sportarrLeagueId=9, title="Second"
        )
    )
    # Construct the real preceding FK schema, then apply the new migration over
    # populated histories, including an upgrade link and invalid artifact proof.
    session.close()
    _run(engine, "stamp", "a6d8f2b9c103")
    _run(engine, "downgrade", "f4a7c9d2e105")
    initial = {7: [event()], 9: [event([file(10, eventId=10)], id=10, leagueId=9)]}
    _move_remote(monkeypatch, sync, initial)
    ids = sync.sync_event_leagues([51, 53], 1, complete=True)
    first, second = ids[51][0], ids[53][0]
    contexts = {
        local: resolve_event_in_session(session, local, 1) for local in (first, second)
    }
    proofs = {
        local: capture_artifact(
            context,
            context.mapped_path.replace(".mkv", ".en.srt"),
            candidate_signature(context, session),
        )
        for local, context in contexts.items()
    }
    for local in (first, second):
        session.execute(
            sa.insert(TableHistorySports).values(
                id=local,
                event_id=local,
                league_id=contexts[local].league_id,
                arr_instance_id=1,
                artifact=proofs[local],
                language="en",
            )
        )
        session.execute(
            sa.insert(TableBlacklistSports).values(
                event_id=local, league_id=contexts[local].league_id, arr_instance_id=1
            )
        )
    session.execute(
        sa.insert(TableHistorySports).values(
            id=999,
            event_id=first,
            league_id=51,
            arr_instance_id=1,
            artifact="invalid proof",
            upgradedFromId=first,
        )
    )
    stale_proof = json.dumps(dict(json.loads(proofs[first]), video="0" * 64))
    session.execute(
        sa.insert(TableHistorySports).values(
            id=1000,
            event_id=first,
            league_id=51,
            arr_instance_id=1,
            artifact=stale_proof,
        )
    )
    invalid_shapes = ["[]", "null", "42", '"stale"'] + [
        json.dumps(dict(json.loads(proofs[first]), **change))
        for change in (
            {"sha256": None},
            {"sha256": "not a digest"},
            {"version": True},
            {"stat": [True] * 5},
            {"path": 42},
        )
    ]
    for offset, proof in enumerate(invalid_shapes, 1001):
        session.execute(
            sa.insert(TableHistorySports).values(
                id=offset,
                event_id=first,
                league_id=51,
                arr_instance_id=1,
                artifact=proof,
            )
        )
    session.close()
    _run(engine, "upgrade", "a6d8f2b9c103")
    before = [
        (row.id, row.league_id, row.file_id, row.sportarrEventId)
        for row in rows(session)
    ]
    destination = event(leagueId=9)
    snapshots = {7: [], 9: [destination, initial[9][0]]}
    if scenario == "swap":
        snapshots = {7: [event([file(10, eventId=10)], id=10)], 9: [destination]}
    if scenario in ("reassign", "owner-contradiction"):
        snapshots = {
            7: [],
            9: [event([file(9, eventId=20)], id=20, leagueId=9), initial[9][0]],
        }
    if scenario == "owner-contradiction":
        snapshots[7] = [event([file(11, eventId=30)], id=30)]
    if scenario == "empty-source-claim":
        snapshots[7] = [event(files=[], hasFile=False)]
    if scenario == "contradiction":
        snapshots[7] = initial[7]
    cancelled = Event() if scenario in ("cancel", "cancel-write") else None
    calls = _move_remote(
        monkeypatch,
        sync,
        snapshots,
        failure=scenario,
        cancel=cancelled if scenario == "cancel" else None,
    )
    if scenario == "cancel-write":
        rebind = sync._rebind_artifacts

        def cancel_after_rebind(*args, **kwargs):
            rebind(*args, **kwargs)
            cancelled.set()

        monkeypatch.setattr(sync, "_rebind_artifacts", cancel_after_rebind)
    failure = scenario in (
        "partial",
        "contradiction",
        "empty-source-claim",
        "owner-contradiction",
        "cancel",
        "cancel-write",
        "locator-contradiction",
    )

    def run():
        if scenario in ("full", "swap"):
            return sync.sync_event_leagues([53, 51], 1, complete=True)
        return sync.sync_events(
            53
            if scenario
            in ("destination", "partial", "contradiction", "empty-source-claim")
            else 51,
            1,
            cancel=cancelled,
        )

    if failure:
        with pytest.raises(ValueError):
            run()
        assert [
            (row.id, row.league_id, row.file_id, row.sportarrEventId)
            for row in rows(session)
        ] == before
        assert (
            session.get(TableHistorySports, first, populate_existing=True).artifact
            == proofs[first]
        )
        assert (
            session.get(TableHistorySports, 999, populate_existing=True).artifact
            == "invalid proof"
        )
        assert (
            session.get(TableHistorySports, 1000, populate_existing=True).artifact
            == stale_proof
        )
        for offset, proof in enumerate(invalid_shapes, 1001):
            assert (
                session.get(TableHistorySports, offset, populate_existing=True).artifact
                == proof
            )
        assert (
            session.execute(
                sa.select(TableBlacklistSports.league_id).where(
                    TableBlacklistSports.event_id == first
                )
            ).scalar_one()
            == 51
        )
        return
    run()
    session.expire_all()
    assert session.get(TableSportsEvents, first).league_id == 53
    assert session.get(TableSportsEvents, second).league_id == (
        51 if scenario == "swap" else 53
    )
    for local in (first, second):
        context = resolve_event_in_session(session, local, 1)
        current = capture_artifact(
            context,
            context.mapped_path.replace(".mkv", ".en.srt"),
            candidate_signature(context, session),
        )
        assert (
            session.get(TableHistorySports, local, populate_existing=True).artifact
            == current
        )
        proof_before, proof_after = json.loads(proofs[local]), json.loads(current)
        assert {
            key: value for key, value in proof_before.items() if key != "video"
        } == {key: value for key, value in proof_after.items() if key != "video"}
    assert session.get(TableHistorySports, 999).artifact == "invalid proof"
    assert session.get(TableHistorySports, 999).upgradedFromId == first
    assert session.get(TableHistorySports, 1000).artifact == stale_proof
    for offset, proof in enumerate(invalid_shapes, 1001):
        assert session.get(TableHistorySports, offset).artifact == proof
    assert len(calls) <= (4 if scenario == "reassign" else 3)
    calls.clear()
    sync.sync_event_leagues([51, 53], 1, complete=True)
    assert len(calls) == 2
    assert session.execute(
        sa.select(sa.func.count()).select_from(TableHistorySports)
    ).scalar_one() == 4 + len(invalid_shapes)


def test_plain_parsed_list_cannot_authorize_destructive_reconciliation(
    library, monkeypatch
):
    session, sync = library
    remote(monkeypatch, sync, [event()])
    original = sync.sync_events(51, 1)
    monkeypatch.setattr(sync, "read_events", lambda *args, **kwargs: [])
    with pytest.raises(ValueError, match="complete Sportarr event snapshot"):
        sync.sync_events(51, 1)
    assert [row.id for row in rows(session)] == original


@pytest.mark.parametrize("phase", ["hash", "publish"])
def test_recording_index_races_do_not_starve_later_files(
    library, monkeypatch, tmp_path, phase
):
    from app.database import TableArrInstances, TableSportsEvents, TableSportsFileIndex
    from sportarr import hash_index

    session, _ = library
    folder = tmp_path / "media"
    folder.mkdir()
    for number in (1, 2):
        (folder / f"file-{number}.mkv").write_bytes(b"\0" * 131072)
        session.execute(
            sa.insert(TableSportsEvents).values(
                id=number,
                arr_instance_id=1,
                league_id=51,
                sportarrEventId=number,
                file_id=number,
                path=f"/sports/file-{number}.mkv",
                title="Recording",
            )
        )
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(folder)]]))
    )
    original_hash, original_revalidate = (
        hash_index.recording_hash,
        hash_index.revalidate,
    )
    calls, pending = [], []

    def grow(path):
        with open(path, "ab") as stream:
            stream.write(b"\0")

    def changing(path, stamp, cancel=None):
        result = original_hash(path, stamp, cancel)
        calls.append(path)
        if path.endswith("file-1.mkv"):
            if phase == "hash":
                grow(path)
            else:
                pending.append(path)
        return result

    def changing_before_publish(*args, **kwargs):
        owner = original_revalidate(*args, **kwargs)
        if pending:
            grow(pending.pop())
        return owner

    monkeypatch.setattr(hash_index, "recording_hash", changing)
    monkeypatch.setattr(hash_index, "revalidate", changing_before_publish)
    for _ in range(2):
        start = len(calls)
        hash_index.refresh_recording_index(1, session=session)
        assert sum(path.endswith("file-1.mkv") for path in calls[start:]) == 2
        assert session.get(TableSportsFileIndex, 1, populate_existing=True) is None
        assert (
            session.get(TableSportsFileIndex, 2, populate_existing=True).moviehash
            is not None
        )
    assert sum(path.endswith("file-2.mkv") for path in calls) == 1
    monkeypatch.setattr(hash_index, "recording_hash", original_hash)
    hash_index.refresh_recording_index(1, session=session)
    assert (
        session.get(TableSportsFileIndex, 1, populate_existing=True).moviehash
        is not None
    )


def _recordings(session, tmp_path, count):
    from app.database import TableArrInstances, TableSportsEvents

    folder = tmp_path / "media"
    folder.mkdir()
    for number in range(1, count + 1):
        (folder / f"file-{number}.mkv").write_bytes(bytes([number]) + b"\0" * 131071)
        session.execute(
            sa.insert(TableSportsEvents).values(
                id=number,
                arr_instance_id=1,
                league_id=51,
                sportarrEventId=number,
                file_id=number,
                path=f"/sports/file-{number}.mkv",
                title="Recording",
            )
        )
    session.execute(
        sa.update(TableArrInstances)
        .where(TableArrInstances.id == 1)
        .values(path_mappings=json.dumps([["/sports", str(folder)]]))
    )


def _queued_sync(owner, order):
    """A sync thread for ``owner`` that records when it gets the lock."""
    from sportarr.connection import owner_sync_lock

    started, errors = threading.Event(), []

    def run():
        started.set()
        try:
            with owner_sync_lock(owner, timeout=5):
                order.append("sync")
        except Exception as exc:
            errors.append(exc)

    return threading.Thread(target=run, daemon=True), started, errors


def _until_queued(owner, seconds=2):
    """Give a sync time to find the lock taken and queue for it.

    Without waiter counts there is nothing to see, so the wait runs out, well
    inside the sync's own 5 s timeout, and the order check fails instead.
    """
    from sportarr import connection

    deadline = time.monotonic() + seconds
    while (
        not getattr(connection, "_waiting", {}).get(owner)
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)


def _watchdog(seconds=10):
    """Cancel a stuck scheduled scan, so a regression fails instead of hanging the run."""
    cancel = threading.Event()
    timer = threading.Timer(seconds, cancel.set)
    timer.daemon = True
    timer.start()
    return cancel, timer


def test_a_scheduled_index_steps_aside_for_a_waiting_sync_and_resumes(
    library, monkeypatch, tmp_path
):
    """A startup sync waited behind the recording index for up to half an hour.

    The scheduled index held the owner lock across its whole scan, so a sync
    that queued behind it only ran once every recording had been hashed. It
    now finishes the recording in hand, lets the sync through and resumes
    after it, without hashing the finished recording again.
    """
    from app.config import settings
    from app.database import TableSportsFileIndex
    from sportarr import connection, hash_index

    session, _ = library
    _recordings(session, tmp_path, 3)
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    original = hash_index.recording_hash
    order = []
    sync, started, errors = _queued_sync(1, order)

    def hashing(path, stamp, cancel=None):
        order.append(os.path.basename(path))
        if not started.is_set():
            sync.start()
            assert started.wait(5)
            _until_queued(1)
        return original(path, stamp, cancel)

    refresh, refreshed = hash_index.refresh_recording, []

    def counting(event_id, *args, **kwargs):
        refreshed.append(event_id)
        return refresh(event_id, *args, **kwargs)

    lock, queued_on_entry = hash_index.owner_sync_lock, []

    def entering(owner, *args, **kwargs):
        queued_on_entry.append(bool(getattr(connection, "_waiting", {}).get(owner)))
        return lock(owner, *args, **kwargs)

    monkeypatch.setattr(hash_index, "recording_hash", hashing)
    monkeypatch.setattr(hash_index, "refresh_recording", counting)
    monkeypatch.setattr(hash_index, "owner_sync_lock", entering)
    cancel, timer = _watchdog()
    hash_index.refresh_recording_index(
        1, session=session, cancel=cancel, scheduled=True
    )
    timer.cancel()
    sync.join(10)
    assert not errors
    assert order == ["file-1.mkv", "sync", "file-2.mkv", "file-3.mkv"]
    # The scan resumes after the recording it finished, not from the start.
    assert refreshed == [1, 2, 3]
    # It takes the lock back once, after the sync has it. Grabbing it while the
    # sync is still queued would only make the scan step aside again, over and
    # over, until the sync happened to win the race.
    assert queued_on_entry == [False, False]
    for number in (1, 2, 3):
        assert (
            session.get(TableSportsFileIndex, number, populate_existing=True).moviehash
            is not None
        )


def test_a_scheduled_index_waiting_behind_a_sync_does_not_count_as_one(
    library, monkeypatch, tmp_path
):
    """Syncs step ahead of the index, never the other way round."""
    from app.config import settings
    from app.database import TableSportsFileIndex
    from sportarr import hash_index
    from sportarr.connection import owner_sync_lock, sync_waiting

    session, _ = library
    _recordings(session, tmp_path, 1)
    monkeypatch.setattr(settings.general, "use_sportarr", True)
    errors, seen = [], []

    def index():
        try:
            hash_index.refresh_recording_index(1, session=session, scheduled=True)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=index, daemon=True)
    with owner_sync_lock(1):
        worker.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            seen.append(sync_waiting(1))
            time.sleep(0.02)
    worker.join(10)
    assert not errors
    assert seen and not any(seen)
    assert (
        session.get(TableSportsFileIndex, 1, populate_existing=True).moviehash
        is not None
    )


def test_the_index_a_sync_runs_for_its_own_events_does_not_step_aside(
    library, monkeypatch, tmp_path
):
    """Only the scheduled scan yields.

    The index a sync runs for the events it just wrote takes the owner lock
    re-entrantly. Stepping aside there could not release the lock, and it
    would then wait forever for the queued sync it was yielding to.
    """
    from app.database import TableSportsFileIndex
    from sportarr import hash_index
    from sportarr.connection import owner_sync_lock, sync_waiting

    session, _ = library
    _recordings(session, tmp_path, 3)
    original = hash_index.recording_hash
    order = []
    sync, started, errors = _queued_sync(1, order)

    def hashing(path, stamp, cancel=None):
        order.append(os.path.basename(path))
        return original(path, stamp, cancel)

    monkeypatch.setattr(hash_index, "recording_hash", hashing)
    with owner_sync_lock(1):
        sync.start()
        deadline = time.monotonic() + 5
        while not sync_waiting(1):
            assert time.monotonic() < deadline, "the second sync never queued"
            time.sleep(0.01)
        hash_index.refresh_recording_index(1, [1, 2, 3], session=session)
        order.append("indexed")
    sync.join(10)
    assert not errors
    assert order == ["file-1.mkv", "file-2.mkv", "file-3.mkv", "indexed", "sync"]
    for number in (1, 2, 3):
        assert (
            session.get(TableSportsFileIndex, number, populate_existing=True).moviehash
            is not None
        )


@pytest.fixture(autouse=True)
def _seed_sportarr_bootstrap_admin(monkeypatch):
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch)
