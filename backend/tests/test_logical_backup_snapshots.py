"""Logical backups keep one snapshot and distinguish full restores."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1 import system
from app.models import Base, Filament, InstalledPlugin, Manufacturer, User


@pytest.mark.parametrize("marker", ["exported", "legacy", "complete", "inventory_with_core_tables"])
async def test_inventory_json_cannot_replace_accounts(
    auth_client, db_engine, tmp_path, monkeypatch, marker
):
    monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
    client, csrf = auth_client
    exported = await client.get("/api/v1/admin/system/backup/export-inventory")
    assert exported.status_code == 200
    payload = exported.json()
    if marker == "legacy":
        payload["metadata"].pop("kind", None)
    elif marker == "complete":
        payload["metadata"]["kind"] = "complete"
    elif marker == "inventory_with_core_tables":
        payload["metadata"]["kind"] = "inventory"
        payload["data"].update(users=[], roles=[], permissions=[], spool_statuses=[])

    async with AsyncSession(db_engine) as fresh:
        users = await fresh.scalar(select(func.count(User.id)))
    assert users
    response = await client.post(
        "/api/v1/admin/system/backup/import",
        files={"file": ("inventory.json", json.dumps(payload), "application/json")},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422, response.text
    async with AsyncSession(db_engine) as fresh:
        assert await fresh.scalar(select(func.count(User.id))) == users
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("operation", ["complete", "inventory", "automatic"])
async def test_export_keeps_snapshot_across_table_reads(tmp_path, monkeypatch, operation):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stock.db'}")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("CREATE TABLE alembic_version (version_num TEXT)"))
        original_stream = AsyncSession.stream

        async def stream_with_concurrent_write(db, statement):
            entity = statement.column_descriptions[0]["entity"]
            if entity is InstalledPlugin:
                async with AsyncSession(engine) as writer:
                    writer.add(InstalledPlugin(
                        plugin_key="during-export", name="New plugin", version="1", installed_by=1
                    ))
                    await writer.commit()
            if entity is Filament:
                async with AsyncSession(engine) as writer:
                    maker = Manufacturer(name="New brand")
                    writer.add(maker)
                    await writer.flush()
                    writer.add(Filament(
                        manufacturer_id=maker.id, designation="New PLA", material_type="PLA", diameter_mm=1.75
                    ))
                    await writer.commit()
            return await original_stream(db, statement)

        monkeypatch.setattr(AsyncSession, "stream", stream_with_concurrent_write)
        monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
        principal = SimpleNamespace(user_id=1, is_superadmin=True)
        async with AsyncSession(engine) as caller:
            if operation == "automatic":
                path = await system._create_auto_backup(caller)
                records = [json.loads(line) for line in path.read_text().splitlines()]
                assert not any(record.get("table") == "filaments" for record in records)
            else:
                route = system.export_backup if operation == "complete" else system.export_inventory_backup
                response = await route(caller, principal, format="json")
                try:
                    payload = json.loads(response.path.read_text())
                finally:
                    response.path.unlink()
                assert not payload["data"]["filaments"]
                if operation == "complete":
                    assert not payload["metadata"]["plugins"]
                    assert not payload["data"]["installed_plugins"]
                assert payload["metadata"]["kind"] == operation
        async with AsyncSession(engine) as fresh:
            assert await fresh.scalar(select(func.count(Filament.id))) == 1
    finally:
        await engine.dispose()


async def test_export_leaves_callers_pending_transaction_open(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stock.db'}")
    try:
        async with engine.begin() as setup:
            await setup.execute(text("PRAGMA journal_mode=WAL"))
            await setup.run_sync(Base.metadata.create_all)
        monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
        async with engine.connect() as connection, AsyncSession(connection) as caller:
            caller.add(Manufacturer(name="Uncommitted"))
            await caller.flush()
            snapshot = await system._create_auto_backup(caller)
            records = [json.loads(line) for line in snapshot.read_text().splitlines()]
            assert not any(record.get("table") == "manufacturers" for record in records)
            assert await caller.scalar(select(Manufacturer.name)) == "Uncommitted"
            await caller.rollback()
        async with AsyncSession(engine) as fresh:
            assert await fresh.scalar(select(Manufacturer.name)) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["complete", "inventory"])
@pytest.mark.parametrize("format", ["jsonl", "json"])
async def test_backup_round_trips_inventory_snapshot_date(
    auth_client, db_session, tmp_path, monkeypatch, kind, format
):
    from datetime import date

    from app.models import InventorySnapshot

    monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
    db_session.add(
        InventorySnapshot(
            snapshot_date=date(2026, 11, 20),
            spool_count=7,
            total_weight_g=1234.5,
            stock_value=42.0,
            purchase_value=50.0,
        )
    )
    await db_session.commit()
    client, token = auth_client
    suffix = "" if kind == "complete" else "-inventory"
    exported = await client.get(f"/api/v1/admin/system/backup/export{suffix}?format={format}")
    assert exported.status_code == 200, exported.text
    response = await client.post(
        f"/api/v1/admin/system/backup/import{suffix}",
        files={"file": (f"backup.{format}", exported.content, exported.headers["content-type"])},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 200, response.text
    db_session.expire_all()
    row = (await db_session.scalars(select(InventorySnapshot))).one()
    assert row.snapshot_date == date(2026, 11, 20)
    assert type(row.snapshot_date) is date
    assert (row.spool_count, row.total_weight_g, row.stock_value, row.purchase_value) == (
        7,
        1234.5,
        42.0,
        50.0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["jsonl", "json"])
async def test_backup_round_trips_and_old_backups_lack_archived_at(
    auth_client, db_session, tmp_path, monkeypatch, format
):
    from datetime import datetime, timezone

    from app.models import Spool, SpoolStatus

    monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
    mfr = Manufacturer(name="Acme")
    db_session.add(mfr)
    await db_session.flush()
    fil = Filament(manufacturer_id=mfr.id, designation="PLA", material_type="PLA", diameter_mm=1.75)
    db_session.add(fil)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "archived"))
    stamp = datetime(2026, 3, 5, 10, 30, tzinfo=timezone.utc)
    db_session.add(Spool(id=1, filament_id=fil.id, status_id=status.id, archived_at=stamp))
    await db_session.commit()

    client, token = auth_client
    exported = await client.get(f"/api/v1/admin/system/backup/export-inventory?format={format}")
    assert exported.status_code == 200, exported.text

    async def restore(content):
        response = await client.post(
            "/api/v1/admin/system/backup/import-inventory",
            files={"file": (f"backup.{format}", content, exported.headers["content-type"])},
            headers={"X-CSRF-Token": token},
        )
        assert response.status_code == 200, response.text
        db_session.expire_all()
        return (await db_session.scalars(select(Spool))).one()

    assert (await restore(exported.content)).archived_at == stamp

    # An old backup has no archived_at key at all.
    if format == "json":
        payload = json.loads(exported.content)
        for row in payload["data"]["spools"]:
            row.pop("archived_at")
        old = json.dumps(payload).encode()
    else:
        lines = []
        for line in exported.content.decode().splitlines():
            record = json.loads(line)
            if record.get("table") == "spools" and "row" in record:
                record["row"].pop("archived_at", None)
            elif isinstance(record.get("data"), dict) and "archived_at" in record["data"]:
                record["data"].pop("archived_at")
            lines.append(json.dumps(record))
        old = ("\n".join(lines) + "\n").encode()
    assert b"archived_at" not in old
    assert (await restore(old)).archived_at is None
