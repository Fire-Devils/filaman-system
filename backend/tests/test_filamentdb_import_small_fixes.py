"""Kleinere Korrekturen am FilamentDB-Import: Header, Nebenlaeufigkeit, Zeilenwahl, Herstellerzuordnung."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from app.core.cache import response_cache
from app.core.fdb_http import fdb_headers
from app.models.filament import Color, Filament, FilamentColor, Manufacturer
from app.services import filamentdb_import_service as imp
from app.services.fdb_color_library import colors_diff
from app.services.filamentdb_import_service import (
    SYNC_CACHE_KEY,
    FilamentDBImportService,
    ImportResult,
)
from sqlalchemy import select


@pytest.fixture(autouse=True)
def _clear():
    response_cache.clear()
    imp.reset_link_check_cache()
    yield
    response_cache.clear()
    imp.reset_link_check_cache()


async def _mfr(db, name, fdb_id=None):
    mfr = Manufacturer(name=name, custom_fields={"filamentdb_id": fdb_id} if fdb_id else None)
    db.add(mfr)
    await db.flush()
    return mfr


async def _fil(db, mfr, designation="PLA X", fdb_id=71, material="PLA"):
    fil = Filament(
        manufacturer_id=mfr.id, designation=designation, material_type=material, diameter_mm=1.75,
        color_mode="single", custom_fields={"filamentdb_id": fdb_id} if fdb_id else None,
    )
    db.add(fil)
    await db.flush()
    return fil


def _set_snapshot(payload):
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "snap", "data": payload})


def _payload(**kw):
    p = {
        "synced_at": "t",
        "manufacturers": [{"id": 5, "name": "Acme"}],
        "filaments": [{"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "PLA X"}],
        "materials": [{"id": 6, "key": "pla", "name": "PLA"}],
        "spool_profiles": [],
        "colors": [],
    }
    p.update(kw)
    return p


# ------------------------------------------------------------ 1: User-Agent


@pytest.mark.asyncio
async def test_all_fdb_requests_send_the_version_user_agent(db_session, monkeypatch, tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("user-agent", ""))
        if "/uploads/logos/" in request.url.path:
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        return httpx.Response(200, json={"synced_at": "t", "manufacturers": [], "filaments": []})

    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(imp.httpx, "AsyncClient", factory)
    monkeypatch.setattr(imp, "LOGO_DIR", tmp_path)
    service = FilamentDBImportService(db_session)
    await service.test_connection()
    await service._fetch_sync_data(force_refresh=True)
    mfr = await _mfr(db_session, "Acme", 5)
    await db_session.commit()
    await service._download_manufacturer_logos(
        [{"id": 5, "name": "Acme", "slug": "acme", "has_web_logo": True}], {5: mfr.id}, ImportResult()
    )
    assert len(seen) == 3
    assert set(seen) == {fdb_headers()["User-Agent"]}
    assert seen[0].startswith("FilaMan/")


# ------------------------------------------------------------ 2a: Single-Flight


@pytest.mark.asyncio
async def test_parallel_cache_misses_download_the_catalog_once(db_session, monkeypatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"synced_at": "t", "manufacturers": [], "filaments": []})

    real = httpx.AsyncClient

    async def slow_factory_get(self, *a, **k):
        await asyncio.sleep(0.05)
        return await real.get(self, *a, **k)

    class Slow(real):
        get = slow_factory_get

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return Slow(*a, **kw)

    monkeypatch.setattr(imp.httpx, "AsyncClient", factory)
    service = FilamentDBImportService(db_session)
    snaps = await asyncio.gather(*(service._fetch_sync_data() for _ in range(5)))
    assert calls == 1
    assert len({s.snapshot_id for s in snaps}) == 1
    await service._fetch_sync_data(force_refresh=True)
    assert calls == 2


# ------------------------------------------------------------ 2b: Schreib-Lock


@pytest.mark.asyncio
async def test_write_paths_never_run_in_parallel(db_session, monkeypatch):
    running = 0
    peak = 0

    async def fake_link(self, *a, **k):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return {"linked": 0}

    monkeypatch.setattr(
        FilamentDBImportService, "link_filaments", imp._serialized_write(fake_link)
    )
    monkeypatch.setattr(
        FilamentDBImportService, "execute", imp._serialized_write(fake_link)
    )
    s = FilamentDBImportService(db_session)
    await asyncio.gather(s.link_filaments([]), s.execute(), s.link_filaments([]), s.execute())
    assert peak == 1


def test_write_methods_are_serialized():
    for name in ("link_filaments", "update_linked_filaments", "execute"):
        assert hasattr(getattr(FilamentDBImportService, name), "__wrapped__"), name


# ------------------------------------------------------------ 2c: Link-Check wartet nicht


@pytest.mark.asyncio
async def test_link_check_waiters_get_stale_state_immediately(db_session, monkeypatch):
    await _mfr(db_session, "Ghost", 77)
    await db_session.commit()
    gate = asyncio.Event()
    calls = 0

    async def slow_fetch(self, *a, **k):
        nonlocal calls
        calls += 1
        await gate.wait()
        return SimpleNamespace(snapshot_id="s", synced_at=None, data={"manufacturers": [{"id": 9, "name": "T"}], "filaments": [{"id": 1}]})

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", slow_fetch)
    first = asyncio.create_task(imp.link_issues_overview(db_session))
    await asyncio.sleep(0.01)
    # Zweiter Aufruf wartet nicht hinter dem laufenden Abruf, sondern bekommt sofort "nicht verfuegbar".
    second = await asyncio.wait_for(imp.link_issues_overview(db_session), timeout=1)
    assert second == {"available": False, "manufacturers": [], "filaments": []}
    gate.set()
    out = await first
    assert out["available"] is True and calls == 1


@pytest.mark.asyncio
async def test_link_check_fetch_has_a_short_timeout(db_session, monkeypatch):
    await _mfr(db_session, "Ghost", 77)
    await db_session.commit()
    monkeypatch.setattr(imp, "LINK_CHECK_FETCH_TIMEOUT", 0.05)

    async def hang(self, *a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", hang)
    out = await asyncio.wait_for(imp.link_issues_overview(db_session), timeout=2)
    assert out["available"] is False
    # Fehlersperre gesetzt: kein erneuter Abruf
    assert imp._link_check_cache.get("error_until", 0) > 0


# ------------------------------------------------------------ 3: Zeilenwahl


@pytest.mark.asyncio
async def test_linked_rows_prefer_matching_manufacturer_then_lowest_id(db_session):
    foreign = await _mfr(db_session, "Collective", 99)
    right = await _mfr(db_session, "Acme", 5)
    f_foreign = await _fil(db_session, foreign)  # kleinste ID, falscher Hersteller
    f_right = await _fil(db_session, right)
    await db_session.commit()
    service = FilamentDBImportService(db_session)
    data = _payload()
    linked, _ = await service._linked_local_filaments(data)
    assert linked[71].id == f_right.id
    # beide gelten weiter als verknuepft (nichts verschwindet): ohne Snapshot kleinste ID
    plain, unlinked = await service._linked_local_filaments()
    assert plain[71].id == f_foreign.id and unlinked == 0
    # kein passender Hersteller -> kleinste ID
    data2 = _payload(manufacturers=[{"id": 6, "name": "Other"}],
                     filaments=[{"id": 71, "manufacturer_id": 6, "material_id": 6}])
    other, _ = await service._linked_local_filaments(data2)
    assert other[71].id == f_foreign.id


@pytest.mark.asyncio
async def test_linked_row_falls_back_to_manufacturer_name(db_session):
    foreign = await _mfr(db_session, "Collective", 99)
    named = await _mfr(db_session, "Acme")  # ohne gespeicherte ID, gleicher Name
    await _fil(db_session, foreign)
    f_named = await _fil(db_session, named)
    await db_session.commit()
    linked, _ = await FilamentDBImportService(db_session)._linked_local_filaments(_payload())
    assert linked[71].id == f_named.id


# ------------------------------------------------------------ 4: Hersteller per ID


@pytest.mark.asyncio
async def test_preview_and_fetch_match_manufacturer_by_stored_id(db_session):
    # lokal umbenannt: Name "Renamed", gespeicherte FDB-ID 5
    mfr = await _mfr(db_session, "Renamed", 5)
    await _fil(db_session, mfr, designation="PLA X", fdb_id=None)
    await db_session.commit()
    _set_snapshot(_payload())
    service = FilamentDBImportService(db_session)
    fetched = await service.fetch_filaments([5], snapshot_id="snap")
    assert fetched.filaments[0]["_exists"] is True
    preview = await service.preview(snapshot_id="snap")
    assert preview.manufacturers[0]["_exists"] is True
    assert preview.filaments[0]["_exists"] is True
    mp = await service.preview_manufacturers(snapshot_id="snap")
    assert mp.manufacturers[0]["_exists"] is True


@pytest.mark.asyncio
async def test_unlinked_suggestions_use_stored_manufacturer_id(db_session):
    mfr = await _mfr(db_session, "Renamed", 5)
    local = await _fil(db_session, mfr, designation="PLA X", fdb_id=None)
    await db_session.commit()
    _set_snapshot(_payload())
    out = await FilamentDBImportService(db_session).unlinked_suggestions(snapshot_id="snap")
    item = next(i for i in out["items"] if i["local_id"] == local.id)
    assert item["suggestion"] and item["suggestion"]["fdb_id"] == 71


@pytest.mark.asyncio
async def test_link_filaments_accepts_stored_manufacturer_id_without_replace(db_session):
    mfr = await _mfr(db_session, "Renamed", 5)
    local = await _fil(db_session, mfr, designation="PLA X", fdb_id=None)
    await db_session.commit()
    _set_snapshot(_payload())
    out = await FilamentDBImportService(db_session).link_filaments(
        [{"local_id": local.id, "fdb_id": 71}], snapshot_id="snap"
    )
    assert out["linked"] == 1
    assert not any("Hersteller passt nicht" in w for w in out["warnings"])


# ------------------------------------------------------------ 6: Farbreihenfolge


@pytest.mark.asyncio
async def test_created_color_order_matches_colors_diff(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    fil = await _fil(db_session, mfr)
    await db_session.commit()
    data = {"id": 71, "colors": [
        {"hex_code": "#111111", "color_name": "A", "position": 0},
        {"hex_code": "#222222", "color_name": "B", "position": 1},
    ]}
    service = FilamentDBImportService(db_session)
    cmap = await service._import_colors(service._extract_colors([data]), ImportResult())
    await service._create_filament_colors(fil.id, data, cmap)
    await db_session.commit()
    rows = (await db_session.execute(
        select(Color.hex_code, Color.name, FilamentColor.display_name_override)
        .join(FilamentColor, FilamentColor.color_id == Color.id)
        .where(FilamentColor.filament_id == fil.id).order_by(FilamentColor.position)
    )).all()
    local = [(h, o or n) for h, n, o in rows]
    assert colors_diff(data, local) is None


# ------------------------------------------------------------ 5: Spulenprofil am Hersteller


@pytest.mark.asyncio
async def test_spool_profile_on_manufacturer_resolves_nested_manufacturer_and_profile(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    await db_session.commit()
    fils = [
        {"id": 1, "manufacturer": {"id": 5}, "spool_profile": {"id": 9, "empty_weight_g": 220, "spool_material": "plastic"}},
        {"id": 2, "manufacturer_id": 5, "spool_profile_id": 9},
    ]
    await FilamentDBImportService(db_session)._apply_spool_profiles_to_manufacturers(
        fils, {5: mfr.id}, {9: {"id": 9, "empty_weight_g": 220, "spool_material": "plastic"}}, ImportResult()
    )
    await db_session.commit()
    await db_session.refresh(mfr)
    assert mfr.empty_spool_weight_g == 220 and mfr.spool_material == "plastic"
