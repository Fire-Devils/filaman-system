"""add news_reports and app_settings.news_stats_enabled

Revision ID: f1a7c3d9e052
Revises: e8c4b2a9d716
Create Date: 2026-12-03 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1a7c3d9e052"
down_revision: str | Sequence[str] | None = "e8c4b2a9d716"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("app_settings")}
    if "news_stats_enabled" not in columns:
        op.add_column(
            "app_settings",
            sa.Column("news_stats_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        )
    if "news_stats_key_enc" not in columns:
        op.add_column("app_settings", sa.Column("news_stats_key_enc", sa.Text(), nullable=True))
    if "news_reports" not in inspector.get_table_names():
        op.create_table(
            "news_reports",
            sa.Column("news_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("event", sa.String(length=10), primary_key=True),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "news_reports" in inspector.get_table_names():
        op.drop_table("news_reports")
    existing = {col["name"] for col in inspector.get_columns("app_settings")}
    with op.batch_alter_table("app_settings") as batch_op:
        if "news_stats_key_enc" in existing:
            batch_op.drop_column("news_stats_key_enc")
        if "news_stats_enabled" in existing:
            batch_op.drop_column("news_stats_enabled")
