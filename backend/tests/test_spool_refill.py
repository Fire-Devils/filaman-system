import pytest

from tests.test_spools import (
    _create_filament,
    _create_manufacturer,
    _create_spool,
    _get_status,
)


def _h(csrf):
    return {"X-CSRF-Token": csrf}


async def _filament(db_session):
    maker = await _create_manufacturer(db_session, name="Refill Maker")
    return await _create_filament(db_session, maker.id, designation="Refill PLA")


@pytest.mark.asyncio
async def test_create_default_true_and_false(auth_client, db_session):
    client, csrf = auth_client
    fil = await _filament(db_session)
    plain = await client.post("/api/v1/spools", json={"filament_id": fil.id}, headers=_h(csrf))
    assert plain.status_code == 201
    assert plain.json()["is_refill"] is False
    refill = await client.post(
        "/api/v1/spools", json={"filament_id": fil.id, "is_refill": True}, headers=_h(csrf)
    )
    assert refill.json()["is_refill"] is True
    explicit = await client.post(
        "/api/v1/spools", json={"filament_id": fil.id, "is_refill": False}, headers=_h(csrf)
    )
    assert explicit.json()["is_refill"] is False


@pytest.mark.asyncio
async def test_update_both_ways_and_keeps_when_omitted_or_null(auth_client, db_session):
    client, csrf = auth_client
    fil = await _filament(db_session)
    status = await _get_status(db_session, "new")
    spool = await _create_spool(db_session, fil.id, status.id)
    url = f"/api/v1/spools/{spool.id}"

    r = await client.patch(url, json={"is_refill": True}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["is_refill"] is True
    r = await client.patch(url, json={"lot_number": "L1"}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["is_refill"] is True
    r = await client.patch(url, json={"is_refill": None}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["is_refill"] is True
    r = await client.patch(url, json={"is_refill": False}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["is_refill"] is False
    r = await client.patch(url, json={"is_refill": None}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["is_refill"] is False


@pytest.mark.asyncio
async def test_bulk_create_carries_flag(auth_client, db_session):
    client, csrf = auth_client
    fil = await _filament(db_session)
    r = await client.post(
        "/api/v1/spools/bulk",
        json={"filament_id": fil.id, "quantity": 3, "is_refill": True},
        headers=_h(csrf),
    )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    items = body if isinstance(body, list) else body.get("items") or body.get("spools")
    assert len(items) == 3 and all(i["is_refill"] is True for i in items)


@pytest.mark.asyncio
async def test_list_filter(auth_client, db_session):
    client, _ = auth_client
    fil = await _filament(db_session)
    status = await _get_status(db_session, "new")
    a = await _create_spool(db_session, fil.id, status.id, is_refill=True)
    b = await _create_spool(db_session, fil.id, status.id)

    async def ids(query):
        r = await client.get(f"/api/v1/spools?page_size=50{query}")
        assert r.status_code == 200
        return {i["id"] for i in r.json()["items"]}

    assert {a.id, b.id} <= await ids("")
    yes = await ids("&is_refill=true")
    assert a.id in yes and b.id not in yes
    no = await ids("&is_refill=false")
    assert b.id in no and a.id not in no


@pytest.mark.asyncio
async def test_weight_and_stock_identical(auth_client, db_session):
    client, _ = auth_client
    fil = await _filament(db_session)
    status = await _get_status(db_session, "new")
    normal = await _create_spool(db_session, fil.id, status.id)
    refill = await _create_spool(db_session, fil.id, status.id, is_refill=True)
    n = (await client.get(f"/api/v1/spools/{normal.id}")).json()
    r = (await client.get(f"/api/v1/spools/{refill.id}")).json()
    assert n["remaining_weight_g"] == r["remaining_weight_g"] == 750.0
    assert n["empty_spool_weight_g"] == r["empty_spool_weight_g"]

    stats = (await client.get("/api/v1/dashboard/stats?include_totals=true")).json()
    row = next(x for x in stats["filament_stats"] if x["filament_type"] == fil.material_type)
    assert row["spool_count"] == 2 and row["total_weight_g"] == 1500.0
