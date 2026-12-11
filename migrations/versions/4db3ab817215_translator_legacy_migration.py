"""Record the 2.7 translator settings imported into the runtime."""

from alembic import op
import sqlalchemy as sa


revision = "4db3ab817215"
down_revision = "1f4c2a6b8d03"
branch_labels = None
depends_on = None


def upgrade():
    # A database created from the models already has the table.
    if "translator_legacy_migration" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "translator_legacy_migration",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("receipt", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("translator_legacy_migration")
