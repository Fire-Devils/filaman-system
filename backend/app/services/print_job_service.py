"""Print job log: creation, completion (consumption booking) and cost snapshot.

Consumption is booked through ``SpoolService.record_consumption`` so spool
weight, auto-opened/auto-empty handling and spool events stay in one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import Principal
from app.models import (
    Filament,
    PrintJob,
    PrintJobUsage,
    Printer,
    PrinterSlot,
    PrinterSlotAssignment,
    Spool,
    SpoolEvent,
)
from app.services.spool_service import SpoolService

PRINT_JOB_EVENT_SOURCE = "print_job"
# Event sources that are not a measurement of the printer: the job's own
# booking and manual bookings in the UI.
NON_MEASURED_SOURCES = (PRINT_JOB_EVENT_SOURCE, "ui")


def consumption_mode(printer) -> str:
    """How a job's consumption is booked: "printer", "filaman" or "auto".

    ``Printer.consumption_by_printer`` True means the printer books it, False
    means FilaMan books the planned grams, None decides per usage at confirm
    time from the measured events.
    """
    value = getattr(printer, "consumption_by_printer", None) if printer is not None else None
    if value is True:
        return "printer"
    if value is False:
        return "filaman"
    return "auto"


async def measured_weight_g(db: AsyncSession, job: PrintJob, spool_id: int | None) -> float | None:
    """Grams the printer booked for ``spool_id`` while the job ran, or None.

    Sums ``print_consumption`` events of other sources than FilaMan's own
    bookings from the earlier of ``started_at`` / ``created_at`` until now.
    """
    if spool_id is None:
        return None
    starts = [t for t in (job.started_at, job.created_at) if t is not None]
    conditions = [
        SpoolEvent.spool_id == spool_id,
        SpoolEvent.event_type == "print_consumption",
        func.coalesce(SpoolEvent.source, "").not_in(NON_MEASURED_SOURCES),
        SpoolEvent.event_at <= datetime.now(timezone.utc),
    ]
    if starts:
        conditions.append(SpoolEvent.event_at >= min(starts))
    total = await db.scalar(select(func.sum(SpoolEvent.delta_weight_g)).where(*conditions))
    if total is None:
        return None
    # Consumption events carry a negative delta.
    return round(abs(float(total)), 1)

# Usages with the spool's filament and manufacturer, as the API shows them.
JOB_LOAD_OPTION = (
    selectinload(PrintJob.usages)
    .selectinload(PrintJobUsage.spool)
    .selectinload(Spool.filament)
    .selectinload(Filament.manufacturer)
)


class PrintJobError(Exception):
    """Base class; ``code`` is returned to API clients."""

    code = "print_job_error"


class PrintJobStateError(PrintJobError):
    code = "print_job_not_pending"


class PrintJobValidationError(PrintJobError):
    code = "invalid_print_job"


@dataclass
class UsageInput:
    spool_id: int | None = None
    slot_no: int | None = None
    planned_weight_g: float = 0.0


def price_per_gram(spool: Spool | None) -> float | None:
    """Price of one gram of filament, or None when no price is known.

    Spool purchase price over the net start weight (gross start weight minus the
    empty spool, else the filament's net weight); otherwise the filament's list
    price over its net weight.
    """
    if spool is None:
        return None
    filament = spool.filament
    filament_net = filament.raw_material_weight_g if filament else None
    if filament_net is not None and filament_net <= 0:
        filament_net = None

    if spool.purchase_price is not None:
        net = None
        if spool.initial_total_weight_g:
            net = spool.initial_total_weight_g - (spool.empty_spool_weight_g or 0)
        if net is None or net <= 0:
            net = filament_net
        if net:
            return spool.purchase_price / net

    if filament is not None and filament.price is not None and filament_net:
        return filament.price / filament_net
    return None


def compute_cost(spool: Spool | None, used_weight_g: float) -> float | None:
    ppg = price_per_gram(spool)
    if ppg is None:
        return None
    return round(used_weight_g * ppg, 4)


async def resolve_spool_for_slot(
    db: AsyncSession, printer_id: int, slot_no: int
) -> Spool | None:
    """The spool currently assigned to a printer slot, if any."""
    spool_id = await db.scalar(
        select(PrinterSlotAssignment.spool_id)
        .join(PrinterSlot, PrinterSlot.id == PrinterSlotAssignment.slot_id)
        .where(PrinterSlot.printer_id == printer_id, PrinterSlot.slot_no == slot_no)
    )
    if spool_id is None:
        return None
    return await SpoolService(db).get_spool(spool_id)


async def build_usages(
    db: AsyncSession, printer_id: int | None, inputs: list[UsageInput]
) -> list[PrintJobUsage]:
    usages: list[PrintJobUsage] = []
    for item in inputs:
        if not isfinite(item.planned_weight_g) or item.planned_weight_g < 0:
            raise PrintJobValidationError("Weight must be a finite number >= 0")
        spool_id = item.spool_id
        if spool_id is None and item.slot_no is not None:
            if printer_id is None:
                raise PrintJobValidationError("slot_no needs a printer")
            spool = await resolve_spool_for_slot(db, printer_id, item.slot_no)
            spool_id = spool.id if spool else None
        elif spool_id is not None and await db.get(Spool, spool_id) is None:
            raise PrintJobValidationError(f"Spool {spool_id} not found")
        usages.append(
            PrintJobUsage(
                spool_id=spool_id,
                slot_no=item.slot_no,
                planned_weight_g=item.planned_weight_g,
            )
        )
    return usages


async def get_job(db: AsyncSession, job_id: int) -> PrintJob | None:
    return await db.scalar(
        select(PrintJob)
        .where(PrintJob.id == job_id)
        .options(JOB_LOAD_OPTION)
        .execution_options(populate_existing=True)
    )


async def _apply_reported(db: AsyncSession, job: PrintJob, reported: dict[int, float]) -> list[int]:
    """Write already booked grams onto the job's usages; returns their ids.

    Grams of one spool are split over its usages by planned weight (evenly when
    nothing was planned). Usages of other spools get 0 g, a reported spool
    without a usage gets a new one.
    """
    service = SpoolService(db)
    by_spool: dict[int, list[PrintJobUsage]] = {}
    for usage in job.usages:
        usage.used_weight_g = 0.0
        usage.cost = None
        if usage.spool_id is not None:
            by_spool.setdefault(usage.spool_id, []).append(usage)
    for spool_id in by_spool.keys() | reported.keys():
        spool = await service.get_spool(spool_id)
        if spool is None:
            continue
        grams = reported.get(spool_id, 0.0)
        rows = by_spool.get(spool_id)
        if rows is None:
            rows = [PrintJobUsage(spool_id=spool_id, planned_weight_g=0.0)]
            job.usages.append(rows[0])
        planned = sum(u.planned_weight_g for u in rows)
        for usage in rows:
            share = usage.planned_weight_g / planned if planned > 0 else 1 / len(rows)
            usage.used_weight_g = grams * share
            usage.cost = compute_cost(spool, usage.used_weight_g)
    await db.flush()  # new usages need an id
    return [u.id for u in job.usages]


async def complete_job(
    db: AsyncSession,
    job: PrintJob,
    usages_override: dict[int, float] | None = None,
    success: bool = True,
    principal: Principal | None = None,
    reported: dict[int, float] | None = None,
) -> PrintJob:
    """Book the consumption of every usage and close the job.

    ``usages_override`` maps usage id to the actually used grams. A job that is
    no longer pending raises ``PrintJobStateError`` and books nothing, so a
    retry or double click can never subtract the grams twice. A failed print
    consumes filament too.

    ``reported`` maps spool id to the grams the printer driver has already
    booked. When given (even empty), nothing is booked here, the job only
    records these grams; ``usages_override`` is not used then.
    """
    if job.status != "pending":
        raise PrintJobStateError(f"Print job is already {job.status}")
    override = usages_override or {}
    known_ids = {u.id for u in job.usages}
    unknown = set(override) - known_ids
    if unknown:
        raise PrintJobValidationError(f"Unknown usage ids: {sorted(unknown)}")
    for grams in [*override.values(), *(reported or {}).values()]:
        if not isfinite(grams) or grams < 0:
            raise PrintJobValidationError("Weight must be a finite number >= 0")

    now = datetime.now(timezone.utc)
    service = SpoolService(db)
    printer = await db.get(Printer, job.printer_id) if job.printer_id else None
    mode = consumption_mode(printer)
    measured_ids: list[int] = []
    if reported is not None:
        measured_ids = await _apply_reported(db, job, reported)
    for usage in job.usages if reported is None else ():
        measured = None
        if mode != "filaman":
            measured = await measured_weight_g(db, job, usage.spool_id)
        use_measured = mode == "printer" or (mode == "auto" and measured is not None and measured > 0)
        if use_measured:
            # The printer already booked it; only record the real grams.
            used = override.get(usage.id, measured or 0.0)
            usage.used_weight_g = used
            measured_ids.append(usage.id)
            if usage.spool_id is not None:
                spool = await service.get_spool(usage.spool_id)
                if spool is not None:
                    usage.cost = compute_cost(spool, used)
            continue
        used = override.get(usage.id, usage.planned_weight_g)
        usage.used_weight_g = used
        if usage.spool_id is None:
            continue
        spool = await service.get_spool(usage.spool_id)
        if spool is None:
            continue
        usage.cost = compute_cost(spool, used)
        if used <= 0:
            continue
        # A stable key makes the booking single-shot and keeps it out of the
        # 5-minute aggregation of ordinary consumption events.
        event, _ = await service.record_consumption(
            spool=spool,
            delta_weight_g=used,
            event_at=job.finished_at or now,
            principal=principal,
            source=PRINT_JOB_EVENT_SOURCE,
            note=f"Print job: {job.name}",
            source_event_key=f"print_job:{job.id}:{usage.id}",
        )
        event.meta = {
            **(event.meta or {}),
            "print_job_id": job.id,
            "print_job_usage_id": usage.id,
        }
        usage.spool_event_id = event.id
    if measured_ids:
        job.meta = {**(job.meta or {}), "measured_usage_ids": measured_ids}

    job.status = "completed" if success else "failed"
    job.finished_at = job.finished_at or now
    if job.print_time_s is None and job.started_at is not None:
        job.print_time_s = max(0, int((job.finished_at - job.started_at).total_seconds()))
    await db.commit()
    return await get_job(db, job.id)  # type: ignore[return-value]


async def cancel_job(db: AsyncSession, job: PrintJob) -> PrintJob:
    """Discard a pending job without booking anything."""
    if job.status != "pending":
        raise PrintJobStateError(f"Print job is already {job.status}")
    job.status = "cancelled"
    job.finished_at = datetime.now(timezone.utc)
    await db.commit()
    return await get_job(db, job.id)  # type: ignore[return-value]
