import pytest
from sqlalchemy import select

from app.core.event_bus import event_bus
from app.models import (
    Color,
    Filament,
    FilamentColor,
    FilamentPrinterParam,
    Manufacturer,
    Printer,
    Spool,
    SpoolPrinterParam,
    SpoolStatus,
)


@pytest.mark.asyncio
async def test_filament_list_token_identifies_the_record_across_id_reuse(auth_client, db_session):
    client, csrf = auth_client
    maker = await _create_manufacturer(db_session)
    headers = {"X-CSRF-Token": csrf}
    data = {"manufacturer_id": maker.id, "designation": "Same PLA", "material_type": "PLA", "diameter_mm": 1.75}
    original = (await client.post("/api/v1/filaments", headers=headers, json=data)).json()
    path = f"/api/v1/filaments/{original['id']}"
    assert "record_token" not in original
    assert "record_token" not in (await client.get(path)).json()
    assert "record_token" not in (await client.get("/api/v1/filaments")).json()["items"][0]
    await _create_filament(db_session, maker.id, designation="Other PLA")
    picker_list = f"/api/v1/filaments?include_record_token=true&filament_id={original['id']}"
    listed = (await client.get(picker_list)).json()["items"]
    assert [item["id"] for item in listed] == [original["id"]]
    original_token = listed[0]["record_token"]
    assert (await client.get(f"{path}?include_record_token=true")).json()["record_token"] == original_token
    updated = (await client.patch(path, headers=headers, json={"diameter_mm": 2.85})).json()
    assert "record_token" not in updated
    assert (await client.get(picker_list)).json()["items"][0]["record_token"] == original_token
    assert (await client.delete(path, headers=headers)).status_code == 204
    replacement = (await client.post("/api/v1/filaments", headers=headers, json=data)).json()
    assert replacement["id"] == original["id"]
    new_token = (await client.get(picker_list)).json()["items"][0]["record_token"]
    assert new_token != original_token
    assert (await client.get(f"{path}?include_record_token=true")).json()["record_token"] == new_token


@pytest.mark.asyncio
async def test_named_color_browsing_keeps_exact_names_union_and_pagination(auth_client, db_session):
    client, _ = auth_client
    maker = await _create_manufacturer(db_session)
    colors = [await _create_color(db_session, name=name) for name in ('Red, Silk', 'Blue', 'red, silk')]
    filaments = [await _create_filament(db_session, maker.id, designation=f'Item {i}') for i in range(4)]
    for filament, assigned in zip(filaments, ([colors[0], colors[1]], [colors[0]], [colors[2]], [])):
        for position, color in enumerate(assigned):
            db_session.add(FilamentColor(filament_id=filament.id, color_id=color.id, position=position))
    await db_session.commit()
    params = [('color_name', 'Red, Silk'), ('color_name', 'Blue'), ('page_size', '1'), ('sort_by', 'id')]
    first = (await client.get('/api/v1/filaments', params=params)).json()
    second = (await client.get('/api/v1/filaments', params=params + [('page', '2')])).json()
    assert first['total'] == second['total'] == 2
    assert [first['items'][0]['id'], second['items'][0]['id']] == [f.id for f in filaments[:2]]
    combined = (await client.get('/api/v1/filaments', params=[('color_name', 'Red, Silk'), ('color_unassigned', 'true')])).json()
    assert combined['total'] == 3
    assert {item['id'] for item in combined['items']} == {filaments[i].id for i in (0, 1, 3)}
    filtered = (await client.get('/api/v1/filaments', params=[('color_name', 'Red, Silk'), ('search', 'Item 1')])).json()
    assert filtered['total'] == 1 and filtered['items'][0]['id'] == filaments[1].id
    assert (await client.get('/api/v1/filaments', params={'color_name': 'Missing'})).json()['total'] == 0


async def _create_manufacturer(
    db_session, name: str = "Test Manufacturer", **kwargs
) -> Manufacturer:
    manufacturer = Manufacturer(name=name, **kwargs)
    db_session.add(manufacturer)
    await db_session.commit()
    await db_session.refresh(manufacturer)
    return manufacturer


async def _create_color(
    db_session,
    name: str = "Red",
    hex_code: str = "#FF0000",
    **kwargs,
) -> Color:
    color = Color(name=name, hex_code=hex_code, **kwargs)
    db_session.add(color)
    await db_session.commit()
    await db_session.refresh(color)
    return color


async def _create_filament(
    db_session,
    manufacturer_id: int,
    designation: str = "Test PLA",
    material_type: str = "PLA",
    diameter_mm: float = 1.75,
    **kwargs,
) -> Filament:
    filament = Filament(
        manufacturer_id=manufacturer_id,
        designation=designation,
        material_type=material_type,
        diameter_mm=diameter_mm,
        **kwargs,
    )
    db_session.add(filament)
    await db_session.commit()
    await db_session.refresh(filament)
    return filament


async def _get_status(db_session, key: str) -> SpoolStatus:
    result = await db_session.execute(select(SpoolStatus).where(SpoolStatus.key == key))
    return result.scalar_one()


async def _create_spool(db_session, filament_id, status_id, **kwargs) -> Spool:
    spool = Spool(
        filament_id=filament_id,
        status_id=status_id,
        initial_total_weight_g=kwargs.pop("initial_total_weight_g", 1000.0),
        empty_spool_weight_g=kwargs.pop("empty_spool_weight_g", 250.0),
        remaining_weight_g=kwargs.pop("remaining_weight_g", 750.0),
        **kwargs,
    )
    db_session.add(spool)
    await db_session.commit()
    await db_session.refresh(spool)
    return spool


@pytest.mark.asyncio
async def test_update_filament_material_clears_bambu_idx(auth_client, db_session):
    client, csrf_token = auth_client
    manufacturer = await _create_manufacturer(db_session)
    filament = await _create_filament(
        db_session, manufacturer.id, designation="Galaxy", material_type="PLA"
    )
    printer = Printer(name="H2D", driver_key="bambuddy")
    db_session.add(printer)
    await db_session.commit()
    await db_session.refresh(printer)
    status = await _get_status(db_session, "new")
    spool = await _create_spool(db_session, filament.id, status.id)
    db_session.add_all(
        [
            FilamentPrinterParam(
                filament_id=filament.id,
                printer_id=printer.id,
                param_key="bambu_idx",
                param_value="SUN20012",
            ),
            FilamentPrinterParam(
                filament_id=filament.id,
                printer_id=printer.id,
                param_key="bambu_slicer_setting_id",
                param_value="PFUSkeepme",
            ),
            SpoolPrinterParam(
                spool_id=spool.id,
                printer_id=printer.id,
                param_key="bambu_idx",
                param_value="SUN20012",
            ),
        ]
    )
    await db_session.commit()

    response = await client.patch(
        f"/api/v1/filaments/{filament.id}",
        json={"material_type": "PETG"},
        headers={"X-CSRF-Token": csrf_token},
    )
    assert response.status_code == 200
    assert response.json()["material_type"] == "PETG"

    leftover_idx = await db_session.execute(
        select(FilamentPrinterParam).where(
            FilamentPrinterParam.filament_id == filament.id,
            FilamentPrinterParam.param_key == "bambu_idx",
        )
    )
    assert leftover_idx.scalars().all() == []
    setting = await db_session.execute(
        select(FilamentPrinterParam).where(
            FilamentPrinterParam.filament_id == filament.id,
            FilamentPrinterParam.param_key == "bambu_slicer_setting_id",
        )
    )
    assert setting.scalar_one().param_value == "PFUSkeepme"
    leftover_spool = await db_session.execute(
        select(SpoolPrinterParam).where(
            SpoolPrinterParam.spool_id == spool.id,
            SpoolPrinterParam.param_key == "bambu_idx",
        )
    )
    assert leftover_spool.scalars().all() == []

    same = await client.patch(
        f"/api/v1/filaments/{filament.id}",
        json={"material_type": "petg"},
        headers={"X-CSRF-Token": csrf_token},
    )
    assert same.status_code == 200
    kept = await db_session.execute(
        select(FilamentPrinterParam).where(
            FilamentPrinterParam.filament_id == filament.id,
            FilamentPrinterParam.param_key == "bambu_slicer_setting_id",
        )
    )
    assert kept.scalar_one().param_value == "PFUSkeepme"


@pytest.mark.asyncio
async def test_filament_catalog_spool_image_survives_weight_overrides_and_can_be_cleared(auth_client, db_session):
    client, csrf = auth_client
    manufacturer = await _create_manufacturer(db_session)
    response = await client.post('/api/v1/filaments', headers={'X-CSRF-Token': csrf}, json={
        'manufacturer_id': manufacturer.id, 'designation': 'Catalog PLA',
        'material_type': 'PLA', 'diameter_mm': 1.75,
        'default_spool_weight_g': 170, 'filamentdb_spool_image_file': '735.png', 'filamentdb_spool_profile_id': 735,
    })
    assert response.status_code == 201
    filament_id = response.json()['id']
    assert response.json()['filamentdb_spool_image_file'] == '735.png'
    assert response.json()['filamentdb_spool_profile_id'] == 735
    response = await client.patch(f'/api/v1/filaments/{filament_id}', headers={'X-CSRF-Token': csrf}, json={'default_spool_weight_g': 164})
    assert response.json()['filamentdb_spool_image_file'] == '735.png'
    assert response.json()['filamentdb_spool_profile_id'] == 735
    status = await _get_status(db_session, 'new')
    spool = await _create_spool(db_session, filament_id, status.id)
    response = await client.patch(f'/api/v1/spools/{spool.id}', headers={'X-CSRF-Token': csrf}, json={'empty_spool_weight_g': 200})
    assert response.status_code == 200
    response = await client.get(f'/api/v1/spools/{spool.id}')
    assert response.json()['filament']['filamentdb_spool_image_file'] == '735.png'
    assert response.json()['filament']['default_spool_weight_g'] == 164
    response = await client.patch(f'/api/v1/filaments/{filament_id}', headers={'X-CSRF-Token': csrf}, json={'filamentdb_spool_image_file': None, 'filamentdb_spool_profile_id': None})
    assert response.status_code == 200
    assert 'filamentdb_spool_image_file' not in response.json()
    assert 'filamentdb_spool_profile_id' not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize('filename', ['../735.png', 'a/b.png', 'a\\b.png', 'https://example.com/image.png', 'x" onerror="alert(1).png'])
async def test_filament_rejects_unsafe_catalog_spool_image_filenames(auth_client, filename):
    client, csrf = auth_client
    response = await client.patch('/api/v1/filaments/1', headers={'X-CSRF-Token': csrf}, json={'filamentdb_spool_image_file': filename})
    assert response.status_code == 422


class TestManufacturerCRUD:
    @pytest.mark.asyncio
    async def test_list_manufacturers_paginated(self, auth_client, db_session, client):
        client, _ = auth_client

        await _create_manufacturer(db_session, name="Maker A")
        await _create_manufacturer(db_session, name="Maker B")

        response = await client.get("/api/v1/manufacturers?page=1&page_size=10")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "page" in data
        assert "total" in data
        names = {item["name"] for item in data["items"]}
        assert {"Maker A", "Maker B"}.issubset(names)

    @pytest.mark.asyncio
    async def test_create_manufacturer(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/manufacturers",
            json={
                "name": "Acme",
                "url": "https://acme.example",
                "empty_spool_weight_g": 280.0,
                "spool_outer_diameter_mm": 200.0,
                "spool_width_mm": 65.0,
                "spool_material": "Cardboard",
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "Acme"
        assert data["url"] == "https://acme.example"
        assert data["empty_spool_weight_g"] == 280.0
        assert data["spool_outer_diameter_mm"] == 200.0
        assert data["spool_width_mm"] == 65.0
        assert data["spool_material"] == "Cardboard"

    @pytest.mark.asyncio
    async def test_create_manufacturer_duplicate_name(self, auth_client, db_session):
        client, csrf_token = auth_client

        await _create_manufacturer(db_session, name="DupMaker")

        response = await client.post(
            "/api/v1/manufacturers",
            json={"name": "DupMaker"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "conflict"

    @pytest.mark.asyncio
    async def test_get_manufacturer(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session, name="GetMaker")

        response = await client.get(f"/api/v1/manufacturers/{manufacturer.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == manufacturer.id
        assert data["name"] == "GetMaker"

    @pytest.mark.asyncio
    async def test_update_manufacturer(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="OldMaker")

        response = await client.patch(
            f"/api/v1/manufacturers/{manufacturer.id}",
            json={"name": "NewMaker", "url": "https://new.example"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "NewMaker"
        assert data["url"] == "https://new.example"

    @pytest.mark.asyncio
    async def test_update_manufacturer_duplicate_name(self, auth_client, db_session):
        client, csrf_token = auth_client

        first = await _create_manufacturer(db_session, name="Maker One")
        second = await _create_manufacturer(db_session, name="Maker Two")

        response = await client.patch(
            f"/api/v1/manufacturers/{second.id}",
            json={"name": first.name},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "conflict"

    @pytest.mark.asyncio
    async def test_delete_manufacturer_no_filaments(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="DeleteMaker")

        response = await client.delete(
            f"/api/v1/manufacturers/{manufacturer.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        result = await db_session.execute(
            select(Manufacturer).where(Manufacturer.id == manufacturer.id)
        )
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_delete_manufacturer_with_filaments_conflict(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="ConflictMaker")
        await _create_filament(db_session, manufacturer.id)

        response = await client.delete(
            f"/api/v1/manufacturers/{manufacturer.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "conflict"

    @pytest.mark.asyncio
    async def test_delete_manufacturer_with_filaments_force(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="ForceMaker")
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        response = await client.delete(
            f"/api/v1/manufacturers/{manufacturer.id}?force=true",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        result = await db_session.execute(
            select(Manufacturer).where(Manufacturer.id == manufacturer.id)
        )
        assert result.scalar_one_or_none() is None
        fil_result = await db_session.execute(
            select(Filament).where(Filament.id == filament.id)
        )
        assert fil_result.scalar_one_or_none() is None
        spool_result = await db_session.execute(
            select(Spool).where(Spool.id == spool.id)
        )
        assert spool_result.scalar_one_or_none() is None


class TestColorCRUD:
    @pytest.mark.asyncio
    async def test_discovery_snapshot_revalidates_the_exact_catalog(self, auth_client, db_session):
        client, _ = auth_client
        color = await _create_color(db_session, name="Translucent", hex_code="#11223380")
        path = "/api/v1/colors/discovery/snapshot"
        initial = await client.get(path)
        assert initial.status_code == 200
        assert initial.headers["cache-control"] == "private, no-cache"
        assert initial.json()["items"] == [
            {"id": color.id, "name": "Translucent", "hex_code": "#11223380", "usage_count": 0}
        ]

        validator = {"If-None-Match": initial.headers["etag"]}
        unchanged = await client.get(path, headers=validator)
        assert unchanged.status_code == 304
        assert unchanged.content == b""

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        db_session.add(FilamentColor(filament_id=filament.id, color_id=color.id, position=1))
        await db_session.commit()

        changed = await client.get(path, headers=validator)
        assert changed.status_code == 200
        assert changed.headers["etag"] != initial.headers["etag"]
        assert changed.json()["items"][0]["usage_count"] == 1

        client.cookies.clear()
        denied = await client.get(path, headers={"If-None-Match": changed.headers["etag"]})
        assert denied.status_code == 401

    @pytest.mark.asyncio
    async def test_list_colors_paginated(self, auth_client, db_session):
        client, _ = auth_client

        color_used = await _create_color(db_session, name="Crimson", hex_code="#AA0000")
        await _create_color(db_session, name="Azure", hex_code="#0000FF")
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        db_session.add(
            FilamentColor(filament_id=filament.id, color_id=color_used.id, position=1)
        )
        await db_session.commit()

        response = await client.get("/api/v1/colors?page=1&page_size=10")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "page" in data
        assert "total" in data
        usage_map = {item["name"]: item["usage_count"] for item in data["items"]}
        assert usage_map["Crimson"] >= 1
        assert usage_map["Azure"] == 0

    @pytest.mark.asyncio
    async def test_create_color(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/colors",
            json={"name": "Green", "hex_code": "#00FF00"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "Green"
        assert data["hex_code"] == "#00FF00"

    @pytest.mark.asyncio
    async def test_create_color_normalizes_alpha_hex(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/colors",
            json={"name": "Clear", "hex_code": "00ffffff"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "Clear"
        assert data["hex_code"] == "#00FFFFFF"

    @pytest.mark.asyncio
    async def test_create_color_preserves_legacy_non_hex_value(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/colors",
            json={"name": "Legacy", "hex_code": "legacy"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        assert response.json()["hex_code"] == "legacy"

    @pytest.mark.asyncio
    async def test_update_color_rejects_explicit_null(self, auth_client, db_session):
        client, csrf_token = auth_client
        color = await _create_color(db_session, name="Strict", hex_code="#123456")

        response = await client.patch(
            f"/api/v1/colors/{color.id}",
            json={"hex_code": None},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 422
        await db_session.refresh(color)
        assert color.hex_code == "#123456"

    @pytest.mark.asyncio
    async def test_get_color(self, auth_client, db_session):
        client, _ = auth_client

        color = await _create_color(db_session, name="Get Blue", hex_code="#1122FF")

        response = await client.get(f"/api/v1/colors/{color.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == color.id
        assert data["name"] == "Get Blue"

    @pytest.mark.asyncio
    async def test_update_color(self, auth_client, db_session):
        client, csrf_token = auth_client

        color = await _create_color(db_session, name="Old", hex_code="#010101")

        response = await client.patch(
            f"/api/v1/colors/{color.id}",
            json={"name": "New", "hex_code": "#020202"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "New"
        assert data["hex_code"] == "#020202"

    @pytest.mark.asyncio
    async def test_delete_color_unused(self, auth_client, db_session):
        client, csrf_token = auth_client

        color = await _create_color(db_session, name="Unused", hex_code="#123456")

        response = await client.delete(
            f"/api/v1/colors/{color.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        result = await db_session.execute(select(Color).where(Color.id == color.id))
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_delete_color_in_use(self, auth_client, db_session):
        client, csrf_token = auth_client

        color = await _create_color(db_session, name="Used", hex_code="#654321")
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        db_session.add(
            FilamentColor(filament_id=filament.id, color_id=color.id, position=1)
        )
        await db_session.commit()

        response = await client.delete(
            f"/api/v1/colors/{color.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "conflict"
        saved = await db_session.execute(
            select(FilamentColor.color_id, FilamentColor.filament_id, FilamentColor.position)
            .join(Color, Color.id == FilamentColor.color_id)
            .join(Filament, Filament.id == FilamentColor.filament_id)
            .where(FilamentColor.color_id == color.id)
        )
        assert saved.all() == [(color.id, filament.id, 1)]


class TestFilamentCRUD:
    @pytest.mark.asyncio
    async def test_list_filament_types(self, auth_client):
        client, _ = auth_client

        response = await client.get("/api/v1/filaments/types")

        assert response.status_code == 200
        types = response.json()
        assert {"PLA", "PETG", "ABS"}.issubset(set(types))

    @pytest.mark.asyncio
    async def test_filter_options_only_include_used_values(
        self, auth_client, db_session
    ):
        client, _ = auth_client
        used_manufacturer = await _create_manufacturer(db_session, name="Used Maker")
        await _create_manufacturer(db_session, name="Unused Maker")
        used_color = await _create_color(
            db_session, name="Ocean Blue", hex_code="#0066CC"
        )
        await _create_color(db_session, name="Unused Orange", hex_code="#FF6600")
        filament = await _create_filament(
            db_session,
            used_manufacturer.id,
            designation="Blue PETG",
            material_type="PETG",
            finish_type="Matte",
            material_subgroup="PETG-CF",
        )
        no_spools = await _create_filament(
            db_session,
            used_manufacturer.id,
            designation="Blue PETG",
            material_type="PETG",
            finish_type="Matte",
            material_subgroup="PETG-CF",
        )
        new_status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament.id, new_status.id)
        await _create_spool(db_session, filament.id, new_status.id)
        db_session.add(
            FilamentColor(filament_id=filament.id, color_id=used_color.id, position=1)
        )
        db_session.add(
            FilamentColor(filament_id=no_spools.id, color_id=used_color.id, position=1)
        )
        await db_session.commit()

        response = await client.get("/api/v1/filaments/filter-options")

        assert response.status_code == 200
        data = response.json()
        assert data["manufacturers"] == [
            {"value": str(used_manufacturer.id), "label": "Used Maker"}
        ]
        assert data["types"] == ["PETG"]
        assert data["designations"] == ["Blue PETG"]
        assert data["diameters"] == [1.75]
        assert data["finishes"] == ["Matte"]
        assert data["subgroups"] == ["PETG-CF"]
        assert data["spool_counts"] == [0, 2]
        assert data["colors"] == [
            {
                "value": "Ocean Blue", "label": "Ocean Blue", "color_hexes": ["#0066CC"],
                "color_stops": [{"id": used_color.id, "hex": "#0066CC"}],
            }
        ]
        assert data["has_empty_colors"] is False

        await _create_spool(db_session, filament.id, new_status.id)
        await event_bus.publish({"event": "spools_changed"})
        refreshed = await client.get("/api/v1/filaments/filter-options")
        assert refreshed.json()["spool_counts"] == [0, 3]

    @pytest.mark.asyncio
    async def test_filter_options_report_filaments_without_colors(
        self, auth_client, db_session
    ):
        client, _ = auth_client
        manufacturer = await _create_manufacturer(db_session, name="No Color Maker")
        await _create_filament(db_session, manufacturer.id, material_type="PLA")

        response = await client.get("/api/v1/filaments/filter-options")

        assert response.status_code == 200
        assert response.json()["has_empty_colors"] is True

    @pytest.mark.asyncio
    async def test_list_filaments_paginated(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session, name="Maker F")
        color = await _create_color(db_session, name="White", hex_code="#FFFFFF")
        filament = await _create_filament(
            db_session, manufacturer.id, designation="PLA White"
        )
        db_session.add(
            FilamentColor(filament_id=filament.id, color_id=color.id, position=1)
        )
        await db_session.commit()

        response = await client.get("/api/v1/filaments?page=1&page_size=10")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "page" in data
        assert "total" in data
        item = next(item for item in data["items"] if item["id"] == filament.id)
        assert item["manufacturer"]["id"] == manufacturer.id
        assert item["colors"][0]["color_id"] == color.id

    @pytest.mark.asyncio
    async def test_list_filaments_filter_by_multiple_manufacturers(
        self, auth_client, db_session
    ):
        client, _ = auth_client

        manufacturer_a = await _create_manufacturer(db_session, name="FilterMaker A")
        manufacturer_b = await _create_manufacturer(db_session, name="FilterMaker B")
        manufacturer_c = await _create_manufacturer(db_session, name="FilterMaker C")
        filament_a = await _create_filament(
            db_session, manufacturer_a.id, designation="A PLA", material_type="PLA"
        )
        filament_b = await _create_filament(
            db_session, manufacturer_b.id, designation="B PETG", material_type="PETG"
        )
        await _create_filament(
            db_session, manufacturer_c.id, designation="C ABS", material_type="ABS"
        )

        response = await client.get(
            f"/api/v1/filaments?manufacturer_id={manufacturer_a.id}&manufacturer_id={manufacturer_b.id}&page=1&page_size=50"
        )

        assert response.status_code == 200
        ids = {item["id"] for item in response.json()["items"]}
        assert filament_a.id in ids
        assert filament_b.id in ids

    @pytest.mark.asyncio
    async def test_list_filaments_filter_by_multiple_types_csv(
        self, auth_client, db_session
    ):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session, name="TypeFilter Maker")
        pla_filament = await _create_filament(
            db_session, manufacturer.id, designation="Type PLA", material_type="PLA"
        )
        petg_filament = await _create_filament(
            db_session, manufacturer.id, designation="Type PETG", material_type="PETG"
        )
        await _create_filament(
            db_session, manufacturer.id, designation="Type ABS", material_type="ABS"
        )

        response = await client.get(
            "/api/v1/filaments?type=PLA,PETG&page=1&page_size=50"
        )

        assert response.status_code == 200
        ids = {item["id"] for item in response.json()["items"]}
        assert pla_filament.id in ids
        assert petg_filament.id in ids

    @pytest.mark.asyncio
    async def test_list_filaments_sort_by_spool_count(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session, name="SortMaker")
        zero_spools = await _create_filament(
            db_session, manufacturer.id, designation="Zero Spools"
        )
        one_spool_a = await _create_filament(
            db_session, manufacturer.id, designation="One Spool A"
        )
        one_spool_b = await _create_filament(
            db_session, manufacturer.id, designation="One Spool B"
        )
        two_spools = await _create_filament(
            db_session, manufacturer.id, designation="Two Spools"
        )

        new_status = await _get_status(db_session, "new")
        archived_status = await _get_status(db_session, "archived")

        await _create_spool(db_session, one_spool_a.id, new_status.id)
        await _create_spool(db_session, one_spool_a.id, archived_status.id)
        await _create_spool(db_session, one_spool_b.id, new_status.id)
        await _create_spool(db_session, two_spools.id, new_status.id)
        await _create_spool(db_session, two_spools.id, new_status.id)

        asc_response = await client.get(
            "/api/v1/filaments?page=1&page_size=10&sort_by=spool_count&sort_order=asc"
        )

        assert asc_response.status_code == 200
        asc_items = [
            item
            for item in asc_response.json()["items"]
            if item["id"]
            in {zero_spools.id, one_spool_a.id, one_spool_b.id, two_spools.id}
        ]
        assert [(item["id"], item["spool_count"]) for item in asc_items] == [
            (zero_spools.id, 0),
            (one_spool_a.id, 1),
            (one_spool_b.id, 1),
            (two_spools.id, 2),
        ]

        desc_response = await client.get(
            "/api/v1/filaments?page=1&page_size=10&sort_by=spool_count&sort_order=desc"
        )

        assert desc_response.status_code == 200
        desc_items = [
            item
            for item in desc_response.json()["items"]
            if item["id"]
            in {zero_spools.id, one_spool_a.id, one_spool_b.id, two_spools.id}
        ]
        assert [(item["id"], item["spool_count"]) for item in desc_items] == [
            (two_spools.id, 2),
            (one_spool_b.id, 1),
            (one_spool_a.id, 1),
            (zero_spools.id, 0),
        ]

    @pytest.mark.asyncio
    async def test_total_remaining_weight_sum_sort_and_detail(self, auth_client, db_session):
        client, _ = auth_client
        maker = await _create_manufacturer(db_session, name="TotalMaker")
        summed = await _create_filament(db_session, maker.id, designation="Summed", raw_material_weight_g=1000.0)
        unknown = await _create_filament(db_session, maker.id, designation="Unknown")
        nospool = await _create_filament(db_session, maker.id, designation="NoSpool")
        small = await _create_filament(db_session, maker.id, designation="Small")
        new = await _get_status(db_session, "new")
        archived = await _get_status(db_session, "archived")
        empty = await _get_status(db_session, "empty")
        await _create_spool(db_session, summed.id, new.id, remaining_weight_g=None)  # inferred 1000
        await _create_spool(db_session, summed.id, new.id, remaining_weight_g=200.5)
        await _create_spool(db_session, summed.id, archived.id, remaining_weight_g=500.0)
        await _create_spool(db_session, summed.id, empty.id, remaining_weight_g=300.0)
        await _create_spool(db_session, unknown.id, empty.id, remaining_weight_g=None)
        await _create_spool(db_session, unknown.id, new.id, remaining_weight_g=None)
        await _create_spool(db_session, small.id, new.id, remaining_weight_g=50.0)
        ids = {summed.id, unknown.id, nospool.id, small.id}

        async def listed(order):
            r = await client.get(
                f"/api/v1/filaments?page_size=50&sort_by=total_remaining_weight_g&sort_order={order}"
            )
            assert r.status_code == 200
            return [i for i in r.json()["items"] if i["id"] in ids]

        asc = await listed("asc")
        by_id = {i["id"]: i["total_remaining_weight_g"] for i in asc}
        assert by_id == {summed.id: 1200.5, unknown.id: None, nospool.id: 0, small.id: 50}
        assert [i["id"] for i in asc] == [unknown.id, nospool.id, small.id, summed.id]
        desc = await listed("desc")
        assert [i["id"] for i in desc] == [summed.id, small.id, nospool.id, unknown.id]

        detail = await client.get(f"/api/v1/filaments/{summed.id}")
        assert detail.json()["total_remaining_weight_g"] == 1200.5
        assert (await client.get(f"/api/v1/filaments/{nospool.id}")).json()["total_remaining_weight_g"] == 0
        assert (await client.get(f"/api/v1/filaments/{unknown.id}")).json()["total_remaining_weight_g"] is None

    @pytest.mark.asyncio
    async def test_remaining_weight_details_distinguish_partial_and_unknown_totals(self, auth_client, db_session):
        client, _ = auth_client
        maker = await _create_manufacturer(db_session)
        partial = await _create_filament(db_session, maker.id, "Partial", raw_material_weight_g=1000)
        unknown = await _create_filament(db_session, maker.id, "Unknown")
        none = await _create_filament(db_session, maker.id, "No stock")
        statuses = {
            key: (await _get_status(db_session, key)).id
            for key in ("new", "opened", "empty", "archived")
        }
        for filament, key, weight in (
            (partial, "new", None),
            (partial, "opened", None),
            (partial, "empty", 50),
            (partial, "archived", None),
            (unknown, "opened", None),
        ):
            await _create_spool(db_session, filament.id, statuses[key], remaining_weight_g=weight)

        path = "/api/v1/filaments"
        field = "unknown_remaining_weight_spool_count"
        legacy = (await client.get(path)).json()["items"]
        assert all(field not in row for row in legacy)
        response = await client.get(path, params={"include_remaining_weight_details": True})
        assert response.status_code == 200, response.text
        assert {
            row["id"]: (row["total_remaining_weight_g"], row[field])
            for row in response.json()["items"]
        } == {partial.id: (1000, 1), unknown.id: (None, 1), none.id: (0, 0)}

    @pytest.mark.asyncio
    async def test_list_filaments_in_stock_filter(self, auth_client, db_session):
        client, _ = auth_client
        maker = await _create_manufacturer(db_session, name="StockMaker")
        other = await _create_manufacturer(db_session, name="StockOther")
        new = await _get_status(db_session, "new")
        archived = await _get_status(db_session, "archived")
        empty = await _get_status(db_session, "empty")
        positive = await _create_filament(db_session, maker.id, designation="Positive")
        unknown = await _create_filament(db_session, maker.id, designation="UnknownW")
        zero = await _create_filament(db_session, maker.id, designation="Zero")
        arch = await _create_filament(db_session, maker.id, designation="Arch")
        emp = await _create_filament(db_session, maker.id, designation="Emp")
        none = await _create_filament(db_session, maker.id, designation="None")
        foreign = await _create_filament(db_session, other.id, designation="Foreign")
        await _create_spool(db_session, positive.id, new.id, remaining_weight_g=10.0)
        await _create_spool(db_session, unknown.id, new.id, remaining_weight_g=None)
        await _create_spool(db_session, zero.id, new.id, remaining_weight_g=0.0)
        await _create_spool(db_session, arch.id, archived.id, remaining_weight_g=500.0)
        await _create_spool(db_session, emp.id, empty.id, remaining_weight_g=500.0)
        await _create_spool(db_session, foreign.id, new.id, remaining_weight_g=30.0)
        mine = {positive.id, unknown.id, zero.id, arch.id, emp.id, none.id, foreign.id}

        async def get(qs):
            r = await client.get(f"/api/v1/filaments?page_size=50&{qs}")
            assert r.status_code == 200
            body = r.json()
            return {i["id"] for i in body["items"]} & mine, body["total"], body["items"]

        base_ids, base_total, _ = await get("")
        assert base_ids == mine
        ids, total, _ = await get("in_stock=true")
        assert ids == {positive.id, unknown.id, foreign.id}
        assert total == base_total - 4
        ids, total, _ = await get(f"in_stock=true&manufacturer_id={maker.id}")
        assert ids == {positive.id, unknown.id}
        assert total == 2
        ids, total, items = await get("in_stock=true&sort_by=total_remaining_weight_g&sort_order=desc")
        order = [i["id"] for i in items if i["id"] in mine]
        assert order == [foreign.id, positive.id, unknown.id]

    @pytest.mark.asyncio
    async def test_create_filament_basic(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "PLA Basic",
                "material_type": "PLA",
                "diameter_mm": 1.75,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["designation"] == "PLA Basic"
        assert data["material_type"] == "PLA"
        assert data["diameter_mm"] == 1.75
        assert "custom_field_definitions" not in data

    @pytest.mark.asyncio
    async def test_create_filament_normalizes_temperature_ranges(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "PLA Temperature",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "extruder_temp_range_c": 210,
                "bed_temp_range_c": {"min": 55, "max": 65},
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201, response.text
        assert response.json()["extruder_temp_range_c"] == {"min": 210, "max": 210}
        assert response.json()["bed_temp_range_c"] == {"min": 55, "max": 65}

    @pytest.mark.asyncio
    async def test_create_filament_round_trips_standard_catalog_and_recommendations(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "PLA Complete",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "manufacturer_sku": "PLA-RED-1000",
                "datasheet_url": "https://example.com/pla.pdf",
                "image_url": "https://example.com/pla.png",
                "is_discontinued": True,
                "drying_temp_c": 55,
                "drying_time_hours": 6,
                "softening_temp_c": 65,
                "cooling_fan_range_percent": {"min": 40, "max": 80},
                "chamber_temp_c": 35,
                "max_volumetric_speed_mm3_s": 18,
                "flow_ratio": 0.97,
                "pressure_advance_k": 0.025,
                "ams_compatibility": ["ams", "ams-2-pro"],
                "build_plate_compatibility": ["pei", "textured-pei"],
                "price_currency": "EUR",
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201, response.text
        data = response.json()
        assert data["manufacturer_sku"] == "PLA-RED-1000"
        assert data["datasheet_url"] == "https://example.com/pla.pdf"
        assert data["image_url"] == "https://example.com/pla.png"
        assert data["is_discontinued"] is True
        assert data["drying_temp_c"] == 55
        assert data["drying_time_hours"] == 6
        assert data["softening_temp_c"] == 65
        assert data["cooling_fan_range_percent"] == {"min": 40, "max": 80}
        assert data["chamber_temp_c"] == 35
        assert data["max_volumetric_speed_mm3_s"] == 18
        assert data["flow_ratio"] == 0.97
        assert data["pressure_advance_k"] == 0.025
        assert data["ams_compatibility"] == ["ams", "ams-2-pro"]
        assert data["build_plate_compatibility"] == ["pei", "textured-pei"]
        assert data["price_currency"] == "EUR"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "temperatures",
        [{"min": 230, "max": 190}, 10**400, {"min": 190, "max": 10**400}],
        ids=["reversed", "oversized-scalar", "oversized-endpoint"],
    )
    async def test_rejects_invalid_temperature_range(
        self, auth_client, db_session, temperatures
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "PLA Invalid Temperature",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "extruder_temp_range_c": temperatures,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_and_clear_filament_specific_field_definition(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        definition = {
            "drying_temperature": {
                "label": "Drying temperature",
                "field_type": "number",
                "config": {"unit": "°C", "decimal_places": 0},
            }
        }

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "Typed PLA",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "custom_fields": {"drying_temperature": 55},
                "custom_field_definitions": definition,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["custom_fields"]["drying_temperature"] == 55
        assert data["custom_field_definitions"] == definition

        legacy_patch_response = await client.patch(
            f"/api/v1/filaments/{data['id']}",
            json={"custom_fields": {"drying_temperature": 60}},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert legacy_patch_response.status_code == 200
        assert legacy_patch_response.json()["custom_fields"]["drying_temperature"] == 60
        assert legacy_patch_response.json()["custom_field_definitions"] == definition

        clear_response = await client.patch(
            f"/api/v1/filaments/{data['id']}",
            json={"custom_field_definitions": None},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert clear_response.status_code == 200
        assert "custom_field_definitions" not in clear_response.json()

    @pytest.mark.asyncio
    async def test_rejects_invalid_filament_specific_field_config(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "Invalid Typed PLA",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "custom_field_definitions": {
                    "temperature": {
                        "field_type": "number",
                        "config": {"decimal_places": 11},
                    }
                },
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 422

        reserved_key_response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "Unsafe Typed PLA",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "custom_field_definitions": {
                    "__proto__.polluted": {"field_type": "text"}
                },
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert reserved_key_response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_filament_cascades_from_manufacturer(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(
            db_session,
            name="CascadeMaker",
            empty_spool_weight_g=300.0,
            spool_outer_diameter_mm=210.0,
            spool_width_mm=70.0,
            spool_material="Plastic",
        )

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "PLA Cascade",
                "material_type": "PLA",
                "diameter_mm": 1.75,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["default_spool_weight_g"] == 300.0
        assert data["spool_outer_diameter_mm"] == 210.0
        assert data["spool_width_mm"] == 70.0
        assert data["spool_material"] == "Plastic"

    @pytest.mark.asyncio
    async def test_resolve_from_tag_creates_manufacturer_filament_and_temps(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={
                "brand": "eSun",
                "type": "PLA",
                "min_temp": "180",
                "max_temp": "230",
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["manufacturer_created"] is True
        assert payload["filament_created"] is True
        assert payload["material_type"] == "PLA"
        assert payload["min_temp"] == 180
        assert payload["max_temp"] == 230

        manufacturer_result = await db_session.execute(
            select(Manufacturer).where(Manufacturer.id == payload["manufacturer_id"])
        )
        manufacturer = manufacturer_result.scalar_one_or_none()
        assert manufacturer is not None
        assert manufacturer.name == "eSun"

        filament_result = await db_session.execute(
            select(Filament).where(Filament.id == payload["filament_id"])
        )
        filament = filament_result.scalar_one_or_none()
        assert filament is not None
        assert filament.extruder_temp_range_c == {"min": 180, "max": 230}
        assert not filament.custom_fields
        assert payload["system_extra_fields_created"] == []

    @pytest.mark.asyncio
    async def test_resolve_from_tag_reuses_existing_records_and_updates_temps(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="Prusament")
        filament = await _create_filament(
            db_session,
            manufacturer.id,
            designation="Prusament PETG",
            material_type="PETG",
            custom_fields={"min_temp": 220},
        )

        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={
                "brand": "prusament",
                "type": "petg",
                "min_temp": "225",
                "max_temp": "255",
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["manufacturer_created"] is False
        assert payload["filament_created"] is False
        assert payload["filament_updated"] is True
        assert payload["filament_id"] == filament.id
        assert payload["manufacturer_id"] == manufacturer.id
        assert payload["material_type"] == "PETG"
        assert payload["min_temp"] == 225
        assert payload["max_temp"] == 255

        await db_session.refresh(filament)
        assert filament.extruder_temp_range_c == {"min": 225, "max": 255}
        assert not filament.custom_fields
        assert payload["system_extra_fields_created"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", ["unknown", "Infinity", "NaN", float("inf"), float("-inf")])
    async def test_resolve_from_tag_partial_temp_preserves_other_endpoint_and_invalid_legacy(
        self, auth_client, db_session, legacy
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session, name="Partial Tag")
        filament = await _create_filament(
            db_session,
            manufacturer.id,
            designation="Partial Tag PLA",
            material_type="PLA",
            custom_fields={"max_temp": legacy},
        )
        filament.extruder_temp_range_c = {"min": 190, "max": 230}
        await db_session.commit()

        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={"brand": "Partial Tag", "type": "PLA", "min_temp": "200"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        assert (response.json()["min_temp"], response.json()["max_temp"]) == (200, 230)
        await db_session.refresh(filament)
        assert filament.extruder_temp_range_c == {"min": 200, "max": 230}
        assert filament.custom_fields == {"max_temp": legacy}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("promoted", [False, True], ids=["legacy", "promoted"])
    @pytest.mark.parametrize(
        "steps",
        [
            [
                ({"min_temp": 240}, (240, 230), True),
                ({"min_temp": 240}, (240, 230), False),
                ({}, (240, 230), False),
                ({"min_temp": 245}, (245, 230), True),
                ({"max_temp": 0}, (245, 0), True),
                ({"min_temp": None}, (245, 0), False),
                ({"min_temp": 0}, (0, 0), True),
                ({}, (0, 0), False),
            ],
            [
                ({"max_temp": 180}, (190, 180), True),
                ({"max_temp": 180}, (190, 180), False),
                ({}, (190, 180), False),
                ({"max_temp": 175}, (190, 175), True),
                ({"min_temp": 200}, (200, 175), True),
                ({"max_temp": None}, (200, 175), False),
                ({"max_temp": 200}, (200, 200), True),
                ({}, (200, 200), False),
            ],
        ],
        ids=["minimum", "maximum"],
    )
    async def test_resolve_from_tag_preserves_legacy_partial_temperature_updates(
        self, auth_client, db_session, promoted, steps
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session, name="Partial Tag")
        initial_range = {"min": 190, "max": 230} if promoted else None
        filament = await _create_filament(
            db_session,
            manufacturer.id,
            extruder_temp_range_c=initial_range,
            custom_fields={"note": "keep"} if promoted else {
                "note": "keep", "min_temp": 190, "max_temp": 230,
            },
            label_field_aliases={
                "min_temp": "extruder_temp_range_c.min",
                "max_temp": "extruder_temp_range_c.max",
            } if promoted else None,
        )

        for patch, expected, updated in steps:
            response = await client.post(
                "/api/v1/filaments/resolve-from-tag",
                json={"brand": "Partial Tag", "type": "PLA", **patch},
                headers={"X-CSRF-Token": csrf_token},
            )
            assert response.status_code == 200
            payload = response.json()
            assert (payload["min_temp"], payload["max_temp"]) == expected
            assert payload["filament_id"] == filament.id
            assert payload["filament_created"] is False
            assert payload["manufacturer_created"] is False
            assert payload["filament_updated"] is updated
            await db_session.refresh(filament)
            if expected[0] > expected[1]:
                assert filament.extruder_temp_range_c == initial_range
                assert filament.custom_fields == {
                    "note": "keep", "min_temp": expected[0], "max_temp": expected[1],
                }
            else:
                assert filament.extruder_temp_range_c == {
                    "min": expected[0], "max": expected[1],
                }
                assert filament.custom_fields == {"note": "keep"}
            # The native detail endpoint still serializes a valid canonical range.
            assert (await client.get(f"/api/v1/filaments/{filament.id}")).status_code == 200

    @pytest.mark.asyncio
    async def test_resolve_from_tag_rejects_reversed_temperature_pair(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session, manufacturer.id,
            extruder_temp_range_c={"min": 190, "max": 230},
        )
        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={"brand": manufacturer.name, "type": "PLA", "min_temp": 240, "max_temp": 230},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 400
        await db_session.refresh(filament)
        assert filament.extruder_temp_range_c == {"min": 190, "max": 230}
        assert not filament.custom_fields

    @pytest.mark.asyncio
    @pytest.mark.parametrize("temperatures", [{"min": 210.5, "max": 231.5}, {"min": None, "max": 231.5}])
    @pytest.mark.parametrize("patch", [{}, {"min_temp": 211}])
    async def test_resolve_from_tag_projects_fractional_temperatures(
        self, auth_client, db_session, temperatures, patch
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session, manufacturer.id, extruder_temp_range_c=temperatures
        )
        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={"brand": manufacturer.name, "type": "PLA", **patch},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        expected = {**temperatures, **({"min": patch["min_temp"]} if patch else {})}
        assert response.json()["min_temp"] == (
            round(expected["min"]) if expected["min"] is not None else None
        )
        assert response.json()["max_temp"] == round(expected["max"])
        await db_session.refresh(filament)
        assert filament.extruder_temp_range_c == expected

    @pytest.mark.asyncio
    async def test_promoted_label_aliases_survive_native_edits_and_backup(self, auth_client, db_session):
        from app.api.v1.system import _deserialize_row, _serialize_row

        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        aliases = {
            "my_dryer": {"target": "drying_temp_c", "definition": {
                "field_type": "number", "config": {"unit": "°C", "decimal_places": 1},
            }},
            "old_dryer": "drying_temp_c",
        }
        filament = await _create_filament(
            db_session, manufacturer.id, drying_temp_c=55, label_field_aliases=aliases
        )
        response = await client.patch(
            f"/api/v1/filaments/{filament.id}",
            json={"drying_temp_c": 65}, headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        assert response.json()["label_field_aliases"] == aliases
        assert response.json()["drying_temp_c"] == 65
        await db_session.refresh(filament)
        restored = _deserialize_row(Filament, "filaments", _serialize_row(filament))
        assert restored["label_field_aliases"] == aliases

    @pytest.mark.asyncio
    async def test_resolve_from_tag_requires_type(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={"brand": "NoType"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "validation_error"

    @pytest.mark.asyncio
    async def test_resolve_from_tag_matches_color_when_available(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="Bambu Lab")
        color_white = await _create_color(db_session, name="White", hex_code="#FFFFFF")
        color_black = await _create_color(db_session, name="Black", hex_code="#000000")

        filament_white = await _create_filament(
            db_session,
            manufacturer.id,
            designation="Bambu Lab PETG Basic White",
            material_type="PETG",
        )
        db_session.add(
            FilamentColor(
                filament_id=filament_white.id, color_id=color_white.id, position=1
            )
        )

        filament_black = await _create_filament(
            db_session,
            manufacturer.id,
            designation="Bambu Lab PETG Basic Black",
            material_type="PETG",
        )
        db_session.add(
            FilamentColor(
                filament_id=filament_black.id, color_id=color_black.id, position=1
            )
        )
        await db_session.commit()

        # Resolve with black color hex (without #)
        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={
                "brand": "Bambu Lab",
                "type": "PETG",
                "color_hex": "000000",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["filament_id"] == filament_black.id

    @pytest.mark.asyncio
    async def test_resolve_from_tag_falls_back_when_color_unmatched(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="Bambu Lab Fallback")
        color_white = await _create_color(db_session, name="White", hex_code="#FFFFFF")
        filament_white = await _create_filament(
            db_session,
            manufacturer.id,
            designation="Bambu Lab PETG Basic White",
            material_type="PETG",
        )
        db_session.add(
            FilamentColor(
                filament_id=filament_white.id, color_id=color_white.id, position=1
            )
        )
        await db_session.commit()

        # Tag has red color which doesn't exist in DB - should fallback to existing PETG
        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={
                "brand": "Bambu Lab Fallback",
                "type": "PETG",
                "color_hex": "FF0000",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["filament_id"] == filament_white.id

    @pytest.mark.asyncio
    async def test_resolve_from_tag_works_without_color_for_backwards_compat(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session, name="Generic Brand")
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Generic PLA", material_type="PLA"
        )
        await db_session.commit()

        # No color_hex provided at all
        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={
                "brand": "Generic Brand",
                "type": "PLA",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["filament_id"] == filament.id

    @pytest.mark.asyncio
    async def test_resolve_from_tag_creates_filament_with_color(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/filaments/resolve-from-tag",
            json={
                "brand": "NewBrand",
                "type": "TPU",
                "color_hex": "#00FF00",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["filament_created"] is True

        # Check color relationship was created
        fc_res = await db_session.execute(
            select(FilamentColor).where(
                FilamentColor.filament_id == payload["filament_id"]
            )
        )
        fc = fc_res.scalar_one_or_none()
        assert fc is not None

        color_res = await db_session.execute(
            select(Color).where(Color.id == fc.color_id)
        )
        color = color_res.scalar_one_or_none()
        assert color is not None
        assert color.hex_code == "#00FF00"

    @pytest.mark.asyncio
    async def test_get_filament_detail(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session, name="DetailMaker")
        color = await _create_color(db_session, name="Detail Red", hex_code="#FF1100")
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Detail PLA"
        )
        db_session.add(
            FilamentColor(filament_id=filament.id, color_id=color.id, position=1)
        )
        await db_session.commit()
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament.id, status.id)

        response = await client.get(f"/api/v1/filaments/{filament.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == filament.id
        assert data["manufacturer"]["id"] == manufacturer.id
        assert data["spool_count"] == 1
        assert data["colors"][0]["color_id"] == color.id

    @pytest.mark.asyncio
    async def test_update_filament(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Old Filament"
        )

        response = await client.patch(
            f"/api/v1/filaments/{filament.id}",
            json={"designation": "New Filament", "price": 22.5},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["designation"] == "New Filament"
        assert data["price"] == 22.5

    @pytest.mark.asyncio
    async def test_delete_filament_no_spools(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Delete Filament"
        )

        response = await client.delete(
            f"/api/v1/filaments/{filament.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        result = await db_session.execute(
            select(Filament).where(Filament.id == filament.id)
        )
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_delete_filament_with_spools_conflict(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Conflict Filament"
        )
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament.id, status.id)

        response = await client.delete(
            f"/api/v1/filaments/{filament.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "conflict"

    @pytest.mark.asyncio
    async def test_delete_filament_with_spools_force(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Force Filament"
        )
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        response = await client.delete(
            f"/api/v1/filaments/{filament.id}?force=true",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        fil_result = await db_session.execute(
            select(Filament).where(Filament.id == filament.id)
        )
        assert fil_result.scalar_one_or_none() is None
        spool_result = await db_session.execute(
            select(Spool).where(Spool.id == spool.id)
        )
        assert spool_result.scalar_one_or_none() is None


class TestFilamentBulkOperations:
    @pytest.mark.asyncio
    async def test_bulk_update_filaments(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament_one = await _create_filament(
            db_session, manufacturer.id, designation="Bulk A"
        )
        filament_two = await _create_filament(
            db_session, manufacturer.id, designation="Bulk B"
        )

        response = await client.patch(
            "/api/v1/filaments/bulk",
            json={"filament_ids": [filament_one.id, filament_two.id], "price": 29.99},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["count"] == 2
        await db_session.refresh(filament_one)
        await db_session.refresh(filament_two)
        assert filament_one.price == 29.99
        assert filament_two.price == 29.99

    @pytest.mark.asyncio
    async def test_bulk_set_clear_low_stock_threshold(self, auth_client, db_session):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        fils = [
            await _create_filament(db_session, manufacturer.id, designation=f"LS {i}")
            for i in range(3)
        ]
        ids = [f.id for f in fils]
        headers = {"X-CSRF-Token": csrf_token}

        r = await client.patch(
            "/api/v1/filaments/bulk",
            json={"filament_ids": ids, "low_stock_threshold_g": 700},
            headers=headers,
        )
        assert r.status_code == 200 and r.json()["count"] == 3
        for f in fils:
            await db_session.refresh(f)
            assert f.low_stock_threshold_g == 700

        # Omitted field leaves the threshold unchanged
        r = await client.patch(
            "/api/v1/filaments/bulk",
            json={"filament_ids": ids, "price": 12.5},
            headers=headers,
        )
        assert r.status_code == 200
        for f in fils:
            await db_session.refresh(f)
            assert f.low_stock_threshold_g == 700
            assert f.price == 12.5

        # Explicit null clears it
        r = await client.patch(
            "/api/v1/filaments/bulk",
            json={"filament_ids": ids, "low_stock_threshold_g": None},
            headers=headers,
        )
        assert r.status_code == 200
        for f in fils:
            await db_session.refresh(f)
            assert f.low_stock_threshold_g is None

    @pytest.mark.asyncio
    async def test_bulk_low_stock_threshold_negative_rejected(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        fil = await _create_filament(db_session, manufacturer.id, designation="Neg")
        r = await client.patch(
            "/api/v1/filaments/bulk",
            json={"filament_ids": [fil.id], "low_stock_threshold_g": -1},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_bulk_delete_filaments(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament_one = await _create_filament(
            db_session, manufacturer.id, designation="Delete A"
        )
        filament_two = await _create_filament(
            db_session, manufacturer.id, designation="Delete B"
        )

        response = await client.request(
            "DELETE",
            "/api/v1/filaments/bulk",
            json={"filament_ids": [filament_one.id, filament_two.id], "force": False},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["count"] == 2
        result = await db_session.execute(
            select(Filament).where(Filament.id.in_([filament_one.id, filament_two.id]))
        )
        assert result.scalars().all() == []

    @pytest.mark.asyncio
    async def test_bulk_delete_filaments_with_spools_skips(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament_keep = await _create_filament(
            db_session, manufacturer.id, designation="Keep"
        )
        filament_delete = await _create_filament(
            db_session, manufacturer.id, designation="Remove"
        )
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament_keep.id, status.id)

        response = await client.request(
            "DELETE",
            "/api/v1/filaments/bulk",
            json={
                "filament_ids": [filament_keep.id, filament_delete.id],
                "force": False,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["count"] == 1
        remaining = await db_session.execute(
            select(Filament).where(Filament.id == filament_keep.id)
        )
        deleted = await db_session.execute(
            select(Filament).where(Filament.id == filament_delete.id)
        )
        assert remaining.scalar_one_or_none() is not None
        assert deleted.scalar_one_or_none() is None


class TestFilamentColors:
    @pytest.mark.asyncio
    async def test_create_filament_with_inline_colors(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        color_one = await _create_color(
            db_session, name="Inline Red", hex_code="#FF0000"
        )
        color_two = await _create_color(
            db_session, name="Inline Blue", hex_code="#0000FF"
        )

        response = await client.post(
            "/api/v1/filaments",
            json={
                "manufacturer_id": manufacturer.id,
                "designation": "Inline Multi",
                "material_type": "PLA",
                "diameter_mm": 1.75,
                "color_mode": "multi",
                "multi_color_style": "striped",
                "colors": [
                    {"color_id": color_one.id, "position": 1},
                    {"color_id": color_two.id, "position": 2},
                ],
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["color_mode"] == "multi"
        assert data["multi_color_style"] == "striped"
        assert len(data["colors"]) == 2
        assert data["colors"][0]["color_id"] == color_one.id
        assert data["colors"][1]["color_id"] == color_two.id

    @pytest.mark.asyncio
    async def test_replace_filament_colors(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        color_one = await _create_color(
            db_session, name="Replace Red", hex_code="#FF1100"
        )
        color_two = await _create_color(
            db_session, name="Replace Green", hex_code="#00FF11"
        )
        filament = await _create_filament(
            db_session, manufacturer.id, designation="Replace Filament"
        )
        db_session.add(
            FilamentColor(filament_id=filament.id, color_id=color_one.id, position=1)
        )
        await db_session.commit()

        response = await client.put(
            f"/api/v1/filaments/{filament.id}/colors",
            json={
                "color_mode": "multi",
                "multi_color_style": "gradient",
                "colors": [
                    {"color_id": color_one.id, "position": 1},
                    {"color_id": color_two.id, "position": 2},
                ],
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 2
        assert data[0]["color_id"] == color_one.id
        assert data[1]["color_id"] == color_two.id
        await db_session.refresh(filament)
        assert filament.color_mode == "multi"
        assert filament.multi_color_style == "gradient"

    @pytest.mark.asyncio
    async def test_replace_filament_colors_not_found(self, auth_client):
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/filaments/999999/colors",
            json={
                "color_mode": "single",
                "multi_color_style": None,
                "colors": [],
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize('profile_id', [True, 0, -1, '735'])
async def test_filament_rejects_invalid_catalog_spool_profile_ids(auth_client, profile_id):
    client, csrf = auth_client
    response = await client.patch('/api/v1/filaments/1', headers={'X-CSRF-Token': csrf}, json={'filamentdb_spool_profile_id': profile_id})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_inventory_backup_round_trip_retains_spool_type_link(auth_client, db_session, tmp_path, monkeypatch):
    from app.api.v1 import system
    monkeypatch.setattr(system, '_get_backup_dir', lambda: tmp_path)
    manufacturer = await _create_manufacturer(db_session)
    filament = await _create_filament(db_session, manufacturer.id, filamentdb_spool_profile_id=735, filamentdb_spool_image_file='735.png', default_spool_weight_g=164)
    filament_id = filament.id
    client, csrf = auth_client
    backup = await client.get('/api/v1/admin/system/backup/export-inventory?format=json')
    assert backup.status_code == 200
    response = await client.post('/api/v1/admin/system/backup/import-inventory', files={'file': ('backup.json', backup.content, 'application/json')}, headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200, response.text
    restored = (await client.get(f'/api/v1/filaments/{filament_id}')).json()
    assert restored['filamentdb_spool_profile_id'] == 735
    assert restored['filamentdb_spool_image_file'] == '735.png'
    assert restored['default_spool_weight_g'] == 164


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,kind", [
    ({"slug": "legacy-web"}, "logo"),
    ({"slug": "label-only", "has_web_logo": False, "has_label_logo": True}, "label-logo"),
    ({"slug": "legacy-web", "has_web_logo": False, "has_label_logo": False}, "logo"),
])
async def test_manufacturer_logo_download_preserves_legacy_and_label_only(auth_client, db_session, monkeypatch, tmp_path, payload, kind):
    import httpx
    from app.api.v1 import filaments

    maker = await _create_manufacturer(db_session, "Label only")
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        return httpx.Response(200, content=b"png", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(filaments, "MANUFACTURER_LOGO_DIR", tmp_path)
    client, csrf = auth_client
    label_only = kind == "label-logo"
    response = await client.post(f"/api/v1/manufacturers/{maker.id}/download-logo", headers={"X-CSRF-Token": csrf}, json=payload)
    assert response.status_code == 200
    assert response.json()["logo_url"].endswith(f"/{kind}")
    asset = await client.request("GET", response.json()["logo_url"])
    assert asset.status_code == 200 and asset.content == b"png"
    assert len(calls) == 1 and calls[0].endswith("/label/label-only.png" if label_only else "/web/legacy-web.png")
    await db_session.refresh(maker)
    assert maker.logo_file == (None if label_only else f"{maker.id}.png")
    assert maker.label_logo_file == (f"{maker.id}_label.png" if label_only else None)


@pytest.mark.asyncio
async def test_manufacturer_profile_catalog_roundtrip_keeps_native_shape(auth_client):
    client, csrf = auth_client
    metadata = {"note": "Keep Ö & <x>", "manufacturer_profile": {"contact_email": "maker@example.test", "description": "Line 1\n日本語"}, "catalog_sources": {"filamentdb": {"id": 119}, "other": {"id": "brand-1", "future": True}}}
    response = await client.post("/api/v1/manufacturers", headers={"X-CSRF-Token": csrf}, json={"name": "Maker Ö", "empty_spool_weight_g": 0, "custom_fields": metadata})
    assert response.status_code == 201
    created = response.json()
    response = await client.patch(f"/api/v1/manufacturers/{created['id']}", headers={"X-CSRF-Token": csrf}, json={"name": "Maker edited"})
    assert response.status_code == 200
    assert set(response.json()) == set(created)
    response = await client.get(f"/api/v1/manufacturers/{created['id']}")
    assert response.json()["custom_fields"] == metadata
    assert response.json()["empty_spool_weight_g"] == 0


@pytest.mark.asyncio
async def test_color_detail_counts_distinct_filaments_and_preserves_legacy_list(auth_client, db_session):
    client, _ = auth_client
    maker = await _create_manufacturer(db_session)
    color = await _create_color(db_session, name='Shared detail', hex_code='#123456')
    unused = await _create_color(db_session, name='Unused detail', hex_code='#654321')
    for index in range(3):
        filament = await _create_filament(db_session, maker.id, designation=f'Shared {index}')
        db_session.add(FilamentColor(filament_id=filament.id, color_id=color.id, position=1))
    await db_session.commit()
    # A merge can retain multiple stops using the same swatch on one filament.
    db_session.add(FilamentColor(filament_id=filament.id, color_id=color.id, position=2))
    await db_session.commit()
    detail = await client.get(f'/api/v1/colors/{color.id}')
    assert detail.status_code == 200
    assert detail.json()['usage_count'] == 3
    listing = await client.get('/api/v1/colors')
    assert next(item['usage_count'] for item in listing.json()['items'] if item['id']==color.id) == 4
    assert (await client.get(f'/api/v1/colors/{unused.id}')).json()['usage_count'] == 0
    missing = await client.get('/api/v1/colors/2147483647')
    assert missing.status_code == 404
    assert missing.json()['detail']['code'] == 'not_found'


@pytest.mark.asyncio
async def test_color_inventory_counts_match_prefiltered_lists(auth_client, db_session):
    client, _ = auth_client
    maker = await _create_manufacturer(db_session)
    shared = await _create_color(db_session, name="Used")
    unused = await _create_color(db_session, name="Unused")
    first = await _create_filament(db_session, maker.id, designation="First")
    second = await _create_filament(db_session, maker.id, designation="Second")
    db_session.add_all([
        FilamentColor(filament_id=first.id, color_id=shared.id, position=1),
        FilamentColor(filament_id=first.id, color_id=shared.id, position=2),
        FilamentColor(filament_id=second.id, color_id=shared.id, position=1),
    ])
    active = await _get_status(db_session, "opened")
    archived = await _get_status(db_session, "archived")
    await _create_spool(db_session, first.id, active.id)
    await _create_spool(db_session, first.id, active.id)
    await _create_spool(db_session, second.id, active.id)
    await _create_spool(db_session, first.id, archived.id)

    legacy = (await client.get("/api/v1/colors")).json()["items"]
    assert all("filament_count" not in color and "spool_count" not in color for color in legacy)
    listed = (await client.get("/api/v1/colors", params={"include_inventory_counts": True})).json()["items"]
    counts = {color["id"]: color for color in listed}
    assert counts[shared.id]["usage_count"] == 3
    assert counts[shared.id]["filament_count"] == 2
    assert counts[shared.id]["spool_count"] == 3
    assert counts[unused.id]["filament_count"] == counts[unused.id]["spool_count"] == 0
    for path, count_key in (("filaments", "filament_count"), ("spools", "spool_count")):
        filtered = (await client.get(f"/api/v1/{path}", params={"color_id": shared.id})).json()
        assert filtered["total"] == counts[shared.id][count_key]
