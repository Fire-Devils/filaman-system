import random
from datetime import datetime

import pytest
from app.models import Spool, SpoolEvent
from app.services.consumption import consumed_grams, consumption_totals_subquery, counted_by_event
from sqlalchemy import select
from sqlalchemy.dialects import mysql, postgresql

CH = lambda a, b: {"changes": {"remaining_weight_g": [a, b]}}  # noqa: E731
WHEN = datetime(2026, 1, 1)

CASES = [
    ("print_consumption", -40.0, None, 40.0),
    ("measurement", None, CH(500.0, 400.0), 100.0),
    ("measurement", None, CH(500.0, 498.0), None),
    ("measurement", None, CH(400.0, 450.0), None),
    ("manual_adjust", None, CH(500.0, 498.0), 2.0),
    ("manual_adjust", None, {**CH(1000.0, 800.0), "adjustment_type": "tara_change"}, None),
    ("manual_adjust", None, {"changes": {}}, None),
    ("manual_adjust", None, None, None),
]


def test_single_event_grams():
    for et, delta, meta, expected in CASES:
        assert consumed_grams(et, delta, meta) == expected, (et, delta, meta)


async def _add_spool(db_session):
    from app.models import Filament, Manufacturer, SpoolStatus

    m = Manufacturer(name=f"M{random.random()}")
    db_session.add(m)
    await db_session.flush()
    f = Filament(manufacturer_id=m.id, designation="x", material_type="PLA", diameter_mm=1.75)
    db_session.add(f)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).limit(1))
    s = Spool(filament_id=f.id, status_id=status.id, remaining_weight_g=0.0)
    db_session.add(s)
    await db_session.flush()
    return s.id


def _ev(spool_id, kind, value=None):
    """kind: print (value = grams), drop (value = signed diff old-new), meas, full, undo."""
    if kind == "print":
        return SpoolEvent(spool_id=spool_id, event_type="print_consumption", event_at=WHEN, delta_weight_g=-value)
    if kind in ("drop", "adj"):
        return SpoolEvent(spool_id=spool_id, event_type="manual_adjust", event_at=WHEN, meta=CH(1000.0, 1000.0 - value))
    if kind == "meas":
        return SpoolEvent(spool_id=spool_id, event_type="measurement", event_at=WHEN, meta=CH(1000.0, 1000.0 - value))
    if kind == "tara":
        return SpoolEvent(spool_id=spool_id, event_type="manual_adjust", event_at=WHEN, meta={**CH(1000.0, 900.0), "adjustment_type": "tara_change"})
    return SpoolEvent(spool_id=spool_id, event_type="spool_full" if kind == "full" else "spool_full_undone", event_at=WHEN)


def _python_totals(events):
    counted = counted_by_event((e.id, e.spool_id, e.event_type, e.delta_weight_g, e.meta) for e in events)
    totals: dict[int, float] = {}
    for e in events:
        if e.id in counted and e.spool_id is not None:
            totals[e.spool_id] = totals.get(e.spool_id, 0.0) + counted[e.id]
    return totals


async def _sql_totals(db_session):
    sub = consumption_totals_subquery()
    return {sid: (c, n) for sid, c, n in (await db_session.execute(select(sub.c.spool_id, sub.c.consumed, sub.c.events))).all()}


@pytest.mark.asyncio
async def test_spec_examples_sql_and_python(db_session):
    scenarios = {
        "fluct": ([("adj", 10), ("adj", -10), ("adj", 10)], 10),
        "print_rise_drop": ([("print", 50), ("adj", -50), ("adj", 50)], 50),
        "rise_first": ([("adj", -200), ("adj", 100)], 100),
        "reset": ([("adj", 100), ("full", None), ("adj", 50)], 150),
        "undo_reset": ([("adj", 100), ("undo", None), ("adj", 100)], 200),
        "small_meas_rise": ([("adj", 100), ("meas", -2), ("adj", 100)], 200),
        "small_meas_drop": ([("adj", 100), ("meas", 2)], 100),
        "tara": ([("adj", 100), ("tara", None), ("adj", -100), ("adj", 100)], 100),
    }
    ids = {}
    events = []
    for name, (seq, _) in scenarios.items():
        sid = await _add_spool(db_session)
        ids[name] = sid
        for kind, v in seq:
            e = _ev(sid, kind, v)
            db_session.add(e)
            events.append(e)
            await db_session.flush()
    sql = await _sql_totals(db_session)
    py = _python_totals(events)
    for name, (_, expected) in scenarios.items():
        assert py[ids[name]] == expected, name
        assert sql[ids[name]][0] == expected, name


@pytest.mark.asyncio
async def test_no_counting_event_gives_no_row(db_session):
    sid = await _add_spool(db_session)
    for kind, v in [("adj", -30), ("tara", None), ("full", None)]:
        db_session.add(_ev(sid, kind, v))
    await db_session.flush()
    assert sid not in await _sql_totals(db_session)


@pytest.mark.asyncio
async def test_sql_matches_python_randomized(db_session):
    rng = random.Random(20261219)
    spool_ids = [await _add_spool(db_session) for _ in range(6)]
    events = []
    kinds = ["print", "drop", "drop", "meas", "tara", "full", "undo"]
    for _ in range(400):
        sid = rng.choice(spool_ids)
        kind = rng.choice(kinds)
        if kind == "print":
            value = rng.randint(0, 60)
        else:
            value = rng.randint(-60, 60)
        e = _ev(sid, kind, value)
        db_session.add(e)
        await db_session.flush()
        events.append(e)
    # events of deleted spools never reach the SQL path
    py = _python_totals(events)
    sql = await _sql_totals(db_session)
    for sid in spool_ids:
        if py.get(sid, 0) > 0:
            assert sql[sid][0] == pytest.approx(py[sid]), sid
        else:
            assert sid not in sql or sql[sid][0] == 0, sid


def test_sql_compiles_for_other_dialects():
    sub = consumption_totals_subquery()
    for dialect in (postgresql.dialect(), mysql.dialect()):
        text = str(select(sub).compile(dialect=dialect))
        assert "OVER" in text and "FILTER" not in text
