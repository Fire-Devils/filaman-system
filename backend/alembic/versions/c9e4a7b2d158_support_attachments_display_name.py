"""add support_attachments.display_name (file name of JSON data files)

Revision ID: c9e4a7b2d158
Revises: b5d2e8f4a137
Create Date: 2026-12-08 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e4a7b2d158"
down_revision: str | Sequence[str] | None = "b5d2e8f4a137"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns() -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns("support_attachments")}


def upgrade() -> None:
    if "display_name" not in _columns():
        op.add_column("support_attachments", sa.Column("display_name", sa.String(length=120), nullable=True))


def downgrade() -> None:
    if "display_name" in _columns():
        with op.batch_alter_table("support_attachments") as batch_op:
            batch_op.drop_column("display_name")
