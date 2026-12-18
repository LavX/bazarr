"""Add nullable plugin_options column to table_languages_profiles.

Revision ID: f9b1c2d3e405
Revises: e9a2c4f6b810
Create Date: 2026-12-17 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "f9b1c2d3e405"
down_revision = "e9a2c4f6b810"
branch_labels = None
depends_on = None


def _columns_of(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {col["name"] for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    if "plugin_options" not in _columns_of("table_languages_profiles"):
        op.add_column(
            "table_languages_profiles",
            sa.Column("plugin_options", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    if "plugin_options" in _columns_of("table_languages_profiles"):
        op.drop_column("table_languages_profiles", "plugin_options")
