import pytest
from sqlalchemy import select

from app.models import (
    Color,
    Filament,
    FilamentColor,
    Location,
    Manufacturer,
    Printer,
    Spool,
    SpoolEvent,
    SpoolStatus,
    SystemExtraField,
)


@pytest.mark.asyncio
async def test_dashboard_inventory_totals_and_problem_spools(auth_client, db_session):
    client, _ = auth_client
    manufacturer = await _create_manufacturer(db_session)
    filament = await _create_filament(db_session, manufacturer.id)
    await _create_filament(db_session, manufacturer.id, designation="Unused")
    active = await _get_status(db_session, "new")
    archived = await _get_status(db_session, "archived")
    low = await _create_spool(db_session, filament.id, active.id, remaining_weight_g=100, low_weight_threshold_g=100)
    empty = await _create_spool(db_session, filament.id, active.id, remaining_weight_g=0, low_weight_threshold_g=-10)
    await _create_spool(db_session, filament.id, active.id, remaining_weight_g=None)
    await _create_spool(db_session, filament.id, active.id)
    await _create_spool(db_session, filament.id, archived.id, remaining_weight_g=0)

    default = (await client.get("/api/v1/dashboard/stats")).json()
    summary = (await client.get("/api/v1/dashboard/stats", params={"include_totals": "true"})).json()
    assert summary == {**default, "spool_count_total": 4, "filament_count_total": 2}
    assert "spool_count_total" not in default and "filament_count_total" not in default

    pages = [
        (await client.get("/api/v1/spools", params={"low_or_empty": "true", "page_size": 1, "page": page})).json()
        for page in (1, 2)
    ]
    assert [page["total"] for page in pages] == [2, 2]
    assert [page["items"][0]["id"] for page in pages] == [empty.id, low.id]
    assert pages[0]["items"][0]["filament"]["designation"] == filament.designation


@pytest.mark.asyncio
async def test_color_browsing_keeps_spool_status_scope_and_exact_page_totals(auth_client, db_session):
    client, _ = auth_client
    maker = await _create_manufacturer(db_session)
    red = Color(name='Red, Silk', hex_code='#FF0000')
    blue = Color(name='Blue', hex_code='#0000FF')
    db_session.add_all([red, blue])
    await db_session.commit()
    filament = await _create_filament(db_session, maker.id)
    empty = await _create_filament(db_session, maker.id, designation='Empty')
    db_session.add_all([FilamentColor(filament_id=filament.id, color_id=color.id, position=i) for i, color in enumerate([red, blue])])
    await db_session.commit()
    active = await _get_status(db_session, 'active')
    archived = await _get_status(db_session, 'archived')
    first = await _create_spool(db_session, filament.id, active.id)
    second = await _create_spool(db_session, filament.id, active.id)
    hidden = await _create_spool(db_session, filament.id, archived.id)
    blank = await _create_spool(db_session, empty.id, active.id)
    params = [('color_name', 'Red, Silk'), ('color_name', 'Blue'), ('page_size', '1')]
    pages = [(await client.get('/api/v1/spools', params=params + [('page', str(page))])).json() for page in (1, 2)]
    assert all(page['total'] == 2 for page in pages)
    assert {page['items'][0]['id'] for page in pages} == {first.id, second.id}
    scope = (await client.get('/api/v1/spools', params=[('color_name', 'Red, Silk'), ('status_id', str(archived.id))])).json()
    assert scope['total'] == 1 and scope['items'][0]['id'] == hidden.id
    combined = (await client.get('/api/v1/spools', params=[('color_name', 'Red, Silk'), ('color_unassigned', 'true')])).json()
    assert combined['total'] == 3
    assert {item['id'] for item in combined['items']} == {first.id, second.id, blank.id}


@pytest.mark.asyncio
async def test_spool_color_facets_and_results_distinguish_exact_stops_and_unnamed_filaments(auth_client, db_session):
    client, _ = auth_client
    manufacturer = await _create_manufacturer(db_session)
    red_filament = await _create_filament(db_session, manufacturer.id, designation="Red Silk")
    blue_filament = await _create_filament(db_session, manufacturer.id, designation="Blue Silk")
    red, blue, blank = [Color(name=name, hex_code=hex_code) for name, hex_code in [
        ("Silk", "#FF0000"), ("Silk", "#0066FF"), ("", "#000000"),
    ]]
    db_session.add_all([red, blue, blank])
    await db_session.flush()
    db_session.add_all([
        FilamentColor(filament_id=red_filament.id, color_id=red.id),
        FilamentColor(filament_id=red_filament.id, color_id=blank.id, position=2),
        FilamentColor(filament_id=blue_filament.id, color_id=blue.id),
    ])
    await db_session.commit()
    status = await _get_status(db_session, "active")
    red_spool = await _create_spool(db_session, red_filament.id, status.id)
    await _create_spool(db_session, blue_filament.id, status.id)

    facets = (await client.get("/api/v1/spools/filter-options")).json()["by_status"][str(status.id)]
    assert facets["has_empty_colors"] is False
    assert facets["colors"][0]["color_stops"] == [
        {"id": blue.id, "hex": "#0066FF"}, {"id": red.id, "hex": "#FF0000"},
    ]
    result = (await client.get("/api/v1/spools", params={"color_id": red.id})).json()
    assert [item["id"] for item in result["items"]] == [red_spool.id]
    result = (await client.get("/api/v1/filaments", params={"color_id": red.id})).json()
    assert [item["id"] for item in result["items"]] == [red_filament.id]

    for path in ("/api/v1/spools", "/api/v1/filaments"):
        invalid = await client.get(path, params={"color_id": 2**63})
        assert invalid.status_code == 422


async def _create_manufacturer(db_session, name: str = "Test Manufacturer") -> Manufacturer:
    manufacturer = Manufacturer(name=name)
    db_session.add(manufacturer)
    await db_session.commit()
    await db_session.refresh(manufacturer)
    return manufacturer


async def _create_filament(
    db_session,
    manufacturer_id: int,
    designation: str = "Test PLA",
    material_type: str = "PLA",
    diameter_mm: float = 1.75,
    default_spool_weight_g: float = 250.0,
    spool_outer_diameter_mm: float | None = None,
    spool_width_mm: float | None = None,
    spool_material: str | None = None,
) -> Filament:
    filament = Filament(
        manufacturer_id=manufacturer_id,
        designation=designation,
        material_type=material_type,
        diameter_mm=diameter_mm,
        default_spool_weight_g=default_spool_weight_g,
        spool_outer_diameter_mm=spool_outer_diameter_mm,
        spool_width_mm=spool_width_mm,
        spool_material=spool_material,
    )
    db_session.add(filament)
    await db_session.commit()
    await db_session.refresh(filament)
    return filament


async def _get_status(db_session, key: str) -> SpoolStatus:
    result = await db_session.execute(select(SpoolStatus).where(SpoolStatus.key == key))
    return result.scalar_one()


async def _create_location(
    db_session,
    name: str = "Shelf A",
    identifier: str | None = None,
) -> Location:
    location = Location(name=name, identifier=identifier)
    db_session.add(location)
    await db_session.commit()
    await db_session.refresh(location)
    return location


async def _create_driver_managed_location(
    db_session,
    name: str = "AMS 1 · Slot 1",
    managed_by: str = "bambuddy_plugin",
) -> Location:
    """A slot location as a printer driver plugin would create it."""
    location = Location(name=name, custom_fields={"managed_by": managed_by})
    db_session.add(location)
    await db_session.commit()
    await db_session.refresh(location)
    return location


async def _create_spool(
    db_session,
    filament_id: int,
    status_id: int,
    **kwargs,
) -> Spool:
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


class TestLocationCRUD:
    @pytest.mark.asyncio
    async def test_create_location(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/locations",
            json={"name": "Main Shelf", "identifier": "main-shelf"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "Main Shelf"
        assert data["identifier"] == "main-shelf"

    @pytest.mark.asyncio
    async def test_list_locations_paginated(self, auth_client, db_session):
        client, _ = auth_client

        await _create_location(db_session, name="Shelf A")
        await _create_location(db_session, name="Shelf B")

        response = await client.get("/api/v1/locations?page=1&page_size=10")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "page" in data
        assert "total" in data
        names = {item["name"] for item in data["items"]}
        assert {"Shelf A", "Shelf B"}.issubset(names)

    @pytest.mark.asyncio
    async def test_get_location(self, auth_client, db_session):
        client, _ = auth_client

        location = await _create_location(db_session, name="Shelf Get")

        response = await client.get(f"/api/v1/locations/{location.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == location.id
        assert data["name"] == "Shelf Get"

    @pytest.mark.asyncio
    async def test_update_location(self, auth_client, db_session):
        client, csrf_token = auth_client

        location = await _create_location(db_session, name="Shelf Old")

        response = await client.patch(
            f"/api/v1/locations/{location.id}",
            json={"name": "Shelf New"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Shelf New"

    @pytest.mark.asyncio
    async def test_delete_location(self, auth_client, db_session):
        client, csrf_token = auth_client

        location = await _create_location(db_session, name="Shelf Delete")

        response = await client.delete(
            f"/api/v1/locations/{location.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        result = await db_session.execute(select(Location).where(Location.id == location.id))
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_delete_location_with_spools_conflict(self, auth_client, db_session):
        client, csrf_token = auth_client

        location = await _create_location(db_session, name="Shelf Conflict")
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament.id, status.id, location_id=location.id)

        response = await client.delete(
            f"/api/v1/locations/{location.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "conflict"

    @pytest.mark.asyncio
    async def test_delete_location_with_only_archived_spools(self, auth_client, db_session):
        """Archived spools are not counted in spool_count, so they must not block delete."""
        client, csrf_token = auth_client

        location = await _create_location(db_session, name="Shelf Archived")
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "archived")
        spool = await _create_spool(
            db_session, filament.id, status.id, location_id=location.id
        )

        response = await client.delete(
            f"/api/v1/locations/{location.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204

        result = await db_session.execute(select(Location).where(Location.id == location.id))
        assert result.scalar_one_or_none() is None

        # The archived spool survives, detached from the deleted location
        await db_session.refresh(spool)
        assert spool.location_id is None


class TestLocationTypes:
    @pytest.mark.asyncio
    async def test_type_is_trimmed_and_reuses_existing_spelling(self, auth_client, db_session):
        client, csrf_token = auth_client
        headers = {"X-CSRF-Token": csrf_token}

        builtin = await client.post(
            "/api/v1/locations", json={"name": "Shelf 1", "location_type": " storage "}, headers=headers
        )
        assert builtin.json()["location_type"] == "Storage"

        first = await client.post(
            "/api/v1/locations", json={"name": "Box 1", "location_type": "Dry Box"}, headers=headers
        )
        second = await client.post(
            "/api/v1/locations", json={"name": "Box 2", "location_type": "dry box"}, headers=headers
        )
        assert first.json()["location_type"] == "Dry Box"
        assert second.json()["location_type"] == "Dry Box"

        cleared = await client.patch(
            f"/api/v1/locations/{second.json()['id']}", json={"location_type": "  "}, headers=headers
        )
        assert cleared.json()["location_type"] is None

        # Fixing capitalization on the only location with that custom type updates it in place.
        recased = await client.patch(
            f"/api/v1/locations/{first.json()['id']}", json={"location_type": "DryBox"}, headers=headers
        )
        assert recased.json()["location_type"] == "DryBox"

        # Non-ASCII folding works identically across SQLite/Postgres via Python casefold().
        umlaut_a = await client.post(
            "/api/v1/locations", json={"name": "Regal 1", "location_type": "Übergabe"}, headers=headers
        )
        umlaut_b = await client.post(
            "/api/v1/locations", json={"name": "Regal 2", "location_type": "übergabe"}, headers=headers
        )
        assert umlaut_a.json()["location_type"] == "Übergabe"
        assert umlaut_b.json()["location_type"] == "Übergabe"

        # Bulk-updating all locations of a custom type can re-case them together.
        bulk_recased = await client.request(
            "PATCH",
            "/api/v1/locations/bulk",
            json={"location_ids": [umlaut_a.json()["id"], umlaut_b.json()["id"]], "location_type": "ÜBERGABE"},
            headers=headers,
        )
        assert bulk_recased.status_code == 200
        for loc_id in (umlaut_a.json()["id"], umlaut_b.json()["id"]):
            res = await client.get(f"/api/v1/locations/{loc_id}")
            assert res.json()["location_type"] == "ÜBERGABE"

    @pytest.mark.asyncio
    async def test_driver_managed_location_defaults_to_ams(self, auth_client, db_session):
        client, _ = auth_client
        slot = await _create_location(db_session, name="AMS A1")
        slot.custom_fields = {"managed_by": "bambuddy_plugin"}
        await db_session.commit()

        response = await client.get(f"/api/v1/locations/{slot.id}")
        assert response.json()["location_type"] == "AMS"
        await db_session.refresh(slot)
        assert slot.location_type is None

        slot.location_type = "Storage"
        await db_session.commit()
        assert (await client.get(f"/api/v1/locations/{slot.id}")).json()["location_type"] == "AMS"

    @pytest.mark.asyncio
    async def test_bulk_change_type(self, auth_client, db_session):
        client, csrf_token = auth_client
        a = await _create_location(db_session, name="Bulk A")
        b = await _create_location(db_session, name="Bulk B")

        response = await client.request(
            "PATCH",
            "/api/v1/locations/bulk",
            json={"location_ids": [a.id, b.id, 999999], "location_type": "Storage"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        body = response.json()
        assert sorted(body["updated"]) == sorted([a.id, b.id])
        assert body["not_found"] == [999999]
        for loc in (a, b):
            await db_session.refresh(loc)
            assert loc.location_type == "Storage"

    @pytest.mark.asyncio
    async def test_bulk_delete_skips_locations_with_active_spools(self, auth_client, db_session):
        client, csrf_token = auth_client
        empty = await _create_location(db_session, name="Bulk Empty")
        busy = await _create_location(db_session, name="Bulk Busy")
        archived_only = await _create_location(db_session, name="Bulk Archived")
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        active = await _get_status(db_session, "new")
        archived = await _get_status(db_session, "archived")
        await _create_spool(db_session, filament.id, active.id, location_id=busy.id)
        old_spool = await _create_spool(db_session, filament.id, archived.id, location_id=archived_only.id)

        response = await client.request(
            "DELETE",
            "/api/v1/locations/bulk",
            json={"location_ids": [empty.id, busy.id, archived_only.id]},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        body = response.json()
        assert sorted(body["deleted"]) == sorted([empty.id, archived_only.id])
        assert body["skipped"] == [busy.id]
        remaining = (await db_session.execute(select(Location.id))).scalars().all()
        assert busy.id in remaining
        assert empty.id not in remaining and archived_only.id not in remaining
        await db_session.refresh(old_spool)
        assert old_spool.location_id is None

    @pytest.mark.asyncio
    async def test_driver_managed_location_keeps_its_type_and_identifier(self, auth_client, db_session):
        client, csrf_token = auth_client
        slot = await _create_location(db_session, name="AMS A1", identifier="bambuddy_13_0_0")
        slot.custom_fields = {"managed_by": "bambuddy_plugin"}
        slot.location_type = "AMS"
        plain = await _create_location(db_session, name="Shelf")
        plain.location_type = "Storage"
        await db_session.commit()
        headers = {"X-CSRF-Token": csrf_token}

        cleared = await client.patch(
            f"/api/v1/locations/{slot.id}", json={"location_type": None}, headers=headers
        )
        assert cleared.status_code == 400
        assert cleared.json()["detail"]["code"] == "driver_managed_type_locked"
        await db_session.refresh(slot)
        assert slot.location_type == "AMS"

        retyped = await client.patch(
            f"/api/v1/locations/{slot.id}", json={"location_type": "Storage"}, headers=headers
        )
        assert retyped.status_code == 400
        assert retyped.json()["detail"]["code"] == "driver_managed_type_locked"
        await db_session.refresh(slot)
        assert slot.location_type == "AMS"

        keep_ams = await client.patch(
            f"/api/v1/locations/{slot.id}", json={"location_type": "ams"}, headers=headers
        )
        assert keep_ams.status_code == 200
        assert keep_ams.json()["location_type"] == "AMS"

        renamed = await client.patch(
            f"/api/v1/locations/{slot.id}", json={"identifier": "moved"}, headers=headers
        )
        assert renamed.status_code == 400
        await db_session.refresh(slot)
        assert slot.identifier == "bambuddy_13_0_0"

        same = await client.patch(
            f"/api/v1/locations/{slot.id}",
            json={"identifier": "bambuddy_13_0_0", "name": "AMS A1 slot"},
            headers=headers,
        )
        assert same.status_code == 200

        bulk = await client.request(
            "PATCH",
            "/api/v1/locations/bulk",
            json={"location_ids": [slot.id, plain.id], "location_type": None},
            headers=headers,
        )
        assert bulk.status_code == 200
        assert bulk.json()["updated"] == [plain.id]
        assert bulk.json()["skipped"] == [slot.id]
        await db_session.refresh(slot)
        await db_session.refresh(plain)
        assert slot.location_type == "AMS"
        assert plain.location_type is None

        restype = await client.request(
            "PATCH",
            "/api/v1/locations/bulk",
            json={"location_ids": [slot.id, plain.id], "location_type": "Storage"},
            headers=headers,
        )
        assert restype.status_code == 200
        assert restype.json()["updated"] == [plain.id]
        assert restype.json()["skipped"] == [slot.id]
        await db_session.refresh(slot)
        await db_session.refresh(plain)
        assert slot.location_type == "AMS"
        assert plain.location_type == "Storage"

    @pytest.mark.asyncio
    async def test_delete_keeps_a_location_assigned_to_a_printer(self, auth_client, db_session):
        client, csrf_token = auth_client
        slot = await _create_location(db_session, name="Workshop")
        empty = await _create_location(db_session, name="Spare")
        db_session.add(Printer(name="H2D", driver_key="bambuddy", location_id=slot.id))
        await db_session.commit()
        headers = {"X-CSRF-Token": csrf_token}

        single = await client.delete(f"/api/v1/locations/{slot.id}", headers=headers)
        assert single.status_code == 409
        assert (await client.get(f"/api/v1/locations/{slot.id}")).status_code == 200

        bulk = await client.request(
            "DELETE",
            "/api/v1/locations/bulk",
            json={"location_ids": [slot.id, empty.id]},
            headers=headers,
        )
        assert bulk.status_code == 200
        body = bulk.json()
        assert body["skipped"] == [slot.id]
        assert body["deleted"] == [empty.id]


class TestSpoolCRUD:
    @pytest.mark.asyncio
    async def test_list_spool_statuses(self, auth_client):
        client, _ = auth_client

        response = await client.get("/api/v1/spools/statuses")

        assert response.status_code == 200
        data = response.json()
        keys = {item["key"] for item in data}
        assert {"new", "opened", "empty", "archived"}.issubset(keys)

    @pytest.mark.asyncio
    async def test_filter_options_are_actual_values_scoped_by_status(self, auth_client, db_session):
        client, _ = auth_client
        active_manufacturer = await _create_manufacturer(db_session, name="Active Maker")
        archived_manufacturer = await _create_manufacturer(db_session, name="Archived Maker")
        await _create_manufacturer(db_session, name="Unused Maker")
        active_filament = await _create_filament(
            db_session, active_manufacturer.id, designation="Active PLA", material_type="PLA"
        )
        archived_filament = await _create_filament(
            db_session, archived_manufacturer.id, designation="Archived PETG", material_type="PETG"
        )
        active_location = await _create_location(db_session, name="Active Shelf")
        archived_location = await _create_location(db_session, name="Archive Shelf")
        await _create_location(db_session, name="Unused Shelf")
        new_status = await _get_status(db_session, "new")
        archived_status = await _get_status(db_session, "archived")
        await _create_spool(db_session, active_filament.id, new_status.id, location_id=active_location.id)
        await _create_spool(
            db_session, archived_filament.id, archived_status.id, location_id=archived_location.id
        )

        response = await client.get("/api/v1/spools/filter-options")

        assert response.status_code == 200
        data = response.json()
        assert data["used_status_ids"] == sorted([new_status.id, archived_status.id])
        assert data["by_status"][str(new_status.id)] == {
            "manufacturers": [{"value": str(active_manufacturer.id), "label": "Active Maker"}],
            "materials": ["PLA"],
            "subgroups": [],
            "locations": [{"value": str(active_location.id), "label": "Active Shelf"}],
            "has_empty_location": False,
            "colors": [],
            "has_empty_colors": True,
        }
        assert data["by_status"][str(archived_status.id)] == {
            "manufacturers": [{"value": str(archived_manufacturer.id), "label": "Archived Maker"}],
            "materials": ["PETG"],
            "subgroups": [],
            "locations": [{"value": str(archived_location.id), "label": "Archive Shelf"}],
            "has_empty_location": False,
            "colors": [],
            "has_empty_colors": True,
        }

    @pytest.mark.asyncio
    async def test_list_spools_material_subgroup_filter_sort_and_options(self, auth_client, db_session):
        client, _ = auth_client
        manufacturer = await _create_manufacturer(db_session, name="Subgroup Maker")
        status = await _get_status(db_session, "new")
        spools = {}
        for name, mat, sub in (("hf", "PLA", "High Flow"), ("silk", "PLA", "Silk"), ("petg", "PETG", "High Flow"), ("none", "PLA", None)):
            fil = await _create_filament(db_session, manufacturer.id, designation=name, material_type=mat)
            fil.material_subgroup = sub
            await db_session.commit()
            spools[name] = await _create_spool(db_session, fil.id, status.id)

        async def ids(query):
            response = await client.get(f"/api/v1/spools?page_size=50&{query}")
            assert response.status_code == 200
            return [item["id"] for item in response.json()["items"]]

        assert set(await ids("material_subgroup=High Flow")) == {spools["hf"].id, spools["petg"].id}
        assert set(await ids("material_subgroup=High Flow&material_subgroup=Silk")) == {
            spools["hf"].id, spools["silk"].id, spools["petg"].id,
        }
        assert await ids("material_subgroup=High Flow&type=PETG") == [spools["petg"].id]
        asc = await ids("sort_by=material_subgroup&sort_order=asc")
        mine = [spools[k].id for k in ("hf", "petg", "silk")]
        assert [i for i in asc if i in mine][-1] == spools["silk"].id
        desc = await ids("sort_by=material_subgroup&sort_order=desc")
        assert [i for i in desc if i in mine][0] == spools["silk"].id

        options = (await client.get("/api/v1/spools/filter-options")).json()
        assert options["by_status"][str(status.id)]["subgroups"] == ["High Flow", "Silk"]

    @pytest.mark.asyncio
    async def test_filter_colors_only_include_spool_backed_colors_by_status(self, auth_client, db_session):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        active = await _create_filament(db_session, manufacturer.id, designation="Active")
        archived = await _create_filament(db_session, manufacturer.id, designation="Archived")
        catalog_only = await _create_filament(db_session, manufacturer.id, designation="Catalog only")
        uncolored = await _create_filament(db_session, manufacturer.id, designation="Uncolored")
        blue = Color(name="Blue", hex_code="#0000FF")
        navy = Color(name="Blue", hex_code="#000080")
        red = Color(name="Red", hex_code="#FF0000")
        green = Color(name="Green", hex_code="#00FF00")
        db_session.add_all([blue, navy, red, green])
        await db_session.flush()
        db_session.add_all([
            FilamentColor(filament_id=active.id, color_id=blue.id, position=1),
            FilamentColor(filament_id=active.id, color_id=navy.id, position=2),
            FilamentColor(filament_id=archived.id, color_id=red.id, position=1),
            FilamentColor(filament_id=catalog_only.id, color_id=green.id, position=1),
        ])
        await db_session.commit()
        opened = await _get_status(db_session, "opened")
        archive = await _get_status(db_session, "archived")
        await _create_spool(db_session, active.id, opened.id)
        await _create_spool(db_session, active.id, opened.id)
        await _create_spool(db_session, uncolored.id, opened.id)
        await _create_spool(db_session, archived.id, archive.id)

        response = await client.get("/api/v1/spools/filter-options")

        assert response.status_code == 200
        scopes = response.json()["by_status"]
        assert scopes[str(opened.id)]["colors"] == [
            {"value": "Blue", "label": "Blue", "color_hexes": ["#000080", "#0000FF"], "color_stops": [{"id": navy.id, "hex": "#000080"}, {"id": blue.id, "hex": "#0000FF"}]},
        ]
        assert scopes[str(opened.id)]["has_empty_colors"] is True
        assert scopes[str(archive.id)]["colors"] == [
            {"value": "Red", "label": "Red", "color_hexes": ["#FF0000"], "color_stops": [{"id": red.id, "hex": "#FF0000"}]},
        ]
        assert scopes[str(archive.id)]["has_empty_colors"] is False

        updated = await client.patch(
            f"/api/v1/colors/{blue.id}",
            json={"name": "Sky", "hex_code": "#00FFFF"},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert updated.status_code == 200
        refreshed = await client.get("/api/v1/spools/filter-options")
        assert refreshed.json()["by_status"][str(opened.id)]["colors"] == [
            {"value": "Blue", "label": "Blue", "color_hexes": ["#000080"], "color_stops": [{"id": navy.id, "hex": "#000080"}]},
            {"value": "Sky", "label": "Sky", "color_hexes": ["#00FFFF"], "color_stops": [{"id": blue.id, "hex": "#00FFFF"}]},
        ]

    @pytest.mark.asyncio
    async def test_filter_options_report_spools_without_locations(self, auth_client, db_session):
        client, _ = auth_client
        manufacturer = await _create_manufacturer(db_session, name="Loose Maker")
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament.id, status.id, location_id=None)

        response = await client.get("/api/v1/spools/filter-options")

        assert response.status_code == 200
        assert response.json()["by_status"][str(status.id)]["has_empty_location"] is True

    @pytest.mark.asyncio
    async def test_create_spool_minimal(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(
            db_session,
            manufacturer.id,
            default_spool_weight_g=275.0,
            spool_outer_diameter_mm=210.0,
            spool_width_mm=70.0,
            spool_material="Cardboard",
        )
        status = await _get_status(db_session, "new")

        response = await client.post(
            "/api/v1/spools",
            json={"filament_id": filament.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["filament_id"] == filament.id
        assert data["status_id"] == status.id
        assert data["empty_spool_weight_g"] == 275.0
        assert data["spool_outer_diameter_mm"] == 210.0
        assert data["spool_width_mm"] == 70.0
        assert data["spool_material"] == "Cardboard"
        assert "custom_field_definitions" not in data

    @pytest.mark.asyncio
    async def test_create_spool_with_specific_field_definition(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        definition = {
            "storage_humidity": {
                "label": "Storage humidity",
                "field_type": "range",
                "config": {"unit": "%", "decimal_places": 0},
            }
        }

        response = await client.post(
            "/api/v1/spools",
            json={
                "filament_id": filament.id,
                "custom_fields": {"storage_humidity": {"min": 10, "max": 20}},
                "custom_field_definitions": definition,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["custom_fields"]["storage_humidity"] == {"min": 10, "max": 20}
        assert data["custom_field_definitions"] == definition

        legacy_patch_response = await client.patch(
            f"/api/v1/spools/{data['id']}",
            json={"custom_fields": {"storage_humidity": {"min": 15, "max": 25}}},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert legacy_patch_response.status_code == 200
        assert legacy_patch_response.json()["custom_fields"]["storage_humidity"] == {
            "min": 15,
            "max": 25,
        }
        assert legacy_patch_response.json()["custom_field_definitions"] == definition

        clear_response = await client.patch(
            f"/api/v1/spools/{data['id']}",
            json={"custom_field_definitions": None},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert clear_response.status_code == 200
        assert "custom_field_definitions" not in clear_response.json()

    @pytest.mark.asyncio
    async def test_rejects_invalid_spool_specific_field_config(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)

        response = await client.post(
            "/api/v1/spools",
            json={
                "filament_id": filament.id,
                "custom_field_definitions": {
                    "notes": {
                        "field_type": "textarea",
                        "config": {"unit": "kg"},
                    }
                },
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_spool_invalid_filament(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/spools",
            json={"filament_id": 999999},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "validation_error"

    @pytest.mark.asyncio
    async def test_list_spools_paginated(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament.id, status.id)

        response = await client.get("/api/v1/spools?page=1&page_size=10")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "page" in data
        assert "total" in data
        assert data["total"] >= 1

    @pytest.mark.asyncio
    async def test_list_spools_has_stable_order_across_pages_with_equal_sort_values(self, auth_client, db_session):
        client, _ = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        first = await _create_spool(db_session, filament.id, status.id)
        second = await _create_spool(db_session, filament.id, status.id)

        ids = []
        for page in (1, 2):
            response = await client.get("/api/v1/spools", params={
                "filament_id": filament.id, "sort_by": "filament_id", "sort_order": "desc",
                "page_size": 1, "page": page,
            })
            assert response.status_code == 200
            ids.append(response.json()["items"][0]["id"])

        assert ids == [second.id, first.id]

    @pytest.mark.asyncio
    async def test_list_spools_filter_by_unassigned_location(self, auth_client, db_session):
        client, _ = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        location = await _create_location(db_session)
        status = await _get_status(db_session, "new")
        unassigned = await _create_spool(db_session, filament.id, status.id)
        await _create_spool(db_session, filament.id, status.id, location_id=location.id)

        response = await client.get("/api/v1/spools?location_unassigned=true")

        assert response.status_code == 200
        assert {item["id"] for item in response.json()["items"]} == {unassigned.id}

    @pytest.mark.asyncio
    async def test_list_spools_filter_by_location_or_unassigned(self, auth_client, db_session):
        client, _ = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        selected_location = await _create_location(db_session, name="Selected")
        other_location = await _create_location(db_session, name="Other")
        status = await _get_status(db_session, "new")
        unassigned = await _create_spool(db_session, filament.id, status.id)
        selected = await _create_spool(
            db_session, filament.id, status.id, location_id=selected_location.id
        )
        await _create_spool(db_session, filament.id, status.id, location_id=other_location.id)

        response = await client.get(
            f"/api/v1/spools?location_id={selected_location.id}&location_unassigned=true"
        )

        assert response.status_code == 200
        assert {item["id"] for item in response.json()["items"]} == {
            unassigned.id,
            selected.id,
        }

    @pytest.mark.asyncio
    async def test_list_spools_filter_by_filament(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament_one = await _create_filament(db_session, manufacturer.id, designation="PLA A")
        filament_two = await _create_filament(db_session, manufacturer.id, designation="PLA B")
        status = await _get_status(db_session, "new")
        await _create_spool(db_session, filament_one.id, status.id)
        await _create_spool(db_session, filament_two.id, status.id)

        response = await client.get(f"/api/v1/spools?filament_id={filament_one.id}")

        assert response.status_code == 200
        data = response.json()
        assert all(item["filament_id"] == filament_one.id for item in data["items"])

    @pytest.mark.asyncio
    async def test_list_spools_filter_by_multiple_manufacturers(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer_a = await _create_manufacturer(db_session, name="SpoolFilter A")
        manufacturer_b = await _create_manufacturer(db_session, name="SpoolFilter B")
        manufacturer_c = await _create_manufacturer(db_session, name="SpoolFilter C")
        filament_a = await _create_filament(db_session, manufacturer_a.id, designation="A", material_type="PLA")
        filament_b = await _create_filament(db_session, manufacturer_b.id, designation="B", material_type="PETG")
        filament_c = await _create_filament(db_session, manufacturer_c.id, designation="C", material_type="ABS")
        status = await _get_status(db_session, "new")
        spool_a = await _create_spool(db_session, filament_a.id, status.id)
        spool_b = await _create_spool(db_session, filament_b.id, status.id)
        await _create_spool(db_session, filament_c.id, status.id)

        response = await client.get(
            f"/api/v1/spools?manufacturer_id={manufacturer_a.id}&manufacturer_id={manufacturer_b.id}&page=1&page_size=50"
        )

        assert response.status_code == 200
        ids = {item["id"] for item in response.json()["items"]}
        assert spool_a.id in ids
        assert spool_b.id in ids

    @pytest.mark.asyncio
    async def test_list_spools_filter_by_multiple_status_csv(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session, name="StatusCsv Maker")
        filament = await _create_filament(db_session, manufacturer.id)
        status_archived = await _get_status(db_session, "archived")
        non_archived_result = await db_session.execute(
            select(SpoolStatus).where(SpoolStatus.key != "archived").order_by(SpoolStatus.id)
        )
        non_archived = non_archived_result.scalars().all()
        assert len(non_archived) >= 2
        status_a = non_archived[0]
        status_b = non_archived[1]
        spool_a = await _create_spool(db_session, filament.id, status_a.id)
        spool_b = await _create_spool(db_session, filament.id, status_b.id)
        await _create_spool(db_session, filament.id, status_archived.id)

        response = await client.get(
            f"/api/v1/spools?status_id={status_a.id},{status_b.id}&include_archived=true&page=1&page_size=50"
        )

        assert response.status_code == 200
        ids = {item["id"] for item in response.json()["items"]}
        assert spool_a.id in ids
        assert spool_b.id in ids

    async def test_list_spools_search_by_id(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(db_session, filament.id, status.id)
        await _create_spool(db_session, filament.id, status.id)

        response = await client.get(f"/api/v1/spools?search={target.id}")
        assert response.status_code == 200
        data = response.json()
        assert [item["id"] for item in data["items"]] == [target.id]

        # Leading '#' is tolerated (%23 = URL-encoded '#')
        response = await client.get(f"/api/v1/spools?search=%23{target.id}")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_by_extra_field_value(self, auth_client, db_session):
        client, _ = auth_client

        db_session.add(
            SystemExtraField(
                target_type="spool",
                key="batch_code",
                label="Batch Code",
                field_type="text",
            )
        )
        await db_session.commit()

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(
            db_session, filament.id, status.id, custom_fields={"batch_code": "XZ-999"}
        )
        await _create_spool(
            db_session, filament.id, status.id, custom_fields={"batch_code": "AA-111"}
        )

        response = await client.get("/api/v1/spools?search=XZ-999")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_extra_field_key_no_false_positive(
        self, auth_client, db_session
    ):
        client, _ = auth_client

        db_session.add(
            SystemExtraField(
                target_type="spool",
                key="batch_code",
                label="Batch Code",
                field_type="text",
            )
        )
        await db_session.commit()

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        await _create_spool(
            db_session, filament.id, status.id, custom_fields={"batch_code": "XZ-999"}
        )

        # Searching for the field *name* must not match — only values are searched.
        response = await client.get("/api/v1/spools?search=batch_code")
        assert response.status_code == 200
        assert response.json()["total"] == 0

    @pytest.mark.asyncio
    async def test_list_spools_search_by_record_local_extra_field(
        self, auth_client, db_session
    ):
        """The case from issue #147: the field is defined on the record only."""
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(
            db_session,
            filament.id,
            status.id,
            custom_fields={"sampleboard_uid": "04:D3:4F:51:6F:61:81"},
            custom_field_definitions={
                "sampleboard_uid": {
                    "label": "Sample Board - UID",
                    "field_type": "text",
                }
            },
        )
        await _create_spool(
            db_session,
            filament.id,
            status.id,
            custom_fields={"sampleboard_uid": "04:AA:BB:CC:DD:EE:FF"},
        )

        response = await client.get("/api/v1/spools?search=04:D3:4F:51:6F:61:81")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_by_undefined_extra_field(
        self, auth_client, db_session
    ):
        """A value written without any definition is searchable too (#147)."""
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(
            db_session,
            filament.id,
            status.id,
            custom_fields={"bambu_color_name": "Olive Green"},
        )

        response = await client.get("/api/v1/spools?search=Olive Green")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_by_filament_extra_field(
        self, auth_client, db_session
    ):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        filament.custom_fields = {"supplier_sku": "SKU-4711"}
        other_filament = await _create_filament(
            db_session, manufacturer.id, designation="Other PLA"
        )
        await db_session.commit()

        status = await _get_status(db_session, "new")
        target = await _create_spool(db_session, filament.id, status.id)
        await _create_spool(db_session, other_filament.id, status.id)

        response = await client.get("/api/v1/spools?search=SKU-4711")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_by_nested_extra_field(
        self, auth_client, db_session
    ):
        """Dotted keys are a nested path, not a flat member name."""
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(
            db_session,
            filament.id,
            status.id,
            custom_fields={"sample": {"board": {"uid": "NESTED-777"}}},
        )
        await _create_spool(db_session, filament.id, status.id)

        response = await client.get("/api/v1/spools?search=NESTED-777")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_by_boolean_extra_field(
        self, auth_client, db_session
    ):
        """SQLite stores JSON booleans as 1/0, PostgreSQL as true/false."""
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(
            db_session, filament.id, status.id, custom_fields={"dried": True}
        )
        await _create_spool(
            db_session, filament.id, status.id, custom_fields={"dried": False}
        )

        response = await client.get("/api/v1/spools?search=true")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_list_spools_search_object_extra_field_ignores_spacing(
        self, auth_client, db_session
    ):
        """Whitespace in the term must not decide whether an object matches."""
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        target = await _create_spool(
            db_session,
            filament.id,
            status.id,
            custom_fields={"temp_range": {"min": 10, "max": 20}},
        )

        response = await client.get('/api/v1/spools?search="min": 10')
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [target.id]

    @pytest.mark.asyncio
    async def test_get_spool_with_filament(self, auth_client, db_session):
        client, _ = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        response = await client.get(f"/api/v1/spools/{spool.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == spool.id
        assert data["filament"]["id"] == filament.id
        assert data["filament"]["manufacturer"]["id"] == manufacturer.id
        assert data["web_url"] is None

    @pytest.mark.asyncio
    async def test_spool_web_url_uses_public_url(
        self, auth_client, db_session, monkeypatch
    ):
        from app.core.config import settings

        client, _ = auth_client
        monkeypatch.setattr(settings, "public_url", "https://example.com/filaman")

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        detail = (await client.get(f"/api/v1/spools/{spool.id}")).json()
        listing = (await client.get("/api/v1/spools")).json()

        expected = f"https://example.com/filaman/spools/{spool.id}"
        assert detail["web_url"] == expected
        assert [i["web_url"] for i in listing["items"] if i["id"] == spool.id] == [
            expected
        ]

    @pytest.mark.asyncio
    async def test_update_spool(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"lot_number": "LOT-123", "purchase_price": 19.99},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["lot_number"] == "LOT-123"
        assert data["purchase_price"] == 19.99

    @pytest.mark.asyncio
    async def test_update_spool_tara_shifts_remaining_down(self, auth_client, db_session):
        """Increasing tara reduces remaining by delta_tara; initial_total unchanged."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 220.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["empty_spool_weight_g"] == 220.0
        assert data["remaining_weight_g"] == 680.0
        assert data["initial_total_weight_g"] == 1200.0

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        assert len(events) == 1
        ev = events[0]
        assert ev.event_type == "manual_adjust"
        assert ev.source == "ui"
        assert ev.delta_weight_g == -20.0
        assert ev.meta["adjustment_type"] == "tara_change"
        assert ev.meta["old_tara_g"] == 200.0
        assert ev.meta["new_tara_g"] == 220.0
        assert ev.meta["old_remaining_g"] == 700.0
        assert ev.meta["new_remaining_g"] == 680.0
        assert "clamped_to_zero" not in ev.meta

    @pytest.mark.asyncio
    async def test_update_spool_tara_shifts_remaining_up(self, auth_client, db_session):
        """Decreasing tara increases remaining by -delta_tara."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 180.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["empty_spool_weight_g"] == 180.0
        assert data["remaining_weight_g"] == 720.0
        assert data["initial_total_weight_g"] == 1200.0

    @pytest.mark.asyncio
    async def test_update_spool_tara_clamps_to_zero(self, auth_client, db_session):
        """If delta_tara exceeds remaining, clamp to 0 and set meta.clamped_to_zero."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 1000.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["remaining_weight_g"] == 0.0
        assert data["initial_total_weight_g"] == 1200.0

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        assert len(events) == 1
        assert events[0].meta.get("clamped_to_zero") is True

    @pytest.mark.asyncio
    async def test_update_spool_tara_from_null_no_shift(self, auth_client, db_session):
        """When old tara is NULL, delta is undefined; remaining unchanged, no event."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=None,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 200.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["empty_spool_weight_g"] == 200.0
        assert data["remaining_weight_g"] == 700.0

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        # No weight shift, but the tara change itself is logged (rewindable).
        assert len(events) == 1
        assert events[0].event_type == "manual_adjust"
        assert events[0].meta["adjustment_type"] == "tara_change"
        assert events[0].meta["changes"] == {"empty_spool_weight_g": [None, 200.0]}

    @pytest.mark.asyncio
    async def test_update_spool_tara_to_null_no_shift(self, auth_client, db_session):
        """When new tara is NULL, remaining unchanged, no event."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": None},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["empty_spool_weight_g"] is None
        assert data["remaining_weight_g"] == 700.0

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        # No weight shift, but the tara change itself is logged (rewindable).
        assert len(events) == 1
        assert events[0].event_type == "manual_adjust"
        assert events[0].meta["adjustment_type"] == "tara_change"
        assert events[0].meta["changes"] == {"empty_spool_weight_g": [200.0, None]}

    @pytest.mark.asyncio
    async def test_update_spool_tara_unchanged_no_event(self, auth_client, db_session):
        """Patching tara with the same value: no event, no shift."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 200.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        assert response.json()["remaining_weight_g"] == 700.0

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        assert len(events) == 0

    @pytest.mark.asyncio
    async def test_update_spool_tara_with_remaining_null_no_event(
        self, auth_client, db_session
    ):
        """When remaining is NULL, no event, remaining stays NULL."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=None,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 220.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["empty_spool_weight_g"] == 220.0
        assert data["remaining_weight_g"] is None

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        # No weight shift, but the tara change itself is logged (rewindable).
        assert len(events) == 1
        assert events[0].event_type == "manual_adjust"
        assert events[0].meta["adjustment_type"] == "tara_change"
        assert events[0].meta["changes"] == {"empty_spool_weight_g": [200.0, 220.0]}

    @pytest.mark.asyncio
    async def test_update_spool_other_field_does_not_touch_remaining(
        self, auth_client, db_session
    ):
        """Patching a non-tara field leaves remaining and events alone."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1200.0,
            empty_spool_weight_g=200.0,
            remaining_weight_g=700.0,
        )

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"lot_number": "LOT-XYZ"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["remaining_weight_g"] == 700.0
        assert data["empty_spool_weight_g"] == 200.0

        events = (
            await db_session.execute(
                select(SpoolEvent).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalars().all()
        assert len(events) == 0

    @pytest.mark.asyncio
    async def test_update_spool_initial_total_never_changes(self, auth_client, db_session):
        """initial_total_weight_g must never be mutated by a tara change."""
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            initial_total_weight_g=1500.0,
            empty_spool_weight_g=250.0,
            remaining_weight_g=900.0,
        )

        # Increase tara
        await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 300.0},
            headers={"X-CSRF-Token": csrf_token},
        )
        await db_session.refresh(spool)
        assert spool.initial_total_weight_g == 1500.0

        # Decrease tara
        await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"empty_spool_weight_g": 100.0},
            headers={"X-CSRF-Token": csrf_token},
        )
        await db_session.refresh(spool)
        assert spool.initial_total_weight_g == 1500.0

    @pytest.mark.asyncio
    async def test_get_spool_not_found(self, auth_client):
        client, _ = auth_client

        response = await client.get("/api/v1/spools/999999")

        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "not_found"

    @pytest.mark.asyncio
    async def test_delete_spool_archives(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        response = await client.delete(
            f"/api/v1/spools/{spool.id}",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        archived_status = await _get_status(db_session, "archived")
        await db_session.refresh(spool)
        assert spool.status_id == archived_status.id

    @pytest.mark.asyncio
    async def test_permanent_delete_spool(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)

        response = await client.delete(
            f"/api/v1/spools/{spool.id}/permanent",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 204
        result = await db_session.execute(select(Spool).where(Spool.id == spool.id))
        assert result.scalar_one_or_none() is None


class TestSpoolBulkOperations:
    @pytest.mark.asyncio
    async def test_bulk_create_spools(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)

        response = await client.post(
            "/api/v1/spools/bulk",
            json={
                "filament_id": filament.id,
                "quantity": 3,
                "rfid_uid": "rfid-1",
                "external_id": "ext-1",
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        data = response.json()
        assert len(data) == 3
        assert all(item["rfid_uid"] is None for item in data)
        assert all(item["external_id"] is None for item in data)

    @pytest.mark.asyncio
    async def test_bulk_update_custom_fields_merges_and_validates(self, auth_client, db_session):
        client, csrf_token = auth_client
        db_session.add(SystemExtraField(
            target_type="spool", key="dry_state", label="Dry state", field_type="dropdown",
            options=["dry", "wet"],
        ))
        await db_session.commit()
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        first = await _create_spool(db_session, filament.id, status.id, custom_fields={"keep": "me", "gone": 1})
        second = await _create_spool(db_session, filament.id, status.id)
        headers = {"X-CSRF-Token": csrf_token}

        response = await client.patch(
            "/api/v1/spools/bulk",
            json={"spool_ids": [first.id, second.id], "custom_fields": {"dry_state": "dry", "gone": None}},
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["count"] == 2
        await db_session.refresh(first)
        await db_session.refresh(second)
        assert first.custom_fields == {"keep": "me", "dry_state": "dry"}
        assert second.custom_fields == {"dry_state": "dry"}

        response = await client.patch(
            "/api/v1/spools/bulk",
            json={"spool_ids": [first.id], "custom_fields": {"dry_state": "soggy"}},
            headers=headers,
        )
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_custom_fields"
        await db_session.refresh(first)
        assert first.custom_fields["dry_state"] == "dry"

    @pytest.mark.asyncio
    async def test_bulk_update_spools(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool_one = await _create_spool(db_session, filament.id, status.id)
        spool_two = await _create_spool(db_session, filament.id, status.id)
        location = await _create_location(db_session, name="Bulk Shelf")

        response = await client.patch(
            "/api/v1/spools/bulk",
            json={
                "spool_ids": [spool_one.id, spool_two.id],
                "location_id": location.id,
                "low_weight_threshold_g": 42,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["count"] == 2

        await db_session.refresh(spool_one)
        await db_session.refresh(spool_two)
        assert spool_one.location_id == location.id
        assert spool_two.location_id == location.id
        assert spool_one.low_weight_threshold_g == 42
        assert spool_two.low_weight_threshold_g == 42

    @pytest.mark.asyncio
    async def test_bulk_delete_spools_archive(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool_one = await _create_spool(db_session, filament.id, status.id)
        spool_two = await _create_spool(db_session, filament.id, status.id)

        response = await client.request(
            "DELETE",
            "/api/v1/spools/bulk",
            json={"spool_ids": [spool_one.id, spool_two.id], "permanent": False},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["count"] == 2

        archived_status = await _get_status(db_session, "archived")
        await db_session.refresh(spool_one)
        await db_session.refresh(spool_two)
        assert spool_one.status_id == archived_status.id
        assert spool_two.status_id == archived_status.id

    @pytest.mark.asyncio
    async def test_bulk_delete_spools_permanent(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool_one = await _create_spool(db_session, filament.id, status.id)
        spool_two = await _create_spool(db_session, filament.id, status.id)

        response = await client.request(
            "DELETE",
            "/api/v1/spools/bulk",
            json={"spool_ids": [spool_one.id, spool_two.id], "permanent": True},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        result = await db_session.execute(select(Spool).where(Spool.id.in_([spool_one.id, spool_two.id])))
        assert result.scalars().all() == []


class TestSpoolEvents:
    @pytest.mark.asyncio
    async def test_record_measurement(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            empty_spool_weight_g=200.0,
            remaining_weight_g=600.0,
        )

        response = await client.post(
            f"/api/v1/spools/{spool.id}/measurements",
            json={"measured_weight_g": 650.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["event_type"] == "measurement"
        assert data["measured_weight_g"] == 650.0

        await db_session.refresh(spool)
        assert spool.remaining_weight_g == 450.0

    @pytest.mark.asyncio
    async def test_record_consumption(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            remaining_weight_g=700.0,
        )

        response = await client.post(
            f"/api/v1/spools/{spool.id}/consumptions",
            json={"delta_weight_g": 100.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["event_type"] == "print_consumption"
        assert data["delta_weight_g"] == -100.0

        await db_session.refresh(spool)
        assert spool.remaining_weight_g == 600.0

    @pytest.mark.asyncio
    async def test_record_consumption_rejects_aggregate_overflow(self, auth_client, db_session):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "opened")
        spool = await _create_spool(
            db_session, filament.id, status.id, remaining_weight_g=1.7e308
        )
        spool_id = spool.id
        request = {
            "json": {"delta_weight_g": 1e308},
            "headers": {"X-CSRF-Token": csrf_token},
        }

        first = await client.post(f"/api/v1/spools/{spool_id}/consumptions", **request)
        assert first.status_code == 200

        second = await client.post(f"/api/v1/spools/{spool_id}/consumptions", **request)
        assert second.status_code == 422

        await db_session.rollback()
        await db_session.refresh(spool)
        event = await db_session.get(SpoolEvent, first.json()["id"])
        assert spool.remaining_weight_g == 1.7e308 - 1e308
        assert event.delta_weight_g == -1e308
        assert event.event_at.isoformat() == first.json()["event_at"].replace("Z", "+00:00")

    @pytest.mark.asyncio
    async def test_change_status(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        new_status = await _get_status(db_session, "new")
        opened_status = await _get_status(db_session, "opened")
        spool = await _create_spool(db_session, filament.id, new_status.id)

        response = await client.post(
            f"/api/v1/spools/{spool.id}/status",
            json={"status": "opened"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["event_type"] == "opened"

        await db_session.refresh(spool)
        assert spool.status_id == opened_status.id

    @pytest.mark.asyncio
    async def test_move_location(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)
        location = await _create_location(db_session, name="Move Shelf")

        response = await client.post(
            f"/api/v1/spools/{spool.id}/move",
            json={"location_id": location.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["event_type"] == "move_location"
        assert data["to_location_id"] == location.id

        await db_session.refresh(spool)
        assert spool.location_id == location.id

    @pytest.mark.asyncio
    async def test_list_spool_events(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id, empty_spool_weight_g=200.0)

        await client.post(
            f"/api/v1/spools/{spool.id}/measurements",
            json={"measured_weight_g": 500.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        response = await client.get(f"/api/v1/spools/{spool.id}/events?page=1&page_size=10")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "page" in data
        assert "total" in data
        assert data["total"] >= 1
        assert all(item["spool_id"] == spool.id for item in data["items"])


class TestDeviceMeasurement:
    @pytest.mark.asyncio
    async def test_device_measurement_by_rfid(self, auth_client, db_session):
        client, csrf_token = auth_client

        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(
            db_session,
            filament.id,
            status.id,
            rfid_uid="rfid-123",
            empty_spool_weight_g=200.0,
        )

        response = await client.post(
            "/api/v1/spool-measurements",
            json={"rfid_uid": "rfid-123", "measured_weight_g": 600.0},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["event_type"] == "measurement"
        assert data["source"] == "device"

        await db_session.refresh(spool)
        assert spool.remaining_weight_g == 400.0


class TestDriverManagedLocations:
    """AMS/slot locations belong to a printer driver plugin.

    Plugins mark them via custom_fields ({"managed_by": "<key>_plugin"}); the
    marker is read in exactly one place, Location.is_driver_managed.
    """

    @pytest.mark.parametrize(
        "custom_fields,expected",
        [
            (None, False),
            ({}, False),
            ({"managed_by": None}, False),
            ({"managed_by": "manual"}, False),
            ({"managed_by": "bambuddy"}, False),
            ({"managed_by": "bambuddy_plugin"}, True),
            ({"managed_by": "moonraker_plugin"}, True),
        ],
    )
    def test_is_driver_managed_marker(self, custom_fields, expected):
        assert (
            Location(name="AMS 1", custom_fields=custom_fields).is_driver_managed
            is expected
        )

    @pytest.mark.asyncio
    async def test_create_spool_rejects_driver_managed_location(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        location = await _create_driver_managed_location(db_session)

        response = await client.post(
            "/api/v1/spools",
            json={"filament_id": filament.id, "location_id": location.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail["code"] == "driver_managed_location"
        assert detail["location_id"] == location.id

    @pytest.mark.asyncio
    async def test_bulk_create_spools_rejects_driver_managed_location(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        location = await _create_driver_managed_location(db_session)

        response = await client.post(
            "/api/v1/spools/bulk",
            json={
                "filament_id": filament.id,
                "quantity": 3,
                "location_id": location.id,
            },
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "driver_managed_location"

        remaining = await db_session.execute(select(Spool))
        assert remaining.scalars().all() == []

    @pytest.mark.asyncio
    async def test_create_spool_accepts_regular_location(self, auth_client, db_session):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        location = await _create_location(db_session, name="Shelf A")

        response = await client.post(
            "/api/v1/spools",
            json={"filament_id": filament.id, "location_id": location.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201
        assert response.json()["location_id"] == location.id

    @pytest.mark.asyncio
    async def test_update_spool_may_claim_driver_managed_location(
        self, auth_client, db_session
    ):
        """The update path stays open — drivers assign and release slots there."""
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)
        location = await _create_driver_managed_location(db_session)

        response = await client.patch(
            f"/api/v1/spools/{spool.id}",
            json={"location_id": location.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        assert response.json()["location_id"] == location.id

    @pytest.mark.asyncio
    async def test_move_rejects_driver_managed_location(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)
        location = await _create_driver_managed_location(db_session)

        response = await client.post(
            f"/api/v1/spools/{spool.id}/move",
            json={"location_id": location.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail["code"] == "driver_managed_location"
        assert detail["location_id"] == location.id

    @pytest.mark.asyncio
    async def test_move_to_regular_location_allowed(self, auth_client, db_session):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        spool = await _create_spool(db_session, filament.id, status.id)
        location = await _create_location(db_session, name="Shelf B")

        response = await client.post(
            f"/api/v1/spools/{spool.id}/move",
            json={"location_id": location.id},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code in (200, 201)

    @pytest.mark.asyncio
    async def test_move_out_of_driver_managed_location_allowed(
        self, auth_client, db_session
    ):
        client, csrf_token = auth_client
        manufacturer = await _create_manufacturer(db_session)
        filament = await _create_filament(db_session, manufacturer.id)
        status = await _get_status(db_session, "new")
        slot = await _create_driver_managed_location(db_session)
        spool = await _create_spool(
            db_session, filament.id, status.id, location_id=slot.id
        )
        shelf = await _create_location(db_session, name="Shelf C")

        response = await client.post(
            f"/api/v1/spools/{spool.id}/move",
            json={"location_id": shelf.id},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code in (200, 201)

        response = await client.post(
            f"/api/v1/spools/{spool.id}/move",
            json={"location_id": None},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code in (200, 201)
