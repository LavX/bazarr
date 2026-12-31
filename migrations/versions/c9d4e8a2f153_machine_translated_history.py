"""Record third-party machine translation provenance on history rows.

Revision ID: c9d4e8a2f153
Revises: d4f9a2c7e813
"""

from alembic import op
import sqlalchemy as sa

revision = "c9d4e8a2f153"
down_revision = "d4f9a2c7e813"
branch_labels = None
depends_on = None

_BOOL_TABLES = ("table_history", "table_history_movie", "table_history_sports")
_SOURCE_TABLE = "table_source_history"
_SOURCE_CHECK = "ck_table_source_history_machine_translated"


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _has_column(table: str, column_name: str) -> bool:
    return column_name in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)
    }


def _has_check_constraint(table: str, constraint_name: str) -> bool:
    return constraint_name in {
        constraint["name"]
        for constraint in sa.inspect(op.get_bind()).get_check_constraints(table)
    }


def upgrade():
    for table in _BOOL_TABLES:
        if not _has_table(table):
            continue
        if not _has_column(table, "machine_translated"):
            op.add_column(
                table, sa.Column("machine_translated", sa.Boolean(), nullable=True)
            )

    if _has_table(_SOURCE_TABLE):
        has_col = _has_column(_SOURCE_TABLE, "machine_translated")
        has_check = _has_check_constraint(_SOURCE_TABLE, _SOURCE_CHECK)
        if not has_col or not has_check:
            with op.batch_alter_table(_SOURCE_TABLE) as batch:
                if not has_col:
                    batch.add_column(
                        sa.Column("machine_translated", sa.Integer(), nullable=True)
                    )
                if not has_check:
                    batch.create_check_constraint(
                        _SOURCE_CHECK, "machine_translated IN (0, 1)"
                    )


def downgrade():
    if _has_table(_SOURCE_TABLE):
        has_col = _has_column(_SOURCE_TABLE, "machine_translated")
        has_check = _has_check_constraint(_SOURCE_TABLE, _SOURCE_CHECK)
        if has_col or has_check:
            with op.batch_alter_table(_SOURCE_TABLE) as batch:
                if has_check:
                    batch.drop_constraint(_SOURCE_CHECK, type_="check")
                if has_col:
                    batch.drop_column("machine_translated")

    for table in _BOOL_TABLES:
        if not _has_table(table):
            continue
        if _has_column(table, "machine_translated"):
            with op.batch_alter_table(table) as batch:
                batch.drop_column("machine_translated")
