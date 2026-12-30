"""Users and roles tables for multi-user identity.

Revision ID: d4f9a2c7e813
Revises: b8e3f1a4c920
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d4f9a2c7e813"
down_revision = "b8e3f1a4c920"
branch_labels = None
depends_on = None


def create_users_and_roles_tables(bind) -> None:
    metadata = sa.MetaData()
    sa.Table(
        "roles",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("slug", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("permissions", sa.Text, nullable=False, server_default="[]"),
        sa.Column("builtin", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Index("ux_roles_slug", "slug", unique=True),
        sa.CheckConstraint("builtin IN (0, 1)", name="ck_roles_builtin"),
    )
    sa.Table(
        "users",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("username", sa.Text, nullable=False),
        sa.Column("username_key", sa.Text, nullable=False),
        sa.Column("password_hash", sa.Text, nullable=False, server_default=""),
        sa.Column("api_key_hash", sa.Text, nullable=False, server_default=""),
        sa.Column("api_key_enc", sa.Text, nullable=False, server_default=""),
        sa.Column("api_key_prefix", sa.Text, nullable=False, server_default=""),
        sa.Column(
            "role_id",
            sa.Integer,
            sa.ForeignKey("roles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("is_bootstrap", sa.Integer, nullable=False, server_default="0"),
        sa.Column("auth_epoch", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("last_login_at", sa.DateTime, nullable=True),
        sa.Column("last_used_at", sa.DateTime, nullable=True),
        sa.Index("ux_users_username_key", "username_key", unique=True),
        sa.Index(
            "ux_users_api_key_hash",
            "api_key_hash",
            unique=True,
            sqlite_where=sa.text("api_key_hash != ''"),
            postgresql_where=sa.text("api_key_hash != ''"),
        ),
        sa.Index("ix_users_role_id", "role_id"),
        sa.Index(
            "ux_users_bootstrap",
            "is_bootstrap",
            unique=True,
            sqlite_where=sa.text("is_bootstrap = 1"),
            postgresql_where=sa.text("is_bootstrap = 1"),
        ),
        sa.CheckConstraint(
            "username_key = lower(username_key)", name="ck_users_username_key_lower"
        ),
        sa.CheckConstraint("enabled IN (0, 1)", name="ck_users_enabled"),
        sa.CheckConstraint("is_bootstrap IN (0, 1)", name="ck_users_is_bootstrap"),
        sa.CheckConstraint("auth_epoch >= 1", name="ck_users_auth_epoch"),
    )
    metadata.create_all(bind)


def upgrade() -> None:
    create_users_and_roles_tables(op.get_bind())


def downgrade() -> None:
    pass
