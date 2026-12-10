"""Central spool event log: change records, catch-all, undo."""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select, update

from app.models import Spool, SpoolEvent
from app.services.spool_event_log import TRACKED_FIELDS
from app.services.spool_service import SpoolService
from tests.test_spools import (
    _create_filament,
    _create_location,
    _create_manufacturer,
    _create_spool,
    _get_status,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


async def _setup(auth_client, db_session, *, status_key="opened", **spool_fields):
    client, csrf = auth_client
    manufacturer = await _create_manufacturer(db_session)
    filament = await _create_filament(db_session, manufacturer.id)
    status = await _get_status(db_session, status_key)
    spool = await _create_spool(db_session, filament.id, status.id, **spool_fields)
    return client, {"X-CSRF-Token": csrf}, spool


async def _svc(db_session, spool_id):
    service = SpoolService(db_session)
    return service, await service.get_spool(spool_id)


async def _consume(db_session, spool_id, grams, source="ui", at=None):
    service, fresh = await _svc(db_session, spool_id)
    event, _ = await service.record_consumption(
        spool=fresh, delta_weight_g=grams, event_at=at or datetime.now(timezone.utc), source=source
    )
    return event.id


async def _events(db_session, spool_id):
    result = await db_session.execute(
        select(SpoolEvent).where(SpoolEvent.spool_id == spool_id).order_by(SpoolEvent.id)
    )
    return list(result.scalars())


async def _state(db_session, spool_id):
    spool = await db_session.get(Spool, spool_id)
    await db_session.refresh(spool)
    return {field: getattr(spool, field) for field in TRACKED_FIELDS}


def _undo(client, hdr, spool_id, event_id, **body):
    return client.post(
        f"/api/v1/spools/{spool_id}/events/undo",
        json={"from_event_id": event_id, "confirm": True, **body},
        headers=hdr,
    )


# --- change records ------------------------------------------------------------


@pytest.mark.asyncio
async def test_capped_consumption_records_real_change(auth_client, db_session):
    _, _, spool = await _setup(auth_client, db_session, status_key="active", remaining_weight_g=30.0)
    event_id = await _consume(db_session, spool.id, 50.0)
    event = await db_session.get(SpoolEvent, event_id)
    assert event.delta_weight_g == -50.0  # the booked amount stays for statistics
    assert event.meta["changes"]["remaining_weight_g"] == [30.0, 0.0]


@pytest.mark.asyncio
async def test_merged_consumption_keeps_first_before(auth_client, db_session):
    _, _, spool = await _setup(auth_client, db_session, status_key="active")
    first = await _consume(db_session, spool.id, 10.0)
    second = await _consume(db_session, spool.id, 5.0)
    assert first == second
    event = await db_session.get(SpoolEvent, first)
    assert event.delta_weight_g == -15.0
    assert event.meta["changes"]["remaining_weight_g"] == [750.0, 735.0]


@pytest.mark.asyncio
async def test_consumption_does_not_merge_across_other_events(auth_client, db_session):
    _, _, spool = await _setup(auth_client, db_session, status_key="active")
    await _consume(db_session, spool.id, 10.0)
    service, fresh = await _svc(db_session, spool.id)
    await service.record_measurement(
        spool=fresh, measured_weight_g=900.0, event_at=datetime.now(timezone.utc)
    )
    await _consume(db_session, spool.id, 10.0)
    consumptions = [
        e for e in await _events(db_session, spool.id) if e.event_type == "print_consumption"
    ]
    assert len(consumptions) == 2


@pytest.mark.asyncio
async def test_consumption_still_merges_over_its_automatic_events(auth_client, db_session):
    _, _, spool = await _setup(auth_client, db_session, status_key="new")
    first = await _consume(db_session, spool.id, 10.0)  # also auto-opens the spool
    second = await _consume(db_session, spool.id, 5.0)
    assert first == second


@pytest.mark.asyncio
async def test_event_list_shows_automatic_events_above_their_trigger(auth_client, db_session):
    client, _, spool = await _setup(auth_client, db_session, status_key="new")
    await _consume(db_session, spool.id, 10.0, at=NOW)  # also auto-opens, same event_at

    resp = await client.get(f"/api/v1/spools/{spool.id}/events")

    assert resp.status_code == 200
    # Newest first, in the order "undo from here" walks them.
    assert [e["event_type"] for e in resp.json()["items"]] == ["opened", "print_consumption"]


@pytest.mark.asyncio
async def test_patch_status_and_location_are_always_logged(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="opened")
    location = await _create_location(db_session, name="AMS 1")
    active = await _get_status(db_session, "active")
    resp = await client.patch(
        f"/api/v1/spools/{spool.id}",
        json={"status_id": active.id, "location_id": location.id},
        headers=hdr,
    )
    assert resp.status_code == 200
    events = await _events(db_session, spool.id)
    assert [e.event_type for e in events] == ["active", "move_location"]
    assert all(e.source == "ui" and e.user_id is not None for e in events)
    assert events[1].meta["changes"] == {"location_id": [None, location.id]}


# --- catch-all ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_orm_write_is_logged_by_the_catch_all(auth_client, db_session):
    """A plugin assigning fields directly still leaves an exact trail."""
    client, hdr, spool = await _setup(auth_client, db_session)
    location = await _create_location(db_session, name="Dryer")
    archived = await _get_status(db_session, "archived")
    spool_id, location_id = spool.id, location.id

    spool.location_id = location_id
    spool.remaining_weight_g = 500.0
    await db_session.commit()
    spool.status_id = archived.id
    await db_session.commit()

    events = await _events(db_session, spool_id)
    assert [(e.event_type, e.source) for e in events] == [
        ("manual_adjust", "untracked"),
        ("archived", "untracked"),
    ]
    assert events[0].meta["changes"] == {
        "remaining_weight_g": [750.0, 500.0],
        "location_id": [None, location_id],
    }
    # archived_at is kept in step with a directly assigned status
    assert set(events[1].meta["changes"]) == {"status_id", "archived_at"}

    resp = await _undo(client, hdr, spool_id, events[0].id)
    assert resp.status_code == 200
    state = await _state(db_session, spool_id)
    assert state["remaining_weight_g"] == 750.0
    assert state["location_id"] is None
    assert state["archived_at"] is None
    assert resp.json()["after"]["status"] == "opened"


@pytest.mark.asyncio
async def test_writes_through_the_log_are_not_logged_twice(auth_client, db_session):
    _, _, spool = await _setup(auth_client, db_session, status_key="active")
    await _consume(db_session, spool.id, 10.0)
    assert [e.event_type for e in await _events(db_session, spool.id)] == ["print_consumption"]


# --- undo ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_undo_restores_every_tracked_field(auth_client, db_session):
    shelf = await _create_location(db_session, name="Shelf A")
    ams = await _create_location(db_session, name="AMS 1")
    shelf_id, ams_id = shelf.id, ams.id
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="new", location_id=shelf_id
    )
    spool_id = spool.id
    start = await _state(db_session, spool_id)

    service, fresh = await _svc(db_session, spool_id)
    first = await service.move_location(spool=fresh, to_location_id=ams_id, event_at=NOW)
    first_id = first.id
    await _consume(db_session, spool_id, 40.0)  # auto-opens: opened_at, last_used_at
    service, fresh = await _svc(db_session, spool_id)
    await service.record_measurement(spool=fresh, measured_weight_g=900.0, event_at=NOW)
    service, fresh = await _svc(db_session, spool_id)
    await service.record_adjustment(
        spool=fresh, adjustment_type="relative", delta_weight_g=-25.0, event_at=NOW
    )
    service, fresh = await _svc(db_session, spool_id)
    await service.record_drying(fresh, temp_c=50.0, dried_at=NOW)
    resp = await client.patch(
        f"/api/v1/spools/{spool_id}", json={"empty_spool_weight_g": 230.0}, headers=hdr
    )
    assert resp.status_code == 200
    service, fresh = await _svc(db_session, spool_id)
    full, _, _ = await service.record_spool_full(
        spool=fresh, measured_weight_g=1240.0, confirm_overwrite=True
    )
    service, fresh = await _svc(db_session, spool_id)
    await service.undo_spool_full(fresh, full.id)
    service, fresh = await _svc(db_session, spool_id)
    await service.change_status(spool=fresh, status_key="archived", event_at=NOW)
    assert await _state(db_session, spool_id) != start

    resp = await _undo(client, hdr, spool_id, first_id, confirm=False, dry_run=True)
    assert resp.status_code == 200 and resp.json()["dry_run"] is True
    assert len(await _events(db_session, spool_id)) == resp.json()["undone_count"]

    resp = await _undo(client, hdr, spool_id, first_id)
    assert resp.status_code == 200
    ids = [e["id"] for e in resp.json()["undone"]]
    assert ids == sorted(ids, reverse=True)
    assert await _state(db_session, spool_id) == start
    assert await _events(db_session, spool_id) == []


@pytest.mark.asyncio
async def test_undo_part_of_the_history(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    older = await _consume(db_session, spool_id, 10.0, source="a")
    newer = await _consume(db_session, spool_id, 20.0, source="b")
    resp = await _undo(client, hdr, spool_id, newer)
    assert resp.status_code == 200
    assert resp.json()["after"]["remaining_weight_g"] == 740.0
    assert [e.id for e in await _events(db_session, spool_id)] == [older]


@pytest.mark.asyncio
async def test_undo_refuses_after_bulk_sql_and_changes_nothing(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    event_id = await _consume(db_session, spool_id, 10.0)
    await db_session.execute(
        update(Spool)
        .where(Spool.id == spool_id)
        .values(remaining_weight_g=500.0)
        .execution_options(synchronize_session=False)
    )
    await db_session.commit()

    resp = await _undo(client, hdr, spool_id, event_id)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "untracked_change"
    assert detail["field"] == "remaining_weight_g"
    assert (await _state(db_session, spool_id))["remaining_weight_g"] == 500.0
    assert len(await _events(db_session, spool_id)) == 1


@pytest.mark.asyncio
async def test_undo_refuses_events_without_change_record(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    legacy = SpoolEvent(
        spool_id=spool_id, event_type="print_consumption", event_at=NOW, delta_weight_g=-5.0
    )
    db_session.add(legacy)
    await db_session.commit()
    resp = await _undo(client, hdr, spool_id, legacy.id)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "not_reversible"


@pytest.mark.asyncio
async def test_undo_removes_informational_events(auth_client, db_session):
    """Unknown event types without a change record (e.g. from a plugin) change no state."""
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    note = SpoolEvent(spool_id=spool_id, event_type="plugin_note", event_at=NOW, meta={"x": 1})
    db_session.add(note)
    await db_session.commit()
    resp = await _undo(client, hdr, spool_id, note.id)
    assert resp.status_code == 200
    assert await _events(db_session, spool_id) == []


@pytest.mark.asyncio
async def test_undo_to_a_deleted_location_warns(auth_client, db_session):
    shelf = await _create_location(db_session, name="Old shelf")
    other = await _create_location(db_session, name="Other")
    shelf_id = shelf.id
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="active", location_id=shelf_id
    )
    spool_id = spool.id
    service, fresh = await _svc(db_session, spool_id)
    event = await service.move_location(spool=fresh, to_location_id=other.id, event_at=NOW)
    event_id = event.id
    resp = await client.delete(f"/api/v1/locations/{shelf_id}", headers=hdr)
    assert resp.status_code in (200, 204)

    resp = await _undo(client, hdr, spool_id, event_id)
    assert resp.status_code == 200
    assert resp.json()["after"]["location_id"] is None
    assert resp.json()["warnings"] == [
        {"code": "location_missing", "event_id": event_id, "location_id": shelf_id}
    ]


@pytest.mark.asyncio
async def test_deleting_a_location_moves_its_spools_with_an_event(auth_client, db_session):
    shelf = await _create_location(db_session, name="Archive shelf")
    shelf_id = shelf.id
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="archived", location_id=shelf_id
    )
    resp = await client.delete(f"/api/v1/locations/{shelf_id}", headers=hdr)
    assert resp.status_code in (200, 204)
    (event,) = await _events(db_session, spool.id)
    assert event.event_type == "move_location"
    assert event.meta["changes"] == {"location_id": [shelf_id, None]}


@pytest.mark.asyncio
async def test_undo_request_validation(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    event_id = await _consume(db_session, spool.id, 5.0)
    resp = await client.post(
        f"/api/v1/spools/{spool.id}/events/undo", json={"from_event_id": event_id}, headers=hdr
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "confirmation_required"
    assert (await _undo(client, hdr, spool.id, 999999)).status_code == 404
    assert (await _undo(client, hdr, 999999, event_id)).status_code == 404


# --- undo the newest event / guards ---------------------------------------------


@pytest.mark.asyncio
async def test_undo_newest_consumption_with_its_automatic_empty(auth_client, db_session):
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="active", remaining_weight_g=30.0
    )
    spool_id = spool.id
    event_id = await _consume(db_session, spool_id, 30.0)
    events = await _events(db_session, spool_id)
    assert [e.event_type for e in events] == ["print_consumption", "empty"]
    resp = await _undo(client, hdr, spool_id, event_id, expected_newest_event_id=events[-1].id)
    assert resp.status_code == 200
    assert resp.json()["after"] == {
        "remaining_weight_g": 30.0,
        "status": "active",
        "location_id": None,
    }
    assert resp.json()["weight_source"] == "recorded"
    assert await _events(db_session, spool_id) == []


@pytest.mark.asyncio
async def test_undo_refuses_when_a_newer_event_arrived(auth_client, db_session):
    """The UI previews the undo, then a printer books another print."""
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    wrong = await _consume(db_session, spool_id, 10.0, source="a")
    resp = await _undo(client, hdr, spool_id, wrong, confirm=False, dry_run=True)
    assert resp.status_code == 200 and resp.json()["undone_count"] == 1
    newer = await _consume(db_session, spool_id, 10.0, source="b")

    resp = await _undo(client, hdr, spool_id, wrong, expected_newest_event_id=wrong)
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "history_changed",
        "expected_newest_event_id": wrong,
        "newest_event_id": newer,
    }
    assert len(await _events(db_session, spool_id)) == 2


@pytest.mark.asyncio
async def test_starting_state_overrides_need_undo_all(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    event_id = await _consume(db_session, spool.id, 10.0)
    resp = await _undo(client, hdr, spool.id, event_id, status="new")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "overrides_need_all"
    assert len(await _events(db_session, spool.id)) == 1


# --- guards ----------------------------------------------------------------------------


BULK_UPDATE = re.compile(r"update\(Spool\)(.*?)\.values\(([^)]*)\)", re.S)


def test_no_bulk_sql_writes_tracked_spool_fields():
    """Bulk SQL bypasses the event log's catch-all; undo would have to refuse."""
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = [
        f"{path.relative_to(app_dir)}: {match.group(2).strip()}"
        for path in app_dir.rglob("*.py")
        for match in BULK_UPDATE.finditer(path.read_text(encoding="utf-8"))
        if any(field in match.group(2) for field in TRACKED_FIELDS)
    ]
    assert not offenders, "bulk SQL bypasses the spool event log:\n" + "\n".join(offenders)


@pytest.mark.asyncio
async def test_backdated_event_at_does_not_matter_for_undo(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="active")
    spool_id = spool.id
    newer = await _consume(db_session, spool_id, 10.0, source="a")
    backdated = await _consume(
        db_session, spool_id, 20.0, source="b", at=datetime.now(timezone.utc) - timedelta(days=30)
    )
    resp = await _undo(client, hdr, spool_id, backdated)
    assert resp.status_code == 200
    assert resp.json()["after"]["remaining_weight_g"] == 740.0
    assert [e.id for e in await _events(db_session, spool_id)] == [newer]


# --- status side effects ----------------------------------------------------------


@pytest.mark.asyncio
async def test_back_to_new_clears_opened_at_and_undo_restores_it(auth_client, db_session):
    opened_at = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="opened", opened_at=opened_at
    )
    spool_id = spool.id
    before = await _state(db_session, spool_id)
    new = await _get_status(db_session, "new")
    resp = await client.patch(
        f"/api/v1/spools/{spool_id}", json={"status_id": new.id}, headers=hdr
    )
    assert resp.status_code == 200
    state = await _state(db_session, spool_id)
    assert state["opened_at"] is None
    events = await _events(db_session, spool_id)
    assert len(events) == 1 and events[0].event_type == "new"
    assert events[0].meta["changes"]["opened_at"][1] is None

    resp = await _undo(client, hdr, spool_id, events[0].id)
    assert resp.status_code == 200
    assert await _state(db_session, spool_id) == before


@pytest.mark.asyncio
async def test_set_status_service_back_to_new_clears_opened_at(auth_client, db_session):
    opened_at = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    _, _, spool = await _setup(
        auth_client, db_session, status_key="active", opened_at=opened_at
    )
    service, fresh = await _svc(db_session, spool.id)
    new = await _get_status(db_session, "new")
    await service.set_status(fresh, new, datetime.now(timezone.utc))
    await db_session.commit()
    assert (await _state(db_session, spool.id))["opened_at"] is None


@pytest.mark.asyncio
async def test_capped_consumption_sets_empty_and_undo_restores(auth_client, db_session):
    client, hdr, spool = await _setup(
        auth_client, db_session, status_key="active", remaining_weight_g=30.0
    )
    spool_id = spool.id
    before = await _state(db_session, spool_id)
    event_id = await _consume(db_session, spool_id, 50.0)  # capped at 0 g
    events = await _events(db_session, spool_id)
    assert [e.event_type for e in events] == ["print_consumption", "empty"]
    assert events[1].id > events[0].id and events[1].meta["auto"] is True
    assert (await _state(db_session, spool_id))["remaining_weight_g"] == 0.0
    spool_row = await db_session.get(Spool, spool_id)
    assert (await _get_status(db_session, "empty")).id == spool_row.status_id

    resp = await _undo(client, hdr, spool_id, event_id)
    assert resp.status_code == 200
    assert await _state(db_session, spool_id) == before


@pytest.mark.asyncio
async def test_capped_and_merged_consumption_behave_the_same(auth_client, db_session):
    _, _, spool = await _setup(
        auth_client, db_session, status_key="active", remaining_weight_g=30.0
    )
    await _consume(db_session, spool.id, 10.0)
    await _consume(db_session, spool.id, 50.0)  # merged, capped at 0 g
    events = await _events(db_session, spool.id)
    assert [e.event_type for e in events] == ["print_consumption", "empty"]


# --- undo from an automatic event starts at its trigger ---------------------------


@pytest.mark.asyncio
async def test_undo_from_auto_event_starts_at_trigger(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="new")
    spool_id = spool.id
    before = await _state(db_session, spool_id)
    await _consume(db_session, spool_id, 10.0)
    events = await _events(db_session, spool_id)
    opened = next(e for e in events if (e.meta or {}).get("auto"))
    assert len(events) == 2

    resp = await _undo(client, hdr, spool_id, opened.id, confirm=True)
    assert resp.status_code == 200
    assert resp.json()["undone_count"] == 2
    assert await _events(db_session, spool_id) == []
    assert await _state(db_session, spool_id) == before


@pytest.mark.asyncio
async def test_undo_from_auto_event_dry_run_shows_trigger(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="new")
    spool_id = spool.id
    await _consume(db_session, spool_id, 10.0)
    events = await _events(db_session, spool_id)
    opened = next(e for e in events if (e.meta or {}).get("auto"))
    opened_id, types = opened.id, {e.event_type for e in events}

    resp = await _undo(client, hdr, spool_id, opened_id, confirm=False, dry_run=True)
    assert resp.status_code == 200
    assert resp.json()["undone_count"] == 2
    assert {u["event_type"] for u in resp.json()["undone"]} == types
    assert len(await _events(db_session, spool_id)) == 2


@pytest.mark.asyncio
async def test_undo_from_auto_event_with_missing_trigger(auth_client, db_session):
    client, hdr, spool = await _setup(auth_client, db_session, status_key="new")
    spool_id = spool.id
    await _consume(db_session, spool_id, 10.0)
    events = await _events(db_session, spool_id)
    opened = next(e for e in events if (e.meta or {}).get("auto"))
    opened.meta = {**opened.meta, "trigger_event_id": 999999}
    await db_session.commit()

    resp = await _undo(client, hdr, spool_id, opened.id)
    assert resp.status_code == 200
    assert resp.json()["undone_count"] == 1
