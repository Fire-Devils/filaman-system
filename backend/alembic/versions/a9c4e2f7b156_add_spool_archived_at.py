"""add spools.archived_at and backfill it from the archive events

Revision ID: a9c4e2f7b156
Revises: f2a7c9d1b843
Create Date: 2026-11-28 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c4e2f7b156"
down_revision: str | Sequence[str] | None = "f2a7c9d1b843"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "ix_spools_archived_at"


def _backfill_archived_at(bind) -> None:
    """archived_at = last event that moved a currently archived spool into 'archived'.

    Spools without such an event stay NULL (never guessed from updated_at).
    """
    statuses = sa.table("spool_statuses", sa.column("id"), sa.column("key"))
    events = sa.table(
        "spool_events",
        sa.column("spool_id"),
        sa.column("event_at", sa.DateTime(timezone=True)),
        sa.column("event_type"),
        sa.column("to_status_id"),
    )
    spools = sa.table(
        "spools",
        sa.column("id"),
        sa.column("status_id"),
        sa.column("archived_at", sa.DateTime(timezone=True)),
    )
    archived_ids = [
        row[0]
        for row in bind.execute(
            sa.select(statuses.c.id).where(statuses.c.key == "archived")
        )
    ]
    if not archived_ids:
        return
    last_archive = (
        sa.select(sa.func.max(events.c.event_at))
        .where(events.c.spool_id == spools.c.id)
        .where(
            sa.or_(
                events.c.to_status_id.in_(archived_ids),
                events.c.event_type == "archived",
            )
        )
        .scalar_subquery()
    )
    bind.execute(
        sa.update(spools)
        .where(spools.c.status_id.in_(archived_ids))
        .values(archived_at=last_archive)
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("spools")}
    if "archived_at" not in columns:
        op.add_column(
            "spools",
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        )
    indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes("spools")}
    if INDEX_NAME not in indexes:
        op.create_index(INDEX_NAME, "spools", ["archived_at"])
    _backfill_archived_at(bind)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    indexes = {idx["name"] for idx in inspector.get_indexes("spools")}
    columns = {col["name"] for col in inspector.get_columns("spools")}
    with op.batch_alter_table("spools") as batch_op:
        if INDEX_NAME in indexes:
            batch_op.drop_index(INDEX_NAME)
        if "archived_at" in columns:
            batch_op.drop_column("archived_at")
