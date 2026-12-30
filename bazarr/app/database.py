# -*- coding: utf-8 -*-
import ast
import atexit
import json
import logging
import os
import sqlite3
import uuid
import flask_migrate

from dogpile.cache import make_region
from datetime import datetime

from sqlalchemy import (
    event,
    create_engine,
    inspect,
    or_,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    UniqueConstraint,
    Index,
    Integer,
    LargeBinary,
    Text,
    Boolean,
    Float,
    func,
    text,
    BigInteger,
    JSON,
)

# importing here to be indirectly imported in other modules later
from sqlalchemy import update, delete, select, func  # noqa: F401, F811
from sqlalchemy.orm import (
    scoped_session,
    sessionmaker,
    mapped_column,
    close_all_sessions,
    declarative_base,
)
from sqlalchemy.pool import NullPool
from alembic.migration import MigrationContext

from flask_sqlalchemy import SQLAlchemy

from .ownership_revision import metadata_created, install_ownership_revision
from .postgres_url import postgres_engine_url
from .config import settings
from .get_args import args
from .upstream_adoption import (
    adopt_upstream_database,
    explain_unknown_revision,
    known_revisions,
    repair_missing_columns_after_upgrade,
    restore_missing_model_indexes,
    stamped_revision,
)

logger = logging.getLogger(__name__)

POSTGRES_ENABLED_ENV = os.getenv("POSTGRES_ENABLED")
if POSTGRES_ENABLED_ENV:
    postgresql = POSTGRES_ENABLED_ENV.lower() == "true"
else:
    postgresql = settings.postgresql.enabled

# Single-entry cache for update_profile_id_list(). No LRU bound is needed
# (one key only). The 60s TTL is a safety net so a missed manual
# invalidation does not pin stale profile data forever.
region = make_region().configure(
    "dogpile.cache.memory",
    expiration_time=60,
)

migrations_directory = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "migrations"
)


def configure_sqlite_connection(dbapi_connection, connection_record):
    # This is registered on the global Engine class (only when the app itself
    # runs on SQLite), so guard against firing PRAGMA on a non-SQLite connection
    # that happens to exist in the same process (e.g. a Postgres engine in tests
    # or tooling) - PRAGMA is invalid SQL on PostgreSQL.
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return
    # SQLite's lower() only folds ASCII. Windows paths also compare non-ASCII letters without case.
    from utilities.path_case import windows_path_casefold

    dbapi_connection.create_function(
        "unicode_path_casefold", 1, windows_path_casefold, deterministic=True
    )
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=60000")
    finally:
        cursor.close()


def optimize_sqlite_database(engine_to_optimize):
    if engine_to_optimize.dialect.name != "sqlite":
        return False
    if sqlite3.sqlite_version_info < (3, 46, 0):
        logger.debug("Skipping PRAGMA optimize on SQLite %s", sqlite3.sqlite_version)
        return False

    try:
        with engine_to_optimize.connect() as connection:
            connection.execute(text("PRAGMA optimize"))
    except Exception:
        logger.exception("Unable to run SQLite PRAGMA optimize.")
        return False
    return True


def log_sqlite_runtime_version(engine_to_log):
    if engine_to_log.dialect.name != "sqlite":
        return False
    logging.info("SQLite runtime version: %s", sqlite3.sqlite_version)
    return True


if postgresql:
    # insert is different between database types
    from sqlalchemy.dialects.postgresql import insert

    url = postgres_engine_url(settings)
    # Log the target the engine really connects to, from its non-secret
    # components rather than by rendering `url`. SQLAlchemy's
    # render_as_string(hide_password=True) masks the password at render time,
    # but the URL object still carries the password value, which trips
    # CodeQL's py/clear-text-logging-sensitive-data because that masking call
    # is not recognised as a sanitizer.
    logger.debug(
        "Connecting to PostgreSQL database: postgresql://%s@%s:%s/%s",
        url.username or "<default>",
        url.host or "<default>",
        url.port or "<default>",
        url.database or "<default>",
    )

    # Postgres: use SQLAlchemy's default QueuePool. NullPool would force a
    # fresh TCP+TLS handshake for every database.execute(...) call (~266
    # callsites), which is catastrophic on Postgres. pool_pre_ping issues a
    # cheap SELECT 1 before handing out a checked-out connection so stale
    # connections (server-side timeout, network blip, db restart) are
    # transparently recycled instead of surfacing as OperationalError.
    # pool_recycle=1800 proactively retires connections after 30 minutes,
    # which is below typical idle-timeout ceilings on managed Postgres.
    engine = create_engine(
        url,
        pool_size=5,
        max_overflow=10,
        pool_pre_ping=True,
        pool_recycle=1800,
        isolation_level="AUTOCOMMIT",
        # Statements bind credentials (the plugin state document); a failed one
        # must not print its values into the log.
        hide_parameters=True,
    )
else:
    # insert is different between database types
    from sqlalchemy.dialects.sqlite import insert

    url = f"sqlite:///{os.path.join(args.config_dir, 'db', 'bazarr.db')}"
    logger.debug(f"Connecting to SQLite database: {url}")  # noqa: G004
    # SQLite: keep NullPool. SQLite's single-writer file-lock model produces
    # "database is locked" errors when connections are pooled and shared
    # across threads, so the safest pattern is one fresh connection per
    # statement and let the WAL / busy_timeout PRAGMAs below absorb
    # contention. Do NOT switch this to QueuePool.
    engine = create_engine(
        url, poolclass=NullPool, isolation_level="AUTOCOMMIT", hide_parameters=True
    )

    from sqlalchemy.engine import Engine
    from sqlalchemy import event

    event.listen(Engine, "connect", configure_sqlite_connection)

# Dev-only slow-query log. Gated by BAZARR_SQL_PROFILE env var; this
# is a cheap function call and a hard early-return when disabled, so
# we wire it once for both engines without branching.
from utilities.sql_profiler import install_slow_query_log  # noqa: E402

install_slow_query_log(engine)

# sessionmaker defaults are wrong for this codebase's access pattern.
# autoflush=False: bazarr writes through Core insert() / update() / delete()
# constructs, never via session.add(); there is nothing for the session to
# auto-flush, and leaving autoflush on would silently flush any future ORM
# mutation right before unrelated SELECTs run, which is a surprise vector.
# expire_on_commit=False: the engine runs in AUTOCOMMIT, so every statement
# commits on its own. With the SQLAlchemy default (expire_on_commit=True),
# every ORM instance returned by the session would be marked expired the
# instant its statement commits, forcing an implicit re-SELECT the next
# time any attribute is accessed. Disabling preserves the loaded values
# for the natural lifetime of the consuming code.
session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
database = scoped_session(session_factory)


def close_database():
    close_all_sessions()
    engine.dispose()


@atexit.register
def _stop_worker_threads():
    database.remove()


Base = declarative_base()
metadata = Base.metadata


class System(Base):
    __tablename__ = "system"

    id = mapped_column(Integer, primary_key=True)
    configured = mapped_column(Text)
    updated = mapped_column(Text)
    admin_reset_hash = mapped_column(Text, nullable=True)


class TableAnnouncements(Base):
    __tablename__ = "table_announcements"

    id = mapped_column(Integer, primary_key=True)
    timestamp = mapped_column(DateTime, nullable=False, default=datetime.now)
    hash = mapped_column(Text)
    text = mapped_column(Text)


class TableMediaServerInstances(Base):
    __tablename__ = "media_server_instances"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('emby', 'jellyfin', 'plex', 'silo')", name="ck_media_server_kind"
        ),
        CheckConstraint("enabled IN (0, 1)", name="ck_media_server_enabled"),
        CheckConstraint("verify_ssl IN (0, 1)", name="ck_media_server_verify_ssl"),
        CheckConstraint(
            "refresh_movies IN (0, 1)", name="ck_media_server_refresh_movies"
        ),
        CheckConstraint(
            "refresh_episodes IN (0, 1)", name="ck_media_server_refresh_episodes"
        ),
    )

    id = mapped_column(Text, primary_key=True)
    kind = mapped_column(Text, nullable=False)
    name = mapped_column(Text, nullable=False)
    enabled = mapped_column(Integer, nullable=False, default=0, server_default="0")
    url = mapped_column(Text, nullable=False)
    api_key = mapped_column(Text, nullable=False, default="", server_default="")
    verify_ssl = mapped_column(Integer, nullable=False, default=1, server_default="1")
    path_mappings = mapped_column(
        Text, nullable=False, default="[]", server_default="[]"
    )
    # Whether this destination refreshes movies or episodes is a property of
    # the instance, not of the server product, so it lives beside the rest of
    # what every kind has rather than in the per-kind options blob.
    refresh_movies = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    refresh_episodes = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # What is genuinely kind-specific: Jellyfin's library ids and refresh
    # method, Plex's library section names. Emby and Silo scope their libraries
    # through path_mappings and leave this empty.
    options = mapped_column(Text, nullable=False, default="{}", server_default="{}")
    revision = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # The address a browser opens this server at, when it is not ``url``: a
    # container name Bazarr reaches is not one a browser can. Every kind has
    # one, so it is a column rather than an option. NULL means use ``url``.
    external_url = mapped_column(Text, nullable=True)


class TableMediaServerImports(Base):
    __tablename__ = "media_server_imports"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('emby', 'jellyfin', 'plex', 'silo')",
            name="ck_media_server_import_kind",
        ),
    )

    kind = mapped_column(Text, primary_key=True)


class TableArrInstances(Base):
    # Multiple Sonarr/Radarr instances (#156). One Bazarr+ install can connect
    # to several named Sonarr/Radarr instances - e.g. split libraries: TV,
    # anime, 4K. Bazarr local IDs are canonical; upstream Sonarr/Radarr IDs
    # become per-instance metadata scoped by arr_instance_id on owned rows.
    #
    # api_key holds an ENCRYPTED payload (secret_store.crypto.encrypt_secret,
    # 'enc:v1:' marker), encrypted/decrypted at the ArrInstanceRepository
    # boundary: arr_instances lives outside config.yaml and does not inherit
    # its Fernet-at-rest encryption.
    __tablename__ = "arr_instances"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('sonarr', 'radarr', 'sportarr')", name="ck_arr_instances_kind"
        ),
        CheckConstraint("enabled IN (0, 1)", name="ck_arr_instances_enabled"),
        CheckConstraint("is_default IN (0, 1)", name="ck_arr_instances_is_default"),
        CheckConstraint(
            "is_default = 0 OR enabled = 1", name="ck_arr_instances_default_enabled"
        ),
        Index("ux_arr_instances_kind_stable_key", "kind", "stable_key", unique=True),
        # At most one enabled default per kind. Partial unique index so disabled
        # or non-default rows never collide. SQLite and PostgreSQL both honour
        # the WHERE predicate; backends without partial-index support fall back
        # to repository/API-level enforcement.
        Index(
            "ux_arr_instances_default_kind",
            "kind",
            unique=True,
            sqlite_where=text("is_default = 1 AND enabled = 1"),
            postgresql_where=text("is_default = 1 AND enabled = 1"),
        ),
    )

    id = mapped_column(Integer, primary_key=True)
    kind = mapped_column(Text, nullable=False)
    stable_key = mapped_column(Text, nullable=False)
    name = mapped_column(Text, nullable=False)
    enabled = mapped_column(Integer, nullable=False, default=1)
    is_default = mapped_column(Integer, nullable=False, default=0)
    # connection - mirrors the scalar settings.sonarr / settings.radarr fields
    ip = mapped_column(Text, nullable=False, default="127.0.0.1")
    port = mapped_column(Integer, nullable=False)
    base_url = mapped_column(Text, nullable=False, default="/")
    ssl = mapped_column(Integer, nullable=False, default=0)
    verify_ssl = mapped_column(Integer, nullable=False, default=0)
    http_timeout = mapped_column(Integer, nullable=False, default=60)
    api_key = mapped_column(Text, nullable=False, default="")  # encrypted at rest
    # per-instance JSON config blobs
    options = mapped_column(Text)  # sync / exclusion options
    path_mappings = mapped_column(Text)  # per-instance remote->local path map
    schedule = mapped_column(Text)  # full_update / sync cadence
    # runtime status
    status = mapped_column(Text)
    last_error = mapped_column(Text)
    last_sync_at = mapped_column(DateTime)
    # timestamps
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name)
            for column in self.__table__.columns
            if column.name != "api_key"
        }


class TableArrInstanceRetiredIds(Base):
    # The id of every deleted arr_instances row. SQLite hands the highest id
    # out again once its row is gone, and a write already in flight when the
    # delete committed can still land afterwards, naming it. The repository
    # picks new ids above these, so no instance ever takes over such a row.
    __tablename__ = "arr_instance_retired_ids"

    id = mapped_column(Integer, primary_key=True, autoincrement=False)


class TableRoles(Base):
    __tablename__ = "roles"
    __table_args__ = (
        Index("ux_roles_slug", "slug", unique=True),
        CheckConstraint("builtin IN (0, 1)", name="ck_roles_builtin"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug = mapped_column(Text, nullable=False)
    name = mapped_column(Text, nullable=False)
    permissions = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    builtin = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableUsers(Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("ux_users_username_key", "username_key", unique=True),
        Index(
            "ux_users_api_key_hash",
            "api_key_hash",
            unique=True,
            sqlite_where=text("api_key_hash != ''"),
            postgresql_where=text("api_key_hash != ''"),
        ),
        Index("ix_users_role_id", "role_id"),
        Index(
            "ux_users_bootstrap",
            "is_bootstrap",
            unique=True,
            sqlite_where=text("is_bootstrap = 1"),
            postgresql_where=text("is_bootstrap = 1"),
        ),
        CheckConstraint(
            "username_key = lower(username_key)", name="ck_users_username_key_lower"
        ),
        CheckConstraint("enabled IN (0, 1)", name="ck_users_enabled"),
        CheckConstraint("is_bootstrap IN (0, 1)", name="ck_users_is_bootstrap"),
        CheckConstraint("auth_epoch >= 1", name="ck_users_auth_epoch"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    username = mapped_column(Text, nullable=False)
    username_key = mapped_column(Text, nullable=False)
    password_hash = mapped_column(Text, nullable=False, default="", server_default="")
    api_key_hash = mapped_column(Text, nullable=False, default="", server_default="")
    api_key_enc = mapped_column(Text, nullable=False, default="", server_default="")
    api_key_prefix = mapped_column(Text, nullable=False, default="", server_default="")
    role_id = mapped_column(
        Integer,
        ForeignKey("roles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    enabled = mapped_column(Integer, nullable=False, default=1, server_default="1")
    is_bootstrap = mapped_column(Integer, nullable=False, default=0, server_default="0")
    auth_epoch = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    last_login_at = mapped_column(DateTime, nullable=True)
    last_used_at = mapped_column(DateTime, nullable=True)


class TablePasskeyCredentials(Base):
    __tablename__ = "passkey_credentials"
    __table_args__ = (
        Index("ix_passkey_credentials_user_id", "user_id"),
        Index("ix_passkey_credentials_passkey_user_id", "passkey_user_id"),
        CheckConstraint(
            "credential_backed_up IN (0, 1)",
            name="ck_passkey_credentials_backed_up",
        ),
        CheckConstraint(
            "counter >= 0",
            name="ck_passkey_credentials_counter",
        ),
    )

    id = mapped_column(Text, primary_key=True)
    user_id = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    passkey_user_id = mapped_column(Text, nullable=False)
    credential_public_key = mapped_column(LargeBinary, nullable=False)
    credential_device_type = mapped_column(
        Text, nullable=False, default="single_device", server_default="single_device"
    )
    credential_backed_up = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    aaguid = mapped_column(Text, nullable=False, default="", server_default="")
    transports = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    counter = mapped_column(Integer, nullable=False, default=0, server_default="0")
    nickname = mapped_column(Text, nullable=False, default="", server_default="")
    registered_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    last_used_at = mapped_column(DateTime, nullable=True)


class TableCompatApiKeys(Base):
    # Distribution Hub: named API keys for the OpenSubtitles-compat endpoint.
    # The full token is never stored - only its sha256 (key_hash) and an
    # 8-char prefix for UI identification. The legacy shared
    # compat_endpoint.token is migrated in as an is_legacy Unlimited row.
    __tablename__ = "compat_api_keys"

    id = mapped_column(Integer, primary_key=True)
    name = mapped_column(Text, nullable=False)
    key_prefix = mapped_column(Text)
    key_hash = mapped_column(Text, nullable=False, unique=True, index=True)
    tier = mapped_column(Text, nullable=False, default="free")
    custom_limits = mapped_column(Text)  # JSON dict or NULL = inherit tier
    excluded_providers = mapped_column(Text)  # JSON list or NULL = drop these
    allowed_providers = mapped_column(
        Text
    )  # JSON list or NULL = allow all (only these)
    timeout_seconds = mapped_column(Integer)  # NULL = inherit global
    enabled = mapped_column(Integer, nullable=False, default=1)
    is_legacy = mapped_column(Integer, nullable=False, default=0)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    last_used_at = mapped_column(DateTime)
    note = mapped_column(Text)


class TableCompatUsage(Base):
    # Distribution Hub: hourly-bucketed per-key usage counters. Source of
    # truth for both rate-limit window sums and usage statistics. One row
    # per (key_id, kind, hour_start); upserted on each metered request.
    __tablename__ = "compat_usage"
    __table_args__ = (
        Index(
            "ix_compat_usage_key_kind_hour", "key_id", "kind", "hour_start", unique=True
        ),
    )

    id = mapped_column(Integer, primary_key=True)
    key_id = mapped_column(Integer, nullable=False, index=True)
    kind = mapped_column(Text, nullable=False)  # 'search' | 'download'
    hour_start = mapped_column(DateTime, nullable=False, index=True)
    count = mapped_column(Integer, nullable=False, default=0)
    blocked = mapped_column(Integer, nullable=False, default=0)


class TableBlacklist(Base):
    __tablename__ = "table_blacklist"
    # Composite instance-scoped indexes match the Phase 1e cutover (fresh==upgraded).
    __table_args__ = (
        Index(
            "ix_blacklist_instance_upstream_series",
            "arr_instance_id",
            "sonarr_series_id",
        ),
        Index(
            "ix_blacklist_instance_upstream_episode",
            "arr_instance_id",
            "sonarr_episode_id",
        ),
        # The media links, looked up once per deleted show or episode: see
        # the comment on table_history.
        Index("ix_table_blacklist_series_id", "series_id"),
        Index("ix_table_blacklist_episode_id", "episode_id"),
    )

    # multi-instance additive columns (#156): nullable owner + local refs.
    arr_instance_id = mapped_column(Integer)
    series_id = mapped_column(Integer, ForeignKey("table_shows.id", ondelete="CASCADE"))
    episode_id = mapped_column(
        Integer, ForeignKey("table_episodes.id", ondelete="CASCADE")
    )
    id = mapped_column(Integer, primary_key=True)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    sonarr_episode_id = mapped_column(Integer)
    sonarr_series_id = mapped_column(Integer)
    subs_id = mapped_column(Text, index=True)
    timestamp = mapped_column(DateTime, default=datetime.now)


class TableBlacklistMovie(Base):
    __tablename__ = "table_blacklist_movie"
    # Composite instance-scoped index matches the Phase 1e cutover (fresh==upgraded).
    __table_args__ = (
        Index("ix_blacklist_movie_instance_upstream", "arr_instance_id", "radarr_id"),
        Index("ix_table_blacklist_movie_movie_id", "movie_id"),
    )

    # multi-instance additive columns (#156): nullable owner + local ref.
    arr_instance_id = mapped_column(Integer)
    movie_id = mapped_column(Integer, ForeignKey("table_movies.id", ondelete="CASCADE"))
    id = mapped_column(Integer, primary_key=True)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    radarr_id = mapped_column(Integer)
    subs_id = mapped_column(Text, index=True)
    timestamp = mapped_column(DateTime, default=datetime.now)


class TableEpisodes(Base):
    __tablename__ = "table_episodes"
    # Phase 8 ORM PK flip (#156): local ``id`` PK; ``series_id`` is the local FK
    # to table_shows.id; the upstream sonarrEpisodeId is unique per instance.
    # Index names match the Phase 1e cutover migration exactly, so a fresh
    # create_all() install and an upgraded install have byte-identical schemas.
    __table_args__ = (
        Index(
            "ux_table_episodes_instance_upstream_id",
            "arr_instance_id",
            "sonarrEpisodeId",
            unique=True,
        ),
        # series_id is the local FK to table_shows.id; the cutover migration
        # indexes it but fresh installs missed it (sonarrSeriesId/episode_file_id
        # are already indexed via index=True on their columns).
        Index("ix_table_episodes_series_id", "series_id"),
        # The Wanted page filters on this exact predicate and orders by
        # sonarrEpisodeId; the partial index lets both the page and its count
        # run off the index instead of scanning every (fat) episode row twice
        # per request. The predicate must stay verbatim in sync with the
        # wanted queries or neither planner will use it.
        Index(
            "ix_table_episodes_wanted",
            "sonarrEpisodeId",
            sqlite_where=text(
                "missing_subtitles IS NOT NULL AND missing_subtitles != '[]'"
            ),
            postgresql_where=text(
                "missing_subtitles IS NOT NULL AND missing_subtitles != '[]'"
            ),
        ),
        # Search runs look up the few episodes with a pending forced search
        # request; the index holds only those rows.
        Index(
            "ix_table_episodes_forced_search",
            "id",
            sqlite_where=text("forced_search_requested_at IS NOT NULL"),
            postgresql_where=text("forced_search_requested_at IS NOT NULL"),
        ),
        Index("ix_episodes_tvdb_id", "tvdbId"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(Integer)
    series_id = mapped_column(Integer, ForeignKey("table_shows.id", ondelete="CASCADE"))
    absoluteEpisode = mapped_column(Integer)
    audio_codec = mapped_column(Text)
    audio_language = mapped_column(Text)
    created_at_timestamp = mapped_column(DateTime)
    episode = mapped_column(Integer, nullable=False)
    episode_file_id = mapped_column(Integer, index=True)
    failedAttempts = mapped_column(Text)
    # When the user asked for a forced duplicate search of this episode; NULL
    # means no request is pending. Only the search runs clear it.
    forced_search_requested_at = mapped_column(DateTime)
    ffprobe_cache = mapped_column(LargeBinary)
    file_size = mapped_column(BigInteger)
    format = mapped_column(Text)
    missing_subtitles = mapped_column(Text)
    monitored = mapped_column(Text)
    path = mapped_column(Text, nullable=False)
    resolution = mapped_column(Text)
    sceneName = mapped_column(Text)
    season = mapped_column(Integer, nullable=False)
    sonarrEpisodeId = mapped_column(Integer)
    sonarrSeriesId = mapped_column(Integer, index=True)
    subtitles = mapped_column(Text)
    title = mapped_column(Text, nullable=False)
    tvdbId = mapped_column(Integer)
    updated_at_timestamp = mapped_column(DateTime)
    video_codec = mapped_column(Text)
    whisper_fallback = mapped_column(Boolean, nullable=True)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableHistory(Base):
    __tablename__ = "table_history"
    # Index set matches the Phase 1e cutover migration (fresh==upgraded): the
    # instance-scoped lookups use the composite (arr_instance_id, upstream id),
    # not a bare single-column index, so query plans are identical either way.
    __table_args__ = (
        Index(
            "ix_table_history_video_path_language_timestamp",
            "video_path",
            "language",
            "timestamp",
        ),
        # Pagination orders by timestamp; without this the History page pays a
        # scan-and-sort of the whole table (six figures of rows once embedded
        # indexing has run). The partial events index serves the default view,
        # which hides Embedded Source rows (action=7): right after a library
        # scan the newest rows are all embedded, so the plain timestamp index
        # would walk the flood before finding a page of real events.
        Index("ix_table_history_timestamp", "timestamp"),
        Index(
            "ix_table_history_events",
            "timestamp",
            sqlite_where=text("action != 7"),
            postgresql_where=text("action != 7"),
        ),
        Index(
            "ix_history_instance_upstream_series", "arr_instance_id", "sonarrSeriesId"
        ),
        Index(
            "ix_history_instance_upstream_episode", "arr_instance_id", "sonarrEpisodeId"
        ),
        # The media links and the upgrade chain: each deleted show, episode or
        # history row looks up the rows pointing at it by these, so without
        # them removing a library read this table once per deleted row.
        Index("ix_table_history_series_id", "series_id"),
        Index("ix_table_history_episode_id", "episode_id"),
        Index("ix_table_history_upgraded_from_id", "upgradedFromId"),
    )

    # multi-instance additive columns (#156): nullable owner + local refs.
    arr_instance_id = mapped_column(Integer)
    series_id = mapped_column(Integer, ForeignKey("table_shows.id", ondelete="CASCADE"))
    episode_id = mapped_column(
        Integer, ForeignKey("table_episodes.id", ondelete="CASCADE")
    )
    id = mapped_column(Integer, primary_key=True)
    action = mapped_column(Integer, nullable=False, index=True)
    description = mapped_column(Text, nullable=False)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    ai_translated = mapped_column(Boolean, nullable=True)
    machine_translated = mapped_column(Boolean, nullable=True)
    score = mapped_column(Integer)
    score_out_of = mapped_column(Integer, nullable=True)
    # Indexed via the composite ix_history_instance_upstream_* above (matching
    # the cutover); no separate single-column index (the migration creates none).
    sonarrEpisodeId = mapped_column(Integer)
    sonarrSeriesId = mapped_column(Integer)
    subs_id = mapped_column(Text)
    subtitles_path = mapped_column(Text)
    timestamp = mapped_column(DateTime, nullable=False, default=datetime.now)
    video_path = mapped_column(Text)
    matched = mapped_column(Text)
    not_matched = mapped_column(Text)
    upgradedFromId = mapped_column(Integer, ForeignKey("table_history.id"))


class TableHistoryMovie(Base):
    __tablename__ = "table_history_movie"
    # Index set matches the Phase 1e cutover migration (fresh==upgraded).
    __table_args__ = (
        Index(
            "ix_table_history_movie_video_path_language_timestamp",
            "video_path",
            "language",
            "timestamp",
        ),
        # Same pair as table_history: see the comment there.
        Index("ix_table_history_movie_timestamp", "timestamp"),
        Index(
            "ix_table_history_movie_events",
            "timestamp",
            sqlite_where=text("action != 7"),
            postgresql_where=text("action != 7"),
        ),
        Index("ix_history_movie_instance_upstream", "arr_instance_id", "radarrId"),
        # Same as table_history: see the comment there.
        Index("ix_table_history_movie_movie_id", "movie_id"),
        Index("ix_table_history_movie_upgraded_from_id", "upgradedFromId"),
    )

    # multi-instance additive columns (#156): nullable owner + local ref.
    arr_instance_id = mapped_column(Integer)
    movie_id = mapped_column(Integer, ForeignKey("table_movies.id", ondelete="CASCADE"))
    id = mapped_column(Integer, primary_key=True)
    action = mapped_column(Integer, nullable=False, index=True)
    description = mapped_column(Text, nullable=False)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    ai_translated = mapped_column(Boolean, nullable=True)
    machine_translated = mapped_column(Boolean, nullable=True)
    # Indexed via the composite ix_history_movie_instance_upstream above.
    radarrId = mapped_column(Integer)
    score = mapped_column(Integer)
    score_out_of = mapped_column(Integer, nullable=True)
    subs_id = mapped_column(Text)
    subtitles_path = mapped_column(Text)
    timestamp = mapped_column(DateTime, nullable=False, default=datetime.now)
    video_path = mapped_column(Text)
    matched = mapped_column(Text)
    not_matched = mapped_column(Text)
    upgradedFromId = mapped_column(Integer, ForeignKey("table_history_movie.id"))


class TableLanguagesProfiles(Base):
    __tablename__ = "table_languages_profiles"

    profileId = mapped_column(Integer, primary_key=True)
    cutoff = mapped_column(Integer)
    originalFormat = mapped_column(Integer)
    items = mapped_column(Text, nullable=False)
    name = mapped_column(Text, nullable=False)
    mustContain = mapped_column(Text)
    mustNotContain = mapped_column(Text)
    tag = mapped_column(Text)
    combine = mapped_column(Text)
    plugin_options = mapped_column(Text)
    provisional_ai_upgrade = mapped_column(Boolean, nullable=True, default=False)


class TableMovies(Base):
    __tablename__ = "table_movies"
    # Phase 8 ORM PK flip (#156): local ``id`` is the canonical PK; the upstream
    # radarrId, path and tmdbId are unique only within an instance.
    # Index names match the Phase 1e cutover migration exactly (fresh==upgraded).
    __table_args__ = (
        Index("ux_table_movies_instance_path", "arr_instance_id", "path", unique=True),
        Index(
            "ux_table_movies_instance_upstream_id",
            "arr_instance_id",
            "radarrId",
            unique=True,
        ),
        Index(
            "ux_table_movies_instance_tmdbid", "arr_instance_id", "tmdbId", unique=True
        ),
        # Same partial wanted index as table_episodes: see the comment there.
        Index(
            "ix_table_movies_wanted",
            "radarrId",
            sqlite_where=text(
                "missing_subtitles IS NOT NULL AND missing_subtitles != '[]'"
            ),
            postgresql_where=text(
                "missing_subtitles IS NOT NULL AND missing_subtitles != '[]'"
            ),
        ),
        Index("ix_movies_imdb_id", "imdbId"),
        Index("ix_movies_movie_file_id", "movie_file_id"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(Integer)
    alternativeTitles = mapped_column(Text)
    audio_codec = mapped_column(Text)
    audio_language = mapped_column(Text)
    created_at_timestamp = mapped_column(DateTime)
    failedAttempts = mapped_column(Text)
    fanart = mapped_column(Text)
    ffprobe_cache = mapped_column(LargeBinary)
    file_size = mapped_column(BigInteger)
    format = mapped_column(Text)
    imdbId = mapped_column(Text)
    missing_subtitles = mapped_column(Text)
    monitored = mapped_column(Text)
    movie_file_id = mapped_column(Integer)
    originalLanguage = mapped_column(Text)
    overview = mapped_column(Text)
    path = mapped_column(Text, nullable=False)
    poster = mapped_column(Text)
    profileId = mapped_column(
        Integer,
        ForeignKey("table_languages_profiles.profileId", ondelete="SET NULL"),
        index=True,
    )
    radarrId = mapped_column(Integer)
    resolution = mapped_column(Text)
    sceneName = mapped_column(Text)
    sortTitle = mapped_column(Text)
    subtitles = mapped_column(Text)
    tags = mapped_column(Text)
    title = mapped_column(Text, nullable=False)
    tmdbId = mapped_column(Text, nullable=False)
    updated_at_timestamp = mapped_column(DateTime)
    video_codec = mapped_column(Text)
    whisper_fallback = mapped_column(Boolean, nullable=True)
    year = mapped_column(Text)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableMoviesRootfolder(Base):
    __tablename__ = "table_movies_rootfolder"
    # Phase 8 ORM PK flip (#156): local_rootfolder_id is the canonical PK; the
    # upstream rootfolder id is unique only within an instance.
    __table_args__ = (
        Index(
            "ux_movies_rootfolder_instance_upstream",
            "arr_instance_id",
            "upstream_rootfolder_id",
            unique=True,
        ),
    )

    arr_instance_id = mapped_column(Integer)
    upstream_rootfolder_id = mapped_column(Integer)
    local_rootfolder_id = mapped_column(Integer, primary_key=True, autoincrement=True)
    accessible = mapped_column(Integer)
    error = mapped_column(Text)
    id = mapped_column(Integer)
    path = mapped_column(Text)


class TableSubsyncEngineFailure(Base):
    __tablename__ = "subsync_engine_failures"
    __table_args__ = (
        Index(
            "ix_subsync_engine_failures_path_engine",
            "subtitle_path",
            "engine",
            unique=True,
        ),
    )

    id = mapped_column(Integer, primary_key=True)
    subtitle_path = mapped_column(Text, nullable=False)
    engine = mapped_column(Text, nullable=False)
    consecutive_failures = mapped_column(Integer, nullable=False, default=0)
    is_skipped = mapped_column(Integer, nullable=False, default=0)
    last_error = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableSubtitleTrash(Base):
    """Archived subtitle sidecar moved into Trash on delete or upgrade replacement.

    Allows restoring a deleted or superseded sidecar back to its authorized
    library path until it expires or is manually purged.
    """

    __tablename__ = "table_subtitle_trash"
    __table_args__ = (
        Index(
            "ix_subtitle_trash_active_expires",
            "purged_at",
            "restored_at",
            "expires_at",
        ),
        Index(
            "ix_subtitle_trash_owner",
            "media_type",
            "deleted_at",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    trash_filename = mapped_column(Text, nullable=False, unique=True)
    original_path = mapped_column(Text, nullable=False)
    media_path = mapped_column(Text, nullable=False)
    media_type = mapped_column(Text, nullable=False)
    arr_instance_id = mapped_column(Integer, nullable=True)
    sonarr_series_id = mapped_column(Integer, nullable=True)
    sonarr_episode_id = mapped_column(Integer, nullable=True)
    radarr_id = mapped_column(Integer, nullable=True)
    sports_event_id = mapped_column(Integer, nullable=True)
    source_item_id = mapped_column(Integer, nullable=True)
    language = mapped_column(Text, nullable=False)
    forced = mapped_column(Boolean, nullable=False, default=False)
    hi = mapped_column(Boolean, nullable=False, default=False)
    action_type = mapped_column(Text, nullable=False)
    size_bytes = mapped_column(Integer, nullable=False)
    sha256 = mapped_column(Text, nullable=False)
    deleted_at = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    expires_at = mapped_column(DateTime, nullable=False)
    restored_at = mapped_column(DateTime, nullable=True)
    purged_at = mapped_column(DateTime, nullable=True)


class TableReleaseTypeMismatch(Base):
    """One recorded release-type mismatch: the item's own release type had no
    acceptable subtitle while another release type did.

    The row exists so a repeated scheduled pass does not re-notify, and so the
    wanted view can flag the item. ``media_id`` is the LOCAL id (#156) and
    ``arr_instance_id`` the owning instance, because upstream ids are not
    unique across instances. ``video_release_type`` is part of the identity: if
    the user re-grabs the item as another release type, that is a new situation
    and may be reported once more.
    """

    __tablename__ = "release_type_mismatches"
    __table_args__ = (
        Index(
            "ix_release_type_mismatches_item",
            "media_type",
            "media_id",
            "arr_instance_id",
            "language",
            "video_release_type",
            unique=True,
        ),
    )

    id = mapped_column(Integer, primary_key=True)
    media_type = mapped_column(Text, nullable=False)
    media_id = mapped_column(Integer, nullable=False)
    arr_instance_id = mapped_column(Integer)
    language = mapped_column(Text, nullable=False)
    video_release_type = mapped_column(Text, nullable=False)
    subtitle_release_type = mapped_column(Text, nullable=False)
    provider = mapped_column(Text)
    release_info = mapped_column(Text)
    score = mapped_column(Integer)
    detected_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableEmbeddedTrackHidden(Base):
    """An embedded subtitle track the user hid on one media row.

    The indexers skip a hidden track, so it is neither listed nor counted as
    satisfying its language, and that language becomes wanted again. The media
    file itself is never touched.

    ``media_id`` is the LOCAL id of a movie, episode or sports event row, and
    ``arr_instance_id`` its owner, stored as 0 when the row has none so the
    unique index covers every row (NULL never equals NULL). ``language`` is
    the key the indexer stores for the track (``en``, ``en:hi``,
    ``en:forced``, ``en:hi:forced``). ``codec`` records what the track was
    when it was hidden, for display only.
    """

    __tablename__ = "table_embedded_track_hidden"
    __table_args__ = (
        Index(
            "ux_embedded_track_hidden_item",
            "media_type",
            "media_id",
            "arr_instance_id",
            "language",
            "stream_index",
            unique=True,
        ),
        CheckConstraint(
            "media_type IN ('movie', 'episode', 'sports', 'source')",
            name="ck_embedded_track_hidden_media_type",
        ),
        CheckConstraint(
            "stream_index >= -1",
            name="ck_embedded_track_hidden_stream_index",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_type = mapped_column(Text, nullable=False)
    media_id = mapped_column(Integer, nullable=False)
    arr_instance_id = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    language = mapped_column(Text, nullable=False)
    stream_index = mapped_column(
        Integer, nullable=False, default=-1, server_default="-1"
    )
    codec = mapped_column(Text)
    hidden_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableSubtitleInventory(Base):
    """Normalized projection of every live subtitle across Episodes, Movies,
    Sports, and Media Sources for fast SQL filtering, facets, and bulk actions
    without disk I/O."""

    __tablename__ = "table_subtitle_inventory"
    __table_args__ = (
        Index(
            "ux_subtitle_inventory_key",
            "media_type",
            "media_id",
            "owner_scope_key",
            "subtitles_path",
            unique=True,
        ),
        Index(
            "ix_subtitle_inventory_domain_owner",
            "media_type",
            "owner_scope_key",
        ),
        Index("ix_subtitle_inventory_language", "language"),
        Index("ix_subtitle_inventory_provider", "provider"),
        Index("ix_subtitle_inventory_origin", "origin"),
        Index("ix_subtitle_inventory_format", "format"),
        Index("ix_subtitle_inventory_embedded", "is_embedded"),
        Index("ix_subtitle_inventory_downloaded_at", "downloaded_at"),
        CheckConstraint(
            "media_type IN ('episode', 'movie', 'sports', 'source')",
            name="ck_subtitle_inventory_media_type",
        ),
        {"sqlite_autoincrement": True},
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_type = mapped_column(Text, nullable=False)
    media_id = mapped_column(Integer, nullable=False)
    upstream_id = mapped_column(Integer, nullable=True)
    series_id = mapped_column(Integer, nullable=True)
    arr_instance_id = mapped_column(Integer, nullable=True)
    source_id = mapped_column(Integer, nullable=True)
    owner_scope_key = mapped_column(Text, nullable=False)
    media_title = mapped_column(Text, nullable=False)
    secondary_title = mapped_column(Text, nullable=True)
    video_path = mapped_column(Text, nullable=True)
    subtitles_path = mapped_column(Text, nullable=False)
    filename = mapped_column(Text, nullable=False)
    language = mapped_column(Text, nullable=False)
    language_raw = mapped_column(Text, nullable=False)
    hi = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    forced = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_embedded = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    format = mapped_column(Text, nullable=True)
    file_size = mapped_column(BigInteger, nullable=True)
    provider = mapped_column(Text, nullable=True)
    subs_id = mapped_column(Text, nullable=True)
    history_action = mapped_column(Integer, nullable=True)
    origin = mapped_column(Text, nullable=False)
    score = mapped_column(Integer, nullable=True)
    score_out_of = mapped_column(Integer, nullable=True)
    downloaded_at = mapped_column(DateTime, nullable=True)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableSubtitleTrust(Base):
    """Durable user trust markers preserved across subtitle inventory rebuilds."""

    __tablename__ = "table_subtitle_trust"
    __table_args__ = (
        Index(
            "ux_subtitle_trust_key",
            "media_type",
            "media_id",
            "owner_scope_key",
            "subtitles_path",
            unique=True,
        ),
        CheckConstraint(
            "media_type IN ('episode', 'movie', 'sports', 'source')",
            name="ck_subtitle_trust_media_type",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_type = mapped_column(Text, nullable=False)
    media_id = mapped_column(Integer, nullable=False)
    owner_scope_key = mapped_column(Text, nullable=False)
    subtitles_path = mapped_column(Text, nullable=False)
    note = mapped_column(Text, nullable=True)
    trusted_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableSubtitleScanCache(Base):
    """Durable heuristic and AI sample MT scan cache preserved across inventory rebuilds."""

    __tablename__ = "table_subtitle_scan_cache"
    __table_args__ = (
        Index(
            "ux_subtitle_scan_cache_key",
            "media_type",
            "media_id",
            "owner_scope_key",
            "subtitles_path",
            "tier",
            unique=True,
        ),
        Index("ix_subtitle_scan_cache_verdict", "verdict"),
        CheckConstraint(
            "media_type IN ('episode', 'movie', 'sports', 'source')",
            name="ck_subtitle_scan_cache_media_type",
        ),
        CheckConstraint(
            "tier IN ('heuristic', 'ai_sample')",
            name="ck_subtitle_scan_cache_tier",
        ),
        CheckConstraint(
            "verdict IN ('clean', 'flagged', 'suspected', 'error')",
            name="ck_subtitle_scan_cache_verdict",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_type = mapped_column(Text, nullable=False)
    media_id = mapped_column(Integer, nullable=False)
    owner_scope_key = mapped_column(Text, nullable=False)
    subtitles_path = mapped_column(Text, nullable=False)
    file_mtime_ns = mapped_column(BigInteger, nullable=True)
    file_size = mapped_column(BigInteger, nullable=True)
    tier = mapped_column(Text, nullable=False)
    verdict = mapped_column(Text, nullable=False)
    confidence = mapped_column(Float, nullable=True)
    signals_json = mapped_column(Text, nullable=True)
    sample_lines_json = mapped_column(Text, nullable=True)
    engine_label = mapped_column(Text, nullable=True)
    scanned_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableProvisionalSubtitles(Base):
    """A provisional AI-translated sidecar awaiting upgrade to a human subtitle.

    ``media_id`` is the LOCAL id of a movie, episode, sports event, or media
    source item, and ``arr_instance_id`` stores 0 when NULL so the unique index
    behaves identically on SQLite and PostgreSQL.
    """

    __tablename__ = "table_provisional_subtitles"
    __table_args__ = (
        Index(
            "ux_provisional_subtitles_item",
            "media_type",
            "media_id",
            "arr_instance_id",
            "language",
            unique=True,
        ),
        Index(
            "ix_provisional_subtitles_active",
            "pinned_at",
            "expires_at",
        ),
        CheckConstraint(
            "media_type IN ('episode', 'movie', 'sports', 'source')",
            name="ck_provisional_subtitles_media_type",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_type = mapped_column(Text, nullable=False)
    media_id = mapped_column(Integer, nullable=False)
    arr_instance_id = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    language = mapped_column(Text, nullable=False)
    subtitle_path = mapped_column(Text, nullable=False)
    source_provider = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    expires_at = mapped_column(DateTime, nullable=False)
    pinned_at = mapped_column(DateTime)


class TableProviderCredentialPools(Base):
    """Encrypted multi-account credential pool entries and learned quota telemetry."""

    __tablename__ = "table_provider_credential_pools"
    __table_args__ = (
        Index(
            "ux_provider_credential_pools_provider_label",
            "provider_id",
            "label",
            unique=True,
        ),
        Index(
            "ix_provider_credential_pools_provider_id",
            "provider_id",
        ),
        CheckConstraint(
            "state IN ('active', 'throttled', 'exhausted', 'auth_failed')",
            name="ck_provider_credential_pools_state",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id = mapped_column(Text, nullable=False)
    label = mapped_column(Text, nullable=False)
    enabled = mapped_column(Boolean, nullable=False, default=True)
    priority = mapped_column(Integer, nullable=False, default=0)
    encrypted_secrets_json = mapped_column(Text, nullable=False, default="{}")
    non_secret_overrides_json = mapped_column(Text)
    state = mapped_column(Text, nullable=False, default="active")
    cooldown_until = mapped_column(DateTime)
    daily_limit_observed = mapped_column(Integer)
    daily_used = mapped_column(Integer, nullable=False, default=0)
    daily_reset_at = mapped_column(DateTime)
    rate_limit_remaining = mapped_column(Integer)
    rate_limit_reset_at = mapped_column(DateTime)
    last_used_at = mapped_column(DateTime)
    last_error_code = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableSettingsLanguages(Base):
    __tablename__ = "table_settings_languages"

    code3 = mapped_column(Text, primary_key=True)
    code2 = mapped_column(Text)
    code3b = mapped_column(Text)
    enabled = mapped_column(Integer)
    name = mapped_column(Text, nullable=False)


class TableSettingsNotifier(Base):
    __tablename__ = "table_settings_notifier"

    name = mapped_column(Text, primary_key=True)
    enabled = mapped_column(Integer)
    url = mapped_column(Text)


class TableShows(Base):
    __tablename__ = "table_shows"
    # Phase 8 ORM PK flip (#156): local ``id`` is the canonical PK (matches the
    # physical schema the cutover migration produced); the upstream
    # sonarrSeriesId and path are unique only within an instance.
    # Index names match the Phase 1e cutover migration exactly (fresh==upgraded).
    __table_args__ = (
        Index("ux_table_shows_instance_path", "arr_instance_id", "path", unique=True),
        Index(
            "ux_table_shows_instance_upstream_id",
            "arr_instance_id",
            "sonarrSeriesId",
            unique=True,
        ),
        Index("ix_shows_imdb_id", "imdbId"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(Integer)
    tvdbId = mapped_column(Integer)
    tmdbId = mapped_column(Integer)
    alternativeTitles = mapped_column(Text)
    audio_language = mapped_column(Text)
    created_at_timestamp = mapped_column(DateTime)
    ended = mapped_column(Text)
    fanart = mapped_column(Text)
    imdbId = mapped_column(Text)
    lastAired = mapped_column(Text)
    monitored = mapped_column(Text)
    originalLanguage = mapped_column(Text)
    overview = mapped_column(Text)
    path = mapped_column(Text, nullable=False)
    poster = mapped_column(Text)
    profileId = mapped_column(
        Integer,
        ForeignKey("table_languages_profiles.profileId", ondelete="SET NULL"),
        index=True,
    )
    seriesType = mapped_column(Text)
    sonarrSeriesId = mapped_column(Integer)
    sortTitle = mapped_column(Text)
    tags = mapped_column(Text)
    title = mapped_column(Text, nullable=False)
    updated_at_timestamp = mapped_column(DateTime)
    whisper_fallback = mapped_column(Boolean, nullable=True)
    year = mapped_column(Text)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableShowsRootfolder(Base):
    __tablename__ = "table_shows_rootfolder"
    # Phase 8 ORM PK flip (#156): local_rootfolder_id is the canonical PK; the
    # upstream rootfolder id is unique only within an instance.
    __table_args__ = (
        Index(
            "ux_shows_rootfolder_instance_upstream",
            "arr_instance_id",
            "upstream_rootfolder_id",
            unique=True,
        ),
    )

    arr_instance_id = mapped_column(Integer)
    upstream_rootfolder_id = mapped_column(Integer)
    local_rootfolder_id = mapped_column(Integer, primary_key=True, autoincrement=True)
    accessible = mapped_column(Integer)
    error = mapped_column(Text)
    id = mapped_column(Integer)
    path = mapped_column(Text)


class TableSportsLeagues(Base):
    __tablename__ = "table_sports_leagues"
    __table_args__ = (
        Index(
            "ux_sports_leagues_owner_upstream",
            "arr_instance_id",
            "sportarrLeagueId",
            unique=True,
        ),
        UniqueConstraint("id", "arr_instance_id", name="uq_sports_leagues_id_owner"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(
        Integer, ForeignKey("arr_instances.id", ondelete="CASCADE"), nullable=False
    )
    sportarrLeagueId = mapped_column(Integer, nullable=False)
    externalId = mapped_column(Text)
    path = mapped_column(Text)
    title = mapped_column(Text, nullable=False)
    sortTitle = mapped_column(Text)
    overview = mapped_column(Text)
    poster = mapped_column(Text)
    fanart = mapped_column(Text)
    sport = mapped_column(Text)
    monitored = mapped_column(Text)
    tags = mapped_column(Text)
    audio_language = mapped_column(Text)
    profileId = mapped_column(
        Integer,
        ForeignKey("table_languages_profiles.profileId", ondelete="SET NULL"),
        index=True,
    )
    created_at_timestamp = mapped_column(DateTime)
    updated_at_timestamp = mapped_column(DateTime)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableSportsEvents(Base):
    __tablename__ = "table_sports_events"
    __table_args__ = (
        Index(
            "ux_sports_events_owner_event_part",
            "arr_instance_id",
            "sportarrEventId",
            "partNumber",
            unique=True,
        ),
        Index("ux_sports_events_owner_file", "arr_instance_id", "file_id", unique=True),
        Index("ix_sports_events_league_owner", "league_id", "arr_instance_id"),
        UniqueConstraint("id", "arr_instance_id", name="uq_sports_events_id_owner"),
        UniqueConstraint(
            "id",
            "league_id",
            "arr_instance_id",
            name="uq_sports_events_id_league_owner",
        ),
        ForeignKeyConstraint(
            ["league_id", "arr_instance_id"],
            ["table_sports_leagues.id", "table_sports_leagues.arr_instance_id"],
            ondelete="CASCADE",
            name="fk_sports_events_league_owner",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(
        Integer, ForeignKey("arr_instances.id", ondelete="CASCADE"), nullable=False
    )
    league_id = mapped_column(Integer, nullable=False)
    sportarrEventId = mapped_column(Integer, nullable=False)
    file_id = mapped_column(Integer, nullable=False)
    sportarrLeagueId = mapped_column(Integer)
    externalId = mapped_column(Text)
    season = mapped_column(Integer)
    episode = mapped_column(Integer)
    partNumber = mapped_column(Integer, nullable=False, server_default="0")
    partName = mapped_column(Text)
    eventDate = mapped_column(Text)
    broadcastDate = mapped_column(Text)
    path = mapped_column(Text, nullable=False)
    title = mapped_column(Text, nullable=False)
    sceneName = mapped_column(Text)
    audio_codec = mapped_column(Text)
    video_codec = mapped_column(Text)
    format = mapped_column(Text)
    resolution = mapped_column(Text)
    audio_language = mapped_column(Text)
    monitored = mapped_column(Text)
    subtitles = mapped_column(Text)
    missing_subtitles = mapped_column(Text)
    failedAttempts = mapped_column(Text)
    file_size = mapped_column(BigInteger)
    ffprobe_cache = mapped_column(LargeBinary)
    created_at_timestamp = mapped_column(DateTime)
    updated_at_timestamp = mapped_column(DateTime)
    whisper_fallback = mapped_column(Boolean, nullable=True)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableSportsFileIndex(Base):
    __tablename__ = "table_sports_file_index"
    __table_args__ = (
        ForeignKeyConstraint(
            ["event_id", "arr_instance_id"],
            ["table_sports_events.id", "table_sports_events.arr_instance_id"],
            ondelete="CASCADE",
            name="fk_sports_file_index_event_owner",
        ),
        Index("ix_sports_file_index_hash", "moviehash"),
        Index("ix_sports_file_index_original_name", "original_name"),
        Index("ix_sports_file_index_mapped_name", "mapped_name"),
        Index("ix_sports_file_index_release_name", "release_name"),
    )
    event_id = mapped_column(Integer, primary_key=True)
    arr_instance_id = mapped_column(Integer, nullable=False)
    file_id = mapped_column(Integer, nullable=False)
    original_path = mapped_column(Text, nullable=False)
    scene_name = mapped_column(Text)
    connection = mapped_column(Text, nullable=False)
    original_name = mapped_column(Text, nullable=False)
    mapped_name = mapped_column(Text, nullable=False)
    release_name = mapped_column(Text, nullable=False)
    physical_path = mapped_column(Text, nullable=False)
    stamp = mapped_column(Text)
    moviehash = mapped_column(Text)


class TableHistorySports(Base):
    __tablename__ = "table_history_sports"
    __table_args__ = (
        Index("ix_table_history_sports_owner_event", "arr_instance_id", "event_id"),
        ForeignKeyConstraint(
            ["event_id", "league_id", "arr_instance_id"],
            [
                "table_sports_events.id",
                "table_sports_events.league_id",
                "table_sports_events.arr_instance_id",
            ],
            ondelete="CASCADE",
            onupdate="CASCADE",
            name="fk_table_history_sports_event_league_owner",
        ),
        UniqueConstraint("id", "arr_instance_id", name="uq_history_sports_id_owner"),
        ForeignKeyConstraint(
            ["upgradedFromId", "arr_instance_id"],
            ["table_history_sports.id", "table_history_sports.arr_instance_id"],
            name="fk_history_sports_upgrade_owner",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(
        Integer, ForeignKey("arr_instances.id", ondelete="CASCADE"), nullable=False
    )
    league_id = mapped_column(Integer, nullable=False)
    event_id = mapped_column(Integer, nullable=False)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    ai_translated = mapped_column(Boolean, nullable=True)
    machine_translated = mapped_column(Boolean, nullable=True)
    subs_id = mapped_column(Text)
    timestamp = mapped_column(DateTime, default=datetime.now)
    action = mapped_column(Integer)
    description = mapped_column(Text)
    score = mapped_column(Integer)
    score_out_of = mapped_column(Integer)
    subtitles_path = mapped_column(Text)
    video_path = mapped_column(Text)
    matched = mapped_column(Text)
    not_matched = mapped_column(Text)
    artifact = mapped_column(Text)
    upgradedFromId = mapped_column(Integer)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableBlacklistSports(Base):
    __tablename__ = "table_blacklist_sports"
    __table_args__ = (
        Index("ix_table_blacklist_sports_owner_event", "arr_instance_id", "event_id"),
        ForeignKeyConstraint(
            ["event_id", "league_id", "arr_instance_id"],
            [
                "table_sports_events.id",
                "table_sports_events.league_id",
                "table_sports_events.arr_instance_id",
            ],
            ondelete="CASCADE",
            onupdate="CASCADE",
            name="fk_table_blacklist_sports_event_league_owner",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(
        Integer, ForeignKey("arr_instances.id", ondelete="CASCADE"), nullable=False
    )
    league_id = mapped_column(Integer, nullable=False)
    event_id = mapped_column(Integer, nullable=False)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    subs_id = mapped_column(Text)
    timestamp = mapped_column(DateTime, default=datetime.now)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableSportsLeaguesRootfolder(Base):
    __tablename__ = "table_sports_leagues_rootfolder"
    __table_args__ = (
        Index(
            "ux_sports_rootfolder_owner_upstream",
            "arr_instance_id",
            "rootfolder_id",
            unique=True,
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    arr_instance_id = mapped_column(
        Integer, ForeignKey("arr_instances.id", ondelete="CASCADE"), nullable=False
    )
    rootfolder_id = mapped_column(Integer, nullable=False)
    path = mapped_column(Text, nullable=False)
    accessible = mapped_column(Integer)
    error = mapped_column(Text)

    def to_dict(self):
        return {
            column.name: getattr(self, column.name) for column in self.__table__.columns
        }


class TableMediaSources(Base):
    """A configured origin of library items that is not an arr: a set of local folders, or one Jellyfin or
    Emby server. Its libraries say what it supplies; its items live in ``table_source_items``."""

    __tablename__ = "media_sources"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('folder', 'jellyfin', 'emby')", name="ck_media_sources_kind"
        ),
        CheckConstraint("enabled IN (0, 1)", name="ck_media_sources_enabled"),
        CheckConstraint(
            "(kind = 'folder' AND media_server_instance_id IS NULL) "
            "OR (kind IN ('jellyfin', 'emby') AND media_server_instance_id IS NOT NULL)",
            name="ck_media_sources_server",
        ),
        Index("ux_media_sources_name", "name", unique=True),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind = mapped_column(Text, nullable=False)
    name = mapped_column(Text, nullable=False)
    enabled = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # The connection a server source reuses (its URL and key, never its path mappings). Text, like
    # media_server_instances.id, which is a UUID string.
    media_server_instance_id = mapped_column(
        Text, ForeignKey("media_server_instances.id", ondelete="CASCADE")
    )
    scan_frequency_hours = mapped_column(
        Integer, nullable=False, default=12, server_default="12"
    )
    last_scan_started_at = mapped_column(DateTime)
    last_scan_finished_at = mapped_column(DateTime)
    last_scan_status = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableMediaSourceLibraries(Base):
    """One folder (folder kind) or one server library (server kinds) of a source, of a single content kind."""

    __tablename__ = "media_source_libraries"
    __table_args__ = (
        CheckConstraint(
            "content_kind IN ('movie', 'series', 'sports')",
            name="ck_media_source_libraries_content_kind",
        ),
        CheckConstraint("enabled IN (0, 1)", name="ck_media_source_libraries_enabled"),
        Index("ux_media_source_libraries_locator", "source_id", "locator", unique=True),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id = mapped_column(
        Integer, ForeignKey("media_sources.id", ondelete="CASCADE"), nullable=False
    )
    content_kind = mapped_column(Text, nullable=False)
    # Folder kind: the Bazarr-visible absolute path. Server kinds: the server's library id.
    locator = mapped_column(Text, nullable=False)
    name = mapped_column(Text)
    profile_id = mapped_column(
        Integer,
        ForeignKey("table_languages_profiles.profileId", ondelete="SET NULL"),
        index=True,
    )
    enabled = mapped_column(Integer, nullable=False, default=1, server_default="1")
    last_scan_status = mapped_column(Text)
    last_scan_message = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableMediaSourceLibraryRoots(Base):
    """Where a library's files are. A server library can have several locations."""

    __tablename__ = "media_source_library_roots"
    __table_args__ = (
        Index(
            "ux_media_source_library_roots_local",
            "library_id",
            "local_path",
            unique=True,
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    library_id = mapped_column(
        Integer,
        ForeignKey("media_source_libraries.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The location as the server reports it; NULL for a folder library.
    server_path = mapped_column(Text)
    # The same location as Bazarr+ sees it; for a folder library, equal to the library's locator.
    local_path = mapped_column(Text, nullable=False)
    # The root directory's st_dev at the last scan, as an unsigned decimal string.
    last_dev = mapped_column(Text)


class TableSourceGroups(Base):
    """The parent of episodes or events: a show (series library) or a league (sports library)."""

    __tablename__ = "table_source_groups"
    __table_args__ = (
        CheckConstraint("kind IN ('show', 'league')", name="ck_source_groups_kind"),
        CheckConstraint(
            "identity_source IN ('filename', 'tmdb', 'media_server', 'user')",
            name="ck_source_groups_identity_source",
        ),
        CheckConstraint(
            "identity_state IN ('identified', 'parsed', 'ambiguous', 'unmatched')",
            name="ck_source_groups_identity_state",
        ),
        CheckConstraint("monitored IN (0, 1)", name="ck_source_groups_monitored"),
        CheckConstraint(
            "identify_pending IN (0, 1)", name="ck_source_groups_identify_pending"
        ),
        Index("ux_source_groups_key", "library_id", "group_key", unique=True),
        Index("ix_source_groups_source_id", "source_id"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id = mapped_column(
        Integer, ForeignKey("media_sources.id", ondelete="CASCADE"), nullable=False
    )
    library_id = mapped_column(
        Integer,
        ForeignKey("media_source_libraries.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind = mapped_column(Text, nullable=False)
    # The show or league directory path, or the server's series id.
    group_key = mapped_column(Text, nullable=False)
    # st_dev and st_ino of the group directory at the last scan, unsigned decimal strings (folder kind).
    dir_dev = mapped_column(Text)
    dir_ino = mapped_column(Text)
    resolution_note = mapped_column(Text)
    # The server's series item id; NULL for folders and for leagues.
    external_id = mapped_column(Text)
    title = mapped_column(Text, nullable=False)
    sort_title = mapped_column(Text, nullable=False)
    parsed_title = mapped_column(Text)
    original_title = mapped_column(Text)
    alternative_titles = mapped_column(Text)
    year = mapped_column(Text)
    # The show's own ids, never an episode's. tmdb_id is Text like table_movies.tmdbId.
    tvdb_id = mapped_column(Integer)
    tmdb_id = mapped_column(Text)
    imdb_id = mapped_column(Text)
    poster = mapped_column(Text)
    identity_source = mapped_column(Text, nullable=False)
    identity_state = mapped_column(Text, nullable=False)
    identity_candidates = mapped_column(Text)
    profile_id = mapped_column(
        Integer,
        ForeignKey("table_languages_profiles.profileId", ondelete="SET NULL"),
        index=True,
    )
    monitored = mapped_column(Integer, nullable=False, default=1, server_default="1")
    whisper_fallback = mapped_column(Boolean, nullable=True)
    identify_pending = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableSourceItems(Base):
    """One video file a source supplies: a movie, an episode or a sports event."""

    __tablename__ = "table_source_items"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('movie', 'episode', 'sports_event')", name="ck_source_items_kind"
        ),
        CheckConstraint(
            "(kind = 'movie' AND group_id IS NULL) "
            "OR (kind IN ('episode', 'sports_event') AND group_id IS NOT NULL)",
            name="ck_source_items_parent",
        ),
        CheckConstraint(
            "identity_source IN ('filename', 'tmdb', 'media_server', 'user')",
            name="ck_source_items_identity_source",
        ),
        CheckConstraint(
            "identity_state IN ('identified', 'parsed', 'ambiguous', 'unmatched')",
            name="ck_source_items_identity_state",
        ),
        CheckConstraint("monitored IN (0, 1)", name="ck_source_items_monitored"),
        CheckConstraint("arr_shadow IN (0, 1)", name="ck_source_items_arr_shadow"),
        CheckConstraint(
            "server_missing IN (0, 1)", name="ck_source_items_server_missing"
        ),
        CheckConstraint(
            "identify_pending IN (0, 1)", name="ck_source_items_identify_pending"
        ),
        CheckConstraint(
            "shadow_arr_table IN ('movie', 'episode', 'sports_event')",
            name="ck_source_items_shadow_arr_table",
        ),
        CheckConstraint(
            "shadow_rung IN ('path', 'inode', 'attributes')",
            name="ck_source_items_shadow_rung",
        ),
        Index("ux_source_items_path", "path", unique=True),
        # Not unique: device numbers of network mounts can change across remounts. The inode leads because a
        # lookup after a device change compares it alone.
        Index("ix_source_items_file_identity", "file_ino", "file_dev"),
        Index("ix_source_items_source_id", "source_id"),
        Index("ix_source_items_library_id", "library_id"),
        Index("ix_source_items_group_id", "group_id"),
        Index("ix_source_items_kind", "kind"),
        Index("ix_source_items_file_size", "file_size"),
        # Same shape as ix_table_movies_wanted: the wanted job walks it.
        Index(
            "ix_source_items_wanted",
            "id",
            sqlite_where=text(
                "missing_subtitles IS NOT NULL AND missing_subtitles != '[]'"
            ),
            postgresql_where=text(
                "missing_subtitles IS NOT NULL AND missing_subtitles != '[]'"
            ),
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id = mapped_column(
        Integer, ForeignKey("media_sources.id", ondelete="CASCADE"), nullable=False
    )
    library_id = mapped_column(
        Integer,
        ForeignKey("media_source_libraries.id", ondelete="CASCADE"),
        nullable=False,
    )
    group_id = mapped_column(
        Integer, ForeignKey("table_source_groups.id", ondelete="CASCADE")
    )
    kind = mapped_column(Text, nullable=False)
    # Bazarr-visible, as found. A floor: one item per physical file is decided by the same-file rules.
    path = mapped_column(Text, nullable=False)
    # st_dev and st_ino as unsigned decimal strings. Both are unsigned 64-bit, and a filesystem that hashes
    # inodes returns values above 2**63 - 1, which a signed integer column would refuse. They are only
    # compared for equality, so text is exact on both dialects.
    file_dev = mapped_column(Text)
    file_ino = mapped_column(Text)
    last_seen_at = mapped_column(DateTime)
    missing_scans = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    server_missing = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    title = mapped_column(Text, nullable=False)
    sort_title = mapped_column(Text, nullable=False)
    parsed_title = mapped_column(Text)
    original_title = mapped_column(Text)
    alternative_titles = mapped_column(Text)
    # For a sports event, the season year, or the provider year when the event has no date.
    year = mapped_column(Text)
    episode_title = mapped_column(Text)
    # Episode: season and episode number. Sports: season and round.
    season = mapped_column(Integer)
    episode = mapped_column(Integer)
    part_number = mapped_column(Integer, nullable=False, default=0, server_default="0")
    part_name = mapped_column(Text)
    # Sports only, ISO YYYY-MM-DD.
    event_date = mapped_column(Text)
    # The item's own ids: a movie's, or an episode's episode-level ids. Show ids live on the group.
    imdb_id = mapped_column(Text)
    tmdb_id = mapped_column(Text)
    tvdb_id = mapped_column(Integer)
    poster = mapped_column(Text)
    # The server item id (server kinds); NULL for folders.
    external_id = mapped_column(Text)
    identity_source = mapped_column(Text, nullable=False)
    identity_state = mapped_column(Text, nullable=False)
    identity_candidates = mapped_column(Text)
    scene_name = mapped_column(Text)
    file_size = mapped_column(BigInteger)
    file_mtime_ns = mapped_column(BigInteger)
    ffprobe_cache = mapped_column(LargeBinary)
    audio_language = mapped_column(Text)
    audio_codec = mapped_column(Text)
    video_codec = mapped_column(Text)
    resolution = mapped_column(Text)
    format = mapped_column(Text)
    subtitles = mapped_column(Text)
    missing_subtitles = mapped_column(Text)
    failed_attempts = mapped_column(Text)
    profile_id = mapped_column(
        Integer,
        ForeignKey("table_languages_profiles.profileId", ondelete="SET NULL"),
        index=True,
    )
    monitored = mapped_column(Integer, nullable=False, default=1, server_default="1")
    whisper_fallback = mapped_column(Boolean, nullable=True)
    # An arr row of an enabled owner holds the same file; the arr side manages it.
    arr_shadow = mapped_column(Integer, nullable=False, default=0, server_default="0")
    shadow_instance_id = mapped_column(
        Integer, ForeignKey("arr_instances.id", ondelete="SET NULL")
    )
    shadow_owner = mapped_column(Text)
    # The arr row that set the shadow. No foreign key: it points into one of three tables.
    shadow_arr_table = mapped_column(Text)
    shadow_arr_row_id = mapped_column(Integer)
    # What that row held when it matched: its mapped path and its arr file id.
    shadow_arr_path = mapped_column(Text)
    shadow_arr_file_id = mapped_column(Integer)
    shadow_rung = mapped_column(Text)
    identify_pending = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    indexed_at = mapped_column(DateTime)


class TableSourceHistory(Base):
    """The history of a source item. The snapshots keep the row meaningful after its item or its source is
    gone, which sets the two links to NULL."""

    __tablename__ = "table_source_history"
    __table_args__ = (
        CheckConstraint(
            "item_kind IN ('movie', 'episode', 'sports_event')",
            name="ck_table_source_history_item_kind",
        ),
        CheckConstraint(
            "ai_translated IN (0, 1)", name="ck_table_source_history_ai_translated"
        ),
        CheckConstraint(
            "machine_translated IN (0, 1)",
            name="ck_table_source_history_machine_translated",
        ),
        Index(
            "ix_table_source_history_video_path_language_timestamp",
            "video_path",
            "language",
            "timestamp",
        ),
        Index("ix_table_source_history_timestamp", "timestamp"),
        Index(
            "ix_table_source_history_events",
            "timestamp",
            sqlite_where=text("action != 7"),
            postgresql_where=text("action != 7"),
        ),
        Index("ix_table_source_history_upgraded_from_id", "upgradedFromId"),
        Index("ix_table_source_history_item_id", "item_id"),
        Index("ix_table_source_history_kind_timestamp", "item_kind", "timestamp"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id = mapped_column(
        Integer, ForeignKey("table_source_items.id", ondelete="SET NULL")
    )
    source_id = mapped_column(
        Integer, ForeignKey("media_sources.id", ondelete="SET NULL")
    )
    item_kind = mapped_column(Text, nullable=False)
    item_title = mapped_column(Text)
    group_title = mapped_column(Text)
    source_name = mapped_column(Text)
    action = mapped_column(Integer, nullable=False)
    description = mapped_column(Text, nullable=False)
    language = mapped_column(Text)
    provider = mapped_column(Text)
    ai_translated = mapped_column(Integer)
    machine_translated = mapped_column(Integer)
    score = mapped_column(Integer)
    score_out_of = mapped_column(Integer)
    subs_id = mapped_column(Text)
    subtitles_path = mapped_column(Text)
    published_file_version = mapped_column(JSON(none_as_null=True))
    timestamp = mapped_column(DateTime, nullable=False, default=datetime.now)
    video_path = mapped_column(Text)
    matched = mapped_column(Text)
    not_matched = mapped_column(Text)
    upgradedFromId = mapped_column(Integer, ForeignKey("table_source_history.id"))


class TableSourceBlacklist(Base):
    """A subtitle release excluded for a source item. SET NULL for the same reason as the history: the source
    pool loads every pair of its kind, so a moved file keeps its exclusions."""

    __tablename__ = "table_source_blacklist"
    __table_args__ = (
        CheckConstraint(
            "item_kind IN ('movie', 'episode', 'sports_event')",
            name="ck_table_source_blacklist_item_kind",
        ),
        Index("ix_table_source_blacklist_item_id", "item_id"),
        Index("ix_table_source_blacklist_subs_id", "subs_id"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    removal_key = mapped_column(Text, nullable=False, default=lambda: uuid.uuid4().hex)
    item_id = mapped_column(
        Integer, ForeignKey("table_source_items.id", ondelete="SET NULL")
    )
    source_id = mapped_column(
        Integer, ForeignKey("media_sources.id", ondelete="SET NULL")
    )
    item_kind = mapped_column(Text, nullable=False)
    video_path = mapped_column(Text)
    item_title = mapped_column(Text)
    group_title = mapped_column(Text)
    source_name = mapped_column(Text)
    provider = mapped_column(Text)
    subs_id = mapped_column(Text)
    language = mapped_column(Text)
    timestamp = mapped_column(DateTime, default=datetime.now)


class TableProviderHubState(Base):
    """The Plugin Hub state as one versioned JSON document.

    A single row (id is always 1). ``revision`` is the compare-and-swap token
    every write checks, ``schema_version`` the shape of ``document``.
    """

    __tablename__ = "provider_hub_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_provider_hub_state_single_row"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=False)
    schema_version = mapped_column(Integer, nullable=False, default=1)
    revision = mapped_column(Integer, nullable=False, default=1)
    document = mapped_column(Text, nullable=False)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableProviderHubRelease(Base):
    """One release of a Plugin Hub plugin: a version of its code with the bundle, environment and manifest it runs from.

    An installation (in the state document) has at most one ``active`` and one ``staged`` release, which the
    partial unique index enforces, and keeps the release it replaced (``retired``) and the last one that did not
    activate (``failed``). ``plugin_id`` names an installation in the state document, which is not a table, so it
    is not a foreign key. Timestamps are the ISO 8601 text the Hub writes everywhere else.
    """

    __tablename__ = "provider_hub_releases"
    __table_args__ = (
        CheckConstraint(
            "state IN ('staged', 'active', 'draining', 'retired', 'failed')",
            name="ck_provider_hub_releases_state",
        ),
        Index("ix_provider_hub_releases_plugin_id", "plugin_id"),
        Index(
            "ux_provider_hub_releases_slot",
            "plugin_id",
            "state",
            unique=True,
            sqlite_where=text("state IN ('staged', 'active')"),
            postgresql_where=text("state IN ('staged', 'active')"),
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    plugin_id = mapped_column(Text, nullable=False)
    version = mapped_column(Text, nullable=False)
    state = mapped_column(Text, nullable=False)
    bundle_path = mapped_column(Text)
    python_path = mapped_column(Text)
    bundle_digest = mapped_column(Text)
    env_key = mapped_column(Text)
    manifest = mapped_column(Text)
    error = mapped_column(Text)
    source_id = mapped_column(Text)
    origin = mapped_column(Text)
    created_at = mapped_column(Text, nullable=False)
    activated_at = mapped_column(Text)
    retired_at = mapped_column(Text)
    ended_seq = mapped_column(Integer)
    fields = mapped_column(Text)


class TableProviderHubReleaseBinding(Base):
    """Which plugin supplies a capability a release needs, recorded with the release."""

    __tablename__ = "provider_hub_release_bindings"

    release_id = mapped_column(
        Integer,
        ForeignKey("provider_hub_releases.id", ondelete="CASCADE"),
        primary_key=True,
    )
    capability = mapped_column(Text, primary_key=True)
    supplier_id = mapped_column(Text, nullable=False)


class TableTranslatorEngineInstance(Base):
    """One configured translator plugin: its settings, an on/off state and a revision.

    ``plugin_id`` names an installation in the Provider Hub state, which is kept in
    the Provider Hub state document rather than a table of its own, so it is not a foreign key. ``revision``
    counts saves of ``settings_json``; it is part of a translation checkpoint key,
    so a changed prompt starts pending jobs afresh. ``plugin_version`` is the
    version of the plugin that declares these settings.
    """

    __tablename__ = "translator_engine_instances"
    __table_args__ = (
        # An engine Bazarr+ serves itself has one instance, however many requests first list it at once. The
        # runtime tables are created by their migration, which declares this same index. The runtime's own check
        # inside its write transaction is the main guard; the index holds across processes.
        Index(
            "ux_translator_engine_instances_legacy",
            "plugin_id",
            unique=True,
            sqlite_where=text("plugin_id IN ('lingarr')"),
            postgresql_where=text("plugin_id IN ('lingarr')"),
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    plugin_id = mapped_column(Text, nullable=False, index=True)
    name = mapped_column(Text, nullable=False, default="", server_default="")
    enabled = mapped_column(Integer, nullable=False, default=1, server_default="1")
    settings_json = mapped_column(
        Text, nullable=False, default="{}", server_default="{}"
    )
    settings_version = mapped_column(Integer)
    plugin_version = mapped_column(Text)
    revision = mapped_column(Integer, nullable=False, default=1, server_default="1")
    awaiting_secrets = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableTranslatorConnection(Base):
    """One back-end connection of an engine instance, tried in ``position`` order.

    ``plugin_id`` is the plugin that declares this connection's settings: the
    engine's own plugin for a built-in back-end type, or the extension that
    serves the type. Prices are per million tokens, and 0 means free.
    """

    __tablename__ = "translator_connections"
    __table_args__ = (
        UniqueConstraint(
            "instance_id", "position", name="ux_translator_connections_position"
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id = mapped_column(
        Integer,
        ForeignKey("translator_engine_instances.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position = mapped_column(Integer, nullable=False)
    plugin_id = mapped_column(Text, nullable=False, default="", server_default="")
    backend_type = mapped_column(Text, nullable=False)
    model = mapped_column(Text, nullable=False, default="", server_default="")
    settings_json = mapped_column(
        Text, nullable=False, default="{}", server_default="{}"
    )
    settings_version = mapped_column(Integer)
    plugin_version = mapped_column(Text)
    # Display prices per million tokens, for a cost estimate a person reads. A float is fine for that.
    # Money that is reserved, summed or compared against a budget must not be computed from these as
    # floats: convert to integer micro-units or Decimal first.
    price_input_per_million = mapped_column(
        Float, nullable=False, default=0, server_default="0"
    )
    price_output_per_million = mapped_column(
        Float, nullable=False, default=0, server_default="0"
    )
    enabled = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # Goes up on every change to the connection, so two saves that read the same state cannot both win.
    revision = mapped_column(Integer, nullable=False, default=1, server_default="1")
    awaiting_secrets = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableTranslatorSecret(Base):
    """An encrypted secret of an engine instance or a connection, bound to the
    destinations it was entered under (``destinations_json``).

    ``owner_id`` points at the instance or the connection by ``owner_kind``, so
    it cannot be a foreign key; the store deletes a row's secrets with it.
    """

    __tablename__ = "translator_secrets"
    __table_args__ = (
        UniqueConstraint(
            "owner_kind", "owner_id", "field", name="ux_translator_secrets_owner_field"
        ),
        CheckConstraint(
            "owner_kind IN ('instance', 'connection')",
            name="ck_translator_secrets_owner_kind",
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_kind = mapped_column(Text, nullable=False)
    owner_id = mapped_column(Integer, nullable=False)
    field = mapped_column(Text, nullable=False)
    encrypted_value = mapped_column(Text, nullable=False)
    destinations_json = mapped_column(
        Text, nullable=False, default="[]", server_default="[]"
    )
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableTranslatorLegacyMigration(Base):
    """Receipts for the legacy settings import and the sidecar drain."""

    __tablename__ = "translator_legacy_migration"

    id = mapped_column(Integer, primary_key=True, autoincrement=False)
    receipt = mapped_column(Text, nullable=False)


class TableTranslatorJob(Base):
    """One translation of a source subtitle into a target, from the request to its end.

    At most one row per ``source_path`` and ``target`` is active (queued, running or
    awaiting a retry); the partial unique index holds that against two requests that
    arrive together. Ended rows stay as the record of what happened.
    ``queue_job_id`` is the in-memory jobs queue's id and means nothing after a restart.
    The engine fields are filled in when the job starts, because the engine is chosen
    at dispatch.
    """

    __tablename__ = "translator_jobs"
    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'running', 'awaiting_retry', 'completed', 'failed', 'cancelled', "
            "'superseded')",
            name="ck_translator_jobs_state",
        ),
        Index(
            "ux_translator_jobs_active",
            "source_path",
            "target",
            unique=True,
            sqlite_where=text("state IN ('queued', 'running', 'awaiting_retry')"),
            postgresql_where=text("state IN ('queued', 'running', 'awaiting_retry')"),
        ),
        Index("ix_translator_jobs_state", "state"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_path = mapped_column(Text, nullable=False)
    target = mapped_column(Text, nullable=False)
    state = mapped_column(
        Text, nullable=False, default="queued", server_default="queued"
    )
    queue_job_id = mapped_column(Integer)
    manual = mapped_column(Integer, nullable=False, default=0, server_default="0")
    pinned_connection_id = mapped_column(Integer)
    engine_instance_id = mapped_column(Integer)
    settings_revision = mapped_column(Integer)
    release_digest = mapped_column(Text)
    source_digest = mapped_column(Text)
    error_class = mapped_column(Text)
    error_message = mapped_column(Text)
    retry_at = mapped_column(DateTime)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    started_at = mapped_column(DateTime)
    finished_at = mapped_column(DateTime)


class TableTranslatorCheckpoint(Base):
    """The batches of one translation that are already done, so a restart resumes after them.

    The key is the source path, a digest of its normalized lines, the target, the engine
    instance, that instance's settings revision and the engine release digest. The
    connection that served a batch is not part of it. ``batches_json`` maps a batch
    index to its translated lines. ``expires_at`` is set only while a failed job waits
    for a retry.
    """

    __tablename__ = "translator_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "source_path",
            "source_digest",
            "target",
            "engine_instance_id",
            "settings_revision",
            "release_digest",
            name="ux_translator_checkpoints_key",
        ),
        Index("ix_translator_checkpoints_source", "source_path", "target"),
        Index("ix_translator_checkpoints_expires_at", "expires_at"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_path = mapped_column(Text, nullable=False)
    source_digest = mapped_column(Text, nullable=False)
    target = mapped_column(Text, nullable=False)
    engine_instance_id = mapped_column(Integer, nullable=False)
    settings_revision = mapped_column(Integer, nullable=False)
    release_digest = mapped_column(Text, nullable=False, default="", server_default="")
    batches_json = mapped_column(
        Text, nullable=False, default="{}", server_default="{}"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    expires_at = mapped_column(DateTime)


class TableTranslationHistory(Base):
    """One row per translation job: what it was for, what it cost and how it ended.

    Money is whole micro-dollars (millionths of a dollar) in every table of the
    ledger, so reserving and settling never add floating-point fractions.

    ``job_id`` is the job's own id, so every attempt of one job writes the same
    row. ``engine_instance_id``, ``declined_by_instance_id`` and
    ``taken_over_by_instance_id`` name engine instances, which can be deleted later,
    so they are plain integers and not foreign keys.
    """

    __tablename__ = "translation_history"
    __table_args__ = (
        UniqueConstraint("job_id", name="ux_translation_history_job_id"),
        Index("ix_translation_history_created_at", "created_at"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id = mapped_column(Text, nullable=False)
    media_type = mapped_column(Text)
    media_id = mapped_column(Integer)
    media_title = mapped_column(Text)
    arr_instance_id = mapped_column(Integer, index=True)
    source_language = mapped_column(Text)
    target_language = mapped_column(Text)
    plugin_id = mapped_column(Text)
    plugin_version = mapped_column(Text)
    engine_instance_id = mapped_column(Integer)
    status = mapped_column(
        Text, nullable=False, default="running", server_default="running", index=True
    )
    input_tokens = mapped_column(Integer, nullable=False, default=0, server_default="0")
    output_tokens = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    cost_micros = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    error_class = mapped_column(Text)
    error_detail = mapped_column(Text)
    failovers = mapped_column(Integer, nullable=False, default=0, server_default="0")
    declined_by_instance_id = mapped_column(Integer)
    declined_reason = mapped_column(Text)
    taken_over_by_instance_id = mapped_column(Integer)
    started_at = mapped_column(DateTime)
    finished_at = mapped_column(DateTime)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableTranslationHistoryConnection(Base):
    """What one connection contributed to one job, including a connection that
    failed over before it produced a batch.

    ``connection_id`` is the connection's id when the job ran. The connection can be
    deleted afterwards, so it is not a foreign key; ``backend_type`` keeps the row
    readable on its own.
    """

    __tablename__ = "translation_history_connections"
    __table_args__ = (
        UniqueConstraint(
            "history_id", "connection_id", name="ux_translation_history_connections_job"
        ),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    history_id = mapped_column(
        Integer,
        ForeignKey("translation_history.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    connection_id = mapped_column(Integer, nullable=False)
    backend_type = mapped_column(Text, nullable=False, default="", server_default="")
    models_json = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    attempts = mapped_column(Integer, nullable=False, default=0, server_default="0")
    batches = mapped_column(Integer, nullable=False, default=0, server_default="0")
    input_tokens = mapped_column(Integer, nullable=False, default=0, server_default="0")
    output_tokens = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    cost_micros = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    failed_over = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error_class = mapped_column(Text)
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


class TableTranslationUsage(Base):
    """One paid call: reserved at its worst-case charge, then settled against what it used.

    A row that is never settled (the process died between the call and its
    settlement) keeps counting at its worst-case charge, so a retry cannot push a
    job or the month past its cap. ``month`` is the month the call was made in.
    ``connection_id`` is empty for an engine that has no connections.
    """

    __tablename__ = "translation_usage"
    __table_args__ = (
        UniqueConstraint("job_id", "call_id", name="ux_translation_usage_call"),
        Index("ix_translation_usage_month", "month"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id = mapped_column(Text, nullable=False, index=True)
    call_id = mapped_column(Text, nullable=False)
    connection_id = mapped_column(Integer)
    backend_type = mapped_column(Text, nullable=False, default="", server_default="")
    model = mapped_column(Text, nullable=False, default="", server_default="")
    month = mapped_column(Text, nullable=False)
    worst_case_micros = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    input_tokens = mapped_column(Integer, nullable=False, default=0, server_default="0")
    output_tokens = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    actual_micros = mapped_column(BigInteger)
    state = mapped_column(
        Text, nullable=False, default="reserved", server_default="reserved"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    settled_at = mapped_column(DateTime)


class TableTranslationBudget(Base):
    """The budget a job holds against a month. ``budget_micros`` empty means no cap applies.

    ``budget_micros`` is the job's whole allowance, what it has already counted included, so
    what it still holds is ``budget_micros`` less its counted usage. ``month`` is the month
    that hold is taken from.
    """

    __tablename__ = "translation_budgets"
    __table_args__ = (
        UniqueConstraint("job_id", name="ux_translation_budgets_job_id"),
        Index("ix_translation_budgets_month_state", "month", "state"),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id = mapped_column(Text, nullable=False)
    month = mapped_column(Text, nullable=False)
    budget_micros = mapped_column(BigInteger)
    state = mapped_column(
        Text, nullable=False, default="active", server_default="active"
    )
    created_at = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at = mapped_column(DateTime, nullable=False, default=datetime.now)


# Tables that only a migration creates: init_db() leaves them out of create_all, and the migration that
# builds them runs on every install, whether or not the translation runtime is switched on, so a boot reaches the same
# tables however it started. The runtime reads and writes them only with its switch on.
MIGRATION_ONLY_TABLES = frozenset(
    {
        TableTranslatorEngineInstance.__tablename__,
        TableTranslatorConnection.__tablename__,
        TableTranslatorSecret.__tablename__,
        TableTranslatorLegacyMigration.__tablename__,
        TableTranslatorJob.__tablename__,
        TableTranslatorCheckpoint.__tablename__,
        TableTranslationHistory.__tablename__,
        TableTranslationHistoryConnection.__tablename__,
        TableTranslationUsage.__tablename__,
        TableTranslationBudget.__tablename__,
    }
)


# Database triggers include direct SQL and bulk native imports in publication checks.
event.listen(Base.metadata, "after_create", metadata_created)


def init_db():
    # Idempotent: bazarr can end up importing `init` under both `bazarr.init`
    # and `init` aliases when tests cross module-namespace boundaries
    # (compat tests sometimes load via the parent-package path; everything
    # else uses the canonical sys.path-rooted path post-encryption-pass).
    # Each fresh import re-runs init.py which calls init_db, but the
    # underlying `database` is a scoped_session shared across instances,
    # so the second begin() raises "A transaction is already begun on
    # this Session". scoped_session proxies don't expose in_transaction
    # so we catch sqlalchemy's own signal directly.
    from sqlalchemy.exc import InvalidRequestError

    try:
        database.begin()
    except InvalidRequestError:
        # Already in a transaction from a previous init_db (likely
        # via a duplicate module import path). Safe to skip; the
        # metadata create_all below is itself idempotent.
        pass

    # Create tables if they don't exist.
    # table_history_sports used to be excluded here, because the sports
    # adoption guard compared its column set for exact equality and the
    # artifact column that create_all builds is added by a later migration, so
    # a created-then-verified history table aborted every fresh install. The
    # guard is a subset test now, so this can create every table like any
    # other and the special case is gone.
    metadata.create_all(
        engine,
        tables=[
            table
            for table in metadata.sorted_tables
            if table.name not in MIGRATION_ONLY_TABLES
        ],
    )

    # Resolve the DB engine/version and current migration revision once, at startup, and
    # stash them in env vars for /system/status to read. The status endpoint used to open a
    # fresh engine.connect() on every request to read the migration revision and never closed
    # it; on Postgres (QueuePool) that leaked a connection per call until the pool was
    # exhausted and requests blocked on pool_timeout (upstream #3361). SQLite was merely
    # wasteful. Computed here so the leak is gone and the values are cheap to serve.
    try:
        database_engine = engine.dialect.name.capitalize()
    except Exception:
        logger.exception("Failed to determine database engine type")
        database_engine = ""

    try:
        database_version = ".".join(
            str(x) for x in (engine.dialect.server_version_info or ())
        )
    except Exception:
        logger.exception("Failed to determine database engine version")
        database_version = ""

    os.environ["BAZARR_DB_ENGINE_VERSION"] = f"{database_engine} {database_version}"

    try:
        with engine.connect() as connection:
            migration_revision = MigrationContext.configure(
                connection
            ).get_current_revision()
    except Exception:
        logger.exception("Failed to determine database migration revision")
        migration_revision = "unknown"
    os.environ["BAZARR_DB_MIGRATION_VERSION"] = migration_revision or "unknown"


def create_db_revision(app):
    logging.info("Creating a new database revision for future migration")
    app.config["SQLALCHEMY_DATABASE_URI"] = url
    db = SQLAlchemy(app, metadata=metadata)
    with app.app_context():
        flask_migrate.Migrate(app, db, render_as_batch=True)
        flask_migrate.migrate(directory=migrations_directory)
        db.engine.dispose()


def migrate_db(app):
    log_sqlite_runtime_version(engine)
    logging.debug("Upgrading database schema")
    app.config["SQLALCHEMY_DATABASE_URI"] = url
    db = SQLAlchemy(app, metadata=metadata)

    insp = inspect(engine)
    alembic_temp_tables_list = [
        x for x in insp.get_table_names() if x.startswith("_alembic_tmp_")
    ]
    for table in alembic_temp_tables_list:
        database.execute(text(f"DROP TABLE IF EXISTS {table}"))

    # A database created by upstream Bazarr carries a revision this fork has no
    # script for, and has had columns the indexer reads dropped out from under
    # it. Alembic cannot start against it at all, so this runs first.
    adopted_from = None
    try:
        with engine.begin() as connection:
            adopted_from = adopt_upstream_database(connection)
    except Exception:
        logging.exception(
            "Upstream database adoption failed; continuing to the normal upgrade"
        )

    if adopted_from is None:
        # Nothing was adopted. If the stamp is still one this codebase does not
        # have, Alembic is about to fail with a single line that says nothing
        # about where such a database comes from, and exit before anything else
        # is logged. Say it plainly first.
        try:
            with engine.connect() as connection:
                pending = stamped_revision(connection)
            if pending and pending not in known_revisions(migrations_directory):
                logging.error(explain_unknown_revision(pending))
        except Exception:
            logging.exception(
                "Could not check the database migration revision before upgrading"
            )

    with app.app_context():
        flask_migrate.Migrate(app, db, render_as_batch=True)
        flask_migrate.upgrade(directory=migrations_directory)
        db.engine.dispose()

    # An adopted database can still be missing a column this fork models and
    # its own migrations never add, because that column predates the point
    # where the two chains diverged. Unconditional rather than gated on this
    # run's adoption: an older build could stamp the shared ancestor and then
    # fail the upgrade, so the next start finds a known revision, adopts
    # nothing, and would otherwise reach head with the column still gone. Both
    # repairs are idempotent and an inspection no-op on a healthy database.
    try:
        with engine.begin() as connection:
            repair_missing_columns_after_upgrade(connection)
    except Exception:
        logging.exception("Post-upgrade column repair failed; continuing startup")

    # Separately, and only once those columns are committed. A migration
    # cannot index a column that is still missing without aborting the whole
    # upgrade, so it skips and the index is made here. It gets its own
    # transaction per index: on PostgreSQL one index that cannot be built
    # would abort the transaction it shared, and the commit that persists
    # the restored columns would fail with it.
    try:
        restore_missing_model_indexes(engine)
    except Exception:
        logging.exception("Post-upgrade index repair failed; continuing startup")

    # add the system table single row if it's not existing
    if not database.execute(select(System)).first():
        database.execute(insert(System).values(configured="0", updated="0"))

    # Native destinations retain one-time scalar import markers independently
    # of destination lifetime. A failed kind remains unavailable to workers.
    from media_servers.backfill import backfill_instances

    backfill_instances(database, settings)

    # Multiple Sonarr/Radarr instances (#156): represent the existing scalar
    # Sonarr/Radarr config as the default arr_instances rows and stamp existing
    # owned rows with their arr_instance_id. Idempotent and non-destructive;
    # guarded so a backfill hiccup never blocks startup.
    try:
        from arr_instances.backfill import backfill_default_instances

        backfill_default_instances(database, settings)
        database.commit()
    except Exception:
        database.rollback()
        logging.exception("Multi-instance default backfill failed; continuing startup")

    # Users and roles identity foundation: seed built-in and starter roles and
    # import the configured admin user on first boot. Fail loud if a login mode
    # is active and the users table is still empty afterwards.
    try:
        from app.auth.backfill import backfill_users

        backfill_users(database, settings)
        database.commit()
    except Exception:
        database.rollback()
        logging.exception("Users and roles backfill failed")
        try:
            has_users = (
                database.execute(select(TableUsers.id).limit(1)).first() is not None
            )
        except Exception:
            has_users = False
        if not has_users and settings.auth.type in ("basic", "form"):
            logging.error(
                "Aborting startup: users table is empty while auth.type=%r is enabled",
                settings.auth.type,
            )
            raise
    else:
        if (
            settings.auth.type in ("basic", "form")
            and database.execute(select(TableUsers.id).limit(1)).first() is None
        ):
            logging.error(
                "Aborting startup: users table is empty while auth.type=%r is enabled",
                settings.auth.type,
            )
            raise RuntimeError("Users table is empty while authentication is enabled")

    # The instance keys live in the database, and only the default Sonarr and
    # Radarr keys are mirrored into the settings, so the log scrubber learns the
    # rest here. A short key is masked only once it is registered.
    from secret_store.scrub import refresh_database_secret_values

    refresh_database_secret_values(database)

    # A library row can name an instance that is gone: deleting an instance
    # keeps its rows, and a one-item write past its owner lookup still lands
    # naming it. Discover counts such a row like one with no owner, so put
    # every one back under the default instance of its kind, or to no owner
    # when the kind has no default. Runs after the backfill above, which would
    # otherwise stamp rows cleared here onto an instance rebuilt from the
    # scalar config of the server just deleted. Idempotent and guarded so a
    # hiccup never blocks startup.
    try:
        from arr_instances.service import reconcile_dangling_library_owners

        reconcile_dangling_library_owners(database)
        database.commit()
    except Exception:
        database.rollback()
        logging.exception("Dangling library owner reconcile failed; continuing startup")

    # Heal installs whose default instance was created directly via the API
    # (onboarding wizard / Connections page) rather than backfilled from the
    # scalar config: their scalar settings.<kind>.* never got populated, so the
    # single-instance compat paths poll the default 127.0.0.1:8989 / :7878 and
    # spam connection-refused errors (#276). Mirror the default instance back
    # into the scalar config. Idempotent (write_config short-circuits when the
    # config is unchanged, e.g. for backfilled installs) and guarded so a hiccup
    # never blocks startup.
    try:
        from arr_instances.service import mirror_scalar_config_from_default

        for _kind in ("sonarr", "radarr"):
            mirror_scalar_config_from_default(database, _kind)
    except Exception:
        logging.exception(
            "Scalar-config reconcile from default instances failed; continuing startup"
        )

    # Sportarr's master toggle is new: before it, the Sports pages were derived
    # from "any enabled Sportarr instance exists". Turn it on once for an
    # install that already had a working Sportarr server, so sports do not
    # silently vanish on upgrade. Guarded so a hiccup never blocks startup.
    try:
        from arr_instances.service import reconcile_sportarr_enable_flag

        reconcile_sportarr_enable_flag(database)
    except Exception:
        logging.exception("Sportarr enable-flag reconcile failed; continuing startup")

    # And heal installs that deleted a language profile before deletion started
    # clearing what pointed at it. A dangling reference makes every save of that
    # instance fail validation with a 400, and it would silently adopt an
    # unrelated profile the moment the editor reuses the id.
    try:
        from arr_instances.resolution import forget_dangling_language_profile_references

        forget_dangling_language_profile_references(database)
    except Exception:
        logging.exception(
            "Language profile reference reconcile failed; continuing startup"
        )

    # Batch migrations can rebuild tables and discard their triggers. Guarded
    # the way every reconcile above it is: sportarr_in_use raises rather than
    # answering False for a database fault, because the caller drops every
    # trigger on a False, and an unguarded raise here would turn a transient
    # fault into a boot that never completes.
    try:
        with engine.begin() as connection:
            install_ownership_revision(connection)
    except Exception:
        logging.exception(
            "Subtitle ownership trigger install failed; continuing startup"
        )

    optimize_sqlite_database(engine)

    # Refresh the cached migration revision now that pending migrations have run. init_db()
    # caches it right after create_all (before this upgrade), so a boot with a pending
    # migration would otherwise leave /system/status reporting the pre-upgrade revision until
    # the next restart. migrate_db() runs before the webserver starts, so this stays current.
    try:
        with engine.connect() as connection:
            os.environ["BAZARR_DB_MIGRATION_VERSION"] = (
                MigrationContext.configure(connection).get_current_revision()
                or "unknown"
            )
    except Exception:
        logger.exception("Failed to refresh database migration revision after upgrade")


def get_exclusion_clause(exclusion_type):
    where_clause = []
    if exclusion_type == "series":
        tagsList = settings.sonarr.excluded_tags
        where_clause.extend(
            or_(TableShows.tags.is_(None), ~(TableShows.tags.contains(f"'{tag}'")))
            for tag in tagsList
        )
    else:
        tagsList = settings.radarr.excluded_tags
        where_clause.extend(
            or_(TableMovies.tags.is_(None), ~(TableMovies.tags.contains(f"'{tag}'")))
            for tag in tagsList
        )

    if exclusion_type == "series":
        monitoredOnly = settings.sonarr.only_monitored
        if monitoredOnly:
            where_clause.append((TableEpisodes.monitored == "True"))
            where_clause.append((TableShows.monitored == "True"))
    else:
        monitoredOnly = settings.radarr.only_monitored
        if monitoredOnly:
            where_clause.append((TableMovies.monitored == "True"))

    if exclusion_type == "series":
        typesList = settings.sonarr.excluded_series_types
        for item in typesList:
            where_clause.append((TableShows.seriesType != item))  # noqa: PERF401

        exclude_season_zero = settings.sonarr.exclude_season_zero
        if exclude_season_zero:
            where_clause.append((TableEpisodes.season != 0))

    return where_clause


def describe_exclusion_reasons(exclusion_type, row):
    """Return human-readable exclusion reasons matching ``get_exclusion_clause``."""
    reasons = []
    raw_tags = getattr(row, "tags", None) or ""
    if exclusion_type == "series":
        reasons.extend(
            f"excluded tag '{tag}'"
            for tag in settings.sonarr.excluded_tags
            if f"'{tag}'" in raw_tags
        )
        if settings.sonarr.only_monitored and (
            str(getattr(row, "monitored", "True")) != "True"
            or str(getattr(row, "series_monitored", "True")) != "True"
        ):
            reasons.append("unmonitored")
        series_type = getattr(row, "seriesType", None)
        if series_type in settings.sonarr.excluded_series_types:
            reasons.append(f"excluded series type '{series_type}'")
        if settings.sonarr.exclude_season_zero and getattr(row, "season", None) == 0:
            reasons.append("excluded season 0")
    else:
        reasons.extend(
            f"excluded tag '{tag}'"
            for tag in settings.radarr.excluded_tags
            if f"'{tag}'" in raw_tags
        )
        if (
            settings.radarr.only_monitored
            and str(getattr(row, "monitored", "True")) != "True"
        ):
            reasons.append("unmonitored")
    return reasons


def _parse_profile_plugin_options(raw):
    from subtitles.language_profiles import split_stored_profile_options

    plugin_opts, _ = split_stored_profile_options(raw)
    return plugin_opts


@region.cache_on_arguments()
def update_profile_id_list():
    from subtitles.language_profiles import split_stored_profile_options

    profiles = []
    for x in database.execute(
        select(
            TableLanguagesProfiles.profileId,
            TableLanguagesProfiles.name,
            TableLanguagesProfiles.cutoff,
            TableLanguagesProfiles.items,
            TableLanguagesProfiles.mustContain,
            TableLanguagesProfiles.mustNotContain,
            TableLanguagesProfiles.originalFormat,
            TableLanguagesProfiles.tag,
            TableLanguagesProfiles.combine,
            TableLanguagesProfiles.plugin_options,
            TableLanguagesProfiles.provisional_ai_upgrade,
        )
    ).all():
        plugin_opts, anime_prefs = split_stored_profile_options(x.plugin_options)
        profiles.append(
            {
                "profileId": x.profileId,
                "name": x.name,
                "cutoff": x.cutoff,
                "items": normalize_profile_items(json.loads(x.items)),
                "mustContain": ast.literal_eval(x.mustContain) if x.mustContain else [],
                "mustNotContain": ast.literal_eval(x.mustNotContain)
                if x.mustNotContain
                else [],
                "originalFormat": x.originalFormat,
                "tag": x.tag,
                "combine": json.loads(x.combine) if x.combine else None,
                "plugin_options": plugin_opts,
                "provisional_ai_upgrade": bool(x.provisional_ai_upgrade),
                "prefer_ass": anime_prefs["prefer_ass"],
                "ignore_signs_only_tracks": anime_prefs["ignore_signs_only_tracks"],
                "avoid_dubtitles": anime_prefs["avoid_dubtitles"],
            }
        )
    return profiles


def get_profiles_list(profile_id=None):
    profile_id_list = update_profile_id_list()
    for profile in profile_id_list:
        normalize_profile_items(profile.get("items"))

    if profile_id and profile_id != "null":
        for profile in profile_id_list:
            if profile["profileId"] == profile_id:
                return profile
    else:
        return profile_id_list


def get_desired_languages(profile_id):
    for profile in update_profile_id_list():
        if profile["profileId"] == profile_id:
            return [x["language"] for x in profile["items"]]


def get_profile_id_name(profile_id):
    for profile in update_profile_id_list():
        if profile["profileId"] == profile_id:
            return profile["name"]


def get_profile_cutoff(profile_id):
    cutoff_language = None
    profile_id_list = update_profile_id_list()

    if profile_id and profile_id != "null":
        cutoff_language = []
        for profile in profile_id_list:
            # Access by key, not positional .values() unpacking: the profile
            # dict can grow new keys (e.g. 'combine') and a fixed-arity unpack
            # would raise ValueError for every profile during indexing.
            profileId = profile["profileId"]
            cutoff = profile["cutoff"]
            items = profile["items"]
            if cutoff:
                if profileId == int(profile_id):
                    for item in items:
                        if item["id"] == cutoff:
                            return [item]
                        elif cutoff == 65535:
                            cutoff_language.append(item)

        if not len(cutoff_language):
            cutoff_language = None

    return cutoff_language


def get_audio_profile_languages(audio_languages_list_str):
    from languages.get_languages import (
        alpha2_from_language,
        alpha3_from_language,
        language_from_alpha2,
    )

    audio_languages = []

    und_default_language = language_from_alpha2(settings.general.default_und_audio_lang)

    try:
        audio_languages_list = ast.literal_eval(audio_languages_list_str or "[]")
    except ValueError:
        pass
    else:
        for language in audio_languages_list:
            if language:
                audio_languages.append(
                    {
                        "name": language,
                        "code2": alpha2_from_language(language) or None,
                        "code3": alpha3_from_language(language) or None,
                    }
                )
            else:
                if und_default_language:
                    logging.debug(
                        f"Undefined language audio track treated as {und_default_language}"  # noqa: G004
                    )
                    audio_languages.append(
                        {
                            "name": und_default_language,
                            "code2": alpha2_from_language(und_default_language) or None,
                            "code3": alpha3_from_language(und_default_language) or None,
                        }
                    )

    return audio_languages


def get_profile_id(series_id=None, episode_id=None, movie_id=None):
    if series_id:
        data = database.execute(
            select(TableShows.profileId).where(TableShows.sonarrSeriesId == series_id)
        ).first()
        if data:
            return data.profileId
    elif episode_id:
        data = database.execute(
            select(TableShows.profileId)
            .select_from(TableShows)
            .join(TableEpisodes)
            .where(TableEpisodes.sonarrEpisodeId == episode_id)
        ).first()
        if data:
            return data.profileId

    elif movie_id:
        data = database.execute(
            select(TableMovies.profileId).where(TableMovies.radarrId == movie_id)
        ).first()
        if data:
            return data.profileId

    return None


def convert_list_to_clause(arr: list):
    if isinstance(arr, list):
        return f"({','.join(str(x) for x in arr)})"
    else:
        return ""


# The per-language keys a profile item may legitimately arrive without: each was
# added to the item shape after profiles already existed, so an older item, or a
# payload from a client that predates them, carries none of them. Absent means
# "no restriction / not set", which is what the readers assume.
PROFILE_ITEM_DEFAULTS = {
    "audio_exclude": "False",
    "audio_only_include": "False",
    "translate_from": None,
}


def normalize_profile_hi_value(value):
    """Normalize legacy/boolean HI values to canonical 'True' or 'False'."""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "only"}:
            return "True"
        if normalized in {"false", "excluded", "never", "also"}:
            return "False"
    return "False"


def normalize_profile_items(items):
    """Fill in the optional per-language keys, in place, and return the items.

    Called from both ends: the startup migration below, and the settings
    endpoint that writes profiles. The migration alone was not enough, because
    it runs at startup only. A POST that omitted a key stored the item as sent,
    and every indexing pass until the next restart raised KeyError on it.
    """
    for language in items or []:
        for key, default in PROFILE_ITEM_DEFAULTS.items():
            language.setdefault(key, default)
        language["hi"] = normalize_profile_hi_value(language.get("hi"))
    return items


def upgrade_languages_profile_values():
    for languages_profile in (
        database.execute(
            select(
                TableLanguagesProfiles.profileId,
                TableLanguagesProfiles.name,
                TableLanguagesProfiles.cutoff,
                TableLanguagesProfiles.items,
                TableLanguagesProfiles.mustContain,
                TableLanguagesProfiles.mustNotContain,
                TableLanguagesProfiles.originalFormat,
                TableLanguagesProfiles.tag,
            )
        )
    ).all():
        items = json.loads(languages_profile.items)
        normalize_profile_items(items)
        database.execute(
            update(TableLanguagesProfiles)
            .values({"items": json.dumps(items)})
            .where(TableLanguagesProfiles.profileId == languages_profile.profileId)
        )


def fix_languages_profiles_with_duplicate_ids():
    languages_profiles = database.execute(
        select(
            TableLanguagesProfiles.profileId,
            TableLanguagesProfiles.items,
            TableLanguagesProfiles.cutoff,
        )
    ).all()
    for languages_profile in languages_profiles:
        if languages_profile.cutoff:
            # ignore profiles that have a cutoff set
            continue
        languages_profile_ids = []
        languages_profile_has_duplicate = False
        languages_profile_items = json.loads(languages_profile.items)
        for items in languages_profile_items:
            if items["id"] in languages_profile_ids:
                languages_profile_has_duplicate = True
                break
            else:
                languages_profile_ids.append(items["id"])

        if languages_profile_has_duplicate:
            item_id = 0
            for items in languages_profile_items:
                item_id += 1
                items["id"] = item_id
            database.execute(
                update(TableLanguagesProfiles)
                .values({"items": json.dumps(languages_profile_items)})
                .where(TableLanguagesProfiles.profileId == languages_profile.profileId)
            )


def _parse_indexed_subtitle_paths(serialized) -> list[str]:
    """Extract non-empty external subtitle paths from a serialized subtitles column."""
    if not serialized or not isinstance(serialized, str):
        return []
    try:
        entries = ast.literal_eval(serialized)
    except (ValueError, SyntaxError, TypeError):
        return []
    if not isinstance(entries, list):
        return []
    return [
        entry[1]
        for entry in entries
        if isinstance(entry, (list, tuple))
        and len(entry) >= 2
        and isinstance(entry[1], str)
        and entry[1]
    ]


def _normalize_indexed_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _can_prefilter_basename(basename: str) -> bool:
    return (
        bool(basename)
        and repr(basename)[1:-1] == basename
        and not any(ch in ("'", '"', "\\") or ord(ch) < 32 for ch in basename)
    )


def _matching_arr_candidates(
    real_path: str,
    norm_path: str,
    is_symlink: bool,
    arr_instance_id,
    media_type: str,
    path_mappings,
) -> set[str]:
    candidates: set[str] = set()
    try:
        reversed_real = path_mappings.path_replace_reverse_instance(
            real_path, arr_instance_id, media_type
        )
    except ValueError:
        return candidates
    if reversed_real:
        candidates.add(reversed_real)
        candidates.add(_normalize_indexed_path(reversed_real))
    if not is_symlink and norm_path != real_path:
        try:
            reversed_norm = path_mappings.path_replace_reverse_instance(
                norm_path, arr_instance_id, media_type
            )
        except ValueError:
            reversed_norm = None
        if reversed_norm:
            candidates.add(reversed_norm)
            candidates.add(_normalize_indexed_path(reversed_norm))
    return candidates


def is_indexed_subtitle_path(subtitles_path, *, session=None) -> bool:
    """Return True only if ``subtitles_path`` matches a subtitle indexed in Bazarr.

    Checks ``TableEpisodes``, ``TableMovies``, ``TableSportsEvents`` (for
    enabled Sportarr owners), and ``TableSourceItems`` (local media sources)
    using per-instance reverse path mappings so API endpoints cannot read or
    modify arbitrary files on disk.
    """
    if (
        not subtitles_path
        or not isinstance(subtitles_path, str)
        or "\x00" in subtitles_path
    ):
        return False

    from utilities.path_mappings import path_mappings

    db = database if session is None else session
    is_symlink = os.path.islink(subtitles_path)
    real_path = os.path.realpath(subtitles_path)
    norm_path = os.path.normpath(subtitles_path)
    real_key = os.path.normcase(real_path)

    basename = os.path.basename(real_path)
    use_prefilter = _can_prefilter_basename(basename)

    arr_tables = (
        (TableEpisodes, "series"),
        (TableMovies, "movie"),
        (TableSportsEvents, "sports"),
    )
    reversed_cache: dict[tuple[str, object], set[str]] = {}

    for table, media_type in arr_tables:
        stmt = select(table.arr_instance_id, table.subtitles).where(
            table.subtitles.is_not(None),
            table.subtitles != "[]",
        )
        if media_type == "sports":
            stmt = stmt.join(
                TableArrInstances,
                TableSportsEvents.arr_instance_id == TableArrInstances.id,
            ).where(
                TableArrInstances.kind == "sportarr",
                TableArrInstances.enabled == 1,
            )
        if use_prefilter:
            stmt = stmt.where(table.subtitles.contains(basename))
        for row in db.execute(stmt).all():
            cache_key = (media_type, row.arr_instance_id)
            candidates = reversed_cache.get(cache_key)
            if candidates is None:
                candidates = _matching_arr_candidates(
                    real_path,
                    norm_path,
                    is_symlink,
                    row.arr_instance_id,
                    media_type,
                    path_mappings,
                )
                reversed_cache[cache_key] = candidates
            if not candidates:
                continue
            for entry_path in _parse_indexed_subtitle_paths(row.subtitles):
                if (
                    entry_path in candidates
                    or _normalize_indexed_path(entry_path) in candidates
                ):
                    return True

    source_stmt = select(TableSourceItems.subtitles).where(
        TableSourceItems.subtitles.is_not(None),
        TableSourceItems.subtitles != "[]",
    )
    if use_prefilter:
        source_stmt = source_stmt.where(TableSourceItems.subtitles.contains(basename))
    for (serialized,) in db.execute(source_stmt).all():
        for entry_path in _parse_indexed_subtitle_paths(serialized):
            if os.path.normcase(os.path.realpath(entry_path)) == real_key:
                return True

    return False
