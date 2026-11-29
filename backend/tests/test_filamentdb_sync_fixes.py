"""Sync review fixes: empty FDB values, savepoints, collective manufacturers, logo bytes, error bodies."""

import json

import httpx
import pytest
from app.api.v1 import system as system_api
from app.core.cache import response_cache
from app.models.filament import Filament, Manufacturer
from app.services import filamentdb_import_service as imp
from app.services.filamentdb_import_service import (
    SYNC_CACHE_KEY,
    FilamentDBImportError,
    FilamentDBImportService,
    ImportResult,
    find_local_manufacturer,
)
from sqlalchemy.exc import IntegrityError

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16


@pytest.fixture(autouse=True)
def _clear_cache():
    response_cache.clear()
    yield
    response_cache.clear()


def _payload(**overrides):
    payload = {
        "synced_at": "2026-01-01T00:00:00Z",
        "manufacturers": [{"id": 5, "name": "Acme", "website": "https://acme.example"}],
        "filaments": [
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Linked PLA",
             "diameter_mm": 1.75, "color_mode": "single"},
        ],
        "materials": [{"id": 6, "key": "pla", "name": "PLA"}],
        "spool_profiles": [],
        "colors": [],
    }
    payload.update(overrides)
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "snap", "data": payload})
    return payload


async def _mfr(db, name, fdb_id=None):
    mfr = Manufacturer(name=name, custom_fields={"filamentdb_id": fdb_id} if fdb_id else None)
    db.add(mfr)
    await db.flush()
    return mfr


async def _fil(db, mfr, designation="Linked PLA", fdb_id=71, **kw):
    fil = Filament(
        manufacturer_id=mfr.id, designation=designation, material_type="PLA", diameter_mm=1.75,
        color_mode="single", custom_fields={"filamentdb_id": fdb_id} if fdb_id else None, **kw,
    )
    db.add(fil)
    await db.flush()
    return fil


def _changed_fields(out):
    return {c["field"] for g in out["manufacturers"] for f in g["filaments"] for c in f["changes"]}


# ------------------------------------------------------------------ A1


@pytest.mark.asyncio
async def test_empty_fdb_values_are_no_change(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    await _fil(db_session, mfr, shop_url="https://shop", price=20.0,
               manufacturer_color_name="Red", density_g_cm3=1.24)
    await db_session.commit()
    _payload(filaments=[{
        "id": 71, "manufacturer_id": 5, "material_id": 6, "designation": " ", "diameter_mm": 1.75,
        "color_mode": "single", "color_name": "", "price": None, "shop_url": None, "density_g_cm3": None,
    }])
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert _changed_fields(out) == set()


@pytest.mark.asyncio
async def test_missing_material_offers_no_pla_fallback(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    fil = await _fil(db_session, mfr)
    fil.material_type = "PETG"
    await db_session.commit()
    _payload(filaments=[{"id": 71, "manufacturer_id": 5, "material_id": 99, "designation": "Linked PLA",
                         "diameter_mm": 1.75, "color_mode": "single"}])
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert "material_type" not in _changed_fields(out)


@pytest.mark.asyncio
async def test_apply_never_writes_empty_values_or_empty_colors(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    fil = await _fil(db_session, mfr, manufacturer_color_name="Red")
    await db_session.commit()
    result = ImportResult()
    ok = await FilamentDBImportService(db_session)._apply_linked_filament_changes(
        fil.id, {"id": 71, "colors": []},
        {"manufacturer_color_name": None, "designation": "", "material_type": None,
         "colors": [{"hex_code": "#ff0000", "name": None}]},
        result,
    )
    assert ok
    await db_session.refresh(fil)
    assert (fil.manufacturer_color_name, fil.designation, fil.material_type) == ("Red", "Linked PLA", "PLA")


@pytest.mark.asyncio
async def test_failing_entry_does_not_roll_back_the_rest(db_session, monkeypatch):
    mfr = await _mfr(db_session, "Acme", 5)
    first = await _fil(db_session, mfr, "One", 71)
    second = await _fil(db_session, mfr, "Two", 72)
    await db_session.commit()
    first_id = first.id
    _payload(filaments=[
        {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "One new", "diameter_mm": 1.75,
         "color_mode": "single"},
        {"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "Two new", "diameter_mm": 1.75,
         "color_mode": "single"},
    ])
    service = FilamentDBImportService(db_session)
    original = service._apply_linked_filament_changes

    async def flaky(local_id, fil_data, chosen, result):
        if local_id == first_id:
            local = await db_session.get(Filament, local_id)
            local.designation = "half written"
            await db_session.flush()
            raise IntegrityError("stmt", {}, Exception("boom"))
        return await original(local_id, fil_data, chosen, result)

    monkeypatch.setattr(service, "_apply_linked_filament_changes", flaky)
    result = await service.update_linked_filaments(
        [{"fdb_id": 71, "fields": ["designation"]}, {"fdb_id": 72, "fields": ["designation"]}],
        snapshot_id="snap",
    )
    assert result.filaments_updated == 1
    assert any("#71" in w and "IntegrityError" in w for w in result.warnings)
    assert not any("boom" in w for w in result.warnings)
    await db_session.refresh(first)
    await db_session.refresh(second)
    assert first.designation == "One" and second.designation == "Two new"


# ------------------------------------------------------------------ A2


async def _collective(db_session, extra_foreign=False):
    generic = await _mfr(db_session, "Generic")
    acme = await _mfr(db_session, "Acme")
    await _fil(db_session, generic, "Old name", 71)
    if extra_foreign:
        await _fil(db_session, generic, "Other", 72)
    await db_session.commit()
    _payload(
        manufacturers=[
            {"id": 5, "name": "Acme", "website": "https://acme.example"},
            {"id": 6, "name": "Other Brand"},
        ],
        filaments=[
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Linked PLA", "diameter_mm": 1.75,
             "color_mode": "single"},
            {"id": 72, "manufacturer_id": 6, "material_id": 6, "designation": "Other", "diameter_mm": 1.75,
             "color_mode": "single"},
        ],
    )
    return generic, acme


@pytest.mark.asyncio
async def test_name_match_wins_over_filament_stage(db_session):
    generic, acme = await _collective(db_session)
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    group = next(g for g in out["manufacturers"] if g["fdb_manufacturer_id"] == 5)
    assert group["local_id"] == acme.id
    await db_session.refresh(generic)
    assert generic.custom_fields is None


@pytest.mark.asyncio
async def test_collective_manufacturer_is_never_stamped_for_a_foreign_brand(db_session):
    generic, _acme = await _collective(db_session, extra_foreign=True)
    # Kein "Acme" lokal: Generic enthaelt Filamente zweier FDB-Hersteller.
    acme = await db_session.get(Manufacturer, _acme.id)
    acme.name = "Something Else"
    await db_session.commit()
    service = FilamentDBImportService(db_session)
    full = await service._linked_detail("snap")
    pkg = await service._linked_detail("snap", only_fdb_fils={71}, only_fdb_mfrs={5})
    for detail in (full, pkg):
        group = next(g for g in detail["manufacturers"] if g["fdb_manufacturer_id"] == 5)
        assert group["local_id"] is None
    await db_session.refresh(generic)
    assert generic.custom_fields is None


@pytest.mark.asyncio
async def test_renamed_manufacturer_still_found_via_filaments(db_session):
    local = await _mfr(db_session, "Totally Different")
    await _fil(db_session, local, "Linked PLA", 71)
    await db_session.commit()
    _payload()
    out = await FilamentDBImportService(db_session)._linked_detail("snap")
    group = next(g for g in out["manufacturers"] if g["fdb_manufacturer_id"] == 5)
    assert group["local_id"] == local.id
    await db_session.refresh(local)
    assert local.custom_fields == {"filamentdb_id": 5}


@pytest.mark.asyncio
async def test_find_local_manufacturer_foreign_ids_param(db_session):
    local = await _mfr(db_session, "Mixed")
    assert await find_local_manufacturer(db_session, 5, "Nope", {local.id}, fdb_mfr_ids_by_local={local.id: {5, 6}}) is None
    found = await find_local_manufacturer(db_session, 5, "Nope", {local.id}, fdb_mfr_ids_by_local={local.id: {5}})
    assert found is local


# ------------------------------------------------------------------ B4


class _LogoClient:
    content = b"<html>nope</html>"

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, *a, **k):
        return httpx.Response(200, content=self.content, request=httpx.Request("GET", url))


@pytest.mark.asyncio
async def test_download_rejects_invalid_logo_bytes(db_session, monkeypatch, tmp_path):
    mfr = await _mfr(db_session, "Acme", 5)
    await db_session.commit()
    monkeypatch.setattr(imp, "LOGO_DIR", tmp_path)
    monkeypatch.setattr(imp.httpx, "AsyncClient", _LogoClient)
    result = ImportResult()
    await FilamentDBImportService(db_session)._download_manufacturer_logos(
        [{"id": 5, "name": "Acme", "slug": "acme", "has_web_logo": True, "has_label_logo": True}],
        {5: mfr.id}, result,
    )
    assert list(tmp_path.iterdir()) == []
    assert result.logos_downloaded == 0 and result.logos_failed == 1
    assert sum("nicht geschrieben" in w for w in result.warnings) == 2
    await db_session.refresh(mfr)
    assert mfr.logo_file is None and mfr.label_logo_file is None


@pytest.mark.asyncio
async def test_download_writes_valid_png(db_session, monkeypatch, tmp_path):
    mfr = await _mfr(db_session, "Acme", 5)
    await db_session.commit()
    monkeypatch.setattr(imp, "LOGO_DIR", tmp_path)
    monkeypatch.setattr(_LogoClient, "content", PNG)
    monkeypatch.setattr(imp.httpx, "AsyncClient", _LogoClient)
    result = ImportResult()
    await FilamentDBImportService(db_session)._download_manufacturer_logos(
        [{"id": 5, "name": "Acme", "slug": "acme", "has_web_logo": True, "has_label_logo": True}],
        {5: mfr.id}, result,
    )
    await db_session.commit()
    assert result.logos_downloaded == 2
    assert (tmp_path / f"{mfr.id}.png").read_bytes() == PNG
    await db_session.refresh(mfr)
    assert mfr.logo_file == f"{mfr.id}.png" and mfr.label_logo_file == f"{mfr.id}_label.png"


# ------------------------------------------------------------------ B5


def _client_returning(resp):
    class _C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, *a, **k):
            return resp

    return _C


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"<html>", b"[1, 2]", b'"x"'])
async def test_sync_and_connection_reject_non_object_json(db_session, monkeypatch, body):
    resp = httpx.Response(200, content=body, request=httpx.Request("GET", "http://x"))
    monkeypatch.setattr(imp.httpx, "AsyncClient", _client_returning(resp))
    service = FilamentDBImportService(db_session)
    with pytest.raises(FilamentDBImportError) as exc:
        await service._fetch_sync_data(force_refresh=True)
    assert exc.value.code == "sync_failed"
    assert response_cache.get(SYNC_CACHE_KEY) is None
    with pytest.raises(FilamentDBImportError) as exc:
        await service.test_connection()
    assert exc.value.code == "sync_failed"


def test_internal_error_response_has_no_traceback():
    try:
        raise RuntimeError("secret SELECT * FROM users /srv/app/x.py")
    except RuntimeError as e:
        resp = system_api._filamentdb_internal_error(e, "FilamentDB test")
    body = json.loads(resp.body)["detail"]
    assert resp.status_code == 500
    assert body == {"code": "internal_error", "message": "Unerwarteter Fehler: RuntimeError", "type": "RuntimeError"}


# ------------------------------------------------------------------ C1


@pytest.mark.asyncio
async def test_results_carry_snapshot_id(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    await _fil(db_session, mfr, "Old", 71)
    free = await _fil(db_session, mfr, "Free", None)
    await db_session.commit()
    _payload()
    service = FilamentDBImportService(db_session)
    assert (await service.diff_linked_filaments(snapshot_id="snap"))["snapshot_id"] == "snap"
    assert (await service.unlinked_suggestions(snapshot_id="snap"))["snapshot_id"] == "snap"
    linked = await service.link_filaments([{"local_id": free.id, "fdb_id": 71}], snapshot_id="snap")
    assert linked["snapshot_id"] == "snap"
    result = await service.update_linked_filaments([{"fdb_id": 71, "fields": ["designation"]}], snapshot_id="snap")
    assert result.snapshot_id == "snap"
