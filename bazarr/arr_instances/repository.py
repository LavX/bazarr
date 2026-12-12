# coding=utf-8
"""Repository for arr_instances rows (multiple Sonarr/Radarr instances, #156).

This repository is the single boundary where per-instance Sonarr/Radarr API
keys are encrypted at rest. arr_instances rows live outside config.yaml's
Fernet-encrypted settings, so the key is encrypted here on write via
``secret_store.encrypt_secret`` and decrypted on read via ``decrypt_secret``.
API-facing callers use :func:`to_safe_dict`, which never carries the key.
"""

import logging
import re
from datetime import datetime

from sqlalchemy import func, inspect, select, union_all

from app.database import Base, TableArrInstanceRetiredIds, TableArrInstances
from media_servers.repository import atomic

from .media_defaults import read_media_defaults
from .subtitle_settings import read_subtitle_settings

VALID_KINDS = ("sonarr", "radarr", "sportarr")
_DEFAULT_PORTS = {"sonarr": 8989, "radarr": 7878, "sportarr": 1867}
_UNSET = object()


def _slugify(value):
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "instance"


class InstanceOwnsRows(ValueError):
    """A plain delete of a Sonarr or Radarr instance that still owns library
    rows. Deleting it together with that library is the explicit alternative."""


class ArrInstanceRepository:
    """CRUD + encryption boundary for arr_instances.

    Takes an explicit SQLAlchemy session so it is trivially testable against
    an in-memory database and never reaches for a global handle.
    """

    def __init__(self, session):
        self._session = session

    # ------------------------------------------------------------------ reads
    def get(self, instance_id):
        return self._session.get(TableArrInstances, instance_id)

    def get_by_key(self, kind, stable_key):
        return self._session.execute(
            select(TableArrInstances).where(
                TableArrInstances.kind == kind,
                TableArrInstances.stable_key == stable_key,
            )
        ).scalar_one_or_none()

    def list(self, kind=None, enabled_only=False):
        stmt = select(TableArrInstances)
        if kind is not None:
            stmt = stmt.where(TableArrInstances.kind == kind)
        if enabled_only:
            stmt = stmt.where(TableArrInstances.enabled == 1)
        stmt = stmt.order_by(TableArrInstances.kind, TableArrInstances.id)
        return list(self._session.execute(stmt).scalars().all())

    def get_default(self, kind):
        return self._session.execute(
            select(TableArrInstances).where(
                TableArrInstances.kind == kind,
                TableArrInstances.is_default == 1,
                TableArrInstances.enabled == 1,
            )
        ).scalar_one_or_none()

    def get_decrypted_api_key(self, instance_id):
        """Return the plaintext API key for runtime use, or None if no row or the
        stored key cannot be decrypted (a rotated/changed master key)."""
        from secret_store import decrypt_secret

        row = self.get(instance_id)
        if row is None:
            return None
        try:
            return decrypt_secret(row.api_key or "")
        except ValueError:
            import logging

            logging.error(
                "Cannot decrypt API key for %s instance id=%s (master key changed?); "
                "re-enter the key in Settings.",
                row.kind,
                instance_id,
            )
            return None

    # ----------------------------------------------------------------- writes
    def create(
        self,
        kind,
        name,
        *,
        api_key="",
        ip="127.0.0.1",
        port=None,
        base_url="/",
        ssl=False,
        verify_ssl=False,
        http_timeout=60,
        enabled=True,
        is_default=None,
        stable_key=None,
        options=None,
        path_mappings=None,
        schedule=None,
    ):
        from secret_store import encrypt_secret

        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r}")
        if port is None:
            port = _DEFAULT_PORTS[kind]
        if stable_key is None:
            stable_key = self._unique_stable_key(kind, _slugify(name))

        enabled_i = 1 if enabled else 0

        # The first enabled instance of a kind becomes its default; an explicit
        # is_default also wins and demotes the previous default. A default must
        # be enabled (mirrors the DB-level check).
        existing_default = self.get_default(kind)
        if is_default is None:
            is_default = existing_default is None and enabled_i == 1
        is_default_i = 1 if is_default else 0
        if is_default_i and not enabled_i:
            raise ValueError("a default instance must be enabled")

        encrypted_key = encrypt_secret(api_key or "")

        # An expression the INSERT evaluates, so the id is read under the
        # INSERT's own write lock. Read earlier in the transaction, WAL mode
        # SQLite would refuse the write at once, whatever the busy timeout,
        # when another connection committed in between, as a library sync may
        # well do while an instance is added. Read before the transaction, a
        # create committing meanwhile would take the same id and fail this one
        # as a duplicate.
        new_id = (
            self._unused_id()
            if self._session.get_bind().dialect.name == "sqlite"
            else None
        )

        # The demote + insert is one unit so a failed insert (e.g. a
        # stable_key conflict) cannot strand the kind with a demoted-but-not-
        # replaced default. The engine runs in AUTOCOMMIT, so session.rollback()
        # cannot undo the already-committed demote. atomic() opens a real
        # transaction first when there is none, because PostgreSQL rejects a
        # bare SAVEPOINT outside one, and nests when the caller has one.
        with atomic(self._session):
            if is_default_i and existing_default is not None:
                existing_default.is_default = 0
                self._session.flush()

            row = TableArrInstances(
                kind=kind,
                stable_key=stable_key,
                name=name,
                enabled=enabled_i,
                is_default=is_default_i,
                ip=ip,
                port=port,
                base_url=base_url,
                ssl=1 if ssl else 0,
                verify_ssl=1 if verify_ssl else 0,
                http_timeout=http_timeout,
                api_key=encrypted_key,
                options=options,
                path_mappings=path_mappings,
                schedule=schedule,
            )
            if new_id is not None:
                row.id = new_id
            self._session.add(row)
            self._session.flush()
        if kind == "sportarr":
            self._refresh_ownership_triggers()
        return row

    def _unused_id(self):
        """An SQL expression for an id above every one an instance has, had,
        or a row still names.

        SQLite gives a new row the highest id plus one, so the id of the
        instance deleted last would go to the next one. A write that was past
        its instance lookup when that delete committed can still land
        afterwards, naming the deleted instance, and the next instance would
        then own that row as its own. delete() keeps the ids it removes in
        arr_instance_retired_ids, which covers a write landing at any time; the
        ids rows still name cover the instances deleted before that table
        existed. PostgreSQL takes ids from a sequence, which never hands one
        out twice. Only the tables that exist are read: the startup backfill
        also runs from a migration, before the later ones are created.
        """
        existing = set(inspect(self._session.connection()).get_table_names())
        columns = [TableArrInstances.id]
        if TableArrInstanceRetiredIds.__tablename__ in existing:
            columns.append(TableArrInstanceRetiredIds.id)
        columns += [
            table.c.arr_instance_id
            for table in Base.metadata.tables.values()
            if "arr_instance_id" in table.c and table.name in existing
        ]
        highest = union_all(
            *(select(func.max(column).label("id")) for column in columns)
        ).subquery()
        return select(func.coalesce(func.max(highest.c.id), 0) + 1).scalar_subquery()

    def _retire_id(self, session, instance_id):
        """Keep a deleted instance's id, so no later instance takes it. Called
        after the delete, once the transaction holds the write lock."""
        if session.get(TableArrInstanceRetiredIds, instance_id) is None:
            session.add(TableArrInstanceRetiredIds(id=instance_id))
            session.flush()

    def update(
        self,
        instance_id,
        *,
        name=_UNSET,
        enabled=_UNSET,
        is_default=_UNSET,
        ip=_UNSET,
        port=_UNSET,
        base_url=_UNSET,
        ssl=_UNSET,
        verify_ssl=_UNSET,
        http_timeout=_UNSET,
        api_key=_UNSET,
        clear_api_key=False,
        options=_UNSET,
        path_mappings=_UNSET,
        schedule=_UNSET,
    ):
        """Update mutable fields. ``kind`` and ``stable_key`` are immutable.

        API-key policy: ``clear_api_key=True`` wipes the key; otherwise a
        non-empty ``api_key`` replaces it (encrypted); an omitted or empty
        ``api_key`` preserves the existing one (so a UI that never received
        the key cannot accidentally erase it).
        """
        row = self.get(instance_id)
        if row is None:
            return None

        if name is not _UNSET:
            row.name = name
        if ip is not _UNSET:
            row.ip = ip
        if port is not _UNSET:
            row.port = port
        if base_url is not _UNSET:
            row.base_url = base_url
        if ssl is not _UNSET:
            row.ssl = 1 if ssl else 0
        if verify_ssl is not _UNSET:
            row.verify_ssl = 1 if verify_ssl else 0
        if http_timeout is not _UNSET:
            row.http_timeout = http_timeout
        if options is not _UNSET:
            row.options = options
        if path_mappings is not _UNSET:
            row.path_mappings = path_mappings
        if schedule is not _UNSET:
            row.schedule = schedule

        # api-key policy
        if clear_api_key:
            row.api_key = ""
        elif api_key is not _UNSET and api_key:
            from secret_store import encrypt_secret

            row.api_key = encrypt_secret(api_key)

        # Persist the plain field updates first (durable under AUTOCOMMIT); the
        # multi-step default election below runs in its own SAVEPOINT.
        self._session.flush()

        # enabled/default interaction (mirrors DB check: is_default=0 OR enabled=1).
        # One SAVEPOINT so a conflict mid-election can't strand the kind with zero
        # defaults (session.rollback() is a no-op under the AUTOCOMMIT engine).
        if enabled is not _UNSET or is_default is not _UNSET:
            with atomic(self._session):
                if enabled is not _UNSET:
                    row.enabled = 1 if enabled else 0
                    if not row.enabled:
                        row.is_default = 0
                if is_default is not _UNSET:
                    if is_default:
                        self._promote_default(row)
                    else:
                        row.is_default = 0
                self._session.flush()
                self._reconcile_default(row.kind, demoted_id=instance_id)

        row.updated_at = datetime.now()
        self._session.flush()
        return row

    def _reconcile_default(self, kind, demoted_id=None):
        """Keep a kind with any enabled instance owning exactly one default.

        No-op when an enabled default already exists. Otherwise it promotes an
        enabled instance, preferring one other than the row just demoted so a
        deliberate "unset default" hands off to a sibling instead of bouncing
        back. If the kind has no enabled instance, it is left with no default.
        """
        if self.get_default(kind) is not None:
            return
        candidates = (
            self._session.execute(
                select(TableArrInstances)
                .where(TableArrInstances.kind == kind, TableArrInstances.enabled == 1)
                .order_by(TableArrInstances.id)
            )
            .scalars()
            .all()
        )
        if not candidates:
            return
        chosen = (
            next((c for c in candidates if c.id != demoted_id), None) or candidates[0]
        )
        chosen.is_default = 1
        self._session.flush()

    def _promote_default(self, row):
        """Make ``row`` its kind's default, demoting the previous. The caller owns
        the transaction/SAVEPOINT (demote-then-promote is not atomic on its own)."""
        current = self.get_default(row.kind)
        if current is not None and current.id != row.id:
            current.is_default = 0
            self._session.flush()
        row.is_default = 1
        self._session.flush()

    def set_default(self, instance_id):
        """Promote one instance to its kind's default, demoting the previous."""
        row = self.get(instance_id)
        if row is None:
            return None
        if not row.enabled:
            raise ValueError("cannot make a disabled instance the default")
        # SAVEPOINT: the demote then promote is two statements; a failure between
        # them must not leave the kind with no default (rollback is a no-op under
        # the AUTOCOMMIT engine, but a SAVEPOINT rolls back).
        with atomic(self._session):
            self._promote_default(row)
        return row

    def delete(self, instance_id, remove_library=False):
        """Delete an instance.

        A sportarr instance is deleted outright: its leagues, events, history
        and blacklist are its own metadata and go with it through the foreign
        key cascade, and no media file is touched. Every other kind refuses
        while it still owns rows, because those rows are media the user would
        lose the ownership of rather than metadata about a server.

        ``remove_library`` is the explicit way past that refusal: the rows go
        with the instance, in the same transaction. Only database rows go,
        never a file on disk.

        The last Sonarr or Radarr instance also answers for the rows of its
        kind that no instance owns (see ``last_of_kind``), for the refusal and
        for the removal alike.
        """
        row = self.get(instance_id)
        if row is None:
            return False
        if row.kind == "sportarr":
            from sqlalchemy import delete
            from sportarr.db import sports_transaction

            with sports_transaction(self._session) as session:
                # The FK cascade removes this owner's metadata, never media files.
                # Release-type mismatches are not part of it: the link is a plain
                # integer, so the cascaded events would leave their rows behind
                # to badge a later recording that reuses one of their ids.
                from sqlalchemy import select as _select
                from app.database import TableSportsLeagues
                from sportarr.sync.leagues import forget_league_event_mismatches

                forget_league_event_mismatches(
                    session,
                    instance_id,
                    session.execute(
                        _select(TableSportsLeagues.id).where(
                            TableSportsLeagues.arr_instance_id == instance_id
                        )
                    )
                    .scalars()
                    .all(),
                )
                session.execute(
                    delete(TableArrInstances).where(TableArrInstances.id == instance_id)
                )
                self._retire_id(session, instance_id)
                ArrInstanceRepository(session)._reconcile_default(
                    "sportarr", demoted_id=instance_id
                )
                session.flush()
            self._session.expire_all()
            self._refresh_ownership_triggers()
            return True
        if not remove_library and self._has_owned_rows(row):
            raise InstanceOwnsRows("cannot delete an instance that still owns rows")
        kind = row.kind
        # SAVEPOINT: delete + re-elect a default is multi-step; keep it atomic so
        # a mid-step failure can't leave the kind defaultless under AUTOCOMMIT.
        # With the library it also means the rows and the instance go together
        # or not at all, so no row is ever left naming an instance that is gone.
        with atomic(self._session):
            if remove_library:
                self._remove_library(row)
            self._session.delete(row)
            self._session.flush()
            self._retire_id(self._session, instance_id)
            self._reconcile_default(kind, demoted_id=instance_id)
        return True

    def last_of_kind(self, row):
        """Whether this is the only Sonarr or Radarr instance of its kind left.

        Such an instance answers for every row of its kind: its own, and those
        no instance owns, with no owner or one that is gone. The startup
        backfill stamps ownerless rows onto a kind's only instance, and once a
        kind has no instance, a row with no owner makes the backfill build one
        from the stored connection settings, even with the kind switched off.
        Left behind by the last instance's delete, those rows would bring it
        back, and the rest would stay with no instance to show them.
        """
        from sqlalchemy import func

        if row.kind not in ("sonarr", "radarr"):
            return False
        return (
            self._session.execute(
                select(func.count())
                .select_from(TableArrInstances)
                .where(TableArrInstances.kind == row.kind)
            ).scalar_one()
            == 1
        )

    def owned_row_counts(self, instance_id):
        """How many rows of each kind deleting this instance's library removes."""
        from sqlalchemy import func

        counts = dict.fromkeys(
            ("series", "episodes", "movies", "history", "blacklist", "root_folders"), 0
        )
        row = self.get(instance_id)
        if row is None:
            return counts
        for name, model, clause in self._library(row)[1]:
            counts[name] += self._session.execute(
                select(func.count()).select_from(model).where(clause)
            ).scalar_one()
        return counts

    def _library(self, row):
        """The rows that make up one Sonarr or Radarr instance's library.

        Returns the release-type mismatch clause and the (name, model, clause)
        list, children before the media they point at. That order is also the
        delete order, so no statement leaves a row pointing at one already
        gone. A history row can upgrade another one, and both have to go in the
        same statement for the self reference to hold, so each history clause
        takes everything that points at this owner's media in one pass.

        Besides this owner's rows, it covers rows with no recorded owner that
        point at this owner's media: they describe media that is about to go,
        and the foreign key cascade would take them anyway. For the last
        instance of a kind it is every row of that kind (see last_of_kind).
        """
        from sqlalchemy import and_, or_, true

        from app.database import (
            TableBlacklist,
            TableBlacklistMovie,
            TableEpisodes,
            TableHistory,
            TableHistoryMovie,
            TableMovies,
            TableMoviesRootfolder,
            TableReleaseTypeMismatch,
            TableShows,
            TableShowsRootfolder,
        )

        instance_id = row.id
        whole_kind = self.last_of_kind(row)
        shows = select(TableShows.id).where(TableShows.arr_instance_id == instance_id)
        episode_clause = or_(
            TableEpisodes.arr_instance_id == instance_id,
            TableEpisodes.series_id.in_(shows),
        )
        episodes = select(TableEpisodes.id).where(episode_clause)
        movies = select(TableMovies.id).where(
            TableMovies.arr_instance_id == instance_id
        )

        def of(kind, clause):
            return true() if whole_kind and row.kind == kind else clause

        def episode_linked(model):
            return of(
                "sonarr",
                or_(
                    model.arr_instance_id == instance_id,
                    model.series_id.in_(shows),
                    model.episode_id.in_(episodes),
                ),
            )

        def movie_linked(model):
            return of(
                "radarr",
                or_(model.arr_instance_id == instance_id, model.movie_id.in_(movies)),
            )

        # The mismatch link is a plain integer to a local media id, not a
        # foreign key, so nothing else removes these, and SQLite reuses a
        # freed id for the next insert.
        mismatch = TableReleaseTypeMismatch
        mismatches = or_(
            mismatch.arr_instance_id == instance_id,
            and_(mismatch.media_type == "series", mismatch.media_id.in_(episodes)),
            and_(mismatch.media_type == "movie", mismatch.media_id.in_(movies)),
        )
        if whole_kind:
            mismatches = or_(
                mismatches,
                mismatch.media_type == ("series" if row.kind == "sonarr" else "movie"),
            )
        return mismatches, (
            ("history", TableHistory, episode_linked(TableHistory)),
            ("history", TableHistoryMovie, movie_linked(TableHistoryMovie)),
            ("blacklist", TableBlacklist, episode_linked(TableBlacklist)),
            ("blacklist", TableBlacklistMovie, movie_linked(TableBlacklistMovie)),
            ("episodes", TableEpisodes, of("sonarr", episode_clause)),
            (
                "series",
                TableShows,
                of("sonarr", TableShows.arr_instance_id == instance_id),
            ),
            (
                "movies",
                TableMovies,
                of("radarr", TableMovies.arr_instance_id == instance_id),
            ),
            (
                "root_folders",
                TableShowsRootfolder,
                of("sonarr", TableShowsRootfolder.arr_instance_id == instance_id),
            ),
            (
                "root_folders",
                TableMoviesRootfolder,
                of("radarr", TableMoviesRootfolder.arr_instance_id == instance_id),
            ),
        )

    def _remove_library(self, row):
        """Delete one Sonarr or Radarr instance's library rows. The caller
        holds the transaction. Set based, so the size of the library does not
        decide how many statements run or how many ids are bound. Every column
        pointing at a deleted row is indexed, so the foreign key lookups each
        deleted row costs stay cheap too, and a Sportarr install records the
        whole removal as one ownership change rather than one per row."""
        from sqlalchemy import delete, update

        from app.database import (
            TableEmbeddedTrackHidden,
            TableEpisodes,
            TableHistory,
            TableHistoryMovie,
            TableMovies,
            TableReleaseTypeMismatch,
        )
        from app.ownership_revision import owner_rows_deleted_in_bulk

        mismatches, tables = self._library(row)
        clauses = {model: clause for _name, model, clause in tables}
        media = TableEpisodes if row.kind == "sonarr" else TableMovies

        def doomed(model):
            # correlate(None): inside an UPDATE of the same table it would
            # otherwise read the outer row instead of selecting the set.
            return select(model.id).where(clauses[model]).correlate(None)

        # First, while the media rows the mismatch clause selects still exist.
        statements = [delete(TableReleaseTypeMismatch).where(mismatches)]
        # The hidden-track records point at the media rows with a plain integer,
        # not a foreign key, and SQLite reuses a deleted id, so a record left
        # behind would hide a track on an unrelated new item.
        statements.append(
            delete(TableEmbeddedTrackHidden).where(
                TableEmbeddedTrackHidden.media_type
                == ("episode" if row.kind == "sonarr" else "movie"),
                TableEmbeddedTrackHidden.media_id.in_(doomed(media)),
            )
        )
        # A history row outside the library can still name one inside it as
        # the entry it upgraded: a legacy row with no owner and no media link.
        # The link has no delete rule, so it would fail the whole removal. The
        # row stays, without the link. Every link into the set goes, the
        # set's own too, because they go with their rows a statement later
        # anyway, and a NOT IN to spare them reads the whole set once per row
        # on PostgreSQL when it does not fit in memory.
        statements += [
            update(model)
            .where(model.upgradedFromId.in_(doomed(model)))
            .values(upgradedFromId=None)
            for model in (TableHistory, TableHistoryMovie)
        ]
        statements += [delete(model).where(clause) for _name, model, clause in tables]
        with owner_rows_deleted_in_bulk(
            self._session.connection(), {media.__tablename__: doomed(media)}
        ):
            for statement in statements:
                self._session.execute(
                    statement.execution_options(synchronize_session=False)
                )
            self._session.flush()

    def _refresh_ownership_triggers(self):
        """Install or drop the ownership triggers when Sportarr appears or goes.

        The triggers tax every write to table_episodes and table_movies, so
        they exist only for an install that has a Sportarr instance. Startup
        alone cannot decide that: the first instance is created from a running
        process. The publication boundary can install them itself when it finds
        none, so this is not the only path and does not have to succeed; doing
        it here keeps the DDL out of a publication.

        Only on a transition. install_ownership_revision is a full rebuild: it
        bumps the revision, clears the change log and drops and recreates every
        trigger, so running it for a second or third instance would throw away
        a valid incremental snapshot and, on PostgreSQL, take ACCESS EXCLUSIVE
        on the two busiest tables from a request thread for no change at all.

        Through sports_transaction, not begin_nested. The rebuild is a dozen
        statements and has to be all or nothing, but this session is usually
        the app one, which is bound to an AUTOCOMMIT engine, and PostgreSQL
        rejects a bare SAVEPOINT outside a transaction block. sports_transaction
        exists for exactly this: it opens a dedicated connection with a real
        transaction when the session needs one, and nests when the caller has
        already opened one. The two probes run inside it too, so a failure in
        either rolls back with the rest instead of leaving the caller's
        transaction aborted.

        Never raises, because a failed refresh must not turn a successful
        create or delete into an error. The next startup reinstalls, and a
        publication installs them itself if it finds none at all.
        """
        from app.ownership_revision import (
            install_ownership_revision,
            ownership_triggers_match,
            sportarr_in_use,
        )
        from sportarr.db import sports_transaction

        try:
            with sports_transaction(self._session) as session:
                connection = session.connection()
                if ownership_triggers_match(session, sportarr_in_use(connection)):
                    return
                install_ownership_revision(connection)
        except Exception:
            logging.exception(
                "BAZARR could not refresh the subtitle ownership triggers"
            )

    def _has_owned_rows(self, row):
        """Whether a plain delete has to refuse: any row the library removal
        would take, apart from release-type mismatch flags."""
        from sqlalchemy import literal

        return any(
            self._session.execute(
                select(literal(1)).select_from(model).where(clause).limit(1)
            ).first()
            is not None
            for _name, model, clause in self._library(row)[1]
        )

    def _unique_stable_key(self, kind, base):
        candidate = base
        n = 2
        while self.get_by_key(kind, candidate) is not None:
            candidate = f"{base}-{n}"
            n += 1
        return candidate


def to_safe_dict(row):
    """API-safe view of an arr_instances row: never carries the API key.

    ``api_key_set`` tells the UI whether a key exists so it can show a masked
    placeholder without ever receiving the secret.
    """
    # The OVERRIDE blob as stored, not the resolved values. The UI renders one
    # row per setting and treats a present key as "this instance overrides the
    # global", so handing it the resolved merge would show all thirteen as
    # overridden and, on the next save, freeze them as real overrides that no
    # longer track the Connections and Scheduler settings.
    from sportarr.settings import read_sports_overrides
    from utilities.path_mappings import read_sports_mappings

    return {
        **(
            {
                "sports_settings": read_sports_overrides(row),
                # inherit=False for the same reason sports_settings serves the raw
                # override: the UI reads a present value as an instance override.
                "path_mappings": read_sports_mappings(row.path_mappings, inherit=False),
            }
            if row.kind == "sportarr"
            else {}
        ),
        "id": row.id,
        "kind": row.kind,
        "stable_key": row.stable_key,
        "name": row.name,
        "display_name": row.name,  # name (stable_key) disambiguation added later
        "enabled": bool(row.enabled),
        "is_default": bool(row.is_default),
        "ip": row.ip,
        "port": row.port,
        "base_url": row.base_url,
        "ssl": bool(row.ssl),
        "verify_ssl": bool(row.verify_ssl),
        "http_timeout": row.http_timeout,
        "api_key_set": bool(row.api_key),
        "subtitle_settings": read_subtitle_settings(row.options),
        "media_defaults": read_media_defaults(row.options),
    }
