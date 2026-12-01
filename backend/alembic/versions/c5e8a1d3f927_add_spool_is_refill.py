"""add spools.is_refill (informational refill flag)

Revision ID: c5e8a1d3f927
Revises: add_label_qr_base_url
Create Date: 2026-12-01 19:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5e8a1d3f927"
down_revision: str | Sequence[str] | None = "add_label_qr_base_url"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("spools")}
    if "is_refill" not in columns:
        op.add_column(
            "spools",
            sa.Column(
                "is_refill",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("spools")}
    if "is_refill" in columns:
        with op.batch_alter_table("spools") as batch_op:
            batch_op.drop_column("is_refill")
