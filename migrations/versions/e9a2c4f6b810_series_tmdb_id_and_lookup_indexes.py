"""Add series tmdbId column and lookup indexes for ffprobe cache and webhooks.

Indexes table_episodes.tvdbId, table_shows.imdbId, table_movies.imdbId, and
table_movies.movie_file_id, and adds table_shows.tmdbId for Sonarr series.

Revision ID: e9a2c4f6b810
Revises: d8f1b3c4e509
Create Date: 2026-12-15 20:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "e9a2c4f6b810"
down_revision = "d8f1b3c4e509"
branch_labels = None
depends_on = None

_SHOWS_TABLE = "table_shows"
_TMDB_COLUMN = "tmdbId"

_INDEXES = (
    ("ix_episodes_tvdb_id", "table_episodes", ["tvdbId"]),
    ("ix_shows_imdb_id", "table_shows", ["imdbId"]),
    ("ix_movies_imdb_id", "table_movies", ["imdbId"]),
    ("ix_movies_movie_file_id", "table_movies", ["movie_file_id"]),
)


def _has_table(bind, table_name):
    return table_name in sa.inspect(bind).get_table_names()


def _columns_of(bind, table_name):
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return set()
    return {column["name"] for column in inspector.get_columns(table_name)}


def _has_index(bind, table_name, index_name):
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return False
    return any(idx["name"] == index_name for idx in inspector.get_indexes(table_name))


def upgrade():
    # Additive and idempotent: fresh installs create tables and indexes from the
    # ORM before walking Alembic, and adopted databases may already have tmdbId
    # or some lookup indexes present.
    bind = op.get_bind()

    if _has_table(bind, _SHOWS_TABLE) and _TMDB_COLUMN not in _columns_of(
        bind, _SHOWS_TABLE
    ):
        op.add_column(
            _SHOWS_TABLE, sa.Column(_TMDB_COLUMN, sa.Integer(), nullable=True)
        )

    for index_name, table_name, columns in _INDEXES:
        if not _has_table(bind, table_name):
            continue
        if _has_index(bind, table_name, index_name):
            continue
        if not set(columns) <= _columns_of(bind, table_name):
            continue
        op.create_index(index_name, table_name, columns, unique=False)


def downgrade():
    bind = op.get_bind()

    for index_name, table_name, _ in reversed(_INDEXES):
        if _has_index(bind, table_name, index_name):
            op.drop_index(index_name, table_name=table_name)

    # Plain DROP COLUMN rather than batch rebuild so foreign keys on SQLite
    # cascading from table_shows remain intact.
    if _TMDB_COLUMN in _columns_of(bind, _SHOWS_TABLE):
        op.drop_column(_SHOWS_TABLE, _TMDB_COLUMN)
