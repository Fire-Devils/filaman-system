"""add support_messages.ai_generated (automatic AI reply flag)

Revision ID: d7a3f9b1c640
Revises: c5e8a1d3f927
Create Date: 2026-12-01 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7a3f9b1c640"
down_revision: str | Sequence[str] | None = "c5e8a1d3f927"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("support_messages")}
    if "ai_generated" not in columns:
        op.add_column(
            "support_messages",
            sa.Column("ai_generated", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("support_messages")}
    if "ai_generated" in columns:
        with op.batch_alter_table("support_messages") as batch_op:
            batch_op.drop_column("ai_generated")
