"""spools, filaments, manufacturers, locations: never reuse ids on SQLite

Without AUTOINCREMENT, SQLite hands the highest deleted id to the next row, so
the id of a permanently deleted spool, filament, manufacturer or location can
come back for a different record. MySQL and PostgreSQL never reuse ids; only
SQLite needs the tables rebuilt.

These are parent tables: many tables reference them, some with ON DELETE
CASCADE or SET NULL. Rebuilding drops the old table, and with
``PRAGMA foreign_keys=ON`` SQLite would then delete or null out child rows. The
migration therefore refuses to run while foreign keys are enforced (they are
off on the Alembic connection, see alembic/env.py).

Revision ID: c7e3a9f1d542
Revises: b4d8e1a7c3f9
Create Date: 2026-12-16 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c7e3a9f1d542"
down_revision: str | Sequence[str] | None = "b4d8e1a7c3f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("manufacturers", "locations", "filaments", "spools")


def _has_autoincrement(bind, table: str) -> bool:
    sql = bind.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).scalar()
    return "AUTOINCREMENT" in (sql or "").upper()


def _ensure_foreign_keys_off(bind) -> None:
    if bind.exec_driver_sql("PRAGMA foreign_keys").scalar():
        # Only takes effect outside a transaction; check again afterwards.
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    if bind.exec_driver_sql("PRAGMA foreign_keys").scalar():
        raise RuntimeError(
            "PRAGMA foreign_keys is ON: rebuilding parent tables would cascade into child rows. "
            "Run the migration on a connection with foreign keys disabled."
        )


def _rebuild(bind, want_autoincrement: bool) -> None:
    if bind.dialect.name != "sqlite":
        return
    todo = [t for t in TABLES if _has_autoincrement(bind, t) != want_autoincrement]
    if not todo:
        return
    _ensure_foreign_keys_off(bind)
    for table in todo:
        # Copying the rows also records the current highest id in sqlite_sequence.
        kwargs = {"table_kwargs": {"sqlite_autoincrement": True}} if want_autoincrement else {}
        with op.batch_alter_table(table, recreate="always", **kwargs):
            pass


def upgrade() -> None:
    _rebuild(op.get_bind(), True)


def downgrade() -> None:
    _rebuild(op.get_bind(), False)
