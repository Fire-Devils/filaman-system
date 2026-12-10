"""Spools without a stored weight count as the nominal filament weight when status is 'new'."""

from datetime import date

import pytest
from app.models import Filament, Location, Manufacturer, Spool, SpoolStatus
from app.services.inventory_snapshots import current_inventory, record_inventory_snapshot
from sqlalchemy import select

STATS = "/api/v1/dashboard/stats?include_totals=true&include_valuation=true"


async def _setup(db, nominal=1000.0, material="PETG-CF"):
    maker = Manufacturer(name=f"Maker {material}")
    db.add(maker)
    await db.commit()
    fil = Filament(
        manufacturer_id=maker.id,
        designation="Black",
        material_type=material,
        diameter_mm=1.75,
        raw_material_weight_g=nominal,
    )
    db.add(fil)
    await db.commit()
    return maker, fil


async def _spool(db, fil, status_key, remaining, location_id=None, initial=None):
    status = (
        await db.execute(select(SpoolStatus).where(SpoolStatus.key == status_key))
    ).scalar_one()
    db.add(
        Spool(
            filament_id=fil.id,
            status_id=status.id,
            remaining_weight_g=remaining,
            initial_total_weight_g=initial,
            location_id=location_id,
        )
    )
    await db.commit()


async def _stats(client):
    return (await client.get(STATS)).json()


@pytest.mark.asyncio
async def test_inferred_new_spool_counts_everywhere(auth_client, db_session):
    client, _ = auth_client
    maker, fil = await _setup(db_session)
    loc = Location(name="Shelf")
    db_session.add(loc)
    await db_session.commit()
    for remaining in (1000.0, 1000.0, 1000.0, None):
        await _spool(db_session, fil, "new", remaining, loc.id)
    await _spool(db_session, fil, "archived", None, loc.id)

    stats = await _stats(client)
    assert stats["filament_stats"] == [
        {"filament_type": "PETG-CF", "spool_count": 4, "total_weight_g": 4000.0}
    ]
    assert stats["spool_distribution"]["full"] == 1  # inferred; stored ones lack initial weight
    assert stats["spool_distribution"]["normal"] == 3
    assert stats["manufacturers_with_spools"][0]["spool_count"] == 4
    locs = (await client.get("/api/v1/dashboard/locations")).json()
    shelf = next(row for row in locs if row["location_name"] == "Shelf")
    assert (shelf["spool_count"], shelf["total_weight_g"]) == (4, 4000.0)

    snap = await record_inventory_snapshot(db_session, date(2026, 5, 4))
    assert snap.total_weight_g == 4000.0
    assert (await current_inventory(db_session)).total_weight_g == 4000.0


@pytest.mark.asyncio
async def test_null_weight_not_inferred_for_other_status_or_no_nominal(auth_client, db_session):
    client, _ = auth_client
    _, fil = await _setup(db_session)
    await _spool(db_session, fil, "opened", None)
    _, bare = await _setup(db_session, nominal=None, material="PLA")
    await _spool(db_session, bare, "new", None)

    stats = await _stats(client)
    assert stats["filament_stats"] == []
    assert stats["manufacturers_with_spools"] == []
    assert sum(stats["spool_distribution"].values()) == 0
    assert (await current_inventory(db_session)).total_weight_g == 0


@pytest.mark.asyncio
async def test_stored_weights_unchanged(auth_client, db_session):
    client, _ = auth_client
    _, fil = await _setup(db_session)
    await _spool(db_session, fil, "opened", 400.0, initial=1000.0)
    await _spool(db_session, fil, "new", 1000.0, initial=1000.0)
    await _spool(db_session, fil, "empty", 0.0)

    stats = await _stats(client)
    assert stats["filament_stats"][0]["spool_count"] == 2
    assert stats["filament_stats"][0]["total_weight_g"] == 1400.0
    dist = stats["spool_distribution"]
    assert (dist["empty"], dist["full"], dist["normal"]) == (1, 1, 1)
    assert (await current_inventory(db_session)).total_weight_g == 1400.0
