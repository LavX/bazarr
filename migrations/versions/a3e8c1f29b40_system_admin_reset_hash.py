"""Add admin_reset_hash column to system table for idempotent boot password reset.

Revision ID: a3e8c1f29b40
Revises: e7b2d4c9a183
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a3e8c1f29b40"
down_revision = "e7b2d4c9a183"
branch_labels = None
depends_on = None


def _has_column(bind, table_name: str, column_name: str) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return False
    return any(col["name"] == column_name for col in inspector.get_columns(table_name))


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("system") and not _has_column(
        bind, "system", "admin_reset_hash"
    ):
        op.add_column(
            "system",
            sa.Column("admin_reset_hash", sa.Text(), nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    if _has_column(bind, "system", "admin_reset_hash"):
        with op.batch_alter_table("system") as batch_op:
            batch_op.drop_column("admin_reset_hash")
