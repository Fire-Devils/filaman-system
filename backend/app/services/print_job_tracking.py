"""Close the pending Slicer-Link job that belongs to a finished print.

Printer drivers call ``close_finished_print`` after they booked a print's
consumption. A job is only closed when exactly one matches; in every doubtful
case it stays pending for the user to confirm.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.event_bus import event_bus
from app.models import Printer, PrintJob
from app.services import print_job_service as svc

logger = logging.getLogger(__name__)

_GCODE_SUFFIX = re.compile(r"\.(gcode|bgcode|gco|g)$", re.IGNORECASE)
MAX_NAME_LENGTH = 255  # PrintJob.name


@dataclass
class FinishedPrint:
    printer_id: int
    file_name: str
    success: bool
    fraction: float  # 0.0 to 1.0
    started_at: datetime  # UTC, since when the driver follows the print
    booked: dict[int, float]  # spool_id -> grams booked by the driver
    source: str  # driver_key, e.g. "prusalink"


def normalize_print_name(name: str) -> str:
    """Comparable form of a file or job name: no path, no G-code suffix."""
    base = re.split(r"[/\\]", name or "")[-1].strip()
    base = _GCODE_SUFFIX.sub("", base)
    base = " ".join(unicodedata.normalize("NFC", base).split()).casefold()
    return base[:MAX_NAME_LENGTH]


async def spools_booked_by_filaman(
    db: AsyncSession, printer_id: int, file_name: str, since: datetime
) -> set[int]:
    """Spools FilaMan itself booked for this print, by closing its job by hand.

    A driver must not book these a second time.
    """
    jobs = await db.scalars(
        select(PrintJob)
        .where(
            PrintJob.printer_id == printer_id,
            PrintJob.status.in_(("completed", "failed")),
            # SQLite drops the offset, so compare in UTC.
            PrintJob.finished_at >= since.astimezone(timezone.utc),
        )
        .options(selectinload(PrintJob.usages))
        .execution_options(populate_existing=True)
    )
    wanted = normalize_print_name(file_name)
    return {
        usage.spool_id
        for job in jobs
        if normalize_print_name(job.name) == wanted
        for usage in job.usages
        if usage.spool_event_id is not None and usage.spool_id is not None
    }


async def close_finished_print(db: AsyncSession, finished: FinishedPrint) -> int | None:
    """Close the one pending job matching ``finished``; returns its id or None."""
    wanted = normalize_print_name(finished.file_name)
    pending = await db.execute(
        select(PrintJob.id, PrintJob.name).where(
            PrintJob.status == "pending",
            PrintJob.source == "slicer_link",
            PrintJob.printer_id == finished.printer_id,
            PrintJob.created_at <= finished.started_at.astimezone(timezone.utc),
        )
    )
    matches = [job_id for job_id, name in pending if wanted and normalize_print_name(name) == wanted]
    if len(matches) != 1:
        logger.info(
            "Print '%s' on printer %s: %s matching pending jobs, nothing closed",
            finished.file_name,
            finished.printer_id,
            len(matches),
        )
        return None
    job = await svc.get_job(db, matches[0])
    if job is None:
        return None

    if await spools_booked_by_filaman(db, finished.printer_id, finished.file_name, finished.started_at):
        # Another export of this print was confirmed by hand meanwhile, so this
        # job does not belong to it.
        logger.info("Print '%s' is already booked, job %s stays open", finished.file_name, job.id)
        return None

    fraction = min(1.0, max(0.0, finished.fraction))
    override: dict[int, float] | None = None
    reported: dict[int, float] | None = None
    printer = await db.get(Printer, finished.printer_id)
    # Grams the driver booked always win: booking again would count them twice.
    if finished.booked:
        reported = finished.booked
    elif svc.consumption_mode(printer) == "filaman":
        override = {usage.id: usage.planned_weight_g * fraction for usage in job.usages}
    elif fraction == 0:
        reported = {}
    else:
        logger.info("Print '%s': the driver booked nothing, job %s stays open", finished.file_name, job.id)
        return None

    job_id = job.id
    if job.started_at is None:
        job.started_at = finished.started_at
    job.meta = {**(job.meta or {}), "auto_completed_by": finished.source}
    try:
        await svc.complete_job(db, job, override, success=finished.success, reported=reported)
    except svc.PrintJobStateError:
        await db.rollback()
        return None
    except Exception:
        # Do not leave started_at / meta behind in the caller's session.
        await db.rollback()
        raise
    await event_bus.publish({"event": "spools_changed"})
    return job_id
