"""Database-owned revision coverage, rebuild and publication race contracts."""

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from test_sportarr_kind_migration import migration_engine, _run  # noqa: F401


@pytest.fixture
def revision_library(migration_engine):  # noqa: F811
    from app.database import Base
    from app.ownership_revision import install_ownership_revision

    Base.metadata.create_all(migration_engine)
    # The triggers tax every write to table_episodes and table_movies, so they
    # are installed only for an install that has a Sportarr instance, and
    # create_all fires the install hook before any row can exist. The instance
    # stays for the life of the fixture: a migration reinstalls from the same
    # condition, so removing it again would drop the triggers a rebuild is
    # meant to restore.
    with migration_engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO arr_instances (id,kind,name,stable_key,port,enabled,is_default,ip,"
                "base_url,ssl,verify_ssl,http_timeout,api_key,created_at,updated_at) "
                "VALUES (99,'sportarr','Seed','seed',1867,1,0,'127.0.0.1','/',0,0,60,'',"
                "'2026-01-01','2026-01-01')"
            )
        )
        install_ownership_revision(connection)
    return migration_engine


def test_direct_sql_insert_update_delete_truncate_and_rollback(revision_library):
    from app.ownership_revision import ownership_revision

    engine = revision_library
    inserts = {
        "arr_instances": "INSERT INTO arr_instances (id,kind,name,stable_key,port,enabled,is_default,ip,base_url,ssl,verify_ssl,http_timeout,api_key,created_at,updated_at) VALUES (1,'sportarr','A','a',1867,1,0,'127.0.0.1','/',0,0,60,'','2026-01-01','2026-01-01')",
        "table_movies": "INSERT INTO table_movies (id,\"radarrId\",\"tmdbId\",title,path) VALUES (1,1,'1','A','/a.mkv')",
        "table_episodes": "INSERT INTO table_episodes (id,\"sonarrEpisodeId\",episode,season,title,path) VALUES (1,1,1,1,'A','/a.mkv')",
        "table_sports_events": "INSERT INTO table_sports_events (id,arr_instance_id,league_id,\"sportarrEventId\",\"partNumber\",file_id,path,title) VALUES (1,2,2,1,0,1,'/a.mkv','A')",
    }
    with engine.connect() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO arr_instances (id,kind,name,stable_key,port,enabled,is_default,ip,base_url,ssl,verify_ssl,http_timeout,api_key,created_at,updated_at) VALUES (2,'sportarr','B','b',1867,1,0,'127.0.0.1','/',0,0,60,'','2026-01-01','2026-01-01')"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO table_sports_leagues (id,arr_instance_id,\"sportarrLeagueId\",title) VALUES (2,2,2,'B')"
            )
        )
        for table, insert in inserts.items():
            previous = ownership_revision(connection)
            connection.execute(sa.text(insert))
            assert ownership_revision(connection) > previous
            previous = ownership_revision(connection)
            column = "name" if table == "arr_instances" else "title"
            connection.execute(
                sa.text(f"UPDATE {table} SET {column}='Changed' WHERE id=1")
            )
            assert ownership_revision(connection) > previous
            previous = ownership_revision(connection)
            connection.execute(sa.text(f"DELETE FROM {table} WHERE id=1"))
            assert ownership_revision(connection) > previous
            if engine.dialect.name == "postgresql":
                previous = ownership_revision(connection)
                connection.execute(sa.text(f"TRUNCATE {table} CASCADE"))
                assert ownership_revision(connection) > previous
                # TRUNCATE of the owner cascades through the seed league.
                if table == "arr_instances":
                    connection.execute(
                        sa.text(
                            "INSERT INTO arr_instances (id,kind,name,stable_key,port,enabled,is_default,ip,base_url,ssl,verify_ssl,http_timeout,api_key,created_at,updated_at) VALUES (2,'sportarr','B','b',1867,1,0,'127.0.0.1','/',0,0,60,'','2026-01-01','2026-01-01')"
                        )
                    )
                    connection.execute(
                        sa.text(
                            "INSERT INTO table_sports_leagues (id,arr_instance_id,\"sportarrLeagueId\",title) VALUES (2,2,2,'B')"
                        )
                    )
        before = ownership_revision(connection)
    with engine.connect().execution_options(
        isolation_level="SERIALIZABLE"
    ) as connection:
        transaction = connection.begin()
        connection.execute(sa.text(inserts["table_movies"]))
        assert ownership_revision(connection) > before
        transaction.rollback()
    with engine.connect() as connection:
        assert ownership_revision(connection) == before
        assert connection.execute(sa.text("SELECT id FROM table_movies")).all() == []


@pytest.mark.parametrize("missing", ["seed", "trigger"])
def test_missing_revision_protection_refuses_publication(
    revision_library, tmp_path, missing
):
    from sportarr.output import SportsOutputNamespace

    engine = revision_library
    with engine.connect() as connection:
        if missing == "seed":
            connection.execute(sa.text("DELETE FROM subtitle_ownership_revision"))
        elif engine.dialect.name == "postgresql":
            connection.execute(
                sa.text("DROP TRIGGER ownership_revision ON table_movies")
            )
        else:
            connection.execute(
                sa.text("DROP TRIGGER ownership_revision_table_movies_insert")
            )
    with Session(engine) as session, pytest.raises(ValueError, match="ownership"):
        SportsOutputNamespace(
            SimpleNamespace(
                mapped_path=str(tmp_path / "event.mkv"), event_id=1, arr_instance_id=1
            ),
            session,
        )


def test_migration_reinstalls_rebuilt_native_table_triggers(revision_library):
    from app.database import TableMovies, TableHistoryMovie, TableBlacklistMovie
    from app.ownership_revision import ownership_revision

    engine = revision_library
    # SQLite batch rebuilds discard triggers; PostgreSQL replacement can too.
    with engine.connect() as connection:
        TableHistoryMovie.__table__.drop(connection)
        TableBlacklistMovie.__table__.drop(connection)
        TableMovies.__table__.drop(connection)
        TableMovies.__table__.create(connection)
        TableHistoryMovie.__table__.create(connection)
        TableBlacklistMovie.__table__.create(connection)
    _run(engine, "stamp", "e7a9c2d4b601")
    _run(engine, "upgrade", "f4a7c9d2e105")
    with engine.connect() as connection:
        previous = ownership_revision(connection)
        connection.execute(
            sa.text(
                "INSERT INTO table_movies (id,\"radarrId\",\"tmdbId\",title,path) VALUES (1,1,'1','A','/a.mkv')"
            )
        )
        assert ownership_revision(connection) > previous


from test_sportarr_manual import manual_library  # noqa: E402,F401
from test_sportarr_indexer import indexed_library  # noqa: E402,F401


@pytest.mark.parametrize("mutation", ["import", "remap"])
def test_stalled_ownership_preparation_allows_native_writer_and_rejects_stale_publication(
    manual_library,  # noqa: F811
    monkeypatch,
    mutation,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy.orm import scoped_session, sessionmaker
    from app.database import TableMovies, TableArrInstances
    from sportarr import output
    from subtitles.cache import subtitle_cache
    from subtitles.tools.subsync_engines import subtitle_write_locks
    import json

    service, session, folder = manual_library
    bound = subtitle_cache.get(
        service.manual_search_sports(61, "en", arr_instance_id=1)[0]["subtitle"]
    )
    sessions = scoped_session(sessionmaker(bind=session.get_bind()))
    monkeypatch.setattr(service, "database", sessions)
    stalled, release = Event(), Event()
    original = output._physical

    def physical(path):
        if str(path) == str(folder / "2"):
            stalled.set()
            assert release.wait(60), "Test did not release ownership preparation"
        return original(path)

    monkeypatch.setattr(output, "_physical", physical)
    destination = folder / "1/event.en.srt"

    def publish():
        try:
            with subtitle_write_locks(bound.context.mapped_path, str(destination)):
                with service.sports_publication(bound):
                    destination.write_text(
                        "Must not publish a stale ownership snapshot"
                    )
        finally:
            sessions.remove()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(publish)
        # A publication that failed before the stall re-raises its own error.
        assert stalled.wait(60) or (future.done() and future.result())
        try:
            with Session(bind=session.get_bind()) as native:
                native.execute(
                    sa.text(
                        "PRAGMA busy_timeout=300"
                        if native.get_bind().dialect.name == "sqlite"
                        else "SET lock_timeout='300ms'"
                    )
                )
                if mutation == "import":
                    native.execute(
                        sa.insert(TableMovies).values(
                            id=100,
                            radarrId=100,
                            tmdbId="100",
                            title="Native import",
                            path=str(folder / "1/event.mkv"),
                        )
                    )
                else:
                    native.execute(
                        sa.update(TableArrInstances)
                        .where(TableArrInstances.id == 2)
                        .values(
                            path_mappings=json.dumps([["/sports", str(folder / "1")]])
                        )
                    )
        finally:
            release.set()
        with pytest.raises(ValueError, match="changed"):
            future.result(timeout=60)
    assert not destination.exists()


@pytest.mark.parametrize("change", ["definition", "function"])
def test_changed_trigger_definition_refuses_cached_snapshot(
    revision_library, tmp_path, change
):
    from sportarr.output import SportsOutputNamespace

    engine = revision_library
    context = SimpleNamespace(
        mapped_path=str(tmp_path / "event.mkv"), event_id=1, arr_instance_id=1
    )
    with Session(engine) as session:
        SportsOutputNamespace(context, session)
        if engine.dialect.name == "sqlite":
            session.execute(
                sa.text("DROP TRIGGER ownership_revision_table_movies_insert")
            )
            session.execute(
                sa.text(
                    "CREATE TRIGGER ownership_revision_table_movies_insert AFTER INSERT ON table_movies BEGIN SELECT 1; END"
                )
            )
        elif change == "function":
            session.execute(
                sa.text(
                    "CREATE OR REPLACE FUNCTION advance_subtitle_ownership_revision() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"
                )
            )
        else:
            session.execute(sa.text("DROP TRIGGER ownership_revision ON table_movies"))
            session.execute(
                sa.text(
                    "CREATE TRIGGER ownership_revision AFTER INSERT ON table_movies FOR EACH ROW EXECUTE FUNCTION advance_subtitle_ownership_revision()"
                )
            )
        with pytest.raises(ValueError, match="protection"):
            SportsOutputNamespace(context, session)


def test_existing_database_upgrade_seeds_bounded_metadata_and_rollback(
    revision_library,
):
    from app.ownership_revision import (
        install_ownership_revision,
        ownership_revision,
        verify_ownership_protection,
    )

    engine = revision_library
    with engine.connect() as connection:
        connection.execute(sa.text("DROP TABLE subtitle_ownership_changes"))
        install_ownership_revision(connection)
        rows = connection.execute(
            sa.text("SELECT table_name, row_id FROM subtitle_ownership_changes")
        ).all()
        assert set(rows) == {("generation", 0), ("*", 0)}
        verify_ownership_protection(Session(connection))
        previous = ownership_revision(connection)
    with engine.connect().execution_options(
        isolation_level="SERIALIZABLE"
    ) as connection:
        transaction = connection.begin()
        connection.execute(
            sa.text(
                "INSERT INTO table_movies (id,\"radarrId\",\"tmdbId\",title,path) VALUES (1,1,'1','A','/a.mkv')"
            )
        )
        for _ in range(5):
            connection.execute(
                sa.text("UPDATE table_movies SET title='changed' WHERE id=1")
            )
        assert (
            connection.execute(
                sa.text(
                    "SELECT count(*) FROM subtitle_ownership_changes WHERE table_name='table_movies'"
                )
            ).scalar_one()
            == 1
        )
        transaction.rollback()
    with engine.connect() as connection:
        assert ownership_revision(connection) == previous
        assert (
            connection.execute(
                sa.text(
                    "SELECT count(*) FROM subtitle_ownership_changes WHERE table_name='table_movies'"
                )
            ).scalar_one()
            == 0
        )


def test_publication_waits_for_an_install_in_progress_instead_of_refusing(
    revision_library, monkeypatch
):
    """The publication boundary installs missing triggers one statement at a
    time on the AUTOCOMMIT app session, so a second publication can read the
    set half written. That is an install still running, not a drifted
    definition: it has to wait for the install lock and then pass, instead of
    refusing with "protection is unavailable"."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, RLock, current_thread
    from sqlalchemy.orm import scoped_session, sessionmaker
    from app import ownership_revision as revision

    engine = revision_library
    with engine.connect() as connection:
        for table in revision.OWNER_TABLES:
            if engine.dialect.name == "postgresql":
                for name in ("ownership_revision", "ownership_revision_truncate"):
                    connection.execute(sa.text(f'DROP TRIGGER {name} ON "{table}"'))
            else:
                for action in ("INSERT", "UPDATE", "DELETE"):
                    name = revision._sqlite_trigger(table, action)[0]
                    connection.execute(sa.text(f'DROP TRIGGER "{name}"'))

    def installing():
        return current_thread().name.startswith("installer")

    partial = Event()  # the installer has committed only part of the set
    queued = Event()  # the second publication reached the install lock

    def pause_after_first_trigger(conn, cursor, statement, *args):
        if installing() and "CREATE TRIGGER" in statement and not partial.is_set():
            partial.set()
            queued.wait(timeout=120)

    class ObservedLock:
        inner = RLock()

        def __enter__(self):
            if not installing():
                queued.set()
            self.inner.acquire()

        def __exit__(self, *exc):
            self.inner.release()

    monkeypatch.setattr(revision, "_install_lock", ObservedLock())
    sa.event.listen(engine, "after_cursor_execute", pause_after_first_trigger)
    sessions = scoped_session(sessionmaker(bind=engine))

    def publish():
        try:
            revision.ensure_ownership_protection(sessions())
        finally:
            sessions.remove()

    try:
        with ThreadPoolExecutor(1, thread_name_prefix="installer") as pool:
            installer = pool.submit(publish)
            # An installer that failed before the pause re-raises its own error.
            assert partial.wait(timeout=120) or (
                installer.done() and installer.result()
            )
            try:
                publish()
            finally:
                queued.set()
            installer.result(timeout=120)
    finally:
        sa.event.remove(engine, "after_cursor_execute", pause_after_first_trigger)
    with Session(engine) as session:
        revision.verify_ownership_protection(session)


def test_owner_rows_deleted_in_bulk_exception_leaves_sqlite_unmodified(
    revision_library,
):
    from app.ownership_revision import owner_rows_deleted_in_bulk, ownership_revision

    engine = revision_library
    with engine.connect() as connection:
        before = ownership_revision(connection)
    with engine.connect().execution_options(
        isolation_level="SERIALIZABLE"
    ) as connection:
        with pytest.raises(RuntimeError, match="boom"):
            with connection.begin():
                with owner_rows_deleted_in_bulk(
                    connection, {"table_movies": sa.text("SELECT 1")}
                ):
                    raise RuntimeError("boom")
    with engine.connect() as connection:
        assert ownership_revision(connection) == before


def test_owner_rows_deleted_in_bulk_pg_exception_and_aborted_tx_handling(monkeypatch):
    from app import ownership_revision as revision

    class _FakeResult:
        def __init__(self, rowcount=1):
            self.rowcount = rowcount

    class _FakePgConnection:
        def __init__(self, *, tx_status=2, invalidated=False, driver_kind="psycopg2"):
            self.dialect = SimpleNamespace(name="postgresql")
            self.invalidated = invalidated
            self.statements = []
            if driver_kind == "psycopg2":
                driver = SimpleNamespace(get_transaction_status=lambda: tx_status)
            else:
                driver = SimpleNamespace(
                    info=SimpleNamespace(transaction_status=tx_status)
                )
            self.connection = SimpleNamespace(driver_connection=driver)

        def execute(self, stmt, *args, **kwargs):
            sql = str(stmt)
            self.statements.append(sql)
            return _FakeResult(rowcount=1)

    monkeypatch.setattr(revision, "_tracked", lambda conn, doomed: ["table_movies"])
    doomed = {"table_movies": [1]}

    # 1. Clean exit: bumps revision and re-enables trigger.
    ok_conn = _FakePgConnection(tx_status=2)
    with revision.owner_rows_deleted_in_bulk(ok_conn, doomed):
        pass
    assert any("UPDATE subtitle_ownership_revision" in s for s in ok_conn.statements)
    assert any("ENABLE TRIGGER ownership_revision" in s for s in ok_conn.statements)

    # 2. Non-aborted Python exception: skips revision bump, still re-enables trigger.
    py_err_conn = _FakePgConnection(tx_status=2)
    with pytest.raises(ValueError, match="caller python error"):
        with revision.owner_rows_deleted_in_bulk(py_err_conn, doomed):
            raise ValueError("caller python error")
    assert not any(
        "UPDATE subtitle_ownership_revision" in s for s in py_err_conn.statements
    )
    assert any("ENABLE TRIGGER ownership_revision" in s for s in py_err_conn.statements)

    # 3. Aborted PostgreSQL transaction (INERROR = 3): skips both bump and ENABLE TRIGGER
    #    so InFailedSqlTransaction never masks the original exception.
    for kind in ("psycopg2", "psycopg3"):
        aborted_conn = _FakePgConnection(tx_status=3, driver_kind=kind)
        with pytest.raises(RuntimeError, match="original sql error"):
            with revision.owner_rows_deleted_in_bulk(aborted_conn, doomed):
                raise RuntimeError("original sql error")
        assert not any(
            "UPDATE subtitle_ownership_revision" in s for s in aborted_conn.statements
        )
        assert not any(
            "ENABLE TRIGGER ownership_revision" in s for s in aborted_conn.statements
        )


def test_sports_publication_exception_unwinds_and_cleans_up(
    manual_library,  # noqa: F811
    monkeypatch,
):
    from subtitles.cache import subtitle_cache
    from subtitles.tools.subsync_engines import subtitle_write_locks

    service, session, folder = manual_library
    bound = subtitle_cache.get(
        service.manual_search_sports(61, "en", arr_instance_id=1)[0]["subtitle"]
    )
    destination = folder / "1/event.en.srt"

    with pytest.raises(RuntimeError, match="write failed"):
        with subtitle_write_locks(bound.context.mapped_path, str(destination)):
            with service.sports_publication(bound):
                raise RuntimeError("write failed")

    # Publication lock and session must be clean after exception unwind.
    with subtitle_write_locks(bound.context.mapped_path, str(destination)):
        with service.sports_publication(bound) as publication:
            assert publication is not None
