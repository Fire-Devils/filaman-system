import pytest
from sqlalchemy import select

from app.models import Filament, Manufacturer, Spool, SpoolStatus


async def _status(db, key):
    return (await db.execute(select(SpoolStatus).where(SpoolStatus.key == key))).scalar_one()


async def _filament(db, manufacturer_id, designation):
    filament = Filament(
        manufacturer_id=manufacturer_id,
        designation=designation,
        material_type="PETG",
        diameter_mm=1.75,
    )
    db.add(filament)
    await db.commit()
    await db.refresh(filament)
    return filament


async def _spool(db, filament_id, status_key, remaining):
    status = await _status(db, status_key)
    db.add(
        Spool(
            filament_id=filament_id,
            status_id=status.id,
            initial_total_weight_g=1000.0,
            empty_spool_weight_g=250.0,
            remaining_weight_g=remaining,
        )
    )
    await db.commit()


async def _active(client):
    return (await client.get("/api/v1/dashboard/stats")).json()["filament_count_active"]


@pytest.mark.asyncio
async def test_filament_count_active_rules(auth_client, db_session):
    client, _ = auth_client
    maker = Manufacturer(name="Maker")
    db_session.add(maker)
    await db_session.commit()

    baseline = await _active(client)

    weighed = await _filament(db_session, maker.id, "Weighed")
    await _spool(db_session, weighed.id, "opened", 300)

    unknown_new = await _filament(db_session, maker.id, "Unknown new")
    await _spool(db_session, unknown_new.id, "new", None)

    unknown_empty = await _filament(db_session, maker.id, "Unknown empty")
    await _spool(db_session, unknown_empty.id, "empty", None)

    zero = await _filament(db_session, maker.id, "Zero")
    await _spool(db_session, zero.id, "opened", 0)

    archived = await _filament(db_session, maker.id, "Archived")
    await _spool(db_session, archived.id, "archived", 500)

    archived_null = await _filament(db_session, maker.id, "Archived null")
    await _spool(db_session, archived_null.id, "archived", None)

    two = await _filament(db_session, maker.id, "Two spools")
    await _spool(db_session, two.id, "opened", 200)
    await _spool(db_session, two.id, "new", None)

    await _filament(db_session, maker.id, "No spools")

    # counts: weighed, unknown_new, two
    assert await _active(client) == baseline + 3
