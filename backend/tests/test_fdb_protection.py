"""Schutz einzelner Hersteller/Filamente vor dem FilaMan-DB-Abgleich."""

import json
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.api.v1 import system
from app.models.filament import Filament, Manufacturer
from app.services import filamentdb_import_service as imp
from app.services.fdb_protection import (
    filament_effectively_protected,
    protected_filament_ids,
)
from app.services.filamentdb_import_service import FilamentDBImportService, find_local_manufacturer
from tests.test_filamentdb_link_check import _clear_cache, _fil, _mfr, _payload  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


# ------------------------------------------------------------ Migration


def test_protection_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    from app.core.config import settings

    url = f"sqlite:///{tmp_path / 'prot.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    config = Config()  # kein ini: dessen Logging-Setup wuerde spaetere Tests stoeren
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    command.upgrade(config, "a9c4e2f7b156")
    engine = sa.create_engine(url)
    now = "CURRENT_TIMESTAMP"
    try:
        with engine.begin() as c:
            c.exec_driver_sql(f"INSERT INTO manufacturers (id, name, created_at, updated_at) VALUES (1, 'Acme', {now}, {now})")
            c.exec_driver_sql(
                "INSERT INTO filaments (id, manufacturer_id, designation, type, diameter_mm, color_mode, "
                f"record_token, created_at, updated_at) VALUES (1, 1, 'PLA', 'PLA', 1.75, 'single', 'tok1', {now}, {now})"
            )
        command.upgrade(config, "d3f7a1c9b284")
        insp = sa.inspect(engine)
        for table, name in (
            ("manufacturers", "fdb_protected"),
            ("manufacturers", "fdb_protect_filaments"),
            ("filaments", "fdb_protected"),
        ):
            col = next(c for c in insp.get_columns(table) if c["name"] == name)
            assert col["nullable"] is False
        with engine.begin() as c:
            assert c.exec_driver_sql("SELECT fdb_protected, fdb_protect_filaments FROM manufacturers").one() == (0, 0)
            assert c.exec_driver_sql("SELECT fdb_protected FROM filaments").scalar_one() == 0
        command.downgrade(config, "a9c4e2f7b156")
        insp = sa.inspect(engine)
        assert "fdb_protected" not in {c["name"] for c in insp.get_columns("manufacturers")}
        assert "fdb_protect_filaments" not in {c["name"] for c in insp.get_columns("manufacturers")}
        assert "fdb_protected" not in {c["name"] for c in insp.get_columns("filaments")}
        with engine.begin() as c:
            assert c.exec_driver_sql("SELECT name FROM manufacturers").scalar_one() == "Acme"
    finally:
        engine.dispose()


# ------------------------------------------------------------ Helfer


@pytest.mark.parametrize(
    "fil,mfr,inherit,expected",
    [
        (False, False, False, False),
        (True, False, False, True),
        (False, True, False, False),  # nur Hersteller geschuetzt: Filamente nicht
        (False, True, True, True),
        (False, False, True, False),  # Vererbung wirkt nur bei Herstellerschutz
        (None, None, None, False),
    ],
)
def test_effective_protection_rule(fil, mfr, inherit, expected):
    assert filament_effectively_protected(fil, mfr, inherit) is expected


@pytest.mark.asyncio
async def test_sql_clause_matches_function(db_session):
    cases = [(f, m, i) for f in (False, True) for m in (False, True) for i in (False, True)]
    ids = {}
    for n, (f, m, i) in enumerate(cases):
        mfr = await _mfr(db_session, f"M{n}")
        mfr.fdb_protected, mfr.fdb_protect_filaments = m, i
        fil = await _fil(db_session, mfr, f"F{n}", fdb_id=None)
        fil.fdb_protected = f
        ids[fil.id] = filament_effectively_protected(f, m, i)
    await db_session.flush()
    assert await protected_filament_ids(db_session) == {k for k, v in ids.items() if v}
    some = list(ids)[:3]
    assert await protected_filament_ids(db_session, some) == {k for k in some if ids[k]}
    assert await protected_filament_ids(db_session, []) == set()


# ------------------------------------------------------------ API


@pytest.mark.asyncio
async def test_api_fields_and_inheritance_reset(auth_client, db_session):
    client, csrf = auth_client
    h = {"X-CSRF-Token": csrf}
    resp = await client.post(
        "/api/v1/manufacturers", json={"name": "Acme", "fdb_protect_filaments": True}, headers=h
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["fdb_protected"] is False and resp.json()["fdb_protect_filaments"] is False
    mid = resp.json()["id"]

    resp = await client.patch(
        f"/api/v1/manufacturers/{mid}", json={"fdb_protected": True, "fdb_protect_filaments": True}, headers=h
    )
    assert resp.status_code == 200
    assert resp.json()["fdb_protected"] and resp.json()["fdb_protect_filaments"]
    listed = (await client.get("/api/v1/manufacturers")).json()
    items = listed["items"] if isinstance(listed, dict) else listed
    entry = next(m for m in items if m["id"] == mid)
    assert entry["fdb_protected"] is True and entry["fdb_protect_filaments"] is True

    fresp = await client.post(
        "/api/v1/filaments",
        json={"manufacturer_id": mid, "designation": "PLA", "material_type": "PLA", "diameter_mm": 1.75},
        headers=h,
    )
    assert fresp.status_code == 201, fresp.text
    fid = fresp.json()["id"]
    assert fresp.json()["fdb_protected"] is False and fresp.json()["fdb_protected_by_manufacturer"] is True
    detail = (await client.get(f"/api/v1/filaments/{fid}")).json()
    assert detail["fdb_protected_by_manufacturer"] is True and detail["manufacturer"]["fdb_protected"] is True
    flist = (await client.get("/api/v1/filaments")).json()["items"]
    assert next(f for f in flist if f["id"] == fid)["fdb_protected_by_manufacturer"] is True

    presp = await client.patch(f"/api/v1/filaments/{fid}", json={"fdb_protected": True}, headers=h)
    assert presp.status_code == 200 and presp.json()["fdb_protected"] is True
    # explizites null aendert nichts (NOT NULL)
    presp = await client.patch(f"/api/v1/filaments/{fid}", json={"fdb_protected": None}, headers=h)
    assert presp.status_code == 200 and presp.json()["fdb_protected"] is True

    # Herstellerschutz aus: Vererbung serverseitig aus
    resp = await client.patch(f"/api/v1/manufacturers/{mid}", json={"fdb_protected": False}, headers=h)
    assert resp.json()["fdb_protected"] is False and resp.json()["fdb_protect_filaments"] is False
    resp = await client.patch(f"/api/v1/manufacturers/{mid}", json={"fdb_protect_filaments": True}, headers=h)
    assert resp.json()["fdb_protect_filaments"] is False
    detail = (await client.get(f"/api/v1/filaments/{fid}")).json()
    assert detail["fdb_protected_by_manufacturer"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["jsonl", "json"])
async def test_backup_round_trip_keeps_protection(auth_client, db_session, tmp_path, monkeypatch, format):
    monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
    mfr = await _mfr(db_session, "Acme")
    mfr.fdb_protected, mfr.fdb_protect_filaments = True, True
    fil = await _fil(db_session, mfr, "PLA", fdb_id=None)
    fil.fdb_protected = True
    await db_session.commit()
    mfr_id, fil_id = mfr.id, fil.id

    client, token = auth_client
    exported = await client.get(f"/api/v1/admin/system/backup/export-inventory?format={format}")
    assert exported.status_code == 200, exported.text

    async def restore(content):
        resp = await client.post(
            "/api/v1/admin/system/backup/import-inventory",
            files={"file": (f"backup.{format}", content, exported.headers["content-type"])},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200, resp.text
        db_session.expire_all()
        m = await db_session.get(Manufacturer, mfr_id)
        f = await db_session.get(Filament, fil_id)
        return m.fdb_protected, m.fdb_protect_filaments, f.fdb_protected

    assert await restore(exported.content) == (True, True, True)

    # Altes Backup ohne die Spalten: Standard false
    def strip(row):
        for key in ("fdb_protected", "fdb_protect_filaments"):
            row.pop(key, None)

    if format == "json":
        payload = json.loads(exported.content)
        for table in ("manufacturers", "filaments"):
            for row in payload["data"][table]:
                strip(row)
        old = json.dumps(payload).encode()
    else:
        lines = []
        for line in exported.content.decode().splitlines():
            record = json.loads(line)
            if record.get("table") in ("manufacturers", "filaments") and "row" in record:
                strip(record["row"])
            elif isinstance(record.get("data"), dict):
                strip(record["data"])
            lines.append(json.dumps(record))
        old = ("\n".join(lines) + "\n").encode()
    assert b"fdb_protect" not in old
    assert await restore(old) == (False, False, False)


# ------------------------------------------------------------ Abgleich (linked)


def _changing_payload(**extra):
    return _payload(
        manufacturers=[{"id": 5, "name": "Acme", "website": "https://acme.example"}],
        filaments=[
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "New Name",
             "diameter_mm": 1.75, "color_mode": "single"},
        ],
        **extra,
    )


async def _linked_pair(db_session, *, mfr_protected=False, inherit=False, fil_protected=False):
    mfr = await _mfr(db_session, "Acme", 5)
    mfr.fdb_protected, mfr.fdb_protect_filaments = mfr_protected, inherit
    fil = await _fil(db_session, mfr, "Old Name", 71)
    fil.fdb_protected = fil_protected
    await db_session.commit()
    return mfr, fil


async def _update_all(db_session, fdb_id=71, fdb_mfr_id=5):
    service = FilamentDBImportService(db_session)
    return await service.update_linked_filaments(
        [{"fdb_id": fdb_id, "fields": ["designation"]}],
        [{"fdb_manufacturer_id": fdb_mfr_id, "fields": ["url"]}],
        snapshot_id="snap",
    )


@pytest.mark.asyncio
async def test_unprotected_is_updated(db_session):
    mfr, fil = await _linked_pair(db_session)
    _changing_payload()
    result = await _update_all(db_session)
    assert result.filaments_updated == 1 and result.manufacturers_updated == 1
    await db_session.refresh(mfr)
    await db_session.refresh(fil)
    assert fil.designation == "New Name" and mfr.url == "https://acme.example"


@pytest.mark.asyncio
async def test_protected_filament_is_never_changed_and_counted(db_session):
    mfr, fil = await _linked_pair(db_session, fil_protected=True)
    _changing_payload()
    service = FilamentDBImportService(db_session)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert out["protected"] == {"manufacturers": 0, "filaments": 1}
    assert out["identical_count"] == 0
    assert all(g["filaments"] == [] for g in out["manufacturers"])
    result = await _update_all(db_session)
    # Manipulierte Anfrage: Warnung, Filament unveraendert; der Hersteller (ungeschuetzt) wird aktualisiert
    assert result.filaments_updated == 0 and any("geschuetzt" in w for w in result.warnings)
    await db_session.refresh(fil)
    await db_session.refresh(mfr)
    assert fil.designation == "Old Name" and mfr.url == "https://acme.example"


@pytest.mark.asyncio
async def test_protected_manufacturer_only_keeps_filaments_updatable(db_session):
    mfr, fil = await _linked_pair(db_session, mfr_protected=True, inherit=False)
    _changing_payload()
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["protected"] == {"manufacturers": 1, "filaments": 0}
    [group] = out["manufacturers"]
    assert group["changes"] == [] and group["sendable_fields"] == []
    assert [f["fdb_id"] for f in group["filaments"]] == [71]
    result = await _update_all(db_session)
    assert result.filaments_updated == 1 and result.manufacturers_updated == 0
    assert any("geschuetzt" in w for w in result.warnings)
    await db_session.refresh(mfr)
    await db_session.refresh(fil)
    assert fil.designation == "New Name" and mfr.url is None and mfr.name == "Acme"


@pytest.mark.asyncio
async def test_inheritance_protects_filaments_too(db_session):
    mfr, fil = await _linked_pair(db_session, mfr_protected=True, inherit=True)
    _changing_payload()
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["protected"] == {"manufacturers": 1, "filaments": 1}
    result = await _update_all(db_session)
    assert result.filaments_updated == 0 and result.manufacturers_updated == 0
    await db_session.refresh(mfr)
    await db_session.refresh(fil)
    assert fil.designation == "Old Name" and mfr.url is None


@pytest.mark.asyncio
async def test_inheritance_flag_without_manufacturer_protection_does_nothing(db_session):
    mfr, fil = await _linked_pair(db_session, mfr_protected=False, inherit=True)
    _changing_payload()
    result = await _update_all(db_session)
    assert result.filaments_updated == 1 and result.manufacturers_updated == 1


@pytest.mark.asyncio
async def test_protected_manufacturer_name_and_logos_not_offered(db_session, monkeypatch, tmp_path):
    mfr = await _mfr(db_session, "acme", 5)
    mfr.fdb_protected = True
    await db_session.commit()
    monkeypatch.setattr(imp, "LOGO_DIR", tmp_path)
    calls = []

    async def fake_get(self, url, *a, **k):
        calls.append(url)
        return httpx.Response(200, content=PNG, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    _payload(
        manufacturers=[{"id": 5, "name": "Acme", "slug": "acme", "has_web_logo": True,
                        "website": "https://acme.example", "web_logo_updated_at": "2026-01-01"}],
        filaments=[],
    )
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["manufacturers"] == [] and calls == []
    await db_session.refresh(mfr)
    assert mfr.name == "acme" and mfr.url is None and mfr.logo_file is None
    assert mfr.custom_fields == {"filamentdb_id": 5}  # keine Logo-Zeitstempel geschrieben

    mfr.fdb_protected = False
    await db_session.commit()
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert calls  # ungeschuetzt: Logo wird geladen und angeboten
    assert {c["field"] for c in out["manufacturers"][0]["changes"]} >= {"name", "url", "logo"}


@pytest.mark.asyncio
async def test_redirect_may_still_follow_id_of_protected_manufacturer(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    mfr.fdb_protected = True
    await db_session.commit()
    _payload(manufacturers=[{"id": 9, "name": "Acme"}], filaments=[], manufacturer_redirects=[{"from_id": 5, "to_id": 9}])
    await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    await db_session.refresh(mfr)
    assert mfr.custom_fields["filamentdb_id"] == 9


@pytest.mark.asyncio
async def test_find_local_manufacturer_does_not_stamp_protected(db_session):
    protected = await _mfr(db_session, "Prot")
    protected.fdb_protected = True
    open_ = await _mfr(db_session, "Open")
    await db_session.commit()
    assert (await find_local_manufacturer(db_session, 7, "prot")).id == protected.id
    assert (await find_local_manufacturer(db_session, 8, "open")).id == open_.id
    assert protected.custom_fields is None
    assert open_.custom_fields == {"filamentdb_id": 8}


# ------------------------------------------------------------ Import (execute)


@pytest.mark.asyncio
async def test_execute_update_skips_protected_and_updates_open(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    prot = await _fil(db_session, mfr, "Old A", 71)
    prot.fdb_protected = True
    open_ = await _fil(db_session, mfr, "Old B", 72)
    await db_session.commit()
    _payload(
        filaments=[
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "New A", "diameter_mm": 1.75, "color_mode": "single"},
            {"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "New B", "diameter_mm": 1.75, "color_mode": "single"},
        ]
    )
    result = await FilamentDBImportService(db_session).execute(
        filament_ids=[71, 72], update_filament_ids=[71, 72], snapshot_id="snap"
    )
    assert result.filaments_created == 0 and result.filaments_updated == 1
    assert any("geschuetzt" in w for w in result.warnings)
    await db_session.refresh(prot)
    await db_session.refresh(open_)
    assert prot.designation == "Old A" and open_.designation == "New B"


@pytest.mark.asyncio
async def test_execute_fully_protected_manufacturer_imports_new_filaments_only(db_session, monkeypatch, tmp_path):
    mfr = await _mfr(db_session, "Acme", 5)
    mfr.fdb_protected, mfr.fdb_protect_filaments = True, True
    mfr.url = "https://own.example"
    existing = await _fil(db_session, mfr, "Linked PLA", 71)
    await db_session.commit()
    monkeypatch.setattr(imp, "LOGO_DIR", tmp_path)
    calls = []

    async def fake_get(self, url, *a, **k):
        calls.append(url)
        return httpx.Response(200, content=PNG, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    _payload(
        manufacturers=[{"id": 5, "name": "Acme", "slug": "acme", "has_web_logo": True,
                        "website": "https://db.example"}],
        filaments=[
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Changed", "diameter_mm": 1.75, "color_mode": "single"},
            {"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "Brand New", "diameter_mm": 1.75,
             "color_mode": "single", "hex_color": "#112233"},
        ],
        spool_profiles=[{"id": 3, "empty_weight_g": 250.0}],
    )
    result = await FilamentDBImportService(db_session).execute(
        spool_detail_target="both", update_filament_ids=[71, 72], snapshot_id="snap"
    )
    assert result.filaments_created == 1 and result.filaments_updated == 0 and result.filaments_skipped == 1
    assert calls == []  # kein Logo-Download fuer den geschuetzten Hersteller
    await db_session.refresh(mfr)
    await db_session.refresh(existing)
    assert mfr.url == "https://own.example" and mfr.logo_file is None and mfr.empty_spool_weight_g is None
    assert existing.designation == "Linked PLA"
    fils = (await db_session.execute(select(Filament).order_by(Filament.id))).scalars().all()
    assert [f.designation for f in fils] == ["Linked PLA", "Brand New"]
    new = fils[1]
    assert new.manufacturer_id == mfr.id and new.custom_fields["filamentdb_id"] == 72
    # Wiederholung: keine Duplikate
    result = await FilamentDBImportService(db_session).execute(snapshot_id="snap")
    assert result.filaments_created == 0
    assert len((await db_session.execute(select(Filament))).scalars().all()) == 2


@pytest.mark.asyncio
async def test_execute_unlinked_protected_manufacturer_matched_by_name_without_stamp(db_session):
    mfr = await _mfr(db_session, "Acme")  # nicht verknuepft
    mfr.fdb_protected = True
    await db_session.commit()
    _payload(
        filaments=[
            {"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "Brand New", "diameter_mm": 1.75, "color_mode": "single"},
        ]
    )
    result = await FilamentDBImportService(db_session).execute(snapshot_id="snap")
    assert result.manufacturers_created == 0 and result.filaments_created == 1
    await db_session.refresh(mfr)
    assert mfr.custom_fields is None  # nicht gestempelt
    assert len((await db_session.execute(select(Manufacturer))).scalars().all()) == 1
    fil = (await db_session.execute(select(Filament))).scalars().one()
    assert fil.manufacturer_id == mfr.id


@pytest.mark.asyncio
async def test_execute_spool_profile_and_logo_applied_to_unprotected_manufacturer(db_session, monkeypatch, tmp_path):
    mfr = await _mfr(db_session, "Acme", 5)
    await db_session.commit()
    monkeypatch.setattr(imp, "LOGO_DIR", tmp_path)

    async def fake_get(self, url, *a, **k):
        return httpx.Response(200, content=PNG, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    _payload(
        manufacturers=[{"id": 5, "name": "Acme", "slug": "acme", "has_web_logo": True}],
        filaments=[{"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "X", "diameter_mm": 1.75,
                    "color_mode": "single", "spool_profile_id": 3}],
        spool_profiles=[{"id": 3, "empty_weight_g": 250.0}],
    )
    await FilamentDBImportService(db_session).execute(spool_detail_target="both", snapshot_id="snap")
    await db_session.refresh(mfr)
    assert mfr.empty_spool_weight_g == 250.0 and mfr.logo_file == f"{mfr.id}.png"


# ------------------------------------------------------------ Verknuepfen / Vorschlaege


@pytest.mark.asyncio
async def test_link_filaments_and_suggestions_skip_protected(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    prot = await _fil(db_session, mfr, "Linked PLA", None)
    prot.fdb_protected = True
    open_ = await _fil(db_session, mfr, "Linked PLA", None)
    await db_session.commit()
    _payload()
    service = FilamentDBImportService(db_session)
    suggestions = await service.unlinked_suggestions(snapshot_id="snap")
    assert [i["local_id"] for i in suggestions["items"]] == [open_.id]
    out = await service.link_filaments(
        [{"local_id": prot.id, "fdb_id": 71}, {"local_id": open_.id, "fdb_id": 71}], snapshot_id="snap"
    )
    assert out["linked"] == 1 and any("geschuetzt" in w for w in out["warnings"])
    await db_session.refresh(prot)
    await db_session.refresh(open_)
    assert prot.custom_fields is None and open_.custom_fields == {"filamentdb_id": 71}


@pytest.mark.asyncio
async def test_diff_filaments_marks_protected_without_changes(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    fil = await _fil(db_session, mfr, "Old", 71)
    fil.fdb_protected = True
    await db_session.commit()
    _changing_payload()
    [res] = (await FilamentDBImportService(db_session).diff_filaments([71], snapshot_id="snap")).results
    assert res["protected"] is True and res["changes"] == [] and res["local_id"] == fil.id
