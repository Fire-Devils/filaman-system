from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config

from alembic import command

PREVIOUS = "f1a7c3d9e052"
REVISION = "b5d2e8f4a137"
NOW = "CURRENT_TIMESTAMP"


def _table_sql(connection):
    return connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'spool_events'"
    ).scalar_one()


def _shape(connection):
    inspector = sa.inspect(connection)
    indexes = sorted((i["name"], tuple(i["column_names"])) for i in inspector.get_indexes("spool_events"))
    fks = sorted(
        (tuple(fk["constrained_columns"]), fk["referred_table"], fk["options"].get("ondelete"))
        for fk in inspector.get_foreign_keys("spool_events")
    )
    usage_fks = [
        fk["referred_table"]
        for fk in inspector.get_foreign_keys("print_job_usages")
        if fk["constrained_columns"] == ["spool_event_id"]
    ]
    columns = [c["name"] for c in inspector.get_columns("spool_events")]
    return indexes, fks, usage_fks, columns


def _add_event(connection, event_id=None):
    if event_id is None:
        connection.exec_driver_sql(
            "INSERT INTO spool_events (spool_id, event_type, event_at, created_at) "
            f"VALUES (1, 'print_consumption', {NOW}, {NOW})"
        )
        return connection.exec_driver_sql("SELECT max(id) FROM spool_events").scalar_one()
    connection.exec_driver_sql(
        "INSERT INTO spool_events (id, spool_id, event_type, event_at, created_at) "
        f"VALUES ({event_id}, 1, 'print_consumption', {NOW}, {NOW})"
    )
    return event_id


def test_spool_event_ids_are_not_reused_after_undo(tmp_path, monkeypatch):
    from app.core.config import settings

    url = f"sqlite:///{tmp_path / 'events.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(config, PREVIOUS)
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f"INSERT INTO manufacturers (id, name, created_at, updated_at) VALUES (1, 'Acme', {NOW}, {NOW})"
            )
            connection.exec_driver_sql(
                "INSERT INTO filaments (id, manufacturer_id, designation, type, diameter_mm, color_mode, "
                f"record_token, created_at, updated_at) VALUES (1, 1, 'PLA', 'PLA', 1.75, 'single', 'tok1', {NOW}, {NOW})"
            )
            status_id = connection.exec_driver_sql("SELECT id FROM spool_statuses LIMIT 1").scalar()
            if status_id is None:
                connection.exec_driver_sql(
                    "INSERT INTO spool_statuses (id, key, label, sort_order, is_system, created_at, updated_at) "
                    f"VALUES (1, 'new', 'New', 0, 1, {NOW}, {NOW})"
                )
                status_id = 1
            connection.exec_driver_sql(
                "INSERT INTO spools (id, filament_id, status_id, low_weight_threshold_g, created_at, updated_at) "
                f"VALUES (1, 1, {status_id}, 100, {NOW}, {NOW})"
            )
            _add_event(connection, 1)
            _add_event(connection, 2)
            # Before the migration SQLite hands a deleted top id out again.
            connection.exec_driver_sql("DELETE FROM spool_events WHERE id = 2")
            assert _add_event(connection) == 2
            assert "AUTOINCREMENT" not in _table_sql(connection).upper()
            shape = _shape(connection)

        command.upgrade(config, REVISION)
        with engine.begin() as connection:
            assert "AUTOINCREMENT" in _table_sql(connection).upper()
            assert _shape(connection) == shape
            assert [r[0] for r in connection.exec_driver_sql("SELECT id FROM spool_events ORDER BY id")] == [1, 2]
            assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
            connection.exec_driver_sql("DELETE FROM spool_events WHERE id = 2")
            assert _add_event(connection) == 3
            connection.exec_driver_sql("DELETE FROM spool_events WHERE id = 3")
            assert _add_event(connection) == 4

        command.downgrade(config, PREVIOUS)
        with engine.begin() as connection:
            assert "AUTOINCREMENT" not in _table_sql(connection).upper()
            assert _shape(connection) == shape
            assert [r[0] for r in connection.exec_driver_sql("SELECT id FROM spool_events ORDER BY id")] == [1, 4]
        command.upgrade(config, REVISION)
        with engine.begin() as connection:
            assert "AUTOINCREMENT" in _table_sql(connection).upper()
    finally:
        engine.dispose()


def test_model_creates_spool_events_with_autoincrement():
    from sqlalchemy.schema import CreateTable

    from app.models import SpoolEvent

    ddl = str(CreateTable(SpoolEvent.__table__).compile(dialect=sa.dialects.sqlite.dialect()))
    assert "AUTOINCREMENT" in ddl.upper()
