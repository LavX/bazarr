"""Add provisional AI subtitle tracking table and per-profile opt-in column.

Revision ID: d4f9a2c7e815
Revises: c6a4e8d2f910
Create Date: 2027-01-01 06:40:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "d4f9a2c7e815"
down_revision = "c6a4e8d2f910"
branch_labels = None
depends_on = None


def _has_column(insp, table_name, column_name):
    return any(col["name"] == column_name for col in insp.get_columns(table_name))


def _has_table(insp, table_name):
    return table_name in insp.get_table_names()


def _has_index(insp, table_name, index_name):
    return any(idx["name"] == index_name for idx in insp.get_indexes(table_name))


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "table_languages_profiles") and not _has_column(
        insp, "table_languages_profiles", "provisional_ai_upgrade"
    ):
        with op.batch_alter_table("table_languages_profiles", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "provisional_ai_upgrade",
                    sa.Boolean(),
                    nullable=True,
                    server_default=sa.false(),
                )
            )

    if not _has_table(insp, "table_provisional_subtitles"):
        op.create_table(
            "table_provisional_subtitles",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("media_id", sa.Integer(), nullable=False),
            sa.Column(
                "arr_instance_id",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("language", sa.Text(), nullable=False),
            sa.Column("subtitle_path", sa.Text(), nullable=False),
            sa.Column("source_provider", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("pinned_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint(
                "media_type IN ('episode', 'movie', 'sports', 'source')",
                name="ck_provisional_subtitles_media_type",
            ),
        )

    insp = sa.inspect(bind)
    if _has_table(insp, "table_provisional_subtitles"):
        if not _has_index(
            insp, "table_provisional_subtitles", "ux_provisional_subtitles_item"
        ):
            op.create_index(
                "ux_provisional_subtitles_item",
                "table_provisional_subtitles",
                ["media_type", "media_id", "arr_instance_id", "language"],
                unique=True,
            )
        if not _has_index(
            insp, "table_provisional_subtitles", "ix_provisional_subtitles_active"
        ):
            op.create_index(
                "ix_provisional_subtitles_active",
                "table_provisional_subtitles",
                ["pinned_at", "expires_at"],
                unique=False,
            )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "table_provisional_subtitles"):
        if _has_index(
            insp, "table_provisional_subtitles", "ix_provisional_subtitles_active"
        ):
            op.drop_index(
                "ix_provisional_subtitles_active",
                table_name="table_provisional_subtitles",
            )
        if _has_index(
            insp, "table_provisional_subtitles", "ux_provisional_subtitles_item"
        ):
            op.drop_index(
                "ux_provisional_subtitles_item",
                table_name="table_provisional_subtitles",
            )
        op.drop_table("table_provisional_subtitles")

    if _has_table(insp, "table_languages_profiles") and _has_column(
        insp, "table_languages_profiles", "provisional_ai_upgrade"
    ):
        with op.batch_alter_table("table_languages_profiles", schema=None) as batch_op:
            batch_op.drop_column("provisional_ai_upgrade")
