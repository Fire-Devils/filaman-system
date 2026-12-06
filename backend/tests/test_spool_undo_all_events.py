from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import PrintJobUsage, SpoolEvent
from app.services.spool_service import SpoolService
from tests.test_spools import (
    _create_filament,
    _create_location,
    _create_manufacturer,
    _create_spool,
    _get_status,
)


async def _setup(
    auth_client, db_session, *, status_key="opened", remaining=750.0, **spool_fields
):
    client, csrf = auth_client
    manufacturer = await _create_manufacturer(db_session)
    filament = await _create_filament(db_session, manufacturer.id)
    status = await _get_status(db_session, status_key)
    # Set at creation: later direct writes would be logged as events themselves.
    spool = await _create_spool(
        db_session, filament.id, status.id, remaining_weight_g=remaining, **spool_fields
    )
    return client, {"X-CSRF-Token": csrf}, spool


def _legacy_event(spool_id, event_type, **fields):
    """An event as written before change tracking (no meta["changes"])."""
    return SpoolEvent(
        spool_id=spool_id,
        event_type=event_type,
        event_at=datetime.now(timezone.utc),
        **fields,
    )


async def _svc(db_session, spool_id):
    service = SpoolService(db_session)
    return service, await service.get_spool(spool_id)


async def _consume(db_session, spool, grams, at=None, **kwargs):
    service, fresh = await _svc(db_session, spool.id)
    event, _ = await service.record_consumption(
        spool=fresh,
        delta_weight_g=grams,
        event_at=at or datetime.now(timezone.utc),
        **kwargs,
    )
    return event.id


def _undo_url(spool_id):
    return f"/api/v1/spools/{spool_id}/events/undo"


async def _events_of(db_session, spool_id):
    result = await db_session.execute(
        select(SpoolEvent).where(SpoolEvent.spool_id == spool_id)
    )
    return list(result.scalars().all())


async def _misassign(db_session, spool, loc_b_id):
    """Simulate a wrong assignment: move, status change, consumption."""
    now = datetime.now(timezone.utc)
    service, fresh = await _svc(db_session, spool.id)
    await service.move_location(spool=fresh, to_location_id=loc_b_id, event_at=now)
    service, fresh = await _svc(db_session, spool.id)
    await service.change_status(spool=fresh, status_key="active", event_at=now)
    await _consume(db_session, spool, 40.0)


@pytest.mark.asyncio
async def test_undo_all_restores_state_before_first_event(auth_client, db_session):
    loc_a = await _create_location(db_session, name="Shelf A")
    loc_b = await _create_location(db_session, name="AMS 1")
    loc_a_id, loc_b_id = loc_a.id, loc_b.id
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="new", remaining=750.0, location_id=loc_a_id
    )
    spool_id = spool.id
    await _misassign(db_session, spool, loc_b_id)

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    data = resp.json()
    assert data["dry_run"] is False
    assert data["undone_count"] >= 3
    assert data["weight_source"] == "recorded"
    assert data["before"]["status"] == "active"
    assert data["after"] == {
        "remaining_weight_g": 750.0,
        "status": "new",
        "location_id": loc_a_id,
    }

    await db_session.refresh(spool)
    assert spool.remaining_weight_g == 750.0
    assert spool.location_id == loc_a_id
    assert spool.opened_at is None
    assert spool.last_used_at is None
    assert await _events_of(db_session, spool_id) == []


@pytest.mark.asyncio
async def test_undo_all_dry_run_changes_nothing(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="new")
    loc_b = await _create_location(db_session, name="AMS 1")
    loc_b_id, spool_id = loc_b.id, spool.id
    await _misassign(db_session, spool, loc_b_id)
    count = len(await _events_of(db_session, spool_id))

    resp = await client.post(_undo_url(spool_id), json={"dry_run": True}, headers=hdr)
    assert resp.status_code == 200
    data = resp.json()
    assert data["dry_run"] is True
    assert data["undone_count"] == count
    assert data["after"]["status"] == "new"
    assert len(await _events_of(db_session, spool_id)) == count
    await db_session.refresh(spool)
    assert spool.remaining_weight_g == 710.0


@pytest.mark.asyncio
async def test_undo_all_requires_confirm(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session)
    event_id = await _consume(db_session, spool, 5.0)
    resp = await client.post(_undo_url(spool.id), json={}, headers=hdr)
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "confirmation_required"
    assert await db_session.get(SpoolEvent, event_id) is not None


@pytest.mark.asyncio
async def test_undo_all_after_measurement_is_exact(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, remaining=600.0)
    spool_id = spool.id
    service, fresh = await _svc(db_session, spool_id)
    await service.record_measurement(
        spool=fresh, measured_weight_g=700.0, event_at=datetime.now(timezone.utc)
    )
    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["weight_source"] == "recorded"
    assert resp.json()["after"]["remaining_weight_g"] == 600.0


@pytest.mark.asyncio
async def test_undo_all_after_capped_consumption_is_exact(auth_client, db_session):
    """Adding the booked grams back would give 50 g; the change record says 30."""
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="active", remaining=30.0
    )
    spool_id = spool.id
    await _consume(db_session, spool, 50.0)

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["weight_source"] == "recorded"
    assert resp.json()["after"]["remaining_weight_g"] == 30.0


@pytest.mark.asyncio
async def test_undo_all_legacy_absolute_weight_uses_initial_baseline(
    auth_client, db_session
):
    client, hdr, spool = await _setup(auth_client, db_session)
    spool_id = spool.id
    db_session.add(_legacy_event(spool_id, "measurement", measured_weight_g=700.0))
    await db_session.commit()
    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["weight_source"] == "initial"
    await db_session.refresh(spool)
    # _create_spool default: initial 1000 - empty 250
    assert spool.remaining_weight_g == 750.0


@pytest.mark.asyncio
async def test_undo_all_weight_not_derivable_and_override(auth_client, db_session):
    client, hdr, spool = await _setup(
        auth_client, db_session, initial_total_weight_g=None
    )
    spool_id = spool.id
    db_session.add(_legacy_event(spool_id, "measurement", measured_weight_g=700.0))
    await db_session.commit()

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "weight_not_derivable"
    assert len(await _events_of(db_session, spool_id)) == 1

    resp = await client.post(
        _undo_url(spool_id),
        json={"confirm": True, "remaining_weight_g": 640.0},
        headers=hdr,
    )
    assert resp.status_code == 200
    assert resp.json()["weight_source"] == "override"
    assert resp.json()["after"]["remaining_weight_g"] == 640.0


@pytest.mark.asyncio
async def test_undo_all_status_override_and_unknown_status(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    await _consume(db_session, spool, 5.0)

    resp = await client.post(
        _undo_url(spool_id), json={"confirm": True, "status": "nope"}, headers=hdr
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "status_not_found"

    resp = await client.post(
        _undo_url(spool_id), json={"confirm": True, "status": "new"}, headers=hdr
    )
    assert resp.status_code == 200
    assert resp.json()["after"]["status"] == "new"


@pytest.mark.asyncio
async def test_auto_empty_records_old_status_and_undo_all_restores_it(
    auth_client, db_session
):
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="active", remaining=30.0
    )
    spool_id = spool.id
    active_id = (await _get_status(db_session, "active")).id
    await _consume(db_session, spool, 30.0)

    empty_events = [
        e for e in await _events_of(db_session, spool_id) if e.event_type == "empty"
    ]
    assert len(empty_events) == 1
    # regression: from_status_id used to be overwritten with the new status
    assert empty_events[0].from_status_id == active_id

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["after"] == {
        "remaining_weight_g": 30.0,
        "status": "active",
        "location_id": None,
    }


@pytest.mark.asyncio
async def test_undo_all_skips_legacy_empty_event_without_old_status(
    auth_client, db_session
):
    """Older automatic "empty" events stored the new status as from_status_id."""
    client, hdr, spool = await _setup(auth_client, db_session, status_key="opened")
    spool_id = spool.id
    empty_id = (await _get_status(db_session, "empty")).id
    db_session.add(
        SpoolEvent(
            spool_id=spool_id,
            event_type="empty",
            event_at=datetime.now(timezone.utc),
            source="system",
            from_status_id=empty_id,
            to_status_id=empty_id,
            meta={"auto": True},
        )
    )
    await db_session.commit()
    service, fresh = await _svc(db_session, spool_id)
    await service.change_status(
        spool=fresh, status_key="active", event_at=datetime.now(timezone.utc)
    )

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["after"]["status"] == "opened"


@pytest.mark.asyncio
async def test_rebuild_empty_event_records_old_status(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    active_id = (await _get_status(db_session, "active")).id
    # a consumption of everything, logged while the spool kept its status
    db_session.add(
        SpoolEvent(
            spool_id=spool_id,
            event_type="print_consumption",
            event_at=datetime.now(timezone.utc),
            delta_weight_g=-750.0,
        )
    )
    await db_session.commit()
    service, fresh = await _svc(db_session, spool_id)
    assert await service.rebuild_remaining_weight(fresh) == 0
    empty = [e for e in await _events_of(db_session, spool_id) if e.event_type == "empty"]
    assert len(empty) == 1 and empty[0].from_status_id == active_id

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    assert resp.json()["weight_source"] == "deltas"  # a legacy event is involved
    assert resp.json()["after"]["status"] == "active"
    assert resp.json()["after"]["remaining_weight_g"] == 750.0


@pytest.mark.asyncio
async def test_undo_all_unlinks_print_job_usage(auth_client, db_session):
    from app.models import PrintJob

    client, hdr, spool = await _setup(auth_client, db_session)
    spool_id = spool.id
    event_id = await _consume(db_session, spool, 15.0)
    job = PrintJob(name="Benchy", status="completed")
    db_session.add(job)
    await db_session.flush()
    usage = PrintJobUsage(
        print_job_id=job.id,
        spool_id=spool_id,
        planned_weight_g=15.0,
        used_weight_g=15.0,
        spool_event_id=event_id,
    )
    db_session.add(usage)
    await db_session.commit()

    resp = await client.post(_undo_url(spool_id), json={"confirm": True}, headers=hdr)
    assert resp.status_code == 200
    await db_session.refresh(usage)
    assert usage.spool_event_id is None


@pytest.mark.asyncio
async def test_undo_all_unknown_spool(auth_client):
    client, csrf = auth_client
    resp = await client.post(
        _undo_url(999999), json={"confirm": True}, headers={"X-CSRF-Token": csrf}
    )
    assert resp.status_code == 404


def test_undo_permission_is_admin_only():
    from app.core.seeds import (
        ADMIN_PERMISSIONS,
        USER_PERMISSIONS,
        VIEWER_PERMISSIONS,
    )

    assert "spool_events:undo" in ADMIN_PERMISSIONS
    assert "spool_events:undo" not in USER_PERMISSIONS
    assert "spool_events:undo" not in VIEWER_PERMISSIONS
