"""add resealed flag to spools

Revision ID: b4d8e1a7c3f9
Revises: a7e2d9c4b1f6
Create Date: 2026-12-15 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d8e1a7c3f9"
down_revision: str | Sequence[str] | None = "a7e2d9c4b1f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("spools") as batch_op:
        batch_op.add_column(
            sa.Column("resealed", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    with op.batch_alter_table("spools") as batch_op:
        batch_op.drop_column("resealed")
