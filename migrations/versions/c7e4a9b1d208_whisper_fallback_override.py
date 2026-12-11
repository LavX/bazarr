"""Add per-item whisper_fallback override column to shows, episodes, movies, and sports events.

Revision ID: c7e4a9b1d208
Revises: 9b2e4d1f6a80
Create Date: 2026-12-11 02:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "c7e4a9b1d208"
down_revision = "9b2e4d1f6a80"
branch_labels = None
depends_on = None

_TABLES = ("table_shows", "table_episodes", "table_movies", "table_sports_events")
_COLUMN = "whisper_fallback"


def _has_table(table):
    return table in sa.inspect(op.get_bind()).get_table_names()


def _has_column(table):
    inspector = sa.inspect(op.get_bind())
    return (
        table in inspector.get_table_names()
        and _COLUMN in {column["name"] for column in inspector.get_columns(table)}
    )


def upgrade():
    # A fresh install builds the tables from the ORM before walking the chain,
    # so the column can already be present; keep upgrade additive and idempotent.
    for table in _TABLES:
        if not _has_table(table):
            continue
        if not _has_column(table):
            op.add_column(table, sa.Column(_COLUMN, sa.Boolean(), nullable=True))


def downgrade():
    # Plain DROP COLUMN rather than batch rebuild so foreign keys on SQLite
    # (which cascade from table_shows, table_episodes, and table_sports_events)
    # are preserved intact.
    for table in _TABLES:
        if _has_column(table):
            op.drop_column(table, _COLUMN)
