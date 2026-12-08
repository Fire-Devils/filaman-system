"""Local state of support tickets sent to the FilaMan-DB (contract: docs/support-messages.md).

Everything here is local to this installation: none of these tables is part of a
backup export. A ticket belongs to exactly one local user.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, TZDateTime


class SupportSender(Base, TimestampMixin):
    """Random pseudonym of a local user towards the FilaMan-DB (never the user id)."""

    __tablename__ = "support_senders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    sender_ref: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)


class SupportState(Base):
    """Single row (id=1): last sync and the cross-worker 60 s lock of the manual sync."""

    __tablename__ = "support_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    last_sync_attempt_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    # ``server_time`` of the last complete sync, used as ``since`` of the next one.
    since_cursor: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)


class SupportTicket(Base, TimestampMixin):
    __tablename__ = "support_tickets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Instance ID the ticket was sent with; differs from the current one after a re-setup.
    instance_id: Mapped[str] = mapped_column(String(32), nullable=False)
    remote_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    client_ref: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    # "draft" (not accepted by the FilaMan-DB yet) or the status of the FilaMan-DB.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", index=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    steps: Mapped[str | None] = mapped_column(Text, nullable=True)
    handbook_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    sender_name: Mapped[str] = mapped_column(String(100), nullable=False)
    fixed_in_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    logs_confirmed_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    # Browser errors of a draft, kept until the ticket is sent (then cleared).
    browser_errors: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    # Page path and request ID the user reported a problem from (validated).
    context_extra: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    has_log: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    send_error: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    remote_created_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    remote_updated_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    # Replies of the support newer than this are unread.
    read_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)


class SupportMessage(Base):
    __tablename__ = "support_messages"
    __table_args__ = (UniqueConstraint("client_ref", name="uq_support_messages_client_ref"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    remote_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_ref: Mapped[str | None] = mapped_column(String(36), nullable=True)
    author: Mapped[str] = mapped_column(String(10), nullable=False)  # sender | support
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # draft = not accepted by the FilaMan-DB yet (sender messages only)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default="sent")
    attach_log: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Automatic AI reply of the support (set by the FilaMan-DB, support messages only).
    ai_generated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    logs_confirmed_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    browser_errors: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    send_error: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)


class SupportAttachment(Base):
    __tablename__ = "support_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("support_messages.id", ondelete="CASCADE"), nullable=True
    )
    remote_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Name of the local copy in DATA_DIR/support_attachments (drafts only).
    filename: Mapped[str | None] = mapped_column(String(80), nullable=True)
    content_type: Mapped[str] = mapped_column(String(40), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # File name shown for JSON data files (screenshots have none).
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
