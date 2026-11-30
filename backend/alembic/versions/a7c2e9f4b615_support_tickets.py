"""support tickets (local state), support key in app_settings

Revision ID: a7c2e9f4b615
Revises: f2b8d4a6c931
Create Date: 2026-11-30 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c2e9f4b615"
down_revision: str | Sequence[str] | None = "f2b8d4a6c931"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "support_attachments",
    "support_messages",
    "support_tickets",
    "support_state",
    "support_senders",
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _has_column() -> bool:
    return "support_key_enc" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("app_settings")}


def upgrade() -> None:
    if not _has_column():
        with op.batch_alter_table("app_settings") as batch_op:
            batch_op.add_column(sa.Column("support_key_enc", sa.Text(), nullable=True))

    existing = _tables()
    tz = sa.DateTime(timezone=True)
    if "support_senders" not in existing:
        op.create_table(
            "support_senders",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("sender_ref", sa.String(length=32), nullable=False),
            sa.Column("created_at", tz, nullable=False),
            sa.Column("updated_at", tz, nullable=False),
            sa.UniqueConstraint("user_id", name="uq_support_senders_user_id"),
            sa.UniqueConstraint("sender_ref", name="uq_support_senders_sender_ref"),
        )
    if "support_state" not in existing:
        op.create_table(
            "support_state",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("last_sync_at", tz, nullable=True),
            sa.Column("last_sync_attempt_at", tz, nullable=True),
            sa.Column("since_cursor", tz, nullable=True),
        )
    if "support_tickets" not in existing:
        op.create_table(
            "support_tickets",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("instance_id", sa.String(length=32), nullable=False),
            sa.Column("remote_id", sa.Integer(), nullable=True),
            sa.Column("client_ref", sa.String(length=36), nullable=False),
            sa.Column("type", sa.String(length=20), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("title", sa.String(length=120), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("steps", sa.Text(), nullable=True),
            sa.Column("handbook_key", sa.String(length=100), nullable=True),
            sa.Column("language", sa.String(length=16), nullable=False),
            sa.Column("sender_name", sa.String(length=100), nullable=False),
            sa.Column("fixed_in_version", sa.String(length=40), nullable=True),
            sa.Column("logs_confirmed_at", tz, nullable=True),
            sa.Column("browser_errors", sa.JSON(), nullable=True),
            sa.Column("context_extra", sa.JSON(), nullable=True),
            sa.Column("has_log", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("send_error", sa.JSON(), nullable=True),
            sa.Column("remote_created_at", tz, nullable=True),
            sa.Column("remote_updated_at", tz, nullable=True),
            sa.Column("closed_at", tz, nullable=True),
            sa.Column("read_at", tz, nullable=True),
            sa.Column("created_at", tz, nullable=False),
            sa.Column("updated_at", tz, nullable=False),
            sa.UniqueConstraint("client_ref", name="uq_support_tickets_client_ref"),
        )
        op.create_index("ix_support_tickets_user_id", "support_tickets", ["user_id"])
        op.create_index("ix_support_tickets_remote_id", "support_tickets", ["remote_id"])
        op.create_index("ix_support_tickets_status", "support_tickets", ["status"])
    if "support_messages" not in existing:
        op.create_table(
            "support_messages",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "ticket_id", sa.Integer(), sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False
            ),
            sa.Column("remote_id", sa.Integer(), nullable=True),
            sa.Column("client_ref", sa.String(length=36), nullable=True),
            sa.Column("author", sa.String(length=10), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("state", sa.String(length=10), nullable=False),
            sa.Column("attach_log", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("logs_confirmed_at", tz, nullable=True),
            sa.Column("browser_errors", sa.JSON(), nullable=True),
            sa.Column("send_error", sa.JSON(), nullable=True),
            sa.Column("created_at", tz, nullable=False),
            sa.UniqueConstraint("client_ref", name="uq_support_messages_client_ref"),
        )
        op.create_index("ix_support_messages_ticket_id", "support_messages", ["ticket_id"])
    if "support_attachments" not in existing:
        op.create_table(
            "support_attachments",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "ticket_id", sa.Integer(), sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False
            ),
            sa.Column(
                "message_id", sa.Integer(), sa.ForeignKey("support_messages.id", ondelete="CASCADE"), nullable=True
            ),
            sa.Column("remote_id", sa.Integer(), nullable=True),
            sa.Column("filename", sa.String(length=80), nullable=True),
            sa.Column("content_type", sa.String(length=40), nullable=False),
            sa.Column("size", sa.Integer(), nullable=False),
            sa.Column("width", sa.Integer(), nullable=True),
            sa.Column("height", sa.Integer(), nullable=True),
        )
        op.create_index("ix_support_attachments_ticket_id", "support_attachments", ["ticket_id"])


def downgrade() -> None:
    existing = _tables()
    for table in TABLES:
        if table in existing:
            op.drop_table(table)
    if _has_column():
        with op.batch_alter_table("app_settings") as batch_op:
            batch_op.drop_column("support_key_enc")
