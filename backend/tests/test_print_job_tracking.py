from datetime import datetime, timedelta, timezone

import pytest
from app.models import Printer, PrintJob, SpoolEvent
from app.services import print_job_service as svc
from app.services import print_job_tracking as tracking
from sqlalchemy import select

from tests.test_print_jobs import _spool


async def _printer(db, mode: bool | None = None, name="P1"):
    printer = Printer(name=name, driver_key="prusalink", consumption_by_printer=mode)
    db.add(printer)
    await db.commit()
    return printer


async def _job(db, printer, usages, name="Vase V2", source="slicer_link", **kwargs):
    job = PrintJob(name=name, status="pending", source=source, printer_id=printer.id, **kwargs)
    job.usages = await svc.build_usages(
        db, printer.id, [svc.UsageInput(spool_id=s.id, planned_weight_g=g) for s, g in usages]
    )
    db.add(job)
    await db.commit()
    return await svc.get_job(db, job.id)


def _finished(printer, booked=None, fraction=1.0, success=True, **kwargs):
    values = {
        "printer_id": printer.id,
        "file_name": "/usb/vase v2.bgcode",
        "success": success,
        "fraction": fraction,
        # After the job was created, as a print always is.
        "started_at": datetime.now(timezone.utc) + timedelta(seconds=5),
        "booked": booked or {},
        "source": "prusalink",
    }
    values.update(kwargs)
    return tracking.FinishedPrint(**values)


async def _events(db, spool):
    return (
        await db.scalars(
            select(SpoolEvent).where(SpoolEvent.spool_id == spool.id, SpoolEvent.event_type == "print_consumption")
        )
    ).all()


def test_normalize_print_name():
    for name in ("/usb/Vase V2.BGCODE", "vase v2.gcode", "Vase  V2"):
        assert tracking.normalize_print_name(name) == "vase v2"
    assert tracking.normalize_print_name("part.v1") == "part.v1"
    assert len(tracking.normalize_print_name("a" * 300 + ".gcode")) == 255


@pytest.mark.asyncio
async def test_closes_single_match_with_reported_grams(db_session):
    spool = await _spool(db_session, purchase_price=20.0, initial_total=1200, empty=200)
    printer = await _printer(db_session)
    job = await _job(db_session, printer, [(spool, 40)])

    assert await tracking.close_finished_print(db_session, _finished(printer, {spool.id: 38.5})) == job.id

    done = await svc.get_job(db_session, job.id)
    assert done.status == "completed"
    assert done.usages[0].used_weight_g == 38.5
    assert done.usages[0].cost == pytest.approx(0.77)
    assert done.started_at is not None and done.finished_at is not None
    assert done.meta["auto_completed_by"] == "prusalink"
    assert done.meta["measured_usage_ids"] == [done.usages[0].id]
    assert await _events(db_session, spool) == []


@pytest.mark.asyncio
async def test_later_prints_do_not_count(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    job = await _job(db_session, printer, [(spool, 40)])
    await svc.SpoolService(db_session).record_consumption(
        spool, 20.0, datetime.now(timezone.utc), source="prusalink", source_event_key="other"
    )

    await tracking.close_finished_print(db_session, _finished(printer, {spool.id: 38.5}))

    assert (await svc.get_job(db_session, job.id)).usages[0].used_weight_g == 38.5


@pytest.mark.asyncio
async def test_failed_print_sets_failed(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    job = await _job(db_session, printer, [(spool, 40)])

    await tracking.close_finished_print(
        db_session, _finished(printer, {spool.id: 20}, fraction=0.5, success=False)
    )

    done = await svc.get_job(db_session, job.id)
    assert done.status == "failed"
    assert done.usages[0].used_weight_g == 20


@pytest.mark.asyncio
async def test_two_matches_stay_open(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    first = await _job(db_session, printer, [(spool, 40)])
    second = await _job(db_session, printer, [(spool, 40)], name="vase v2.gcode")

    assert await tracking.close_finished_print(db_session, _finished(printer, {spool.id: 38})) is None

    for job_id in (first.id, second.id):
        job = await svc.get_job(db_session, job_id)
        assert job.status == "pending"
        assert job.started_at is None and job.meta is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other_printer", "other_name", "manual_source", "created_later"])
async def test_no_match(db_session, case):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    job_printer = await _printer(db_session, name="P2") if case == "other_printer" else printer
    kwargs = {}
    if case == "other_name":
        kwargs["name"] = "Benchy"
    if case == "manual_source":
        kwargs["source"] = "manual"
    job = await _job(db_session, job_printer, [(spool, 40)], **kwargs)
    finished = _finished(printer, {spool.id: 38})
    if case == "created_later":
        finished.started_at = datetime.now(timezone.utc) - timedelta(hours=1)

    assert await tracking.close_finished_print(db_session, finished) is None
    assert (await svc.get_job(db_session, job.id)).status == "pending"


@pytest.mark.asyncio
async def test_started_at_in_other_timezone_is_compared_as_utc(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    await _job(db_session, printer, [(spool, 40)])
    started = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(timezone(timedelta(hours=5)))

    finished = _finished(printer, {spool.id: 38}, started_at=started)

    assert await tracking.close_finished_print(db_session, finished) is None


@pytest.mark.asyncio
async def test_filaman_mode_books_planned_times_fraction(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session, mode=False)
    job = await _job(db_session, printer, [(spool, 40)])

    assert await tracking.close_finished_print(db_session, _finished(printer, fraction=0.5)) == job.id

    events = await _events(db_session, spool)
    assert [e.delta_weight_g for e in events] == [-20.0]
    done = await svc.get_job(db_session, job.id)
    assert done.meta["auto_completed_by"] == "prusalink"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, True])
async def test_nothing_booked_stays_open(db_session, mode):
    spool = await _spool(db_session)
    printer = await _printer(db_session, mode=mode)
    job = await _job(db_session, printer, [(spool, 40)])

    assert await tracking.close_finished_print(db_session, _finished(printer, fraction=0.5)) is None

    left = await svc.get_job(db_session, job.id)
    assert left.status == "pending"
    assert left.started_at is None and left.meta is None


@pytest.mark.asyncio
async def test_zero_progress_closes_with_zero(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    job = await _job(db_session, printer, [(spool, 40)])

    await tracking.close_finished_print(db_session, _finished(printer, fraction=0.0, success=False))

    done = await svc.get_job(db_session, job.id)
    assert done.status == "failed"
    assert done.usages[0].used_weight_g == 0
    assert await _events(db_session, spool) == []


@pytest.mark.asyncio
async def test_changed_spool_is_recorded(db_session):
    planned = await _spool(db_session)
    used = await _spool(db_session, purchase_price=20.0, initial_total=1200, empty=200)
    printer = await _printer(db_session)
    job = await _job(db_session, printer, [(planned, 40)])

    await tracking.close_finished_print(db_session, _finished(printer, {used.id: 12}))

    done = await svc.get_job(db_session, job.id)
    old, new = done.usages
    assert (old.spool_id, old.used_weight_g) == (planned.id, 0)
    assert (new.spool_id, new.planned_weight_g, new.used_weight_g) == (used.id, 0, 12)
    assert new.cost == pytest.approx(0.24)
    assert done.meta["measured_usage_ids"] == [old.id, new.id]
    assert await _events(db_session, planned) == [] and await _events(db_session, used) == []


@pytest.mark.asyncio
async def test_two_usages_same_spool_split(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session)
    job = await _job(db_session, printer, [(spool, 30), (spool, 10)])

    await tracking.close_finished_print(db_session, _finished(printer, {spool.id: 20}))

    assert [u.used_weight_g for u in (await svc.get_job(db_session, job.id)).usages] == [15, 5]


@pytest.mark.asyncio
async def test_spools_booked_by_filaman(db_session):
    spool = await _spool(db_session)
    unbooked = await _spool(db_session)
    printer = await _printer(db_session, mode=False)
    since = datetime.now(timezone.utc)
    job = await _job(db_session, printer, [(spool, 40), (unbooked, 0)])
    await svc.complete_job(db_session, job)

    name = "/usb/Vase V2.bgcode"
    assert await tracking.spools_booked_by_filaman(db_session, printer.id, name, since) == {spool.id}
    later = datetime.now(timezone.utc) + timedelta(seconds=5)
    assert await tracking.spools_booked_by_filaman(db_session, printer.id, name, later) == set()
    assert await tracking.spools_booked_by_filaman(db_session, printer.id, "benchy", since) == set()


@pytest.mark.asyncio
async def test_filaman_mode_does_not_book_a_second_job_after_manual_completion(db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session, mode=False)
    first = await _job(db_session, printer, [(spool, 40)])
    second = await _job(db_session, printer, [(spool, 40)])
    finished = _finished(printer, started_at=datetime.now(timezone.utc))
    await svc.complete_job(db_session, first)

    assert await tracking.close_finished_print(db_session, finished) is None

    assert (await svc.get_job(db_session, second.id)).status == "pending"
    assert len(await _events(db_session, spool)) == 1


@pytest.mark.asyncio
async def test_driver_grams_do_not_close_a_second_job_after_manual_completion(db_session):
    spool = await _spool(db_session)
    other = await _spool(db_session)
    printer = await _printer(db_session, mode=None)
    first = await _job(db_session, printer, [(spool, 40)])
    second = await _job(db_session, printer, [(spool, 40)])
    finished = _finished(printer, started_at=datetime.now(timezone.utc), booked={other.id: 5.0})
    await svc.complete_job(db_session, first)

    assert await tracking.close_finished_print(db_session, finished) is None

    assert (await svc.get_job(db_session, second.id)).status == "pending"
