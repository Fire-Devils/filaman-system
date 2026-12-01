"""Store the installation's label QR base URL."""

import sqlalchemy as sa

from alembic import op

revision = "add_label_qr_base_url"
down_revision = "a7c2e9f4b615"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("app_settings", sa.Column("label_qr_base_url", sa.String(2048), nullable=True))


def downgrade() -> None:
    op.drop_column("app_settings", "label_qr_base_url")
