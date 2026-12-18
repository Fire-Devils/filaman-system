import json
from datetime import datetime, timezone

import pytest
from app.models import (
    Color,
    Filament,
    FilamentColor,
    Manufacturer,
    Spool,
    SpoolEvent,
    SpoolStatus,
)
from sqlalchemy import select

URL = "/api/v1/archive"


def _dt(y, m, d, h=12):
    return datetime(y, m, d, h, tzinfo=timezone.utc)


async def _status(db, key):
    return await db.scalar(select(SpoolStatus).where(SpoolStatus.key == key))


async def _mfr(db, name):
    m = await db.scalar(select(Manufacturer).where(Manufacturer.name == name))
    if m is None:
        m = Manufacturer(name=name)
        db.add(m)
        await db.flush()
    return m


async def _filament(db, mfr="Acme", designation="Basic", material="PLA", colour=None):
    m = await _mfr(db, mfr)
    f = Filament(manufacturer_id=m.id, designation=designation, material_type=material, diameter_mm=1.75)
    db.add(f)
    await db.flush()
    if colour:
        c = Color(name=colour, hex_code="#FF0000")
        db.add(c)
        await db.flush()
        db.add(FilamentColor(filament_id=f.id, color_id=c.id, position=1))
        await db.flush()
    return f


async def _spool(db, filament, status="archived", archived_at=None, price=None, consumed=None, lot=None):
    s = Spool(
        filament_id=filament.id,
        status_id=(await _status(db, status)).id,
        archived_at=archived_at,
        purchase_price=price,
        lot_number=lot,
        remaining_weight_g=10.0,
    )
    db.add(s)
    await db.flush()
    for delta in consumed or []:
        db.add(
            SpoolEvent(
                spool_id=s.id,
                filament_id=filament.id,
                event_type="print_consumption",
                event_at=_dt(2026, 1, 1),
                delta_weight_g=delta,
            )
        )
    await db.flush()
    return s


async def _get(client, **params):
    r = await client.get(URL, params=params)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_requires_login(client):
    assert (await client.get(URL)).status_code == 401


@pytest.mark.asyncio
async def test_empty(auth_client):
    client, _ = auth_client
    data = await _get(client)
    assert data["items"] == [] and data["total"] == 0 and data["groups"] == []
    assert data["summary"]["spool_count"] == 0
    assert data["filter_options"] == {"manufacturers": [], "materials": [], "years": [], "has_undated": False}


@pytest.mark.asyncio
async def test_only_archived_item_fields(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session, colour="Red")
    await _spool(db_session, f, status="opened")
    s = await _spool(db_session, f, archived_at=_dt(2026, 2, 3), price=20.0, consumed=[-100.0, 50.0])
    await _spool(db_session, f, archived_at=_dt(2026, 2, 4))
    await db_session.commit()
    data = await _get(client, sort_by="consumed_weight_g")
    assert data["total"] == 2
    top = data["items"][0]
    assert top["id"] == s.id
    assert top["consumed_weight_g"] == 150.0 and top["consumed_unknown"] is False
    assert top["colors"] == [{"name": "Red", "hex": "#FF0000"}]
    assert top["manufacturer_name"] == "Acme" and top["purchase_price"] == 20.0
    other = data["items"][1]
    assert other["consumed_weight_g"] == 0 and other["consumed_unknown"] is True


@pytest.mark.asyncio
async def test_non_consumption_events_do_not_count(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session)
    s = await _spool(db_session, f, archived_at=_dt(2026, 2, 3))
    db_session.add(
        SpoolEvent(spool_id=s.id, event_type="manual_adjust", event_at=_dt(2026, 1, 1), delta_weight_g=-30.0)
    )
    await db_session.commit()
    data = await _get(client)
    assert data["items"][0]["consumed_unknown"] is True
    assert data["summary"]["no_consumption_count"] == 1 and data["summary"]["consumed_weight_g"] == 0


@pytest.mark.asyncio
async def test_date_bounds_inclusive_and_undated(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session)
    first = await _spool(db_session, f, archived_at=datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc))
    last = await _spool(db_session, f, archived_at=datetime(2026, 3, 31, 23, 59, 59, tzinfo=timezone.utc))
    before = await _spool(db_session, f, archived_at=datetime(2026, 2, 28, 23, 59, 59, tzinfo=timezone.utc))
    after = await _spool(db_session, f, archived_at=datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc))
    undated = await _spool(db_session, f)
    await db_session.commit()

    data = await _get(client, **{"from": "2026-03-01", "to": "2026-03-31"})
    assert {i["id"] for i in data["items"]} == {first.id, last.id}
    assert data["summary"]["undated_count"] == 0
    only_from = await _get(client, **{"from": "2026-03-01"})
    assert {i["id"] for i in only_from["items"]} == {first.id, last.id, after.id}
    everything = await _get(client)
    assert {i["id"] for i in everything["items"]} == {first.id, last.id, before.id, after.id, undated.id}
    assert everything["summary"]["undated_count"] == 1
    assert everything["filter_options"]["has_undated"] is True
    r = await client.get(URL, params={"from": "2026-04-01", "to": "2026-03-01"})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_typed_archive_filters_cover_rows_groups_and_summary(auth_client, db_session):
    client, _ = auth_client
    basic = await _filament(db_session, designation="Standard")
    silk = await _filament(db_session, designation="Silk PLA")
    await _spool(db_session, basic, archived_at=_dt(2026, 2, 3), consumed=[10])
    await _spool(db_session, silk, archived_at=_dt(2026, 2, 3), consumed=[10])
    await _spool(db_session, silk, archived_at=_dt(2026, 2, 3), consumed=[20])
    await _spool(db_session, silk, archived_at=_dt(2026, 3, 3), consumed=[100])
    dated = {
        "filament": {"type": "text", "operator": "startsWith", "value": "silk"},
        "archived_at": {"type": "date", "operator": "on", "value": "2026-02-03"},
    }
    await db_session.commit()

    data = await _get(client, page_size=1, filters=json.dumps(dated), group_by="filament")
    assert len(data["items"]) == 1 and data["total"] == 2
    assert data["summary"]["consumed_weight_g"] == 30
    assert [(group["key"], group["spool_count"]) for group in data["groups"]] == [(str(silk.id), 2)]


@pytest.mark.asyncio
async def test_consumed_filter_matches_reported_precision(auth_client, db_session):
    client, _ = auth_client
    filament = await _filament(db_session)
    measured = await _spool(db_session, filament, consumed=[100.1, 200.2])
    tie = await _spool(db_session, filament, consumed=[0.03125])
    unknown = await _spool(db_session, filament)
    await db_session.commit()

    def filters(operator, value=""):
        return json.dumps({"consumed_weight_g": {"type": "number", "operator": operator, "value": value}})

    data = await _get(client, filters=filters("eq", "300.3"))
    assert [(item["id"], item["consumed_weight_g"]) for item in data["items"]] == [(measured.id, 300.3)]
    for operator, expected in [("eq", {tie.id}), ("neq", {measured.id}), ("lte", {tie.id}), ("gt", {measured.id})]:
        data = await _get(client, filters=filters(operator, "0.0312"))
        assert {item["id"] for item in data["items"]} == expected
        if operator == "eq":
            assert data["items"][0]["consumed_weight_g"] == data["summary"]["consumed_weight_g"] == 0.0312
    data = await _get(client, filters=filters("isEmpty"))
    assert [item["id"] for item in data["items"]] == [unknown.id]


@pytest.mark.asyncio
async def test_typed_archive_between_allows_either_inclusive_bound(auth_client, db_session):
    client, _ = auth_client
    filament = await _filament(db_session)
    before = await _spool(db_session, filament, archived_at=_dt(2026, 2, 2))
    on_day = await _spool(db_session, filament, archived_at=_dt(2026, 2, 3))
    after = await _spool(db_session, filament, archived_at=_dt(2026, 2, 4))
    await _spool(db_session, filament)
    await db_session.commit()

    def filters(start, end):
        return json.dumps({"archived_at": {"type": "date", "operator": "between", "value": start, "valueTo": end}})

    for start, end, expected in [("2026-02-03", "", {on_day.id, after.id}), ("", "2026-02-03", {before.id, on_day.id})]:
        data = await _get(client, filters=filters(start, end))
        assert {item["id"] for item in data["items"]} == expected

    invalid = await client.get(URL, params={"filters": filters("2026-02-04", "2026-02-03")})
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_filament_filter_accepts_full_designation(auth_client, db_session):
    client, _ = auth_client
    designation = "Filament " + "X" * 246
    filament = await _filament(db_session, designation=designation)
    spool = await _spool(db_session, filament)
    await db_session.commit()

    filters = json.dumps({"filament": {"type": "text", "operator": "equals", "value": designation}})
    data = await _get(client, filters=filters)
    assert [item["id"] for item in data["items"]] == [spool.id]


@pytest.mark.asyncio
async def test_archive_date_filters_at_maximum_supported_day(auth_client, db_session):
    client, _ = auth_client
    filament = await _filament(db_session)
    ordinary = await _spool(db_session, filament, archived_at=_dt(2026, 2, 3))
    maximum = await _spool(db_session, filament, archived_at=_dt(9999, 12, 31))
    await _spool(db_session, filament)
    await db_session.commit()

    for operator, expected in [("before", [ordinary.id]), ("on", [maximum.id]), ("after", []), ("between", [maximum.id])]:
        filters = json.dumps({"archived_at": {
            "type": "date", "operator": operator, "value": "9999-12-31", "valueTo": "9999-12-31",
        }})
        assert [item["id"] for item in (await _get(client, filters=filters))["items"]] == expected


@pytest.mark.asyncio
async def test_year_filter_and_year_groups(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session)
    a = await _spool(db_session, f, archived_at=_dt(2025, 12, 31, 23), price=10.0, consumed=[40.0])
    b = await _spool(db_session, f, archived_at=_dt(2026, 1, 1, 0), price=5.0)
    c = await _spool(db_session, f, archived_at=_dt(2026, 6, 1))
    u = await _spool(db_session, f)
    await db_session.commit()

    assert {i["id"] for i in (await _get(client, year=2026))["items"]} == {b.id, c.id}
    assert {i["id"] for i in (await _get(client, year=2025))["items"]} == {a.id}
    local_date = json.dumps({"archived_at": {"type": "date", "operator": "on", "value": "2025-12-31"}})
    local = await _get(client, filters=local_date, timezone_name="America/Chicago")
    assert {i["id"] for i in local["items"]} == {a.id, b.id}
    assert [i["id"] for i in (await _get(client, year="unknown"))["items"]] == [u.id]
    assert (await client.get(URL, params={"year": "abc"})).status_code == 422

    data = await _get(client, group_by="year")
    assert [(g["key"], g["label"], g["spool_count"]) for g in data["groups"]] == [
        ("2026", "2026", 2),
        ("2025", "2025", 1),
        ("unknown", None, 1),
    ]
    assert data["groups"][1]["consumed_weight_g"] == 40.0 and data["groups"][1]["total_spent"] == 10.0
    assert data["filter_options"]["years"] == [2026, 2025]


@pytest.mark.asyncio
async def test_groups_filters_and_filter_options_unfiltered(auth_client, db_session):
    client, _ = auth_client
    acme_pla = await _filament(db_session, "Acme", "Basic", "PLA")
    acme_petg = await _filament(db_session, "Acme", "Flow", "PETG")
    zeta_pla = await _filament(db_session, "Zeta", "Silk", "PLA")
    await _spool(db_session, acme_pla, archived_at=_dt(2026, 1, 5), consumed=[10.0])
    await _spool(db_session, acme_petg, archived_at=_dt(2026, 1, 6), consumed=[300.0])
    await _spool(db_session, zeta_pla, archived_at=_dt(2026, 1, 7), consumed=[100.0], price=12.5)
    await db_session.commit()

    by_mfr = await _get(client, group_by="manufacturer")
    assert [(g["label"], g["spool_count"], g["consumed_weight_g"]) for g in by_mfr["groups"]] == [
        ("Acme", 2, 310.0),
        ("Zeta", 1, 100.0),
    ]
    by_mat = await _get(client, group_by="material")
    assert [(g["key"], g["consumed_weight_g"]) for g in by_mat["groups"]] == [("PETG", 300.0), ("PLA", 110.0)]
    by_fil = await _get(client, group_by="filament")
    assert [g["label"] for g in by_fil["groups"]] == ["Acme · Flow", "Zeta · Silk", "Acme · Basic"]

    zeta = (await _get(client, group_by="manufacturer"))["filter_options"]["manufacturers"]
    zeta_id = next(m["id"] for m in zeta if m["name"] == "Zeta")
    filtered = await _get(client, manufacturer_id=zeta_id, material=["PLA"])
    assert filtered["total"] == 1 and filtered["summary"]["total_spent"] == 12.5
    # filter_options come from ALL archived spools.
    assert filtered["filter_options"]["materials"] == ["PETG", "PLA"]
    assert len(filtered["filter_options"]["manufacturers"]) == 2
    multi = await _get(client, filament_id=[acme_pla.id, acme_petg.id])
    assert multi["total"] == 2


@pytest.mark.asyncio
async def test_summary_groups_top_cover_more_than_one_page(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session, designation="Big")
    for i in range(5):
        await _spool(
            db_session, f, archived_at=_dt(2026, 1, 1 + i), price=10.0 if i % 2 == 0 else None, consumed=[100.0] if i else None
        )
    await _spool(db_session, f, status="opened")
    await db_session.commit()

    data = await _get(client, page_size=2, group_by="material")
    assert len(data["items"]) == 2
    assert data["total"] == 5
    s = data["summary"]
    assert s["spool_count"] == 5 and s["consumed_weight_g"] == 400.0
    assert s["total_spent"] == 30.0 and s["unpriced_count"] == 2
    assert s["no_consumption_count"] == 1 and s["undated_count"] == 0
    assert data["groups"][0]["spool_count"] == 5
    assert data["top_filaments"] == [
        {
            "filament_id": f.id,
            "filament_name": "Big",
            "manufacturer_name": "Acme",
            "material_type": "PLA",
            "colors": [],
            "spool_count": 5,
            "consumed_weight_g": 400.0,
            "active_spool_count": 1,
        }
    ]
    page2 = await _get(client, page_size=2, page=3)
    assert len(page2["items"]) == 1


@pytest.mark.asyncio
async def test_top_filaments_limit_and_zero_excluded(auth_client, db_session):
    client, _ = auth_client
    for i in range(12):
        f = await _filament(db_session, designation=f"F{i:02d}")
        await _spool(db_session, f, archived_at=_dt(2026, 1, 1), consumed=[float(i + 1)])
    idle = await _filament(db_session, designation="Idle")
    await _spool(db_session, idle, archived_at=_dt(2026, 1, 1))
    await db_session.commit()
    top = (await _get(client))["top_filaments"]
    assert len(top) == 10
    assert top[0]["filament_name"] == "F11" and top[-1]["filament_name"] == "F02"
    assert all(t["consumed_weight_g"] > 0 for t in top)


@pytest.mark.asyncio
async def test_search_fields_and_wildcard_escape(auth_client, db_session):
    client, _ = auth_client
    f1 = await _filament(db_session, "Prusament", "Galaxy Black", "PLA", colour="Midnight")
    f2 = await _filament(db_session, "Other", "Plain", "PETG")
    s1 = await _spool(db_session, f1, archived_at=_dt(2026, 1, 1), lot="LOT-42")
    s2 = await _spool(db_session, f2, archived_at=_dt(2026, 1, 2), lot="100%_done")
    await db_session.commit()

    async def ids(q):
        return {i["id"] for i in (await _get(client, search=q))["items"]}

    assert await ids("galaxy") == {s1.id}
    assert await ids("PRUSA") == {s1.id}
    assert await ids("midnight") == {s1.id}
    assert await ids("lot-42") == {s1.id}
    assert await ids("100%") == {s2.id}
    assert await ids("%") == {s2.id}
    assert await ids("_") == {s2.id}
    assert await ids("zzz") == set()
    assert (await client.get(URL, params={"search": "x" * 201})).status_code == 422


@pytest.mark.asyncio
async def test_sorting_nulls_last_and_tie_break(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session)
    old = await _spool(db_session, f, archived_at=_dt(2026, 1, 1), price=3.0)
    new = await _spool(db_session, f, archived_at=_dt(2026, 5, 1), price=None)
    undated = await _spool(db_session, f, price=9.0)
    same = await _spool(db_session, f, archived_at=_dt(2026, 1, 1), price=3.0)
    await db_session.commit()

    desc = [i["id"] for i in (await _get(client))["items"]]
    assert desc == [new.id, same.id, old.id, undated.id]
    asc = [i["id"] for i in (await _get(client, sort_order="asc"))["items"]]
    assert asc == [same.id, old.id, new.id, undated.id]
    assert asc[-1] == undated.id
    price_asc = [i["id"] for i in (await _get(client, sort_by="purchase_price", sort_order="asc"))["items"]]
    assert price_asc[-1] == new.id
    price_desc = [i["id"] for i in (await _get(client, sort_by="purchase_price"))["items"]]
    assert price_desc[0] == undated.id and price_desc[-1] == new.id
    assert (await client.get(URL, params={"sort_by": "bogus"})).status_code == 422


@pytest.mark.asyncio
async def test_extreme_archive_dates_do_not_break_the_page(auth_client, db_session):
    client, _ = auth_client
    fil = await _filament(db_session)
    await _spool(db_session, fil, archived_at=_dt(1, 1, 2))
    await _spool(db_session, fil, archived_at=_dt(2026, 5, 1))
    await _spool(db_session, fil, archived_at=_dt(9999, 12, 31))
    await db_session.commit()

    data = await _get(client, group_by="year")
    assert data["filter_options"]["years"] == [9999, 2026, 1]
    assert [g["key"] for g in data["groups"]] == ["9999", "2026", "1"]
    assert (await _get(client, year="9999"))["total"] == 1
    assert (await _get(client, to="9999-12-31"))["total"] == 3
    assert (await client.get(URL, params={"year": "²"})).status_code == 422


@pytest.mark.asyncio
async def test_color_filter_and_options_cover_the_archive_before_pagination(auth_client, db_session):
    client, _ = auth_client
    red = await _filament(db_session, designation="Red", colour="Red")
    plain = await _filament(db_session, designation="Plain")
    active = await _filament(db_session, designation="Blue", colour="Blue")
    older = await _spool(db_session, red, archived_at=_dt(2026, 1, 1), price=10)
    newer = await _spool(db_session, red, archived_at=_dt(2026, 1, 2), price=20)
    unassigned = await _spool(db_session, plain, archived_at=_dt(2026, 2, 1))
    await _spool(db_session, active, status="opened")
    red_id = await db_session.scalar(select(Color.id).where(Color.name == "Red"))
    await db_session.commit()

    legacy = (await client.get(URL)).json()
    assert "color_options" not in legacy["filter_options"]
    response = await client.get(URL, params={"include_color_options": True, "color_id": red_id, "page_size": 1, "group_by": "material"})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert [row["id"] for row in data["items"]] == [newer.id]
    assert data["summary"]["total_spent"] == 30
    assert data["groups"][0]["spool_count"] == 2
    assert data["filter_options"]["color_options"] == {
        "stops": [{"id": red_id, "name": "Red", "hex": "#FF0000"}], "has_empty": True,
    }
    names = await client.get(URL, params={"color_name": "Red", "page": 2, "page_size": 1})
    assert [row["id"] for row in names.json()["items"]] == [older.id]
    empty = await client.get(URL, params={"color_unassigned": True})
    assert [row["id"] for row in empty.json()["items"]] == [unassigned.id]


@pytest.mark.asyncio
async def test_measurements_only_count_as_consumption(auth_client, db_session):
    client, _ = auth_client
    f = await _filament(db_session)
    s = await _spool(db_session, f, archived_at=_dt(2026, 2, 3))
    for old, new in [(500.0, 400.0), (400.0, 398.0), (398.0, 450.0)]:
        db_session.add(
            SpoolEvent(
                spool_id=s.id,
                event_type="measurement",
                event_at=_dt(2026, 1, 1),
                meta={"changes": {"remaining_weight_g": [old, new]}},
            )
        )
    await db_session.commit()
    item = (await _get(client))["items"][0]
    assert item["consumed_weight_g"] == 100.0 and item["consumed_unknown"] is False
