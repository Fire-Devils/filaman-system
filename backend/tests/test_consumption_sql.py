import pytest
from app.models import Spool, SpoolEvent
from app.services.consumption import consumed_grams, consumed_grams_sql
from sqlalchemy import select

CH = lambda a, b: {"changes": {"remaining_weight_g": [a, b]}}  # noqa: E731

CASES = [
    ("print_consumption", -40.0, None),
    ("measurement", None, CH(500.0, 400.0)),
    ("measurement", None, CH(500.0, 498.0)),
    ("measurement", None, CH(400.0, 450.0)),
    ("manual_adjust", None, CH(500.0, 498.0)),
    ("manual_adjust", None, {**CH(1000.0, 800.0), "adjustment_type": "tara_change"}),
    ("manual_adjust", None, {"changes": {}}),
    ("manual_adjust", None, None),
]


@pytest.mark.asyncio
async def test_sql_matches_python(db_session):
    ids = []
    for et, delta, meta in CASES:
        e = SpoolEvent(event_type=et, event_at=__import__("datetime").datetime(2026, 1, 1), delta_weight_g=delta, meta=meta)
        db_session.add(e)
        await db_session.flush()
        ids.append(e.id)
    rows = dict((await db_session.execute(select(SpoolEvent.id, consumed_grams_sql()))).all())
    for eid, (et, delta, meta) in zip(ids, CASES):
        assert rows[eid] == consumed_grams(et, delta, meta), (et, delta, meta)
