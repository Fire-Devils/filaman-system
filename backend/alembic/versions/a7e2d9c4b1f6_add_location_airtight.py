"""add airtight flag to locations

Revision ID: a7e2d9c4b1f6
Revises: f3c9a1d6b8e4
Create Date: 2026-12-15 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7e2d9c4b1f6"
down_revision: str | Sequence[str] | None = "f3c9a1d6b8e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("locations") as batch_op:
        batch_op.add_column(
            sa.Column("airtight", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    with op.batch_alter_table("locations") as batch_op:
        batch_op.drop_column("airtight")
