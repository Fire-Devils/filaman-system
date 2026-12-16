from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command

PREVIOUS = "b4d8e1a7c3f9"
REVISION = "c7e3a9f1d542"
NOW = "CURRENT_TIMESTAMP"
TABLES = ("manufacturers", "locations", "filaments", "spools")


def _sql(connection, table):
    return connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).scalar_one()


def _shape(connection):
    inspector = sa.inspect(connection)
    out = {}
    for table in TABLES:
        out[table] = (
            [c["name"] for c in inspector.get_columns(table)],
            sorted((i["name"], tuple(i["column_names"]), i["unique"]) for i in inspector.get_indexes(table)),
            sorted(
                (tuple(f["constrained_columns"]), f["referred_table"], f["options"].get("ondelete"))
                for f in inspector.get_foreign_keys(table)
            ),
            sorted(tuple(u["column_names"]) for u in inspector.get_unique_constraints(table)),
        )
    return out


def _children(connection):
    return {
        "spool_events": connection.exec_driver_sql("SELECT id, spool_id FROM spool_events ORDER BY id").all(),
        "label_print_requests": connection.exec_driver_sql(
            "SELECT id, spool_id, filament_id FROM label_print_requests ORDER BY id"
        ).all(),
        "filament_colors": connection.exec_driver_sql(
            "SELECT id, filament_id FROM filament_colors ORDER BY id"
        ).all(),
    }


def _seed(connection):
    x = connection.exec_driver_sql
    x(f"INSERT INTO manufacturers (id, name, created_at, updated_at) VALUES (1, 'Acme', {NOW}, {NOW})")
    x(f"INSERT INTO locations (id, name, created_at, updated_at) VALUES (1, 'Shelf', {NOW}, {NOW})")
    x(
        "INSERT INTO filaments (id, manufacturer_id, designation, type, diameter_mm, color_mode, "
        f"record_token, created_at, updated_at) VALUES (1, 1, 'PLA', 'PLA', 1.75, 'single', 'tok1', {NOW}, {NOW})"
    )
    status_id = x("SELECT id FROM spool_statuses LIMIT 1").scalar()
    if status_id is None:
        x(
            "INSERT INTO spool_statuses (id, key, label, sort_order, is_system, created_at, updated_at) "
            f"VALUES (1, 'new', 'New', 0, 1, {NOW}, {NOW})"
        )
        status_id = 1
    for spool_id in (1, 2):
        x(
            "INSERT INTO spools (id, filament_id, status_id, low_weight_threshold_g, created_at, updated_at) "
            f"VALUES ({spool_id}, 1, {status_id}, 100, {NOW}, {NOW})"
        )
    x(
        "INSERT INTO spool_events (id, spool_id, event_type, event_at, created_at) "
        f"VALUES (1, 1, 'print_consumption', {NOW}, {NOW})"
    )
    x(f"INSERT INTO colors (id, name, hex_code, record_token, created_at, updated_at) VALUES (1, 'Red', '#ff0000', 'ctok', {NOW}, {NOW})")
    x(f"INSERT INTO filament_colors (id, filament_id, color_id, position, created_at) VALUES (1, 1, 1, 0, {NOW})")
    # user_id is not enforced here: this connection has foreign keys off.
    x("INSERT INTO label_print_requests (id, spool_id, user_id) VALUES (1, 1, 99)")
    x("INSERT INTO label_print_requests (id, filament_id, user_id) VALUES (2, 1, 99)")


@pytest.fixture
def migrated_env(tmp_path, monkeypatch):
    from app.core.config import settings

    url = f"sqlite:///{tmp_path / 'core.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    config = Config()  # no ini: its logging setup would silence app loggers for later tests
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    command.upgrade(config, PREVIOUS)
    engine = sa.create_engine(url)
    yield config, engine
    engine.dispose()


def test_core_tables_keep_children_and_stop_reusing_ids(migrated_env):
    config, engine = migrated_env
    with engine.begin() as connection:
        _seed(connection)
        for table in TABLES:
            assert "AUTOINCREMENT" not in _sql(connection, table).upper()
        shape = _shape(connection)
        children = _children(connection)
        assert children["spool_events"] == [(1, 1)]

    command.upgrade(config, REVISION)
    with engine.begin() as connection:
        for table in TABLES:
            assert "AUTOINCREMENT" in _sql(connection, table).upper()
        assert _shape(connection) == shape
        # Nothing cascaded or was set to NULL while the parents were rebuilt.
        assert _children(connection) == children
        # Only the dummy user_id of the seed rows may dangle.
        assert {row[2] for row in connection.exec_driver_sql("PRAGMA foreign_key_check")} <= {"users"}
        sequences = dict(connection.exec_driver_sql("SELECT name, seq FROM sqlite_sequence").all())
        assert sequences["spools"] == 2
        assert sequences["filaments"] == 1
        assert sequences["manufacturers"] == 1
        assert sequences["locations"] == 1

    command.downgrade(config, PREVIOUS)
    with engine.begin() as connection:
        for table in TABLES:
            assert "AUTOINCREMENT" not in _sql(connection, table).upper()
        assert _shape(connection) == shape
        assert _children(connection) == children
    command.upgrade(config, REVISION)


@pytest.mark.parametrize("table", TABLES)
def test_deleted_top_id_is_not_reused(migrated_env, table):
    config, engine = migrated_env
    command.upgrade(config, REVISION)
    x_new = {
        "manufacturers": lambda c, n: c.exec_driver_sql(
            f"INSERT INTO manufacturers (name, created_at, updated_at) VALUES ('{n}', {NOW}, {NOW})"
        ),
        "locations": lambda c, n: c.exec_driver_sql(
            f"INSERT INTO locations (name, created_at, updated_at) VALUES ('{n}', {NOW}, {NOW})"
        ),
        "filaments": lambda c, n: c.exec_driver_sql(
            "INSERT INTO filaments (manufacturer_id, designation, type, diameter_mm, color_mode, "
            f"record_token, created_at, updated_at) VALUES (1, 'P', 'PLA', 1.75, 'single', '{n}', {NOW}, {NOW})"
        ),
        "spools": lambda c, n: c.exec_driver_sql(
            "INSERT INTO spools (filament_id, status_id, low_weight_threshold_g, created_at, updated_at) "
            f"VALUES (1, 1, 100, {NOW}, {NOW})"
        ),
    }
    with engine.begin() as connection:
        connection.exec_driver_sql(f"INSERT INTO manufacturers (id, name, created_at, updated_at) VALUES (1, 'A', {NOW}, {NOW})")
        x_new["filaments"](connection, "t0")
        if connection.exec_driver_sql("SELECT count(*) FROM spool_statuses").scalar() == 0:
            connection.exec_driver_sql(
                "INSERT INTO spool_statuses (id, key, label, sort_order, is_system, created_at, updated_at) "
                f"VALUES (1, 'new', 'New', 0, 1, {NOW}, {NOW})"
            )
        existing = connection.exec_driver_sql(f"SELECT max(id) FROM {table}").scalar() or 0
        x_new[table](connection, "t1")
        top = connection.exec_driver_sql(f"SELECT max(id) FROM {table}").scalar()
        assert top > existing
        connection.exec_driver_sql(f"DELETE FROM {table} WHERE id = {top}")
        x_new[table](connection, "t2")
        assert connection.exec_driver_sql(f"SELECT max(id) FROM {table}").scalar() > top


def test_children_survive_even_if_connections_enforce_foreign_keys(migrated_env):
    config, engine = migrated_env
    with engine.begin() as connection:
        _seed(connection)
        children = _children(connection)
    from sqlalchemy import event

    @event.listens_for(sa.engine.Engine, "connect")
    def _fk_on(dbapi_connection, record):
        dbapi_connection.isolation_level = None
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    try:
        command.upgrade(config, REVISION)
    finally:
        event.remove(sa.engine.Engine, "connect", _fk_on)
    with engine.begin() as connection:
        assert "AUTOINCREMENT" in _sql(connection, "spools").upper()
        assert _children(connection) == children


def test_models_create_tables_with_autoincrement():
    from sqlalchemy.schema import CreateTable

    from app.models import Filament, Location, Manufacturer, Spool

    for model in (Spool, Filament, Manufacturer, Location):
        ddl = str(CreateTable(model.__table__).compile(dialect=sa.dialects.sqlite.dialect()))
        assert "AUTOINCREMENT" in ddl.upper()
