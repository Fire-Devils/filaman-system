from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

PREVIOUS = "f2a7c9d1b843"
REVISION = "a9c4e2f7b156"


def test_archived_at_backfill_and_downgrade(tmp_path, monkeypatch):
    from app.core.config import settings

    url = f"sqlite:///{tmp_path / 'archive.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    # No ini file: its logging setup would disable the app loggers for later tests.
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    command.upgrade(config, PREVIOUS)
    engine = sa.create_engine(url)
    now = "CURRENT_TIMESTAMP"
    try:
        with engine.begin() as c:
            c.exec_driver_sql(
                f"INSERT INTO manufacturers (id, name, created_at, updated_at) VALUES (1, 'Acme', {now}, {now})"
            )
            c.exec_driver_sql(
                "INSERT INTO filaments (id, manufacturer_id, designation, type, diameter_mm, color_mode, "
                f"record_token, created_at, updated_at) VALUES (1, 1, 'PLA', 'PLA', 1.75, 'single', 'tok1', {now}, {now})"
            )
            for sid, key in ((11, "opened"), (12, "archived")):
                c.exec_driver_sql(
                    "INSERT INTO spool_statuses (id, key, label, sort_order, is_system, created_at, updated_at) "
                    f"VALUES ({sid}, '{key}', '{key}', {sid}, 1, {now}, {now})"
                )
            ids = {
                key: sid
                for sid, key in c.exec_driver_sql("SELECT id, key FROM spool_statuses").all()
            }
            arch, opened = ids["archived"], ids["opened"]
            # 1: archived twice (last event wins), 2: archived without event,
            # 3: unarchived again (stale archive event, must stay NULL), 4: archived by event_type only
            for sid, status in ((1, arch), (2, arch), (3, opened), (4, arch)):
                c.exec_driver_sql(
                    "INSERT INTO spools (id, filament_id, status_id, low_weight_threshold_g, created_at, updated_at) "
                    f"VALUES ({sid}, 1, {status}, 100, '2030-01-01 00:00:00', '2030-01-01 00:00:00')"
                )
            events = [
                (1, 1, "archived", "2026-01-10 10:00:00", arch),
                (2, 1, "opened", "2026-02-01 10:00:00", opened),
                (3, 1, "archived", "2026-03-05 10:00:00", arch),
                (4, 3, "archived", "2026-04-01 10:00:00", arch),
                (5, 4, "archived", "2026-05-01 10:00:00", None),
                (6, 2, "print_consumption", "2026-06-01 10:00:00", None),
            ]
            for eid, sid, etype, at, to_status in events:
                c.exec_driver_sql(
                    "INSERT INTO spool_events (id, spool_id, event_type, event_at, to_status_id, created_at) "
                    f"VALUES ({eid}, {sid}, '{etype}', '{at}', {to_status if to_status else 'NULL'}, {now})"
                )

        command.upgrade(config, REVISION)
        with engine.begin() as c:
            rows = dict(c.exec_driver_sql("SELECT id, archived_at FROM spools").all())
            assert str(rows[1]).startswith("2026-03-05")
            assert rows[2] is None
            assert rows[3] is None
            assert str(rows[4]).startswith("2026-05-01")
            assert "ix_spools_archived_at" in {i["name"] for i in sa.inspect(c).get_indexes("spools")}

        command.downgrade(config, PREVIOUS)
        with engine.begin() as c:
            cols = {col["name"] for col in sa.inspect(c).get_columns("spools")}
            assert "archived_at" not in cols
    finally:
        engine.dispose()
