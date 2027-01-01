"""Add provider credential pools table for multi-account rotation and quota telemetry.

Revision ID: e7b2d4c9a183
Revises: d4f9a2c7e815
Create Date: 2027-01-01 06:55:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "e7b2d4c9a183"
down_revision = "d4f9a2c7e815"
branch_labels = None
depends_on = None


def _has_table(insp, table_name):
    return table_name in insp.get_table_names()


def _has_index(insp, table_name, index_name):
    return any(idx["name"] == index_name for idx in insp.get_indexes(table_name))


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not _has_table(insp, "table_provider_credential_pools"):
        op.create_table(
            "table_provider_credential_pools",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("provider_id", sa.Text(), nullable=False),
            sa.Column("label", sa.Text(), nullable=False),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "priority",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "encrypted_secrets_json",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
            sa.Column("non_secret_overrides_json", sa.Text(), nullable=True),
            sa.Column(
                "state",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'active'"),
            ),
            sa.Column("cooldown_until", sa.DateTime(), nullable=True),
            sa.Column("daily_limit_observed", sa.Integer(), nullable=True),
            sa.Column(
                "daily_used",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("daily_reset_at", sa.DateTime(), nullable=True),
            sa.Column("rate_limit_remaining", sa.Integer(), nullable=True),
            sa.Column("rate_limit_reset_at", sa.DateTime(), nullable=True),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("last_error_code", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint(
                "state IN ('active', 'throttled', 'exhausted', 'auth_failed')",
                name="ck_provider_credential_pools_state",
            ),
        )

    insp = sa.inspect(bind)
    if _has_table(insp, "table_provider_credential_pools"):
        if not _has_index(
            insp,
            "table_provider_credential_pools",
            "ux_provider_credential_pools_provider_label",
        ):
            op.create_index(
                "ux_provider_credential_pools_provider_label",
                "table_provider_credential_pools",
                ["provider_id", "label"],
                unique=True,
            )
        if not _has_index(
            insp,
            "table_provider_credential_pools",
            "ix_provider_credential_pools_provider_id",
        ):
            op.create_index(
                "ix_provider_credential_pools_provider_id",
                "table_provider_credential_pools",
                ["provider_id"],
                unique=False,
            )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "table_provider_credential_pools"):
        for idx_name in (
            "ix_provider_credential_pools_provider_id",
            "ux_provider_credential_pools_provider_label",
        ):
            if _has_index(insp, "table_provider_credential_pools", idx_name):
                op.drop_index(idx_name, table_name="table_provider_credential_pools")
        op.drop_table("table_provider_credential_pools")
