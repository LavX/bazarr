"""Add original_title and alternative_titles columns to table_source_groups and table_source_items.

Revision ID: b8e3f1a4c920
Revises: a7c4e9b2d108
Create Date: 2026-12-26 16:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b8e3f1a4c920"
down_revision = "a7c4e9b2d108"
branch_labels = None
depends_on = None

_TABLES = ("table_source_groups", "table_source_items")
_COLUMNS = ("original_title", "alternative_titles")


def _table_columns(table_name: str) -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if table_name not in inspector.get_table_names():
        return None
    return {column["name"] for column in inspector.get_columns(table_name)}


def upgrade() -> None:
    # Additive and idempotent: fresh installs create tables from the ORM before walking Alembic.
    for table in _TABLES:
        existing = _table_columns(table)
        if existing is None:
            continue
        missing = [column for column in _COLUMNS if column not in existing]
        if not missing:
            continue
        for column in missing:
            op.add_column(table, sa.Column(column, sa.Text(), nullable=True))


def downgrade() -> None:
    for table in _TABLES:
        existing = _table_columns(table)
        if existing is None:
            continue
        present = [column for column in reversed(_COLUMNS) if column in existing]
        if not present:
            continue
        for column in present:
            op.drop_column(table, column)
