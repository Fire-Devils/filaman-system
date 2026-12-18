"""Filament consumption as the statistics count it.

Print jobs record their grams in ``delta_weight_g``. Users without a connected
printer only weigh a spool or adjust its weight by hand: those events
(``measurement``, ``manual_adjust``) change the remaining weight, old minus new
from ``meta["changes"]``. Measurements below MEASUREMENT_NOISE_G are scale noise
and are skipped; manual adjustments and print jobs have no threshold, and tara
changes never count.

A weight rise offsets later weight drops of the same spool, so a fluctuating
weight (900, 890, 900, 890) does not add up. Per spool, in write order
(``SpoolEvent.id``, not ``event_at`` which can be backdated), with U = net used
and T = total counted so far:

- print job (p grams): U += p, T += p, counts p.
- weight drop (diff > 0): U += diff, counts max(0, U - T), then T = max(T, U).
- weight rise (diff < 0): U = max(0, U + diff), counts nothing. The floor means
  a rise before any usage (a corrected start weight) earns no credit.
- ``spool_full`` / ``spool_full_undone`` reset U and T (a new segment).

A measurement after a print job starts from the already reduced weight, so
nothing is counted twice. Events of permanently deleted spools have no
``spool_id`` (the FK is SET NULL and the meta keeps no spool id), so each is
evaluated on its own. ``consumption_totals_subquery`` is the SQL twin that
yields the lifetime total per spool in closed form.
"""

from __future__ import annotations

from collections.abc import Iterable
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
# Events that start a new consumption segment of a spool.
RESET_EVENT_TYPES = ("spool_full", "spool_full_undone")
HISTORY_EVENT_TYPES = (*CONSUMPTION_EVENT_TYPES, *RESET_EVENT_TYPES)
# Typical scale noise of a kitchen/filament scale (±1–2 g); smaller measurements are ignored.
MEASUREMENT_NOISE_G = 3.0


def weight_change(event_type: str, meta: dict[str, Any] | None) -> float | None:
    """Signed drop (old - new, > 0 = weight fell) of a weight event, None when it is skipped."""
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
    diff = float(old) - float(new)
    if event_type == "measurement" and abs(diff) < MEASUREMENT_NOISE_G:
        return None
    return diff


def counted_by_event(
    rows: Iterable[tuple[int, int | None, str, float | None, dict[str, Any] | None]],
) -> dict[int, float]:
    """Grams each event counts, from (event_id, spool_id, event_type, delta_weight_g, meta) rows.

    Rows may come in any order; they are processed per spool in event id order.
    Only events that count (> 0) appear in the result.
    """
    state: dict[int, list[float]] = {}  # spool_id -> [U, T]
    result: dict[int, float] = {}
    for event_id, spool_id, event_type, delta, meta in sorted(rows, key=lambda r: r[0]):
        # No spool id (deleted spool): evaluate the event alone.
        ut = state.setdefault(spool_id, [0.0, 0.0]) if spool_id is not None else [0.0, 0.0]
        if event_type in RESET_EVENT_TYPES:
            ut[0] = ut[1] = 0.0
        elif event_type == PRINT_EVENT_TYPE:
            grams = abs(delta) if delta else 0.0
            if grams > 0:
                ut[0] += grams
                ut[1] += grams
                result[event_id] = grams
        else:
            diff = weight_change(event_type, meta)
            if diff is None:
                continue
            if diff < 0:
                ut[0] = max(0.0, ut[0] + diff)
            elif diff > 0:
                ut[0] += diff
                counted = max(0.0, ut[0] - ut[1])
                ut[1] = max(ut[1], ut[0])
                if counted > 0:
                    result[event_id] = counted
    return result


def consumed_grams(event_type: str, delta_weight_g: float | None, meta: dict[str, Any] | None) -> float | None:
    """Grams one event counts on its own (no spool history), None when it does not count."""
    return counted_by_event([(0, None, event_type, delta_weight_g, meta)]).get(0)


def consumption_totals_subquery(spool_condition=None):
    """SQL twin of ``counted_by_event``: lifetime total per spool, columns spool_id, consumed, events.

    ``events`` counts the print jobs and weight drops; spools without one get no
    row (consumption unknown). ``spool_condition`` optionally restricts the
    spools (a SpoolEvent.spool_id expression, e.g. an IN subquery).

    Closed form per spool segment (segments split at reset events), events in id
    order: x = p for print jobs, the signed drop for weight events; P = running
    sum(x), Pr = running sum(p), M = min(0, running min(P)). The net used is
    P - M, the weight part of the total is max(0, max(P - M - Pr)) and the
    segment total is sum(p) + weight part. Portable: only window functions in
    separate subquery levels, no FILTER, no two-argument MIN/MAX.
    """
    changes = SpoolEvent.meta[CHANGES_KEY]["remaining_weight_g"]
    old = changes[0].as_float()
    new = changes[1].as_float()
    diff = old - new
    adjustment = SpoolEvent.meta["adjustment_type"].as_string()
    weight_ok = and_(
        SpoolEvent.event_type.in_(WEIGHT_EVENT_TYPES),
        or_(adjustment.is_(None), adjustment != "tara_change"),
        old.is_not(None),
        new.is_not(None),
        or_(SpoolEvent.event_type != "measurement", func.abs(diff) >= MEASUREMENT_NOISE_G),
    )
    print_g = case(
        (
            and_(SpoolEvent.event_type == PRINT_EVENT_TYPE, func.abs(SpoolEvent.delta_weight_g) > 0),
            func.abs(SpoolEvent.delta_weight_g),
        ),
        else_=None,
    )
    drop = case((weight_ok, diff), else_=None)

    base_where = [SpoolEvent.event_type.in_(HISTORY_EVENT_TYPES), SpoolEvent.spool_id.is_not(None)]
    if spool_condition is not None:
        base_where.append(spool_condition)
    # Column labels must differ case-insensitively (SQLite): p vs P would clash.
    base = (
        select(
            SpoolEvent.id.label("id"),
            SpoolEvent.spool_id.label("spool_id"),
            case((print_g.is_not(None), print_g), else_=0.0).label("p"),
            case((drop.is_not(None), drop), else_=0.0).label("d"),
            case((SpoolEvent.event_type.in_(RESET_EVENT_TYPES), 1), else_=0).label("is_reset"),
        )
        .where(*base_where)
        .subquery()
    )
    # x = p + d (one of them is 0 per row); hits = print jobs and drops.
    x = base.c.p + base.c.d
    hits = case((x > 0, 1), else_=0)

    segmented = select(
        base.c.id,
        base.c.spool_id,
        base.c.p,
        x.label("x"),
        hits.label("hit"),
        func.sum(base.c.is_reset)
        .over(partition_by=base.c.spool_id, order_by=base.c.id, rows=(None, 0))
        .label("seg"),
    ).subquery()

    def running(expr, func_):
        return func_(expr).over(
            partition_by=(segmented.c.spool_id, segmented.c.seg), order_by=segmented.c.id, rows=(None, 0)
        )

    sums = select(
        segmented.c.spool_id,
        segmented.c.seg,
        segmented.c.id,
        segmented.c.p,
        segmented.c.hit,
        running(segmented.c.x, func.sum).label("cum_x"),
        running(segmented.c.p, func.sum).label("cum_p"),
    ).subquery()

    mins = select(
        sums.c.spool_id,
        sums.c.seg,
        sums.c.p,
        sums.c.hit,
        sums.c.cum_x,
        sums.c.cum_p,
        func.min(sums.c.cum_x)
        .over(partition_by=(sums.c.spool_id, sums.c.seg), order_by=sums.c.id, rows=(None, 0))
        .label("runmin"),
    ).subquery()

    net = case((mins.c.runmin < 0, mins.c.cum_x - mins.c.runmin), else_=mins.c.cum_x)  # U = P - min(0, runmin)
    segments = (
        select(
            mins.c.spool_id,
            func.sum(mins.c.p).label("printed"),
            func.max(net - mins.c.cum_p).label("weight_max"),
            func.sum(mins.c.hit).label("hits"),
        )
        .group_by(mins.c.spool_id, mins.c.seg)
        .subquery()
    )
    total = segments.c.printed + case((segments.c.weight_max > 0, segments.c.weight_max), else_=0.0)
    return (
        select(
            segments.c.spool_id.label("spool_id"),
            func.sum(total).label("consumed"),
            func.sum(segments.c.hits).label("events"),
        )
        .group_by(segments.c.spool_id)
        .having(func.sum(segments.c.hits) > 0)
        .subquery()
    )


@dataclass(frozen=True)
class ConsumptionEvent:
    event_id: int
    spool_id: int | None
    filament_id: int | None  # of the spool, else the event (deleted spools)
    event_at: datetime
    grams: float


async def load_consumption(
    db: AsyncSession, *, since: datetime | None = None, until: datetime | None = None
) -> list[ConsumptionEvent]:
    """Counting consumption events inside [since, until) (by event_at; open ends allowed).

    The per-spool state is built from the full history of every spool that has
    a consumption event in the window, but only events inside the window are returned.
    """
    in_window = [SpoolEvent.event_type.in_(CONSUMPTION_EVENT_TYPES)]
    if since is not None:
        in_window.append(SpoolEvent.event_at >= since)
    if until is not None:
        in_window.append(SpoolEvent.event_at < until)
    window_spools = select(SpoolEvent.spool_id).where(*in_window, SpoolEvent.spool_id.is_not(None))
    query = (
        select(
            SpoolEvent.id,
            SpoolEvent.spool_id,
            func.coalesce(Spool.filament_id, SpoolEvent.filament_id),
            SpoolEvent.event_type,
            SpoolEvent.delta_weight_g,
            SpoolEvent.meta,
            SpoolEvent.event_at,
            case((and_(*in_window), 1), else_=0),
        )
        .select_from(SpoolEvent)
        .outerjoin(Spool, SpoolEvent.spool_id == Spool.id)
        .where(
            SpoolEvent.event_type.in_(HISTORY_EVENT_TYPES),
            or_(
                SpoolEvent.spool_id.in_(window_spools),
                and_(SpoolEvent.spool_id.is_(None), *in_window),
            ),
        )
    )
    rows = (await db.execute(query)).all()
    counted = counted_by_event((r[0], r[1], r[3], r[4], r[5]) for r in rows)
    return [
        ConsumptionEvent(event_id, spool_id, filament_id, at, counted[event_id])
        for event_id, spool_id, filament_id, _t, _d, _m, at, inside in rows
        if inside and event_id in counted
    ]
