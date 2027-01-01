"""Add subtitle inventory projection, trust, and MT scan cache tables.

Revision ID: e2a6c9d4b317
Revises: c9d4e8a2f153
"""

from alembic import op
import sqlalchemy as sa

revision = "e2a6c9d4b317"
down_revision = "c9d4e8a2f153"
branch_labels = None
depends_on = None


def _has_table(bind, table_name):
    return table_name in sa.inspect(bind).get_table_names()


def upgrade():
    bind = op.get_bind()

    if not _has_table(bind, "table_subtitle_inventory"):
        op.create_table(
            "table_subtitle_inventory",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("media_id", sa.Integer(), nullable=False),
            sa.Column("upstream_id", sa.Integer(), nullable=True),
            sa.Column("series_id", sa.Integer(), nullable=True),
            sa.Column("arr_instance_id", sa.Integer(), nullable=True),
            sa.Column("source_id", sa.Integer(), nullable=True),
            sa.Column("owner_scope_key", sa.Text(), nullable=False),
            sa.Column("media_title", sa.Text(), nullable=False),
            sa.Column("secondary_title", sa.Text(), nullable=True),
            sa.Column("video_path", sa.Text(), nullable=True),
            sa.Column("subtitles_path", sa.Text(), nullable=False),
            sa.Column("filename", sa.Text(), nullable=False),
            sa.Column("language", sa.Text(), nullable=False),
            sa.Column("language_raw", sa.Text(), nullable=False),
            sa.Column(
                "hi", sa.Boolean(), nullable=False, server_default=sa.text("false")
            ),
            sa.Column(
                "forced",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column(
                "is_embedded",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column("format", sa.Text(), nullable=True),
            sa.Column("file_size", sa.BigInteger(), nullable=True),
            sa.Column("provider", sa.Text(), nullable=True),
            sa.Column("subs_id", sa.Text(), nullable=True),
            sa.Column("history_action", sa.Integer(), nullable=True),
            sa.Column("origin", sa.Text(), nullable=False),
            sa.Column("score", sa.Integer(), nullable=True),
            sa.Column("score_out_of", sa.Integer(), nullable=True),
            sa.Column("downloaded_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint(
                "media_type IN ('episode', 'movie', 'sports', 'source')",
                name="ck_subtitle_inventory_media_type",
            ),
            sqlite_autoincrement=True,
        )
        op.create_index(
            "ux_subtitle_inventory_key",
            "table_subtitle_inventory",
            ["media_type", "media_id", "owner_scope_key", "subtitles_path"],
            unique=True,
        )
        op.create_index(
            "ix_subtitle_inventory_domain_owner",
            "table_subtitle_inventory",
            ["media_type", "owner_scope_key"],
        )
        op.create_index(
            "ix_subtitle_inventory_language", "table_subtitle_inventory", ["language"]
        )
        op.create_index(
            "ix_subtitle_inventory_provider", "table_subtitle_inventory", ["provider"]
        )
        op.create_index(
            "ix_subtitle_inventory_origin", "table_subtitle_inventory", ["origin"]
        )
        op.create_index(
            "ix_subtitle_inventory_format", "table_subtitle_inventory", ["format"]
        )
        op.create_index(
            "ix_subtitle_inventory_embedded",
            "table_subtitle_inventory",
            ["is_embedded"],
        )
        op.create_index(
            "ix_subtitle_inventory_downloaded_at",
            "table_subtitle_inventory",
            ["downloaded_at"],
        )

    if not _has_table(bind, "table_subtitle_trust"):
        op.create_table(
            "table_subtitle_trust",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("media_id", sa.Integer(), nullable=False),
            sa.Column("owner_scope_key", sa.Text(), nullable=False),
            sa.Column("subtitles_path", sa.Text(), nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("trusted_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint(
                "media_type IN ('episode', 'movie', 'sports', 'source')",
                name="ck_subtitle_trust_media_type",
            ),
        )
        op.create_index(
            "ux_subtitle_trust_key",
            "table_subtitle_trust",
            ["media_type", "media_id", "owner_scope_key", "subtitles_path"],
            unique=True,
        )

    if not _has_table(bind, "table_subtitle_scan_cache"):
        op.create_table(
            "table_subtitle_scan_cache",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("media_id", sa.Integer(), nullable=False),
            sa.Column("owner_scope_key", sa.Text(), nullable=False),
            sa.Column("subtitles_path", sa.Text(), nullable=False),
            sa.Column("file_mtime_ns", sa.BigInteger(), nullable=True),
            sa.Column("file_size", sa.BigInteger(), nullable=True),
            sa.Column("tier", sa.Text(), nullable=False),
            sa.Column("verdict", sa.Text(), nullable=False),
            sa.Column("confidence", sa.Float(), nullable=True),
            sa.Column("signals_json", sa.Text(), nullable=True),
            sa.Column("sample_lines_json", sa.Text(), nullable=True),
            sa.Column("engine_label", sa.Text(), nullable=True),
            sa.Column("scanned_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint(
                "media_type IN ('episode', 'movie', 'sports', 'source')",
                name="ck_subtitle_scan_cache_media_type",
            ),
            sa.CheckConstraint(
                "tier IN ('heuristic', 'ai_sample')",
                name="ck_subtitle_scan_cache_tier",
            ),
            sa.CheckConstraint(
                "verdict IN ('clean', 'flagged', 'suspected', 'error')",
                name="ck_subtitle_scan_cache_verdict",
            ),
        )
        op.create_index(
            "ux_subtitle_scan_cache_key",
            "table_subtitle_scan_cache",
            ["media_type", "media_id", "owner_scope_key", "subtitles_path", "tier"],
            unique=True,
        )
        op.create_index(
            "ix_subtitle_scan_cache_verdict",
            "table_subtitle_scan_cache",
            ["verdict"],
        )


def downgrade():
    bind = op.get_bind()
    for name in (
        "table_subtitle_scan_cache",
        "table_subtitle_trust",
        "table_subtitle_inventory",
    ):
        if _has_table(bind, name):
            op.drop_table(name)
