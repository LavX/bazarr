"""Migrate legacy table_languages_profiles.workflow_id into plugin_options.

Revision ID: a7c4e9b2d108
Revises: f9b1c2d3e405
Create Date: 2026-12-18 00:00:00.000000
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "a7c4e9b2d108"
down_revision = "f9b1c2d3e405"
branch_labels = None
depends_on = None

_TABLE = "table_languages_profiles"
_LEGACY_SLOT = "fallback_workflow"


def _columns_of(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {col["name"] for col in inspector.get_columns(table_name)}


def _load_options(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def upgrade() -> None:
    bind = op.get_bind()
    cols = _columns_of(_TABLE)
    if "plugin_options" not in cols:
        op.add_column(
            _TABLE,
            sa.Column("plugin_options", sa.Text(), nullable=True),
        )
        cols.add("plugin_options")
    if "workflow_id" not in cols:
        return

    pk_name = "profileId" if "profileId" in cols else "profileid"
    profiles = sa.table(
        _TABLE,
        sa.column(pk_name),
        sa.column("workflow_id"),
        sa.column("plugin_options"),
    )
    rows = bind.execute(
        sa.select(
            profiles.c[pk_name],
            profiles.c.workflow_id,
            profiles.c.plugin_options,
        ).where(profiles.c.workflow_id.is_not(None))
    ).all()
    for profile_id, raw_workflow_id, raw_options in rows:
        if not isinstance(raw_workflow_id, str):
            continue
        wf_value = raw_workflow_id.strip()
        if not wf_value:
            continue
        options = _load_options(raw_options)
        existing_val = options.get(_LEGACY_SLOT)
        if isinstance(existing_val, str) and existing_val.strip():
            continue
        options[_LEGACY_SLOT] = wf_value
        bind.execute(
            sa.update(profiles)
            .where(profiles.c[pk_name] == profile_id)
            .values(plugin_options=json.dumps(options, sort_keys=True))
        )

    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column("workflow_id")


def downgrade() -> None:
    # plugin_options is owned by f9b1c2d3e405; dropping migrated values is a no-op.
    pass
