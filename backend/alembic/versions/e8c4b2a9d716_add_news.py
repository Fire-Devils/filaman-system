"""add news_reads and app_settings.news_enabled

Revision ID: e8c4b2a9d716
Revises: d7a3f9b1c640
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8c4b2a9d716"
down_revision: str | Sequence[str] | None = "d7a3f9b1c640"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("app_settings")}
    if "news_enabled" not in columns:
        op.add_column(
            "app_settings",
            sa.Column("news_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        )
    if "news_reads" not in inspector.get_table_names():
        op.create_table(
            "news_reads",
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("news_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "news_reads" in inspector.get_table_names():
        op.drop_table("news_reads")
    if "news_enabled" in {col["name"] for col in inspector.get_columns("app_settings")}:
        with op.batch_alter_table("app_settings") as batch_op:
            batch_op.drop_column("news_enabled")
