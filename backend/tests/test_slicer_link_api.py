import asyncio
import contextlib
import math
from datetime import datetime, timedelta, timezone

import pytest
from app.api.v1 import slicer_link as api
from app.api.deps import Principal
from app.core.security import generate_token_secret, hash_token
from app.models import (
    Color,
    FilamentColor,
    Printer,
    PrinterSlot,
    PrinterSlotAssignment,
    PrintJob,
    Role,
    User,
    UserApiKey,
    UserRole,
    UserSession,
)
from app.models.base import Base
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.test_print_jobs import _login_as_role, _spool

URL = "/api/v1/slicer-link"


@pytest.fixture(autouse=True)
def _contacts_file(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "CONTACTS_FILE", tmp_path / "contacts.json")


async def _printer(db, slot_nos=(1, 2, 3), assign=None, inactive=()):
    printer = Printer(name="Ender", driver_key="manual")
    db.add(printer)
    await db.flush()
    slots = {}
    for no in slot_nos:
        slot = PrinterSlot(printer_id=printer.id, slot_no=no, is_active=no not in inactive)
        db.add(slot)
        await db.flush()
        slots[no] = slot
    for no, spool in (assign or {}).items():
        db.add(PrinterSlotAssignment(slot_id=slots[no].id, spool_id=spool.id, present=True))
    await db.commit()
    return printer


def _body(printer, filaments, **extra):
    return {
        "printer_id": printer.id,
        "job_name": "Benchy",
        "slicer": "PrusaSlicer",
        "script_version": "1.0.0",
        "filaments": filaments,
        **extra,
    }


@pytest.mark.asyncio
async def test_default_mapping_uses_ith_active_slot_by_slot_no(client, db_session):
    s0, s2 = await _spool(db_session), await _spool(db_session)
    # slot 1 is inactive, so index 0 -> slot 2, index 1 -> slot 3 (empty), index 2 -> none
    printer = await _printer(db_session, slot_nos=(3, 1, 2), assign={2: s0, 3: s2}, inactive=(1,))
    await _login_as_role(client, db_session, "user")

    resp = await client.post(
        f"{URL}/jobs",
        json=_body(printer, [{"index": 0, "weight_g": 5}, {"index": 1, "weight_g": 6}, {"index": 2, "weight_g": 7}]),
    )
    assert resp.status_code == 201, resp.text
    mapping = {m["index"]: m for m in resp.json()["mapping"]}
    assert (mapping[0]["slot_no"], mapping[0]["spool_id"], mapping[0]["reason"]) == (2, s0.id, None)
    assert (mapping[1]["slot_no"], mapping[1]["spool_id"]) == (3, s2.id)
    assert (mapping[2]["slot_no"], mapping[2]["spool_id"], mapping[2]["reason"]) == (None, None, "no_slot")

    job = await db_session.get(PrintJob, resp.json()["job_id"])
    assert job.status == "pending" and job.source == "slicer_link"
    assert job.meta["slicer"] == "PrusaSlicer" and job.meta["slot_map_explicit"] is False
    assert len(job.meta["mapping"]) == 3


@pytest.mark.asyncio
async def test_explicit_map_and_empty_slot(client, db_session):
    spool = await _spool(db_session)
    printer = await _printer(db_session, assign={3: spool})
    await _login_as_role(client, db_session, "user")

    resp = await client.post(
        f"{URL}/jobs",
        json=_body(printer, [{"index": 0, "weight_g": 5}, {"index": 1, "weight_g": 6}, {"index": 2, "weight_g": 4}],
                   slot_map={"0": 3, "1": 2, "2": 99}),
    )
    assert resp.status_code == 201, resp.text
    mapping = {m["index"]: m for m in resp.json()["mapping"]}
    assert mapping[0]["spool_id"] == spool.id and mapping[0]["slot_no"] == 3
    assert (mapping[1]["slot_no"], mapping[1]["spool_id"], mapping[1]["reason"]) == (2, None, "slot_empty")
    assert (mapping[2]["slot_no"], mapping[2]["reason"]) == (None, "no_slot")  # slot 99 does not exist
    assert (await db_session.get(PrintJob, resp.json()["job_id"])).meta["slot_map_explicit"] is True


@pytest.mark.asyncio
async def test_meters_become_grams_with_filament_density_and_default(client, db_session):
    spool = await _spool(db_session)
    spool.filament.density_g_cm3 = 1.27
    spool.filament.diameter_mm = 2.85
    await db_session.commit()
    printer = await _printer(db_session, slot_nos=(1, 2), assign={1: spool})
    await _login_as_role(client, db_session, "user")

    resp = await client.post(f"{URL}/jobs", json=_body(printer, [
        {"index": 0, "length_mm": 1000}, {"index": 1, "length_mm": 1000},
    ]))
    assert resp.status_code == 201, resp.text
    weights = {m["index"]: m["weight_g"] for m in resp.json()["mapping"]}
    assert weights[0] == pytest.approx(math.pi * 0.1425**2 * 100 * 1.27, abs=0.01)
    assert weights[1] == pytest.approx(math.pi * 0.0875**2 * 100 * 1.24, abs=0.01)  # 1.24 g/cm3, 1.75 mm
    job = await db_session.get(PrintJob, resp.json()["job_id"])
    await db_session.refresh(job, ["usages"])
    assert sum(u.planned_weight_g for u in job.usages) == pytest.approx(sum(weights.values()))


@pytest.mark.asyncio
async def test_zero_gram_entries_are_skipped_and_all_zero_is_rejected(client, db_session):
    printer = await _printer(db_session)
    await _login_as_role(client, db_session, "user")

    ok = await client.post(f"{URL}/jobs", json=_body(printer, [{"index": 0, "weight_g": 0}, {"index": 1, "weight_g": 3}]))
    assert ok.status_code == 201
    assert [m["index"] for m in ok.json()["mapping"]] == [1]

    none = await client.post(f"{URL}/jobs", json=_body(printer, [{"index": 0, "weight_g": 0}]))
    assert none.status_code == 422 and none.json()["detail"]["code"] == "no_filament_usage"

    unknown = await client.post(f"{URL}/jobs", json={**_body(printer, [{"index": 0, "weight_g": 1}]), "printer_id": 9999})
    assert unknown.status_code == 422 and unknown.json()["detail"]["code"] == "invalid_printer"


@pytest.mark.asyncio
async def test_viewer_gets_403_and_job_can_be_completed_later(client, db_session):
    spool = await _spool(db_session, remaining=100)
    printer = await _printer(db_session, assign={1: spool})
    await _login_as_role(client, db_session, "viewer")
    denied = await client.post(f"{URL}/jobs", json=_body(printer, [{"index": 0, "weight_g": 5}]))
    assert denied.status_code == 403
    assert (await client.post(f"{URL}/ping", json={})).status_code == 403

    await _login_as_role(client, db_session, "user")
    created = await client.post(f"{URL}/jobs", json=_body(printer, [{"index": 0, "weight_g": 5}]))
    job_id = created.json()["job_id"]
    done = await client.post(f"/api/v1/print-jobs/{job_id}/complete", json={"success": True, "usages": []})
    assert done.status_code == 200
    await db_session.refresh(spool)
    assert spool.remaining_weight_g == pytest.approx(95.0)


@pytest.mark.asyncio
async def test_api_key_authentication_and_scope(client, db_session):
    printer = await _printer(db_session)
    user = User(email="key@example.com", password_hash="x", display_name="k", is_superadmin=False, is_active=True)
    db_session.add(user)
    await db_session.commit()
    role = await db_session.scalar(select(Role).where(Role.key == "user"))
    db_session.add(UserRole(user_id=user.id, role_id=role.id))
    secrets = {}
    for name, scopes in (("ok", None), ("narrow", ["spools:read"])):
        secrets[name] = generate_token_secret()
        key = UserApiKey(user_id=user.id, name=name, key_hash=hash_token(secrets[name]), scopes=scopes)
        db_session.add(key)
        await db_session.flush()
        secrets[name] = f"uak.{key.id}.{secrets[name]}"
    await db_session.commit()

    body = _body(printer, [{"index": 0, "weight_g": 2}])
    assert (await client.post(f"{URL}/jobs", json=body)).status_code == 401
    good = await client.post(f"{URL}/jobs", json=body, headers={"Authorization": f"ApiKey {secrets['ok']}"})
    assert good.status_code == 201, good.text
    assert (await db_session.get(PrintJob, good.json()["job_id"])).user_id == user.id
    narrow = await client.post(f"{URL}/jobs", json=body, headers={"Authorization": f"ApiKey {secrets['narrow']}"})
    assert narrow.status_code == 403


@pytest.mark.asyncio
async def test_ping_creates_no_job_but_status_shows_contact_and_update(client, db_session):
    printer = await _printer(db_session)
    await _login_as_role(client, db_session, "user")

    idle = (await client.get(f"{URL}/status")).json()
    entry = next(p for p in idle["printers"] if p["printer_id"] == printer.id)
    assert entry["last_contact_at"] is None
    assert [s["slot_no"] for s in entry["slots"]] == [1, 2, 3]

    ping = await client.post(f"{URL}/ping", json={"printer_id": printer.id, "script_version": "0.1.0"})
    assert ping.status_code == 200
    assert ping.json()["ok"] is True and ping.json()["update_available"] is True
    assert ping.json()["latest_script_version"] == api.script_version()
    assert (await db_session.scalars(select(PrintJob))).all() == []

    after = (await client.get(f"{URL}/status")).json()
    entry = next(p for p in after["printers"] if p["printer_id"] == printer.id)
    assert entry["last_contact_at"] and entry["update_available"] is True
    assert after["recent_jobs"] == []

    current = await client.post(f"{URL}/ping", json={"printer_id": printer.id, "script_version": api.script_version()})
    assert current.json()["update_available"] is False

    await client.post(f"{URL}/jobs", json=_body(printer, [{"index": 0, "weight_g": 2}]))
    recent = (await client.get(f"{URL}/status")).json()["recent_jobs"]
    assert len(recent) == 1 and recent[0]["name"] == "Benchy" and recent[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_script_download_matches_file_and_requires_auth(client, db_session):
    assert (await client.get(f"{URL}/script")).status_code == 401
    await _login_as_role(client, db_session, "viewer")
    resp = await client.get(f"{URL}/script")
    assert resp.status_code == 200
    assert resp.content == api.SCRIPT_PATH.read_bytes()
    assert "filaman_slicer_link.py" in resp.headers["content-disposition"]
    assert f'SCRIPT_VERSION = "{api.script_version()}"'.encode() in resp.content


def test_grams_from_length_fallbacks():
    assert api.grams_from_length(1000, None, None) == pytest.approx(2.98, abs=0.01)
    assert api.grams_from_length(1000, 0, 0) == api.grams_from_length(1000, None, None)


async def _colored_spool(db, hex_code, material="PLA"):
    spool = await _spool(db)
    spool.filament.material_type = material
    color = Color(name=f"c{hex_code}{material}{spool.id}", hex_code=hex_code)
    db.add(color)
    await db.flush()
    db.add(FilamentColor(filament_id=spool.filament_id, color_id=color.id, position=1))
    await db.commit()
    return spool


async def _post(client, printer, filaments, **extra):
    resp = await client.post(f"{URL}/jobs", json=_body(printer, filaments, **extra))
    assert resp.status_code == 201, resp.text
    return {m["index"]: m for m in resp.json()["mapping"]}


@pytest.mark.asyncio
async def test_color_match_books_on_matching_slot(client, db_session):
    s1 = await _colored_spool(db_session, "#FF0000")
    s3 = await _colored_spool(db_session, "#0000FF")
    printer = await _printer(db_session, assign={1: s1, 3: s3})
    await _login_as_role(client, db_session, "user")
    m = await _post(client, printer, [{"index": 0, "weight_g": 5, "material": "pla", "color_hex": "#0A0AF0"}])
    assert (m[0]["slot_no"], m[0]["spool_id"], m[0]["matched_by"]) == (3, s3.id, "color")


@pytest.mark.asyncio
async def test_color_match_with_different_material_falls_back_to_index(client, db_session):
    s3 = await _colored_spool(db_session, "#0000FF", material="PETG")
    printer = await _printer(db_session, assign={3: s3})
    await _login_as_role(client, db_session, "user")
    m = await _post(client, printer, [{"index": 0, "weight_g": 5, "material": "PLA", "color_hex": "#0000FF"}])
    assert (m[0]["slot_no"], m[0]["matched_by"]) == (1, "index")


@pytest.mark.asyncio
async def test_no_matching_color_uses_index_rule(client, db_session):
    s3 = await _colored_spool(db_session, "#0000FF")
    printer = await _printer(db_session, assign={3: s3})
    await _login_as_role(client, db_session, "user")
    m = await _post(client, printer, [{"index": 0, "weight_g": 5, "material": "PETG", "color_hex": "#00FF00"}])
    assert (m[0]["slot_no"], m[0]["matched_by"]) == (1, "index")


@pytest.mark.asyncio
async def test_slot_map_wins_over_color(client, db_session):
    s3 = await _colored_spool(db_session, "#0000FF")
    printer = await _printer(db_session, assign={3: s3})
    await _login_as_role(client, db_session, "user")
    m = await _post(
        client, printer, [{"index": 0, "weight_g": 5, "color_hex": "#0000FF"}], slot_map={"0": 2}
    )
    assert (m[0]["slot_no"], m[0]["matched_by"]) == (2, "explicit")


@pytest.mark.asyncio
async def test_same_color_twice_uses_different_slots(client, db_session):
    sa = await _colored_spool(db_session, "#0000FF")
    sb = await _colored_spool(db_session, "#0000FF")
    printer = await _printer(db_session, assign={2: sa, 3: sb})
    await _login_as_role(client, db_session, "user")
    m = await _post(
        client,
        printer,
        [
            {"index": 0, "weight_g": 5, "color_hex": "#0000FF"},
            {"index": 1, "weight_g": 5, "color_hex": "#0000FF"},
        ],
    )
    assert m[0]["matched_by"] == m[1]["matched_by"] == "color"
    assert {m[0]["slot_no"], m[1]["slot_no"]} == {2, 3}


def test_pick_slot_by_color_accepts_material_variants():
    candidates = [(1, ["#FF0000"], "PETG"), (2, ["#FF0000"], "PLA+/Pro"), (3, ["#FF0000"], "PLA Matte")]
    # PETG contradicts PLA, the PLA variants do not; tie goes to the lower slot_no.
    assert api.pick_slot_by_color("#FF0000", "PLA", candidates, None, set()) == 2
    assert api.pick_slot_by_color("#FF0000", "PLA", candidates, None, {2}) == 3
    assert api.pick_slot_by_color("#FF0000", "ABS", candidates, None, set()) is None


@pytest.mark.asyncio
async def test_unique_material_slot_is_used_when_color_too_far(client, db_session):
    s1 = await _colored_spool(db_session, "#000000", material="PLA")
    s2 = await _colored_spool(db_session, "#FFFFF0", material="PLA")
    s4 = await _colored_spool(db_session, "#C0C0C0", material="PETG")
    printer = await _printer(db_session, slot_nos=(1, 2, 3, 4), assign={1: s1, 2: s2, 4: s4})
    await _login_as_role(client, db_session, "user")
    m = await _post(client, printer, [{"index": 1, "weight_g": 5, "material": "PETG", "color_hex": "#FF00FF"}])
    assert (m[1]["slot_no"], m[1]["spool_id"], m[1]["matched_by"]) == (4, s4.id, "material")


@pytest.mark.asyncio
async def test_ambiguous_material_keeps_index_rule(client, db_session):
    s1 = await _colored_spool(db_session, "#000000", material="PLA")
    s2 = await _colored_spool(db_session, "#FFFFF0", material="PLA")
    printer = await _printer(db_session, slot_nos=(1, 2, 3), assign={1: s1, 2: s2})
    await _login_as_role(client, db_session, "user")
    m = await _post(client, printer, [{"index": 2, "weight_g": 5, "material": "PLA", "color_hex": "#FF00FF"}])
    assert (m[2]["slot_no"], m[2]["matched_by"]) == (3, "index")


def test_pick_slot_by_material_unique_and_unused():
    cands = [(1, [], "PLA"), (2, [], "PETG"), (4, [], "PLA+")]
    assert api.pick_slot_by_material("PETG", cands, set()) == 2
    assert api.pick_slot_by_material("PETG", cands, {2}) is None
    assert api.pick_slot_by_material("PLA", cands, set()) is None
    assert api.pick_slot_by_material(None, cands, set()) is None


async def _job_ids(client, first, second):
    ids = []
    for body in (first, second):
        resp = await client.post(f"{URL}/jobs", json=body)
        assert resp.status_code == 201, resp.text
        ids.append(resp.json()["job_id"])
    return ids


_TWO = [
    {"index": 0, "weight_g": 5, "material": "PLA", "color_hex": "#FF0000"},
    {"index": 1, "weight_g": 6, "material": "PETG", "color_hex": "#00FF00"},
]


@pytest.mark.asyncio
async def test_identical_report_returns_the_same_job(client, db_session):
    printer = await _printer(db_session)
    await _login_as_role(client, db_session, "user")

    first = await client.post(f"{URL}/jobs", json=_body(printer, _TWO, print_time_s=100))
    again = await client.post(f"{URL}/jobs", json=_body(printer, _TWO[::-1], print_time_s=100))
    assert first.status_code == again.status_code == 201, again.text
    assert again.json() == first.json()
    assert len((await db_session.scalars(select(PrintJob))).all()) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"filaments": [{**_TWO[0], "weight_g": 5.5}, _TWO[1]]},
        {"job_name": "Other"},
        {"print_time_s": 101},
        {"slot_map": {"0": 2}},
    ],
)
@pytest.mark.asyncio
async def test_different_report_creates_a_second_job(client, db_session, change):
    printer = await _printer(db_session)
    await _login_as_role(client, db_session, "user")
    body = _body(printer, _TWO, print_time_s=100)
    first, second = await _job_ids(client, body, {**body, **change})
    assert first != second


@pytest.mark.asyncio
async def test_other_printer_creates_a_second_job(client, db_session):
    a, b = await _printer(db_session), await _printer(db_session)
    await _login_as_role(client, db_session, "user")
    first, second = await _job_ids(client, _body(a, _TWO), _body(b, _TWO))
    assert first != second


@pytest.mark.parametrize(
    "change",
    [
        {"created_at": datetime.now(timezone.utc) - timedelta(seconds=api.DUPLICATE_WINDOW_S + 5)},
        {"status": "completed"},
    ],
)
@pytest.mark.asyncio
async def test_old_or_closed_job_is_not_reused(client, db_session, change):
    printer = await _printer(db_session)
    await _login_as_role(client, db_session, "user")
    body = _body(printer, _TWO)
    first = (await client.post(f"{URL}/jobs", json=body)).json()["job_id"]
    job = await db_session.get(PrintJob, first)
    for key, value in change.items():
        setattr(job, key, value)
    await db_session.commit()
    assert (await client.post(f"{URL}/jobs", json=body)).json()["job_id"] != first


@pytest.mark.parametrize("separate_workers", [False, True])
@pytest.mark.asyncio
async def test_concurrent_reports_create_one_job(tmp_path, monkeypatch, separate_workers):
    # The shared fixtures use one session; this needs a file database with two.
    if separate_workers:  # other processes do not share the asyncio lock
        monkeypatch.setattr(api, "_ingest_lock", contextlib.nullcontext())
    else:
        monkeypatch.setattr(api, "_ingest_lock", asyncio.Lock())
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            printer = await _printer(db)
        data = api.JobIn(**_body(printer, _TWO))
        principal = Principal(auth_type="session", user_id=None)

        async with sessions() as one, sessions() as two:
            results = await asyncio.gather(
                api.ingest_job(data, one, principal), api.ingest_job(data, two, principal)
            )
        assert results[0]["job_id"] == results[1]["job_id"]
        async with sessions() as db:
            assert len((await db.scalars(select(PrintJob))).all()) == 1
    finally:
        await engine.dispose()
