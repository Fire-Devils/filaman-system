import asyncio
import re

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import fdb_http
from app.core.fdb_http import fdb_headers, load_instance_id
from app.models import AppSettings, Base

HEX32 = re.compile(r"^[0-9a-f]{32}\Z")


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch):
    monkeypatch.setattr(fdb_http, "_instance_id", None)


async def _stored(db) -> str | None:
    db.expire_all()
    return await db.scalar(select(AppSettings.instance_id).where(AppSettings.id == 1))


async def _delete_row(db) -> None:
    await db.execute(AppSettings.__table__.delete())
    await db.commit()


@pytest.mark.asyncio
async def test_header_absent_before_and_present_after_load(db_session):
    assert "X-FilaMan-Instance" not in fdb_headers()
    instance_id = await load_instance_id(db_session)
    assert HEX32.match(instance_id)
    assert fdb_headers()["X-FilaMan-Instance"] == instance_id
    assert fdb_headers()["User-Agent"].startswith("FilaMan/")


@pytest.mark.asyncio
async def test_missing_row_creates_row(db_session):
    await _delete_row(db_session)
    instance_id = await load_instance_id(db_session)
    assert HEX32.match(instance_id)
    assert await _stored(db_session) == instance_id


@pytest.mark.asyncio
async def test_null_row_gets_id_and_other_settings_stay(db_session):
    db_session.add(AppSettings(id=1, currency="USD", mcp_enabled=True, instance_id=None))
    await db_session.commit()
    instance_id = await load_instance_id(db_session)
    row = await db_session.get(AppSettings, 1)
    await db_session.refresh(row)
    assert row.instance_id == instance_id
    assert row.currency == "USD"
    assert row.mcp_enabled is True


@pytest.mark.asyncio
async def test_id_stable_across_loads_after_clearing_cache(db_session, monkeypatch):
    first = await load_instance_id(db_session)
    monkeypatch.setattr(fdb_http, "_instance_id", None)
    assert "X-FilaMan-Instance" not in fdb_headers()
    assert await load_instance_id(db_session) == first


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["abc", "G" * 32, "A" * 32, ("a" * 32) + "\n"])
async def test_invalid_stored_value_is_replaced(db_session, bad):
    db_session.add(AppSettings(id=1))
    await db_session.commit()
    await db_session.execute(update(AppSettings).where(AppSettings.id == 1).values(instance_id=bad))
    await db_session.commit()
    instance_id = await load_instance_id(db_session)
    assert HEX32.match(instance_id) and instance_id != bad
    assert await _stored(db_session) == instance_id


@pytest.mark.asyncio
async def test_preferred_id_used_when_valid(db_session):
    await _delete_row(db_session)
    preferred = "0123456789abcdef" * 2
    assert await load_instance_id(db_session, preferred=preferred) == preferred


@pytest_asyncio.fixture
async def file_sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}", connect_args={"timeout": 30})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_row", [False, True])
async def test_parallel_loaders_agree(file_sessions, with_row):
    if with_row:
        async with file_sessions() as db:
            db.add(AppSettings(id=1))
            await db.commit()

    async def load() -> str | None:
        async with file_sessions() as db:
            return await load_instance_id(db)

    results = await asyncio.gather(*(load() for _ in range(6)))
    assert len(set(results)) == 1 and HEX32.match(results[0])
    async with file_sessions() as db:
        assert await _stored(db) == results[0]
        assert len((await db.scalars(select(AppSettings))).all()) == 1


@pytest.mark.asyncio
async def test_instance_id_not_in_app_settings_api(auth_client, db_session):
    client, csrf_token = auth_client
    instance_id = await load_instance_id(db_session)
    got = await client.get("/api/v1/admin/app-settings/")
    put = await client.put(
        "/api/v1/admin/app-settings/", json={"currency": "USD"}, headers={"X-CSRF-Token": csrf_token}
    )
    for response in (got, put):
        assert response.status_code == 200
        assert "instance_id" not in response.json()
        assert instance_id not in response.text
    rejected = await client.put(
        "/api/v1/admin/app-settings/",
        json={"instance_id": "f" * 32},
        headers={"X-CSRF-Token": csrf_token},
    )
    assert rejected.status_code in (200, 422)
    assert await _stored(db_session) == instance_id


@pytest.mark.asyncio
async def test_lifespan_survives_instance_id_failure(monkeypatch, tmp_path):
    from app import main

    async def boom(_db):
        raise RuntimeError("db down")

    monkeypatch.setattr(main, "load_instance_id", boom)
    monkeypatch.setattr(main, "run_migrations", lambda: None)
    monkeypatch.setattr(main, "MANUFACTURER_LOGO_DIR", tmp_path)
    monkeypatch.setattr(main, "_try_primary_lock", lambda: False)
    for name in ("_driver_watchdog", "_display_snapshot_loop", "_firmware_auto_import_loop",
                 "_filamentdb_contributions_loop", "_inventory_snapshot_loop", "_support_sync_loop"):
        async def idle():
            await asyncio.sleep(3600)
        monkeypatch.setattr(main, name, idle)
    async with main.lifespan(main.app):
        pass
    assert "X-FilaMan-Instance" not in fdb_headers()
