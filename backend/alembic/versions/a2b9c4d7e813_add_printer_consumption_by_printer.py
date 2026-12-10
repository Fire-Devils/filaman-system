"""add printers.consumption_by_printer

Revision ID: a2b9c4d7e813
Revises: f1a7c3d9e052
Create Date: 2026-12-06 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a2b9c4d7e813"
down_revision: str | Sequence[str] | None = "f1a7c3d9e052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {col["name"] for col in inspector.get_columns("printers")}
    if "consumption_by_printer" not in columns:
        with op.batch_alter_table("printers") as batch:
            batch.add_column(sa.Column("consumption_by_printer", sa.Boolean(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {col["name"] for col in inspector.get_columns("printers")}
    if "consumption_by_printer" in columns:
        with op.batch_alter_table("printers") as batch:
            batch.drop_column("consumption_by_printer")
