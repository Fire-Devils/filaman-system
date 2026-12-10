"""spool_events: never reuse ids on SQLite

Undoing events deletes them. Without AUTOINCREMENT, SQLite hands the highest
deleted id to the next event, so an id the UI has seen (for example as
expected_newest_event_id) could name a different event later. MySQL and
PostgreSQL never reuse ids; only SQLite needs the table rebuilt.

Revision ID: b5d2e8f4a137
Revises: a2b9c4d7e813
Create Date: 2026-12-06 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b5d2e8f4a137"
down_revision: str | Sequence[str] | None = "a2b9c4d7e813"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same names as f2a7c9d1b843, which rebuilt this table before.
NAMING = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}


def _has_autoincrement(bind) -> bool:
    sql = bind.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'spool_events'"
    ).scalar()
    return "AUTOINCREMENT" in (sql or "").upper()


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite" or _has_autoincrement(bind):
        return
    # Copying the rows also records the current highest id in sqlite_sequence.
    with op.batch_alter_table(
        "spool_events",
        recreate="always",
        naming_convention=NAMING,
        table_kwargs={"sqlite_autoincrement": True},
    ):
        pass


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite" or not _has_autoincrement(bind):
        return
    with op.batch_alter_table("spool_events", recreate="always", naming_convention=NAMING):
        pass
