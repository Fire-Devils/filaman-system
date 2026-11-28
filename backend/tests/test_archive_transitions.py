"""archived_at and the single transition event on every path into/out of 'archived'."""

from datetime import datetime, timezone

import pytest
from app.models import Filament, Manufacturer, Spool, SpoolEvent, SpoolStatus
from app.services.spool_service import SpoolService
from sqlalchemy import func, select

STAMP = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)


async def _status(db, key):
    return await db.scalar(select(SpoolStatus).where(SpoolStatus.key == key))


async def _make(db, key="opened", archived_at=None, count=1):
    mfr = Manufacturer(name=f"M{datetime.now().timestamp()}")
    db.add(mfr)
    await db.flush()
    fil = Filament(manufacturer_id=mfr.id, designation="PLA", material_type="PLA", diameter_mm=1.75)
    db.add(fil)
    await db.flush()
    status = await _status(db, key)
    spools = []
    for _ in range(count):
        spool = Spool(
            filament_id=fil.id, status_id=status.id, remaining_weight_g=500.0, archived_at=archived_at
        )
        db.add(spool)
        spools.append(spool)
    await db.commit()
    return spools if count > 1 else spools[0]


async def _events(db, spool_id):
    return (
        await db.execute(select(SpoolEvent).where(SpoolEvent.spool_id == spool_id).order_by(SpoolEvent.id))
    ).scalars().all()


async def _reload(db, spool):
    await db.refresh(spool)
    return spool


def _h(csrf):
    return {"X-CSRF-Token": csrf}


@pytest.mark.asyncio
async def test_patch_archive_and_restore(auth_client, db_session):
    client, csrf = auth_client
    spool = await _make(db_session)
    arch, opened = await _status(db_session, "archived"), await _status(db_session, "opened")

    r = await client.patch(f"/api/v1/spools/{spool.id}", json={"status_id": arch.id}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["archived_at"] is not None
    await _reload(db_session, spool)
    first = spool.archived_at
    events = await _events(db_session, spool.id)
    assert [e.event_type for e in events] == ["archived"]
    assert events[0].to_status_id == arch.id and events[0].from_status_id == opened.id
    assert events[0].user_id is not None

    # Archiving again changes nothing.
    r = await client.patch(f"/api/v1/spools/{spool.id}", json={"status_id": arch.id}, headers=_h(csrf))
    assert r.status_code == 200
    await _reload(db_session, spool)
    assert spool.archived_at == first
    assert len(await _events(db_session, spool.id)) == 1

    r = await client.patch(f"/api/v1/spools/{spool.id}", json={"status_id": opened.id}, headers=_h(csrf))
    assert r.json()["archived_at"] is None
    await _reload(db_session, spool)
    assert spool.archived_at is None
    assert [e.event_type for e in await _events(db_session, spool.id)] == ["archived", "opened"]


@pytest.mark.asyncio
async def test_patch_without_status_change_writes_no_event(auth_client, db_session):
    client, csrf = auth_client
    spool = await _make(db_session)
    opened = await _status(db_session, "opened")
    await client.patch(
        f"/api/v1/spools/{spool.id}", json={"status_id": opened.id, "lot_number": "X"}, headers=_h(csrf)
    )
    assert await _events(db_session, spool.id) == []


@pytest.mark.asyncio
async def test_archived_at_cannot_be_set_through_payload(auth_client, db_session):
    client, csrf = auth_client
    spool = await _make(db_session)
    await client.patch(
        f"/api/v1/spools/{spool.id}", json={"archived_at": "2020-01-01T00:00:00Z"}, headers=_h(csrf)
    )
    await _reload(db_session, spool)
    assert spool.archived_at is None


@pytest.mark.asyncio
async def test_bulk_patch_status(auth_client, db_session):
    client, csrf = auth_client
    kept = datetime(2025, 5, 5, tzinfo=timezone.utc)
    a, b = await _make(db_session, count=2)
    c = await _make(db_session, key="archived", archived_at=kept)
    arch, opened = await _status(db_session, "archived"), await _status(db_session, "opened")

    r = await client.patch(
        "/api/v1/spools/bulk", json={"spool_ids": [a.id, b.id, c.id], "status_id": arch.id}, headers=_h(csrf)
    )
    assert r.status_code == 200
    for s in (a, b, c):
        await _reload(db_session, s)
    assert a.archived_at is not None and b.archived_at is not None
    assert c.archived_at == kept
    assert len(await _events(db_session, a.id)) == 1
    assert len(await _events(db_session, c.id)) == 0

    r = await client.patch(
        "/api/v1/spools/bulk", json={"spool_ids": [a.id], "status_id": opened.id}, headers=_h(csrf)
    )
    await _reload(db_session, a)
    assert a.archived_at is None
    assert [e.event_type for e in await _events(db_session, a.id)] == ["archived", "opened"]


@pytest.mark.asyncio
async def test_bulk_delete_non_permanent_archives(auth_client, db_session):
    client, csrf = auth_client
    kept = datetime(2025, 5, 5, tzinfo=timezone.utc)
    a = await _make(db_session)
    c = await _make(db_session, key="archived", archived_at=kept)
    r = await client.request(
        "DELETE", "/api/v1/spools/bulk", json={"spool_ids": [a.id, c.id]}, headers=_h(csrf)
    )
    assert r.status_code == 200 and r.json()["count"] == 2
    await _reload(db_session, a)
    await _reload(db_session, c)
    assert a.archived_at is not None and c.archived_at == kept
    assert len(await _events(db_session, a.id)) == 1
    assert len(await _events(db_session, c.id)) == 0


@pytest.mark.asyncio
async def test_delete_single_archives(auth_client, db_session):
    client, csrf = auth_client
    a = await _make(db_session)
    assert (await client.delete(f"/api/v1/spools/{a.id}", headers=_h(csrf))).status_code == 204
    await _reload(db_session, a)
    assert a.archived_at is not None
    first = a.archived_at
    assert (await client.delete(f"/api/v1/spools/{a.id}", headers=_h(csrf))).status_code == 204
    await _reload(db_session, a)
    assert a.archived_at == first
    assert len(await _events(db_session, a.id)) == 1


@pytest.mark.asyncio
async def test_create_directly_as_archived_sets_date_without_event(auth_client, db_session):
    client, csrf = auth_client
    spool = await _make(db_session)
    arch = await _status(db_session, "archived")
    body = {"filament_id": spool.filament_id, "status_id": arch.id}
    r = await client.post("/api/v1/spools", json=body, headers=_h(csrf))
    assert r.status_code == 201 and r.json()["archived_at"] is not None
    assert await _events(db_session, r.json()["id"]) == []
    r = await client.post("/api/v1/spools/bulk", json={**body, "quantity": 2}, headers=_h(csrf))
    assert r.status_code == 201
    assert all(item["archived_at"] is not None for item in r.json())
    r = await client.post("/api/v1/spools", json={"filament_id": spool.filament_id}, headers=_h(csrf))
    assert r.json()["archived_at"] is None


@pytest.mark.asyncio
async def test_status_endpoints_set_keep_and_clear(auth_client, db_session):
    client, csrf = auth_client
    a = await _make(db_session)
    r = await client.post(f"/api/v1/spools/{a.id}/status", json={"status": "archived"}, headers=_h(csrf))
    assert r.status_code == 200
    await _reload(db_session, a)
    first = a.archived_at
    assert first is not None
    # Existing behaviour: a status change always writes its event, but the date is kept.
    await client.post(f"/api/v1/spools/{a.id}/status", json={"status": "archived"}, headers=_h(csrf))
    await _reload(db_session, a)
    assert a.archived_at == first

    r = await client.post(
        "/api/v1/spools/bulk/status", json={"spool_ids": [a.id], "status": "opened"}, headers=_h(csrf)
    )
    assert r.status_code == 200
    await _reload(db_session, a)
    assert a.archived_at is None
    r = await client.post(
        "/api/v1/spools/bulk/status", json={"spool_ids": [a.id], "status": "archived"}, headers=_h(csrf)
    )
    await _reload(db_session, a)
    assert a.archived_at is not None


@pytest.mark.asyncio
async def test_service_change_status_uses_event_time(db_session):
    spool = await _make(db_session)
    await SpoolService(db_session).change_status(spool, "archived", STAMP)
    await _reload(db_session, spool)
    assert spool.archived_at == STAMP
    assert await db_session.scalar(
        select(func.count()).select_from(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
    ) == 1


@pytest.mark.asyncio
async def test_auto_empty_leaves_archive(db_session):
    spool = await _make(db_session, key="archived", archived_at=STAMP)
    service = SpoolService(db_session)
    spool = await service.get_spool(spool.id)
    await service._handle_auto_empty(spool, 0, 1, STAMP)
    await db_session.commit()
    await _reload(db_session, spool)
    assert spool.archived_at is None


@pytest.mark.asyncio
async def test_plain_status_assignment_maintains_the_date(db_session):
    """Plugins (e.g. the Spoolman API) assign status_id directly."""
    spool = await _make(db_session)
    arch, opened = await _status(db_session, "archived"), await _status(db_session, "opened")
    empty = await _status(db_session, "empty")

    spool.status_id = arch.id
    await db_session.commit()
    await _reload(db_session, spool)
    first = spool.archived_at
    assert first is not None

    spool.lot_number = "changed"
    await db_session.commit()
    await _reload(db_session, spool)
    assert spool.archived_at == first

    spool.status_id = opened.id
    await db_session.commit()
    await _reload(db_session, spool)
    assert spool.archived_at is None

    spool.status_id = empty.id
    await db_session.commit()
    await _reload(db_session, spool)
    assert spool.archived_at is None


@pytest.mark.asyncio
async def test_explicit_date_wins_over_plain_status_assignment(db_session):
    spool = await _make(db_session)
    spool.status_id = (await _status(db_session, "archived")).id
    spool.archived_at = STAMP
    await db_session.commit()
    await _reload(db_session, spool)
    assert spool.archived_at == STAMP


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["delete", "bulk_delete", "bulk_status"])
async def test_rearchiving_keeps_an_unknown_date(auth_client, db_session, path):
    client, csrf = auth_client
    spool = await _make(db_session, key="archived", archived_at=None)
    if path == "delete":
        r = await client.delete(f"/api/v1/spools/{spool.id}", headers=_h(csrf))
    elif path == "bulk_delete":
        r = await client.request(
            "DELETE", "/api/v1/spools/bulk", json={"spool_ids": [spool.id]}, headers=_h(csrf)
        )
    else:
        r = await client.post(
            "/api/v1/spools/bulk/status",
            json={"spool_ids": [spool.id], "status": "archived"},
            headers=_h(csrf),
        )
    assert r.status_code in (200, 204)
    await _reload(db_session, spool)
    assert spool.archived_at is None


@pytest.mark.asyncio
async def test_future_event_time_does_not_archive_in_the_future(auth_client, db_session):
    client, csrf = auth_client
    spool = await _make(db_session)
    r = await client.post(
        f"/api/v1/spools/{spool.id}/status",
        json={"status": "archived", "event_at": "9999-12-31T23:00:00Z"},
        headers=_h(csrf),
    )
    assert r.status_code == 200, r.text
    await _reload(db_session, spool)
    assert spool.archived_at <= datetime.now(timezone.utc)
