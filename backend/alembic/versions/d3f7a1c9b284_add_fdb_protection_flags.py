"""add FilaMan-DB protection flags to manufacturers and filaments

Revision ID: d3f7a1c9b284
Revises: a9c4e2f7b156
Create Date: 2026-11-29 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d3f7a1c9b284"
down_revision: str | Sequence[str] | None = "a9c4e2f7b156"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("manufacturers", "fdb_protected"),
    ("manufacturers", "fdb_protect_filaments"),
    ("filaments", "fdb_protected"),
)


def upgrade() -> None:
    bind = op.get_bind()
    for table, name in COLUMNS:
        existing = {col["name"] for col in sa.inspect(bind).get_columns(table)}
        if name in existing:
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.add_column(
                sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false())
            )


def downgrade() -> None:
    bind = op.get_bind()
    for table, name in reversed(COLUMNS):
        existing = {col["name"] for col in sa.inspect(bind).get_columns(table)}
        if name not in existing:
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column(name)
