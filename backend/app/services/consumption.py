"""Filament consumption as the statistics count it.

Print jobs record their grams in ``delta_weight_g``. Users without a connected
printer only weigh a spool or adjust its weight by hand: those events
(``measurement``, ``manual_adjust``) count as consumption when they lowered the
remaining weight. The amount is old minus new from ``meta["changes"]``. A rise
is a correction or a weighing error and never counts. A measurement after a
print job starts from the already reduced weight, so nothing is counted twice.
Measurements below MEASUREMENT_NOISE_G are scale noise and do not count;
manual adjustments and print jobs have no threshold.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.spool import Spool, SpoolEvent
from app.services.spool_event_log import CHANGES_KEY

PRINT_EVENT_TYPE = "print_consumption"
WEIGHT_EVENT_TYPES = ("measurement", "manual_adjust")
CONSUMPTION_EVENT_TYPES = (PRINT_EVENT_TYPE, *WEIGHT_EVENT_TYPES)
# Typical scale noise of a kitchen/filament scale (±1–2 g); smaller measured drops are ignored.
MEASUREMENT_NOISE_G = 3.0


def consumed_grams(event_type: str, delta_weight_g: float | None, meta: dict[str, Any] | None) -> float | None:
    """Grams an event consumed, or None when it does not count."""
    if event_type == PRINT_EVENT_TYPE:
        return abs(delta_weight_g) if delta_weight_g else None
    if event_type not in WEIGHT_EVENT_TYPES:
        return None
    meta = meta or {}
    if meta.get("adjustment_type") == "tara_change":
        return None  # gross weight stays constant, nothing was used
    change = (meta.get(CHANGES_KEY) or {}).get("remaining_weight_g")
    if not change or len(change) != 2:
        return None
    old, new = change
    if old is None or new is None:
        return None
    grams = float(old) - float(new)
    if grams <= 0:
        return None
    if event_type == "measurement" and grams < MEASUREMENT_NOISE_G:
        return None
    return grams


def consumed_grams_sql():
    """SQL twin of ``consumed_grams``: grams per SpoolEvent row, NULL when it does not count."""
    changes = SpoolEvent.meta[CHANGES_KEY]["remaining_weight_g"]
    old = changes[0].as_float()
    new = changes[1].as_float()
    diff = old - new
    adjustment = SpoolEvent.meta["adjustment_type"].as_string()
    weight_ok = and_(old.is_not(None), new.is_not(None), diff > 0)
    return case(
        (
            SpoolEvent.event_type == PRINT_EVENT_TYPE,
            case((func.abs(SpoolEvent.delta_weight_g) > 0, func.abs(SpoolEvent.delta_weight_g)), else_=None),
        ),
        (
            and_(
                SpoolEvent.event_type.in_(WEIGHT_EVENT_TYPES),
                or_(adjustment.is_(None), adjustment != "tara_change"),
                weight_ok,
                or_(SpoolEvent.event_type != "measurement", diff >= MEASUREMENT_NOISE_G),
            ),
            diff,
        ),
        else_=None,
    )


@dataclass(frozen=True)
class ConsumptionEvent:
    event_id: int
    spool_id: int | None
    filament_id: int | None  # of the spool, else the event (deleted spools)
    event_at: datetime
    grams: float


async def load_consumption(
    db: AsyncSession, *, since: datetime | None = None
) -> list[ConsumptionEvent]:
    """All counting consumption events (optionally since a point in time)."""
    query = (
        select(
            SpoolEvent.id,
            SpoolEvent.spool_id,
            func.coalesce(Spool.filament_id, SpoolEvent.filament_id),
            SpoolEvent.event_type,
            SpoolEvent.delta_weight_g,
            SpoolEvent.meta,
            SpoolEvent.event_at,
        )
        .select_from(SpoolEvent)
        .outerjoin(Spool, SpoolEvent.spool_id == Spool.id)
        .where(SpoolEvent.event_type.in_(CONSUMPTION_EVENT_TYPES))
    )
    if since is not None:
        query = query.where(SpoolEvent.event_at >= since)
    result = []
    for event_id, spool_id, filament_id, event_type, delta, meta, at in (await db.execute(query)).all():
        grams = consumed_grams(event_type, delta, meta)
        if grams:
            result.append(ConsumptionEvent(event_id, spool_id, filament_id, at, grams))
    return result
