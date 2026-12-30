"""Add passkey_credentials table for WebAuthn passkeys.

Revision ID: c7e4a9b12d53
Revises: a3e8c1f29b40
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c7e4a9b12d53"
down_revision = "a3e8c1f29b40"
branch_labels = None
depends_on = None


def create_passkey_credentials_table(bind) -> None:
    inspector = sa.inspect(bind)
    if inspector.has_table("passkey_credentials"):
        return

    metadata = sa.MetaData()
    sa.Table(
        "users",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
    )
    sa.Table(
        "passkey_credentials",
        metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("passkey_user_id", sa.Text, nullable=False),
        sa.Column("credential_public_key", sa.LargeBinary, nullable=False),
        sa.Column(
            "credential_device_type",
            sa.Text,
            nullable=False,
            server_default="single_device",
        ),
        sa.Column(
            "credential_backed_up",
            sa.Integer,
            nullable=False,
            server_default="0",
        ),
        sa.Column("aaguid", sa.Text, nullable=False, server_default=""),
        sa.Column("transports", sa.Text, nullable=False, server_default="[]"),
        sa.Column("counter", sa.Integer, nullable=False, server_default="0"),
        sa.Column("nickname", sa.Text, nullable=False, server_default=""),
        sa.Column("registered_at", sa.DateTime, nullable=False),
        sa.Column("last_used_at", sa.DateTime, nullable=True),
        sa.Index("ix_passkey_credentials_user_id", "user_id"),
        sa.Index("ix_passkey_credentials_passkey_user_id", "passkey_user_id"),
        sa.CheckConstraint(
            "credential_backed_up IN (0, 1)",
            name="ck_passkey_credentials_backed_up",
        ),
        sa.CheckConstraint(
            "counter >= 0",
            name="ck_passkey_credentials_counter",
        ),
    )
    metadata.tables["passkey_credentials"].create(bind=bind, checkfirst=True)


def upgrade():
    bind = op.get_bind()
    create_passkey_credentials_table(bind)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("passkey_credentials"):
        op.drop_table("passkey_credentials")
