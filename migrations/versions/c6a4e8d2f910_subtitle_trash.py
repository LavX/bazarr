"""Add table_subtitle_trash for restorable sidecar Trash.

Revision ID: c6a4e8d2f910
Revises: d1f5a9b3c204
Create Date: 2026-12-31 12:45:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c6a4e8d2f910"
down_revision = "d1f5a9b3c204"
branch_labels = None
depends_on = None

_TABLE = "table_subtitle_trash"
_INDEXES = (
    (
        "ix_subtitle_trash_active_expires",
        ["purged_at", "restored_at", "expires_at"],
    ),
    (
        "ix_subtitle_trash_owner",
        ["media_type", "deleted_at"],
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("trash_filename", sa.Text(), nullable=False, unique=True),
            sa.Column("original_path", sa.Text(), nullable=False),
            sa.Column("media_path", sa.Text(), nullable=False),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("arr_instance_id", sa.Integer(), nullable=True),
            sa.Column("sonarr_series_id", sa.Integer(), nullable=True),
            sa.Column("sonarr_episode_id", sa.Integer(), nullable=True),
            sa.Column("radarr_id", sa.Integer(), nullable=True),
            sa.Column("sports_event_id", sa.Integer(), nullable=True),
            sa.Column("source_item_id", sa.Integer(), nullable=True),
            sa.Column("language", sa.Text(), nullable=False),
            sa.Column(
                "forced",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "hi",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("action_type", sa.Text(), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=False),
            sa.Column("sha256", sa.Text(), nullable=False),
            sa.Column("deleted_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("restored_at", sa.DateTime(), nullable=True),
            sa.Column("purged_at", sa.DateTime(), nullable=True),
        )
        inspector = sa.inspect(bind)

    existing_indexes = {idx["name"] for idx in inspector.get_indexes(_TABLE)}
    for name, columns in _INDEXES:
        if name not in existing_indexes:
            op.create_index(name, _TABLE, columns)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE not in inspector.get_table_names():
        return
    existing_indexes = {idx["name"] for idx in inspector.get_indexes(_TABLE)}
    for name, _columns in reversed(_INDEXES):
        if name in existing_indexes:
            op.drop_index(name, table_name=_TABLE)
    op.drop_table(_TABLE)
