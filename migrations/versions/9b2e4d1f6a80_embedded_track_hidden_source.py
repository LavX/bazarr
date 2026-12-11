"""Allow embedded track hiding on media source items.

Revision ID: 9b2e4d1f6a80
Revises: 81f9c46a2b73
"""

from alembic import op
import sqlalchemy as sa

revision = "9b2e4d1f6a80"
down_revision = "81f9c46a2b73"
branch_labels = None
depends_on = None

TABLE_NAME = "table_embedded_track_hidden"
CONSTRAINT_NAME = "ck_embedded_track_hidden_media_type"
INDEX_NAME = "ux_embedded_track_hidden_item"
OLD_VALUES = "media_type IN ('movie', 'episode', 'sports')"
NEW_VALUES = "media_type IN ('movie', 'episode', 'sports', 'source')"


def _has_source_check(bind):
    inspector = sa.inspect(bind)
    for check in inspector.get_check_constraints(TABLE_NAME):
        sqltext = (check.get("sqltext") or "").lower()
        if "'source'" in sqltext:
            return True
    return False


def _replace_check(bind, expression):
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return
    if bind.dialect.name == "sqlite":
        if (expression == NEW_VALUES and _has_source_check(bind)) or (
            expression == OLD_VALUES and not _has_source_check(bind)
        ):
            return
        with op.batch_alter_table(TABLE_NAME, recreate="always") as batch:
            # SQLite reflects unnamed/named checks reliably when the constraint name is passed to drop_constraint
            # only if known; recreate with batch copy avoids stale constraint mismatches while preserving index.
            for check in inspector.get_check_constraints(TABLE_NAME):
                name = check.get("name")
                if name:
                    batch.drop_constraint(name, type_="check")
            batch.create_check_constraint(CONSTRAINT_NAME, expression)
        return

    existing = {
        check.get("name")
        for check in inspector.get_check_constraints(TABLE_NAME)
        if check.get("name")
    }
    if CONSTRAINT_NAME in existing:
        op.drop_constraint(CONSTRAINT_NAME, TABLE_NAME, type_="check")
    op.create_check_constraint(CONSTRAINT_NAME, TABLE_NAME, expression)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return
    if _has_source_check(bind):
        return
    _replace_check(bind, NEW_VALUES)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if TABLE_NAME not in inspector.get_table_names():
        return
    op.execute(sa.text(f"DELETE FROM {TABLE_NAME} WHERE media_type = 'source'"))
    _replace_check(bind, OLD_VALUES)
