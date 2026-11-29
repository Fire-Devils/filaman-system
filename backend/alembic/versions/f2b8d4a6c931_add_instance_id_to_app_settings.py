"""add instance_id to app_settings

Revision ID: f2b8d4a6c931
Revises: d3f7a1c9b284
Create Date: 2026-11-29 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2b8d4a6c931"
down_revision: str | Sequence[str] | None = "d3f7a1c9b284"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column() -> bool:
    return "instance_id" in {col["name"] for col in sa.inspect(op.get_bind()).get_columns("app_settings")}


def upgrade() -> None:
    if _has_column():
        return
    with op.batch_alter_table("app_settings") as batch_op:
        batch_op.add_column(sa.Column("instance_id", sa.String(length=32), nullable=True))


def downgrade() -> None:
    if not _has_column():
        return
    with op.batch_alter_table("app_settings") as batch_op:
        batch_op.drop_column("instance_id")
