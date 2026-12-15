"""Add per-item whisper_fallback override column to table_source_groups and table_source_items.

Revision ID: d8f1b3c4e509
Revises: c7e4a9b1d208
Create Date: 2026-12-15 00:30:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "d8f1b3c4e509"
down_revision = "c7e4a9b1d208"
branch_labels = None
depends_on = None

_TABLES = ("table_source_groups", "table_source_items")
_COLUMN = "whisper_fallback"


def _has_table(table):
    return table in sa.inspect(op.get_bind()).get_table_names()


def _has_column(table):
    inspector = sa.inspect(op.get_bind())
    return table in inspector.get_table_names() and _COLUMN in {
        column["name"] for column in inspector.get_columns(table)
    }


def upgrade():
    # Additive and idempotent: fresh installs create tables from the ORM before walking Alembic.
    for table in _TABLES:
        if not _has_table(table):
            continue
        if not _has_column(table):
            op.add_column(table, sa.Column(_COLUMN, sa.Boolean(), nullable=True))


def downgrade():
    for table in _TABLES:
        if _has_column(table):
            op.drop_column(table, _COLUMN)
