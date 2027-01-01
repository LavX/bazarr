"""Add stream_index identity column to table_embedded_track_hidden.

Revision ID: d1f5a9b3c204
Revises: e2a6c9d4b317
"""

from alembic import op
import sqlalchemy as sa

revision = "d1f5a9b3c204"
down_revision = "e2a6c9d4b317"
branch_labels = None
depends_on = None

TABLE_NAME = "table_embedded_track_hidden"
INDEX_NAME = "ux_embedded_track_hidden_item"
CHECK_NAME = "ck_embedded_track_hidden_stream_index"
MEDIA_CHECK_NAME = "ck_embedded_track_hidden_media_type"
MEDIA_CHECK_EXPR = "media_type IN ('movie', 'episode', 'sports', 'source')"


def _has_column(bind, table_name, column_name):
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return False
    return any(col["name"] == column_name for col in inspector.get_columns(table_name))


def _index_columns(bind, table_name, index_name):
    inspector = sa.inspect(bind)
    for idx in inspector.get_indexes(table_name):
        if idx.get("name") == index_name:
            return list(idx.get("column_names") or [])
    return None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return

    has_col = _has_column(bind, TABLE_NAME, "stream_index")
    idx_cols = _index_columns(bind, TABLE_NAME, INDEX_NAME)
    target_cols = [
        "media_type",
        "media_id",
        "arr_instance_id",
        "language",
        "stream_index",
    ]
    if has_col and idx_cols == target_cols:
        return

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(TABLE_NAME, recreate="always") as batch:
            if idx_cols is not None:
                batch.drop_index(INDEX_NAME)
            if not has_col:
                batch.add_column(
                    sa.Column(
                        "stream_index",
                        sa.Integer(),
                        nullable=False,
                        server_default="-1",
                    )
                )
            for check in inspector.get_check_constraints(TABLE_NAME):
                name = check.get("name")
                if name:
                    batch.drop_constraint(name, type_="check")
            batch.create_check_constraint(MEDIA_CHECK_NAME, MEDIA_CHECK_EXPR)
            batch.create_check_constraint(CHECK_NAME, "stream_index >= -1")
            batch.create_index(INDEX_NAME, target_cols, unique=True)
        return

    if not has_col:
        op.add_column(
            TABLE_NAME,
            sa.Column(
                "stream_index",
                sa.Integer(),
                nullable=False,
                server_default="-1",
            ),
        )
    existing_checks = {
        c.get("name")
        for c in inspector.get_check_constraints(TABLE_NAME)
        if c.get("name")
    }
    if CHECK_NAME not in existing_checks:
        op.create_check_constraint(CHECK_NAME, TABLE_NAME, "stream_index >= -1")
    if idx_cols != target_cols:
        if idx_cols is not None:
            op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
        op.create_index(INDEX_NAME, TABLE_NAME, target_cols, unique=True)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return
    if not _has_column(bind, TABLE_NAME, "stream_index"):
        return

    old_cols = ["media_type", "media_id", "arr_instance_id", "language"]
    # Collapse duplicate language hides before restoring the 4-column unique index.
    op.execute(
        sa.text(
            f"DELETE FROM {TABLE_NAME} "
            f"WHERE id NOT IN ("
            f"SELECT MIN(id) FROM {TABLE_NAME} "
            f"GROUP BY media_type, media_id, arr_instance_id, language"
            f")"
        )
    )

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(TABLE_NAME, recreate="always") as batch:
            if _index_columns(bind, TABLE_NAME, INDEX_NAME) is not None:
                batch.drop_index(INDEX_NAME)
            for check in inspector.get_check_constraints(TABLE_NAME):
                name = check.get("name")
                if name:
                    batch.drop_constraint(name, type_="check")
            batch.drop_column("stream_index")
            batch.create_check_constraint(MEDIA_CHECK_NAME, MEDIA_CHECK_EXPR)
            batch.create_index(INDEX_NAME, old_cols, unique=True)
        return

    if _index_columns(bind, TABLE_NAME, INDEX_NAME) is not None:
        op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
    existing_checks = {
        c.get("name")
        for c in inspector.get_check_constraints(TABLE_NAME)
        if c.get("name")
    }
    if CHECK_NAME in existing_checks:
        op.drop_constraint(CHECK_NAME, TABLE_NAME, type_="check")
    op.drop_column(TABLE_NAME, "stream_index")
    op.create_index(INDEX_NAME, TABLE_NAME, old_cols, unique=True)
