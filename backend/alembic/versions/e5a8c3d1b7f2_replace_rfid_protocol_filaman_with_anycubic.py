"""replace rfid_protocol filaman with openspool

Revision ID: e5a8c3d1b7f2
Revises: d7b2f4a9c1e6
Create Date: 2026-12-12 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e5a8c3d1b7f2"
down_revision: str | Sequence[str] | None = "d7b2f4a9c1e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE app_settings SET rfid_protocol = 'openspool' WHERE rfid_protocol = 'filaman'")


def downgrade() -> None:
    pass
