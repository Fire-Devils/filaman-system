"""add firmware_update_check to app_settings

Revision ID: d7b2f4a9c1e6
Revises: c9e4a7b2d158
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7b2f4a9c1e6"
down_revision: str | Sequence[str] | None = "c9e4a7b2d158"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("app_settings") as batch_op:
        batch_op.add_column(
            sa.Column("firmware_update_check", sa.Boolean(), nullable=False, server_default=sa.true())
        )


def downgrade() -> None:
    with op.batch_alter_table("app_settings") as batch_op:
        batch_op.drop_column("firmware_update_check")
