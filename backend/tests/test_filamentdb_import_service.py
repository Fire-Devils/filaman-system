import copy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.cache import response_cache
from app.models.filament import Color, Filament, FilamentColor, Manufacturer
from app.services.filamentdb_import_service import (
    SYNC_CACHE_KEY,
    FilamentDBImportService,
    ImportResult,
    SyncSnapshot,
    _material_type_from_fdb,
    find_local_manufacturer,
)
from sqlalchemy import delete, select

# ------------------------------------------------------------------ #
#  Fixtures
# ------------------------------------------------------------------ #


def _make_sync_payload() -> dict:
    """Minimal valid sync payload from FilamentDB."""
    return {
        "synced_at": "2026-01-01T00:00:00Z",
        "manufacturers": [],
        "filaments": [],
        "materials": [],
        "spool_profiles": [],
        "colors": [],
    }


def _mock_httpx_response(payload: dict):
    """Create a mock httpx response that returns *payload* as JSON."""
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.return_value = payload
    return resp


@pytest.fixture(autouse=True)
def _clear_cache():
    """Ensure the global response_cache is clean before and after each test."""
    response_cache.clear()
    yield
    response_cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['filament', 'both', 'spool'])
async def test_import_retains_filament_spool_image_for_every_packaging_target(db_session, target):
    manufacturer = Manufacturer(name='Photo Brand')
    db_session.add(manufacturer)
    await db_session.flush()
    service = FilamentDBImportService(db_session)
    record = {'id': 71, 'manufacturer_id': 5, 'material_id': 6, 'designation': 'PLA', 'spool_profile_id': 735}
    await service._import_filaments([record], {6: 'PLA'}, {5: manufacturer.id}, {}, {735: {'id': 735, 'image_file': '735.png', 'empty_weight_g': 170}}, target, ImportResult())
    filament = await db_session.scalar(select(Filament))
    assert filament.filamentdb_spool_image_file == '735.png'
    await service._import_filaments([record], {6: 'PLA'}, {5: manufacturer.id}, {}, {735: {'id': 735, 'image_file': None}}, target, ImportResult(), update_filament_ids=[71])
    await db_session.refresh(filament)
    assert filament.filamentdb_spool_image_file is None


# ------------------------------------------------------------------ #
#  Snapshot caching tests
# ------------------------------------------------------------------ #


@pytest.mark.asyncio
async def test_fetch_sync_data_caches_snapshot(db_session):
    """After one fetch the snapshot should be cached; a second call with the
    same snapshot_id must NOT trigger another HTTP request."""
    service = FilamentDBImportService(db_session)
    payload = _make_sync_payload()

    mock_resp = _mock_httpx_response(payload)
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "app.services.filamentdb_import_service.httpx.AsyncClient",
        return_value=mock_client,
    ):
        # First call — should hit the network
        snap1 = await service._fetch_sync_data()
        assert snap1.snapshot_id
        assert mock_client.get.call_count == 1

        # Second call with same snapshot_id — should use cache
        snap2 = await service._fetch_sync_data(snapshot_id=snap1.snapshot_id)
        assert snap2.snapshot_id == snap1.snapshot_id
        assert mock_client.get.call_count == 1  # No additional HTTP call


@pytest.mark.asyncio
async def test_fetch_sync_data_force_refresh_bypasses_cache(db_session):
    """force_refresh=True must always fetch fresh data from the API,
    even if a cached snapshot exists."""
    service = FilamentDBImportService(db_session)
    payload = _make_sync_payload()

    mock_resp = _mock_httpx_response(payload)
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "app.services.filamentdb_import_service.httpx.AsyncClient",
        return_value=mock_client,
    ):
        snap1 = await service._fetch_sync_data()
        assert mock_client.get.call_count == 1

        # force_refresh — should hit the network again
        snap2 = await service._fetch_sync_data(force_refresh=True)
        assert mock_client.get.call_count == 2
        # New snapshot gets a different ID
        assert snap2.snapshot_id != snap1.snapshot_id


@pytest.mark.asyncio
async def test_fetch_sync_data_cache_miss_on_unknown_snapshot_id(db_session):
    """Requesting a snapshot_id that is not in the cache must fetch fresh data."""
    service = FilamentDBImportService(db_session)
    payload = _make_sync_payload()

    mock_resp = _mock_httpx_response(payload)
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "app.services.filamentdb_import_service.httpx.AsyncClient",
        return_value=mock_client,
    ):
        snap1 = await service._fetch_sync_data()
        assert mock_client.get.call_count == 1

        # Request with a wrong snapshot_id
        snap2 = await service._fetch_sync_data(snapshot_id="nonexistent-id")
        assert mock_client.get.call_count == 2
        assert snap2.snapshot_id != snap1.snapshot_id


@pytest.mark.asyncio
async def test_fetch_sync_data_no_snapshot_id_returns_cached(db_session):
    """Calling without snapshot_id should return the cached snapshot
    (if one exists) — no network hit."""
    service = FilamentDBImportService(db_session)
    payload = _make_sync_payload()

    mock_resp = _mock_httpx_response(payload)
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "app.services.filamentdb_import_service.httpx.AsyncClient",
        return_value=mock_client,
    ):
        snap1 = await service._fetch_sync_data()
        assert mock_client.get.call_count == 1

        # No snapshot_id given — should still return cached
        snap2 = await service._fetch_sync_data()
        assert snap2.snapshot_id == snap1.snapshot_id
        assert mock_client.get.call_count == 1


@pytest.mark.asyncio
async def test_catalog_consumers_copy_only_returned_rows_and_isolate_nested_data(
    db_session, monkeypatch
):
    payload = _make_sync_payload()
    payload["manufacturers"] = [{"id": 1, "name": "Brand", "metadata": {"tags": []}}]
    payload["materials"] = [{"id": 2, "key": "PLA", "metadata": {"tags": []}}]
    payload["spool_profiles"] = [{"id": 3, "metadata": {"tags": []}}]
    payload["filaments"] = [
        {
            "id": index,
            "manufacturer_id": 1 if index == 1 else 99,
            "designation": f"PLA {index}",
            "material_id": 2,
            "ams_compatible": ["ams"],
            "colors": [{"hex_code": "#ff0000", "color_name": "Red"}],
            "spool_profile": {"id": 3, "metadata": {"tags": []}},
        }
        for index in range(1, 101)
    ]
    manufacturer = Manufacturer(name="Brand")
    db_session.add(manufacturer)
    await db_session.flush()
    db_session.add(
        Filament(
            manufacturer_id=manufacturer.id,
            designation="PLA 1",
            material_type="PLA",
            diameter_mm=1.75,
            custom_fields={"filamentdb_id": 1},
        )
    )
    await db_session.flush()
    original = copy.deepcopy(payload)
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "catalog", "data": payload})
    copied = []
    copied_filaments = []
    filament_objects = {id(row) for row in payload["filaments"]}
    deepcopy = copy.deepcopy

    def count_filaments(value):
        if id(value) in filament_objects:
            copied_filaments.append(value)
        elif isinstance(value, dict):
            for child in value.values():
                count_filaments(child)
        elif isinstance(value, list):
            for child in value:
                count_filaments(child)

    def record_copy(value):
        copied.append(value)
        count_filaments(value)
        return deepcopy(value)

    monkeypatch.setattr(
        "app.services.filamentdb_import_service.copy.deepcopy", record_copy
    )
    service = FilamentDBImportService(db_session)
    manufacturers = await service.preview_manufacturers(snapshot_id="catalog")
    selected = await service.fetch_filaments([1], snapshot_id="catalog")
    diff = await service.diff_filaments([1], snapshot_id="catalog")
    compatibility = next(
        change
        for change in diff.results[0]["changes"]
        if change["field"] == "ams_compatibility"
    )
    compatibility["new"].append("changed")
    assert manufacturers.total_filaments == 100
    assert manufacturers.manufacturers[0]["_filament_count"] == 1
    assert len(selected.filaments) == 1
    assert selected.filaments[0]["_material_key"] == "PLA"
    assert not any(
        value is payload or value is payload["filaments"] for value in copied
    )
    assert len(copied_filaments) == 1
    assert copied_filaments[0] is payload["filaments"][0]
    assert payload == original

    manufacturers.manufacturers[0]["metadata"]["tags"].append("changed")
    manufacturers.materials[0]["metadata"]["tags"].append("changed")
    selected.filaments[0]["colors"][0]["color_name"] = "changed"
    selected.filaments[0]["spool_profile"]["metadata"]["tags"].append("changed")
    preview = await service.preview(snapshot_id="catalog")
    assert preview.manufacturers[0]["metadata"]["tags"] == []
    assert preview.filaments[0]["colors"][0]["color_name"] == "Red"
    preview.manufacturers[0]["metadata"]["tags"].append("changed")
    preview.materials[0]["metadata"]["tags"].append("changed")
    preview.filaments[0]["colors"][0]["color_name"] = "changed"
    preview.spool_profiles[0]["metadata"]["tags"].append("changed")
    assert payload == original
    again = await service.fetch_filaments([1], snapshot_id="catalog")
    assert again.filaments[0]["colors"][0]["color_name"] == "Red"


# ------------------------------------------------------------------ #
#  Regression: stale filament_colors rows
# ------------------------------------------------------------------ #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("currency", "expected"),
    [("usd", "USD"), (" eUr ", "EUR"), ("EURO", None), (123, None)],
    ids=["lowercase", "whitespace", "invalid-code", "invalid-type"],
)
async def test_catalog_currency_import_and_update_remain_readable(
    db_session, auth_client, currency, expected
):
    client, _ = auth_client
    manufacturer = Manufacturer(name="Currency Manufacturer")
    db_session.add(manufacturer)
    await db_session.flush()
    service = FilamentDBImportService(db_session)
    record = {"id": 71, "manufacturer_id": 5, "material_id": 6,
              "designation": "Currency PLA", "currency": currency, "price": 20}
    args = ([record], {6: "PLA"}, {5: manufacturer.id}, {}, {}, "filament")
    await service._import_filaments(*args, ImportResult())
    await db_session.commit()
    filament = await db_session.scalar(select(Filament))
    response = await client.get(f"/api/v1/filaments/{filament.id}")
    assert response.status_code == 200
    assert response.json()["price_currency"] == expected
    if expected is None:
        assert response.json()["custom_fields"]["currency"] == currency
    filament.price_currency = "GBP"
    await db_session.commit()
    await service._import_filaments(*args, ImportResult(), update_filament_ids=[71])
    await db_session.commit()
    response = await client.get(f"/api/v1/filaments/{filament.id}")
    assert response.status_code == 200
    assert response.json()["price_currency"] == (expected or "GBP")
    if expected is None:
        assert response.json()["custom_fields"]["currency"] == currency
    else:
        assert "currency" not in response.json()["custom_fields"]


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["USD", "EURO"], ids=["native", "unsupported"])
async def test_catalog_update_preserves_unrelated_custom_fields(db_session, currency):
    manufacturer = Manufacturer(name="Custom field owner")
    db_session.add(manufacturer)
    await db_session.flush()
    custom = {
        "filamentdb_id": 71, "currency": False, "datasheet_url": "Internal note",
        "temp_nozzle_min": "Lab minimum", "temp_nozzle_max": "Lab maximum",
        "temp_bed": False, "fan_speed_min": False, "fan_speed_max": True,
    }
    definitions = {
        "currency": {"label": "Payment verified", "field_type": "checkbox"},
        "datasheet_url": {"label": "Internal reference", "field_type": "text"},
        "temp_nozzle_min": {"label": "Lab note", "field_type": "text"},
        "fan_speed_min": {"label": "Fan verified", "field_type": "checkbox"},
    }
    native = currency == "USD"
    filament = Filament(
        manufacturer_id=manufacturer.id, designation="Custom PLA", material_type="PLA",
        diameter_mm=1.75, price_currency="GBP", custom_fields=custom, custom_field_definitions=definitions,
    )
    db_session.add(filament)
    await db_session.commit()
    await FilamentDBImportService(db_session)._import_filaments(
        [{"id": 71, "manufacturer_id": 5, "material_id": 6,
          "designation": "Custom PLA", "currency": currency, "price": 20,
          "datasheet_url": "https://example.test/catalog.pdf",
          "temp_nozzle_min": 190 if native else "Unavailable", "temp_nozzle_max": 220,
          "temp_bed": 60 if native else "Unavailable",
          "fan_speed_min": 20 if native else False, "fan_speed_max": 80}],
        {6: "PLA"}, {5: manufacturer.id}, {}, {}, "filament", ImportResult(),
        update_filament_ids=[71],
    )
    await db_session.commit()
    await db_session.refresh(filament)
    assert filament.price_currency == ("USD" if currency == "USD" else "GBP")
    assert filament.datasheet_url == "https://example.test/catalog.pdf"
    assert filament.extruder_temp_range_c == ({"min": 190, "max": 220} if native else None)
    assert filament.bed_temp_range_c == ({"min": 60, "max": 60} if native else None)
    assert filament.cooling_fan_range_percent == ({"min": 20, "max": 80} if native else None)
    assert filament.custom_fields == custom
    assert filament.custom_field_definitions == definitions


@pytest.mark.asyncio
async def test_import_and_update_use_standard_temperature_ranges(db_session):
    manufacturer = Manufacturer(name="Temperature Manufacturer")
    db_session.add(manufacturer)
    await db_session.flush()
    service = FilamentDBImportService(db_session)
    base = {
        "id": 71,
        "manufacturer_id": 5,
        "material_id": 6,
        "designation": "Temperature PLA",
        "temp_nozzle_min": 190,
        "temp_nozzle_max": 230,
        "temp_bed": 60,
        "sku": "PLA-42",
        "datasheet_url": "https://example.com/pla.pdf",
        "discontinued": True,
        "dry_temp": 55,
        "dry_time_hours": 6,
        "softening_temp": 65,
        "fan_speed_min": 40,
        "fan_speed_max": 80,
        "chamber_temp": 35,
        "max_volumetric_speed": 18,
        "flow_ratio": 0.97,
        "k_value": 0.025,
        "ams_compatible": "ams,ams-2-pro",
        "build_plates": "pei,textured-pei",
        "currency": "EUR",
        "price": 20,
        "shop_url": "https://example.com/pla",
    }

    await service._import_filaments(
        [base],
        {6: "PLA"},
        {5: manufacturer.id},
        {},
        {},
        "filament",
        ImportResult(),
    )
    filament = await db_session.scalar(select(Filament))
    assert filament is not None
    assert filament.extruder_temp_range_c == {"min": 190, "max": 230}
    assert filament.bed_temp_range_c == {"min": 60, "max": 60}
    assert filament.manufacturer_sku == "PLA-42"
    assert filament.datasheet_url == "https://example.com/pla.pdf"
    assert filament.is_discontinued is True
    assert filament.drying_temp_c == 55
    assert filament.drying_time_hours == 6
    assert filament.softening_temp_c == 65
    assert filament.cooling_fan_range_percent == {"min": 40, "max": 80}
    assert filament.chamber_temp_c == 35
    assert filament.max_volumetric_speed_mm3_s == 18
    assert filament.flow_ratio == 0.97
    assert filament.pressure_advance_k == 0.025
    assert filament.ams_compatibility == ["ams", "ams-2-pro"]
    assert filament.build_plate_compatibility == ["pei", "textured-pei"]
    assert filament.price_currency == "EUR"
    assert filament.shop_url == "https://example.com/pla"
    for key in (
        "sku",
        "dry_temp",
        "dry_time_hours",
        "softening_temp",
        "fan_speed_min",
        "fan_speed_max",
        "chamber_temp",
        "max_volumetric_speed",
        "flow_ratio",
        "k_value",
    ):
        assert key not in filament.custom_fields
    assert "temp_nozzle_min" not in filament.custom_fields
    assert "temp_nozzle_max" not in filament.custom_fields
    assert "temp_bed" not in filament.custom_fields

    filament.custom_fields = {
        **filament.custom_fields,
        "temp_nozzle_min": 190,
        "temp_nozzle_max": 230,
        "temp_bed": 60,
    }
    await db_session.commit()

    await service._import_filaments(
        [
            {
                **base,
                "temp_nozzle_min": 200,
                "temp_nozzle_max": 240,
                "temp_bed": 70,
                "shop_url": "https://example.com/pla-v2",
            }
        ],
        {6: "PLA"},
        {5: manufacturer.id},
        {},
        {},
        "filament",
        ImportResult(),
        update_filament_ids=[71],
    )
    await db_session.refresh(filament)
    assert filament.extruder_temp_range_c == {"min": 200, "max": 240}
    assert filament.bed_temp_range_c == {"min": 70, "max": 70}
    assert filament.shop_url == "https://example.com/pla-v2"
    # Reintroduced record extras are not proof of catalog ownership.
    assert filament.custom_fields == {
        "filamentdb_id": 71, "temp_nozzle_min": 190, "temp_nozzle_max": 230, "temp_bed": 60,
    }


@pytest.mark.asyncio
async def test_diff_offers_standard_field_backfill_for_linked_filament(db_session):
    manufacturer = Manufacturer(name="Temperature Manufacturer")
    db_session.add(manufacturer)
    await db_session.flush()
    db_session.add(
        Filament(
            manufacturer_id=manufacturer.id,
            designation="Temperature PLA",
            material_type="PLA",
            diameter_mm=1.75,
            color_mode="single",
            custom_fields={"filamentdb_id": 71},
        )
    )
    await db_session.flush()

    service = FilamentDBImportService(db_session)
    service._fetch_sync_data = AsyncMock(
        return_value=SyncSnapshot(
            snapshot_id="temperatures",
            synced_at=None,
            data={
                "manufacturers": [{"id": 5, "name": manufacturer.name}],
                "materials": [{"id": 6, "key": "PLA"}],
                "spool_profiles": [{"id": 735, "image_file": "735.png"}],
                "filaments": [
                    {
                        "id": 71,
                        "manufacturer_id": 5,
                        "material_id": 6,
                        "designation": "Temperature PLA",
                        "diameter_mm": 1.75,
                        "color_mode": "single",
                        "temp_nozzle_min": 190,
                        "temp_nozzle_max": 230,
                        "temp_bed": 60,
                        "sku": "TEMP-PLA",
                        "spool_profile_id": 735,
                        "dry_temp": 55,
                        "fan_speed_min": 40,
                        "fan_speed_max": 80,
                        "ams_compatible": ["ams"],
                        "shop_url": "https://example.com/temperature-pla",
                    }
                ],
            },
        )
    )

    [result] = (await service.diff_filaments([71])).results
    assert {change["field"] for change in result["changes"]} == {
        "extruder_temp_range_c",
        "bed_temp_range_c",
        "manufacturer_sku",
        "drying_temp_c",
        "cooling_fan_range_percent",
        "ams_compatibility",
        "shop_url",
        "filamentdb_spool_image_file",
        "filamentdb_spool_profile_id",
    }


@pytest.mark.asyncio
async def test_create_filament_colors_replaces_stale_rows_for_reused_filament_ids(
    db_session,
):
    """Regression: stale filament_colors rows from a deleted filament must not
    collide with new color assignments when SQLite reuses the same filament ID."""
    manufacturer = Manufacturer(name="Test Manufacturer")
    old_color = Color(name="Legacy Red", hex_code="#ff0000")
    new_color = Color(name="Silk Blue", hex_code="#0000ff")
    db_session.add_all([manufacturer, old_color, new_color])
    await db_session.flush()

    original_filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="Original",
        material_type="pla",
        diameter_mm=1.75,
        color_mode="single",
    )
    db_session.add(original_filament)
    await db_session.flush()

    reused_filament_id = original_filament.id
    db_session.add(
        FilamentColor(
            filament_id=reused_filament_id,
            color_id=old_color.id,
            position=1,
            display_name_override="Legacy Red",
        )
    )
    await db_session.commit()

    # Delete the filament but leave the filament_colors row behind
    # (simulates missing CASCADE enforcement in older SQLite DBs)
    await db_session.execute(delete(Filament).where(Filament.id == reused_filament_id))
    await db_session.commit()

    # Create a replacement filament that reuses the same ID
    replacement_filament = Filament(
        id=reused_filament_id,
        manufacturer_id=manufacturer.id,
        designation="Replacement",
        material_type="pla",
        diameter_mm=1.75,
        color_mode="multi",
    )
    db_session.add(replacement_filament)
    await db_session.flush()

    # This must NOT raise IntegrityError even though stale rows exist
    service = FilamentDBImportService(db_session)
    await service._create_filament_colors(
        replacement_filament.id,
        {
            "colors": [
                {
                    "hex_code": "#0000ff",
                    "position": 1,
                    "color_name": "Silk Blue",
                }
            ]
        },
        {("#0000FF", "silk blue"): new_color.id},
    )
    await db_session.commit()

    result = await db_session.execute(
        select(FilamentColor)
        .where(FilamentColor.filament_id == replacement_filament.id)
        .order_by(FilamentColor.position)
    )
    colors = result.scalars().all()

    assert len(colors) == 1
    assert colors[0].color_id == new_color.id
    assert colors[0].position == 1
    assert colors[0].display_name_override == "Silk Blue"


@pytest.mark.parametrize(
    ("material", "expected"),
    [
        ({"id": 31, "key": "pla-plus", "name": "PLA+/Pro"}, "PLA+/Pro"),
        ({"id": 1, "key": "pla", "name": "PLA"}, "PLA"),
        ({"id": 2, "key": "petg"}, "PETG"),
        ({"id": 3}, "PLA"),
    ],
)
def test_material_type_prefers_display_name_over_key(material, expected):
    assert _material_type_from_fdb(material) == expected


async def _legacy_material_catalog(db_session, *, catalog_id=71, material="PLA-PLUS", designation="Legacy PLA"):
    from app.models.spool import Spool, SpoolStatus

    manufacturer = Manufacturer(name="Catalog Match Fixture")
    db_session.add(manufacturer)
    await db_session.flush()
    custom = {"notes": "keep"}
    if catalog_id is not None:
        custom["filamentdb_id"] = catalog_id
    filament = Filament(
        manufacturer_id=manufacturer.id, designation=designation,
        material_type=material, diameter_mm=1.75,
        raw_material_weight_g=1000, color_mode="single", custom_fields=custom,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "new"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    await db_session.commit()
    payload = _make_sync_payload()
    payload.update(
        manufacturers=[{"id": 5, "name": manufacturer.name}],
        materials=[{"id": 6, "key": "pla-plus", "name": "PLA+/Pro"}],
        filaments=[{"id": 71, "manufacturer_id": 5, "material_id": 6,
                    "designation": "Legacy PLA", "diameter_mm": 1.75,
                    "nominal_weight_g": 1000, "color_mode": "single"}],
    )
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "material-match", "data": payload})
    return FilamentDBImportService(db_session), filament, spool, payload


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_id,material", [
    (71, "PLA-PLUS"), ("71", "PLA-PLUS"), (None, "PLA-PLUS"), (None, "PLA+/Pro"),
])
@pytest.mark.parametrize("update", [False, True])
async def test_material_name_change_matches_existing_records_through_import(
    db_session, catalog_id, material, update,
):
    service, filament, spool, _ = await _legacy_material_catalog(
        db_session, catalog_id=catalog_id, material=material,
    )
    original_id = filament.id
    preview = await service.preview(snapshot_id="material-match")
    assert preview.filaments[0]["_exists"] is True
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert selected.filaments[0]["_exists"] is True
    diff = await service.diff_filaments([71], snapshot_id="material-match")
    expected = [] if material == "PLA+/Pro" else [
        {"field": "material_type", "old": "PLA-PLUS", "new": "PLA+/Pro"},
    ]
    assert diff.results[0]["changes"] == expected
    assert filament.material_type == material
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71] if update else [],
        snapshot_id="material-match",
    )
    assert result.filaments_created == 0
    assert result.filaments_updated == int(update)
    assert result.filaments_skipped == int(not update)
    assert list(await db_session.scalars(select(Filament.id))) == [original_id]
    await db_session.refresh(filament)
    await db_session.refresh(spool)
    assert spool.filament_id == original_id
    assert filament.material_type == ("PLA+/Pro" if update else material)
    assert filament.custom_fields["notes"] == "keep"
    if update:
        assert filament.custom_fields["filamentdb_id"] == 71


@pytest.mark.asyncio
async def test_saved_catalog_id_wins_over_renamed_fields_and_unlinked_lookalike(db_session):
    service, filament, spool, _ = await _legacy_material_catalog(
        db_session, material="My material", designation="My renamed product",
    )
    lookalike = Filament(
        manufacturer_id=filament.manufacturer_id, designation="Legacy PLA",
        material_type="PLA+/Pro", diameter_mm=1.75,
    )
    db_session.add(lookalike)
    await db_session.commit()
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71], snapshot_id="material-match",
    )
    assert result.filaments_created == 0
    assert result.filaments_updated == 1
    await db_session.refresh(filament)
    await db_session.refresh(lookalike)
    assert filament.designation == "Legacy PLA"
    assert filament.material_type == "PLA+/Pro"
    assert filament.custom_fields["notes"] == "keep"
    assert lookalike.raw_material_weight_g is None
    assert spool.filament_id == filament.id


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_id", [71, "71"])
async def test_comparison_and_update_use_the_same_manufacturer_for_all_fields(db_session, catalog_id):
    service, target, spool, payload = await _legacy_material_catalog(db_session, catalog_id=None)
    changes = {
        "material_type": ("PLA-PLUS", "PLA+/Pro"),
        "designation": ("Legacy PLA", "Legacy PLA Pro"),
        "material_subgroup": ("Basic", "Plus"),
        "diameter_mm": (2.85, 1.75),
        "manufacturer_color_name": ("Old red", "New red"),
        "raw_material_weight_g": (750, 1000),
        "price": (20, 30),
        "density_g_cm3": (1.24, 1.3),
        "color_mode": ("single", "multi"),
        "default_spool_weight_g": (210, 220),
        "spool_outer_diameter_mm": (197, 200),
        "spool_width_mm": (65, 70),
        "spool_material": ("cardboard", "plastic"),
        "filamentdb_spool_profile_id": (None, 9),
    }
    for field, (old, _) in changes.items():
        setattr(target, field, old)
    other_manufacturer = Manufacturer(name="Customized manufacturer")
    db_session.add(other_manufacturer)
    await db_session.flush()
    other = Filament(
        manufacturer_id=other_manufacturer.id, designation="Unrelated product",
        material_type="ABS", diameter_mm=3, price=10,
        custom_fields={"filamentdb_id": catalog_id, "notes": "other"},
    )
    db_session.add(other)
    await db_session.commit()
    payload["filaments"][0].update({
        "designation": "Legacy PLA Pro", "material_subtype": "Plus",
        "color_name": "New red", "price": 30, "density_g_cm3": 1.3,
        "color_mode": "multi", "spool_profile_id": 9,
    })
    payload["spool_profiles"] = [{
        "id": 9, "empty_weight_g": 220, "outer_diameter_mm": 200,
        "width_mm": 70, "spool_material": "plastic",
    }]
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert selected.filaments[0]["_matched_name"] == "Legacy PLA"
    diff = await service.diff_filaments([71], snapshot_id="material-match")
    assert {c["field"]: (c["old"], c["new"]) for c in diff.results[0]["changes"]} == changes
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71], snapshot_id="material-match",
    )
    assert result.filaments_updated == 1
    assert result.filaments_created == 0
    await db_session.refresh(target)
    await db_session.refresh(other)
    await db_session.refresh(spool)
    for field, (_, new) in changes.items():
        assert getattr(target, field) == new
    assert (other.designation, other.material_type, other.diameter_mm, other.price) == (
        "Unrelated product", "ABS", 3, 10,
    )
    assert other.custom_fields == {"filamentdb_id": catalog_id, "notes": "other"}
    assert spool.filament_id == target.id


@pytest.mark.asyncio
@pytest.mark.parametrize("update", [False, True])
async def test_existing_catalog_link_persists_approved_metadata_updates(db_session, update):
    service, filament, _, payload = await _legacy_material_catalog(
        db_session, catalog_id="71", material="PLA+/Pro",
    )
    original = {"filamentdb_id": "71", "notes": "keep", "sku": "OLD", "temp_bed": 50}
    filament.custom_fields = original.copy()
    await db_session.commit()
    metadata = {
        "sku": "NEW", "temp_nozzle_min": 205, "temp_nozzle_max": 225,
        "temp_bed": 60, "fan_speed_min": 0, "fan_speed_max": 100,
        "chamber_temp": 35, "max_volumetric_speed": 20, "flow_ratio": 0.98,
        "k_value": 0.025, "dry_temp": 55, "dry_time_hours": 6, "softening_temp": 65,
    }
    payload["filaments"][0].update(metadata)
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71] if update else [],
        snapshot_id="material-match",
    )
    assert result.filaments_updated == int(update)
    await db_session.refresh(filament)
    # Native catalog values and the normalized link must survive the colors flush.
    assert filament.custom_fields == (original | {"filamentdb_id": 71} if update else original)
    expected_native = {
        "manufacturer_sku": "NEW",
        "extruder_temp_range_c": {"min": 205, "max": 225},
        "bed_temp_range_c": {"min": 60, "max": 60},
        "cooling_fan_range_percent": {"min": 0, "max": 100},
        "chamber_temp_c": 35,
        "max_volumetric_speed_mm3_s": 20,
        "flow_ratio": 0.98,
        "pressure_advance_k": 0.025,
        "drying_temp_c": 55,
        "drying_time_hours": 6,
        "softening_temp_c": 65,
    }
    for field, value in expected_native.items():
        assert getattr(filament, field) == (value if update else None)


@pytest.mark.asyncio
async def test_unlinked_different_material_is_not_merged(db_session):
    service, filament, _, _ = await _legacy_material_catalog(
        db_session, catalog_id=None, material="ABS",
    )
    preview = await service.preview(snapshot_id="material-match")
    assert preview.filaments[0]["_exists"] is False
    result = await service.execute(filament_ids=[71], snapshot_id="material-match")
    assert result.filaments_created == 1
    assert result.filaments_updated == 0
    await db_session.refresh(filament)
    assert filament.material_type == "ABS"


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_id", [72, "72"])
@pytest.mark.parametrize("designation", ["Legacy PLA", "Legacy-PLA"])
@pytest.mark.parametrize("update", [False, True])
async def test_name_matching_never_relinks_another_catalog_product(
    db_session, catalog_id, designation, update,
):
    service, filament, spool, _ = await _legacy_material_catalog(
        db_session, catalog_id=catalog_id, designation=designation,
    )
    filament.diameter_mm = 2.85
    await db_session.commit()
    preview = await service.preview(snapshot_id="material-match")
    assert preview.filaments[0]["_exists"] is False
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert selected.filaments[0]["_exists"] is False
    diff = await service.diff_filaments([71], snapshot_id="material-match")
    assert diff.results[0]["not_found"] is True

    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71] if update else [],
        snapshot_id="material-match",
    )
    assert result.filaments_created == 1
    assert result.filaments_updated == result.filaments_skipped == 0
    await db_session.refresh(filament)
    await db_session.refresh(spool)
    assert filament.custom_fields == {"filamentdb_id": catalog_id, "notes": "keep"}
    assert (filament.designation, filament.material_type, filament.diameter_mm) == (
        designation, "PLA-PLUS", 2.85,
    )
    assert spool.filament_id == filament.id
    imported = await db_session.scalar(select(Filament).where(Filament.id != filament.id))
    assert imported.custom_fields["filamentdb_id"] == 71
    assert imported.diameter_mm == 1.75


@pytest.mark.asyncio
async def test_legacy_material_matches_when_catalog_material_is_nested_only(db_session):
    service, filament, _, payload = await _legacy_material_catalog(db_session, catalog_id=None)
    payload["filaments"][0]["material"] = payload["materials"].pop()
    payload["filaments"][0].pop("material_id")
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert selected.filaments[0]["_exists"] is True
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71], snapshot_id="material-match",
    )
    assert result.filaments_created == 0
    assert result.filaments_updated == 1
    await db_session.refresh(filament)
    assert filament.material_type == "PLA+/Pro"


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [False, True])
async def test_legacy_material_fuzzy_match_honors_explicit_rejection(db_session, reject):
    service, filament, _, _ = await _legacy_material_catalog(
        db_session, catalog_id=None, designation="Legacy-PLA",
    )
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert selected.filaments[0]["_exists"] is True
    assert selected.filaments[0]["_match_type"] == "fuzzy"
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71],
        skip_fuzzy_ids=[71] if reject else [], snapshot_id="material-match",
    )
    assert result.filaments_created == int(reject)
    assert result.filaments_updated == int(not reject)
    await db_session.refresh(filament)
    assert filament.material_type == ("PLA-PLUS" if reject else "PLA+/Pro")


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_existing_legacy_current_duplicate_pair_is_skipped_safely(db_session, linked):
    service, filament, _, _ = await _legacy_material_catalog(
        db_session, catalog_id=71 if linked else None,
    )
    duplicate = Filament(
        manufacturer_id=filament.manufacturer_id, designation=filament.designation,
        material_type="PLA+/Pro", diameter_mm=1.75,
        custom_fields={"filamentdb_id": 71} if linked else None,
    )
    db_session.add(duplicate)
    await db_session.commit()
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71], snapshot_id="material-match",
    )
    assert result.filaments_created == result.filaments_updated == 0
    assert result.filaments_skipped == 1
    assert len(result.warnings) == 1
    await db_session.refresh(filament)
    await db_session.refresh(duplicate)
    assert (filament.material_type, duplicate.material_type) == ("PLA-PLUS", "PLA+/Pro")


@pytest.mark.asyncio
async def test_fuzzy_update_changes_the_same_record_shown_in_the_diff(db_session):
    service, legacy, _, payload = await _legacy_material_catalog(
        db_session, catalog_id=None, designation="Legacy-PLA",
    )
    legacy.price = 10
    current = Filament(
        manufacturer_id=legacy.manufacturer_id, designation="Legacy_PLA",
        material_type="PLA+/Pro", diameter_mm=1.75, price=20,
    )
    db_session.add(current)
    await db_session.commit()
    payload["filaments"][0]["price"] = 30
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert selected.filaments[0]["_matched_name"] == "Legacy_PLA"
    diff = await service.diff_filaments([71], snapshot_id="material-match")
    assert {"field": "price", "old": 20, "new": 30} in diff.results[0]["changes"]
    result = await service.execute(
        filament_ids=[71], update_filament_ids=[71], snapshot_id="material-match",
    )
    assert result.filaments_updated == 1
    await db_session.refresh(legacy)
    await db_session.refresh(current)
    assert legacy.price == 10
    assert current.price == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("material", ["PLA+/Pro", "PLA-PLUS"])
@pytest.mark.parametrize("approve_first", [False, True])
async def test_batch_updates_never_switch_to_an_unreviewed_fuzzy_match(
    db_session, material, approve_first,
):
    from app.models.spool import Spool

    service, reviewed, spool, payload = await _legacy_material_catalog(
        db_session, catalog_id=None, material=material, designation="Legacy_PLA",
    )
    reviewed.price = 10
    unreviewed = Filament(
        manufacturer_id=reviewed.manufacturer_id, designation="Legacy PLA Pro Blue",
        material_type=material, diameter_mm=1.75, price=20,
    )
    db_session.add(unreviewed)
    await db_session.flush()
    other_spool = Spool(filament_id=unreviewed.id, status_id=spool.status_id)
    db_session.add(other_spool)
    await db_session.commit()
    payload["filaments"][0]["price"] = 30
    payload["filaments"].append({
        **payload["filaments"][0], "id": 72,
        "designation": "Legacy PLA Pro Red", "price": 40,
    })
    selected = await service.fetch_filaments([5], snapshot_id="material-match")
    assert [f["_matched_name"] for f in selected.filaments] == ["Legacy_PLA", "Legacy_PLA"]
    diff = await service.diff_filaments([71, 72], snapshot_id="material-match")
    for row, price in zip(diff.results, [30, 40], strict=True):
        assert {"field": "price", "old": 10, "new": price} in row["changes"]

    result = await service.execute(
        filament_ids=[71, 72], update_filament_ids=[71, 72] if approve_first else [72],
        snapshot_id="material-match",
    )
    assert result.filaments_created == 0
    assert result.filaments_updated == result.filaments_skipped == 1
    assert len(result.warnings) == int(approve_first)
    await db_session.refresh(reviewed)
    await db_session.refresh(unreviewed)
    await db_session.refresh(spool)
    await db_session.refresh(other_spool)
    assert (reviewed.price, reviewed.custom_fields["filamentdb_id"]) == (
        (30, 71) if approve_first else (40, 72)
    )
    assert (unreviewed.designation, unreviewed.price, unreviewed.custom_fields) == (
        "Legacy PLA Pro Blue", 20, None,
    )
    assert (spool.filament_id, other_spool.filament_id) == (reviewed.id, unreviewed.id)


async def test_catalog_update_preserves_migrated_label_definition_and_scalar_target(db_session):
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.services.spoolman_projection import FilamentCompatibilityView

    from tests.test_filament_temperature_migration import (
        legacy_schema,
        load_migration_module,
    )

    metadata, filaments, _, _ = legacy_schema()
    definitions = {
        key: {'label': label, 'field_type': 'number', 'config': {'unit': '°C', 'decimal_places': 1}}
        for key, label in [('dry_temp', 'Drying temperature'), ('temp_bed', 'Bed temperature')]
    }
    with sa.create_engine('sqlite://').begin() as connection:
        metadata.create_all(connection)
        connection.execute(filaments.insert(), {'id': 1, 'custom_fields': {'dry_temp': 55, 'temp_bed': 60}, 'custom_field_definitions': definitions})
        migration = load_migration_module()
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        table = sa.Table('filaments', sa.MetaData(), autoload_with=connection)
        row = dict(connection.execute(sa.select(table)).mappings().one())
    before = copy.deepcopy(row['label_field_aliases'])
    manufacturer = Manufacturer(name='Alias catalog')
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(**row, manufacturer=manufacturer, designation='PLA', material_type='PLA', diameter_mm=1.75)
    db_session.add(filament)
    await db_session.flush()
    await FilamentDBImportService(db_session)._update_existing_filament(filament, {'dry_temp': 65, 'temp_bed': 70}, 'PLA', {}, 'filament', {})
    for key in ('dry_temp', 'temp_bed'):
        assert filament.label_field_aliases[key]['target'] == before[key]['target']
        assert filament.label_field_aliases[key]['definition'] == definitions[key]
    assert filament.label_field_aliases['temp_bed']['target'] == 'bed_temp_range_c.min'
    assert FilamentCompatibilityView(filament).custom_fields['dry_temp'] == 65
    assert FilamentCompatibilityView(filament).custom_fields['temp_bed'] == 70
    filament.bed_temp_range_c = {'min': 75, 'max': 85}
    assert FilamentCompatibilityView(filament).custom_fields['temp_bed'] == 75


async def test_catalog_does_not_claim_source_alias_for_another_native_property(db_session):
    from app.services.spoolman_projection import promotion_alias
    manufacturer = Manufacturer(name='Existing aliases')
    db_session.add(manufacturer)
    await db_session.flush()
    aliases = {'dry_temp': promotion_alias('manufacturer_sku', 'DRY-SKU', 'DRY-SKU')}
    filament = Filament(manufacturer=manufacturer, designation='PLA', material_type='PLA', diameter_mm=1.75,
                        manufacturer_sku='DRY-SKU', label_field_aliases=copy.deepcopy(aliases))
    db_session.add(filament)
    await db_session.flush()
    await FilamentDBImportService(db_session)._update_existing_filament(filament, {'dry_temp': 65}, 'PLA', {}, 'filament', {})
    assert filament.label_field_aliases == aliases
    assert filament.drying_temp_c == 65



async def _linked_fixture(db_session, *, local_color=None):
    manufacturer = Manufacturer(name="Linked Fixture Mfr")
    db_session.add(manufacturer)
    await db_session.flush()
    linked = Filament(
        manufacturer_id=manufacturer.id, designation="Linked PLA", material_type="PLA",
        diameter_mm=1.75, price=10, default_spool_weight_g=100, color_mode="single",
        custom_fields={"filamentdb_id": 71},
    )
    gone = Filament(
        manufacturer_id=manufacturer.id, designation="Gone PLA", material_type="PLA",
        diameter_mm=1.75, color_mode="single", custom_fields={"filamentdb_id": 99},
    )
    free = Filament(
        manufacturer_id=manufacturer.id, designation="Free PETG", material_type="PETG",
        diameter_mm=1.75, color_mode="single",
    )
    db_session.add_all([linked, gone, free])
    await db_session.flush()
    if local_color:
        color = Color(name="Local", hex_code=local_color)
        db_session.add(color)
        await db_session.flush()
        db_session.add(FilamentColor(filament_id=linked.id, color_id=color.id, position=1))
    await db_session.commit()
    payload = _make_sync_payload()
    payload.update(
        manufacturers=[
            {"id": 5, "name": manufacturer.name, "website": "https://mfr.example"},
            {"id": 8, "name": "Other Mfr"},
        ],
        materials=[{"id": 6, "key": "PLA"}],
        spool_profiles=[{"id": 9, "empty_weight_g": 220, "width_mm": 70}],
        filaments=[
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Linked PLA",
             "diameter_mm": 1.75, "price": 25, "color_mode": "single", "spool_profile_id": 9,
             "colors": [{"hex_code": "#FF0000", "color_name": "Red", "position": 1}]},
            {"id": 72, "manufacturer_id": 8, "material_id": 6, "designation": "Unlinked New",
             "diameter_mm": 1.75, "color_mode": "single"},
        ],
    )
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "linked", "data": payload})
    return FilamentDBImportService(db_session), linked, manufacturer


async def _counts(db_session):
    out = []
    for model in (Filament, Manufacturer):
        out.append(len((await db_session.execute(select(model))).scalars().all()))
    return tuple(out)


@pytest.mark.asyncio
async def test_diff_linked_groups_changes_by_manufacturer(db_session):
    service, linked, mfr = await _linked_fixture(db_session)
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert out["linked_count"] == 2
    assert out["unlinked_count"] == 1
    assert out["identical_count"] == 0
    assert [m["fdb_id"] for m in out["missing_in_db"]] == [99]
    [group] = out["manufacturers"]
    assert group["fdb_manufacturer_id"] == 5
    assert {c["field"] for c in group["changes"]} == {
        "url", "empty_spool_weight_g", "spool_width_mm",
    }
    [fil] = group["filaments"]
    assert (fil["fdb_id"], fil["local_id"]) == (71, linked.id)
    assert {"price", "default_spool_weight_g", "spool_width_mm", "colors"} <= {
        c["field"] for c in fil["changes"]
    }
    colors = next(c for c in fil["changes"] if c["field"] == "colors")
    assert (colors["old"], colors["new"]) == ([], [{"hex_code": "#ff0000", "name": "Red"}])


@pytest.mark.asyncio
async def test_update_linked_writes_only_selected_fields(db_session):
    service, linked, mfr = await _linked_fixture(db_session)
    before = await _counts(db_session)
    result = await service.update_linked_filaments(
        [{"fdb_id": 71, "fields": ["price"]}], [], snapshot_id="linked"
    )
    assert result.filaments_updated == 1
    assert result.filaments_created == 0 and result.manufacturers_created == 0
    await db_session.refresh(linked)
    assert linked.price == 25
    assert linked.default_spool_weight_g == 100  # abgewaehlt -> bleibt alt
    assert linked.spool_width_mm is None
    colors = (await db_session.execute(select(FilamentColor))).scalars().all()
    assert colors == []
    await db_session.refresh(mfr)
    assert mfr.url is None
    assert await _counts(db_session) == before


@pytest.mark.asyncio
async def test_update_linked_marks_contributions_in_sync(db_session):
    from app.models import FilamentDBContribution
    from app.services import filamentdb_contribution_service as csvc

    service, linked, mfr = await _linked_fixture(db_session)
    rows = []
    for type_, obj in (("filament", linked), ("manufacturer", mfr)):
        row = FilamentDBContribution(
            entity_type=type_, local_id=obj.id, status="published",
            payload_hash=await csvc.local_fingerprint(db_session, type_, obj.id),
        )
        db_session.add(row)
        rows.append(row)
    await db_session.commit()

    result = await service.update_linked_filaments(
        [{"fdb_id": 71, "fields": ["colors"]}],
        [{"fdb_manufacturer_id": 5, "fields": ["url"]}],
        snapshot_id="linked",
    )
    assert result.filaments_updated == 1 and result.manufacturers_updated == 1
    for row in rows:
        await db_session.refresh(row)
        assert row.payload_hash == await csvc.local_fingerprint(db_session, row.entity_type, row.local_id)
        assert (await csvc.serialize(db_session, row))["changed"] is False


@pytest.mark.asyncio
async def test_update_linked_spool_weight_manufacturer_and_colors(db_session):
    service, linked, mfr = await _linked_fixture(db_session, local_color="#00ff00")
    before = await _counts(db_session)
    result = await service.update_linked_filaments(
        [{"fdb_id": 71, "fields": ["default_spool_weight_g", "colors"]}],
        [{"fdb_manufacturer_id": 5, "fields": ["url", "empty_spool_weight_g"]}],
        snapshot_id="linked",
    )
    assert result.filaments_updated == 1
    assert result.manufacturers_updated == 1
    await db_session.refresh(linked)
    await db_session.refresh(mfr)
    assert linked.default_spool_weight_g == 220
    assert linked.price == 10  # nicht gewaehlt
    assert (mfr.url, mfr.empty_spool_weight_g) == ("https://mfr.example", 220)
    assert mfr.spool_width_mm is None  # nicht gewaehlt
    assert mfr.name == "Linked Fixture Mfr"
    rows = (
        await db_session.execute(
            select(Color.hex_code)
            .join(FilamentColor, FilamentColor.color_id == Color.id)
            .where(FilamentColor.filament_id == linked.id)
        )
    ).scalars().all()
    assert [h.lower() for h in rows] == ["#ff0000"]
    assert await _counts(db_session) == before


@pytest.mark.asyncio
async def test_update_linked_ignores_unlinked_unknown_ids_and_fields(db_session):
    service, linked, mfr = await _linked_fixture(db_session)
    before = await _counts(db_session)
    result = await service.update_linked_filaments(
        [
            {"fdb_id": 72, "fields": ["price"]},
            {"fdb_id": 12345, "fields": ["price"]},
            {"fdb_id": 71, "fields": ["bogus_field", "custom_fields", "id"]},
        ],
        [{"fdb_manufacturer_id": 8, "fields": ["url"]}, {"fdb_manufacturer_id": 5, "fields": ["name"]}],
        snapshot_id="linked",
    )
    assert result.filaments_updated == 0 and result.manufacturers_updated == 0
    assert len(result.warnings) >= 5
    await db_session.refresh(linked)
    await db_session.refresh(mfr)
    assert linked.price == 10 and linked.custom_fields == {"filamentdb_id": 71}
    assert mfr.name == "Linked Fixture Mfr"
    assert await _counts(db_session) == before


@pytest.mark.asyncio
async def test_update_linked_empty_selection_is_noop(db_session):
    service, _, _ = await _linked_fixture(db_session)
    service._linked_detail = AsyncMock()
    result = await service.update_linked_filaments([], [])
    service._linked_detail.assert_not_called()
    assert result.filaments_updated == 0


# ------------------------------------------------------------------ #
#  Hersteller-Logos im Abgleich
# ------------------------------------------------------------------ #

_PNG = b"\x89PNG\r\n\x1a\n" + b"logo-bytes"


class _FakeLogoClient:
    responses: dict = {}

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        status, content = self.responses[url.rsplit("/logos/", 1)[1]]
        return MagicMock(status_code=status, content=content)


async def _logo_fixture(db_session, tmp_path, monkeypatch, responses, *, web=True, label=False):
    monkeypatch.setattr("app.services.filamentdb_import_service.LOGO_DIR", tmp_path)
    monkeypatch.setattr("app.services.filamentdb_import_service.httpx.AsyncClient", _FakeLogoClient)
    _FakeLogoClient.responses = responses
    service, linked, mfr = await _linked_fixture(db_session)
    cached = response_cache.get(SYNC_CACHE_KEY)
    m = cached["data"]["manufacturers"][0]
    m.update(slug="acme", has_web_logo=web, has_label_logo=label)
    response_cache.set(SYNC_CACHE_KEY, cached)
    return service, mfr


def _logo_changes(out):
    return {c["field"]: c for c in out["manufacturers"][0]["changes"] if "logo" in c["field"]}


@pytest.mark.asyncio
async def test_logo_missing_locally_is_a_change_and_update_writes_it(db_session, tmp_path, monkeypatch):
    service, mfr = await _logo_fixture(
        db_session, tmp_path, monkeypatch, {"web/acme.png": (200, _PNG), "label/acme.png": (200, _PNG)}, label=True
    )
    out = await service.diff_linked_filaments(snapshot_id="linked")
    ch = _logo_changes(out)
    assert set(ch) == {"logo", "label_logo"}
    assert ch["logo"]["old"] is None and len(ch["logo"]["new"]) == 12
    assert "_logo_cache" not in out
    result = await service.update_linked_filaments(
        [], [{"fdb_manufacturer_id": 5, "fields": ["logo"]}], snapshot_id="linked"
    )
    assert result.logos_downloaded == 1
    await db_session.refresh(mfr)
    assert mfr.logo_file == f"{mfr.id}.png"
    assert (tmp_path / f"{mfr.id}.png").read_bytes() == _PNG
    assert not (tmp_path / f"{mfr.id}_label.png").exists()  # abgewaehlt
    assert mfr.label_logo_file is None


@pytest.mark.asyncio
async def test_same_logo_is_no_change_and_different_logo_is_change(db_session, tmp_path, monkeypatch):
    service, mfr = await _logo_fixture(db_session, tmp_path, monkeypatch, {"web/acme.png": (200, _PNG)})
    (tmp_path / f"{mfr.id}.png").write_bytes(_PNG)
    mfr.logo_file = f"{mfr.id}.png"
    await db_session.commit()
    assert _logo_changes(await service.diff_linked_filaments(snapshot_id="linked")) == {}
    (tmp_path / f"{mfr.id}.png").write_bytes(_PNG + b"old")
    ch = _logo_changes(await service.diff_linked_filaments(snapshot_id="linked"))
    assert ch["logo"]["old"] == "vorhanden"
    await service.update_linked_filaments([], [{"fdb_manufacturer_id": 5, "fields": ["logo"]}], snapshot_id="linked")
    assert (tmp_path / f"{mfr.id}.png").read_bytes() == _PNG


@pytest.mark.asyncio
async def test_invalid_logo_is_discarded_with_warning(db_session, tmp_path, monkeypatch):
    for content in (b"<html>not png</html>", _PNG + b"x" * (2 * 1024 * 1024)):
        service, _mfr = await _logo_fixture(db_session, tmp_path, monkeypatch, {"web/acme.png": (200, content)})
        out = await service.diff_linked_filaments(snapshot_id="linked")
        assert _logo_changes(out) == {}
        assert any("verworfen" in w for w in out["warnings"])
        await db_session.rollback()
        await db_session.execute(delete(Filament))
        await db_session.execute(delete(Manufacturer))
        await db_session.commit()


@pytest.mark.asyncio
async def test_logo_http_error_gives_warning_not_change(db_session, tmp_path, monkeypatch):
    service, _mfr = await _logo_fixture(db_session, tmp_path, monkeypatch, {"web/acme.png": (404, b"")})
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert _logo_changes(out) == {}
    assert any("404" in w for w in out["warnings"])


class _CountingClient(_FakeLogoClient):
    calls = 0

    async def get(self, url):
        type(self).calls += 1
        return await super().get(url)


async def _ts_fixture(db_session, tmp_path, monkeypatch, *, fdb_ts, local_ts, local_bytes):
    service, mfr = await _logo_fixture(db_session, tmp_path, monkeypatch, {"web/acme.png": (200, _PNG)})
    monkeypatch.setattr("app.services.filamentdb_import_service.httpx.AsyncClient", _CountingClient)
    _CountingClient.calls = 0
    cached = response_cache.get(SYNC_CACHE_KEY)
    if fdb_ts:
        cached["data"]["manufacturers"][0]["web_logo_updated_at"] = fdb_ts
    response_cache.set(SYNC_CACHE_KEY, cached)
    mfr.logo_file = f"{mfr.id}.png"
    (tmp_path / f"{mfr.id}.png").write_bytes(local_bytes)
    if local_ts:
        mfr.custom_fields = {"filamentdb_logo_updated_at": local_ts}
    await db_session.commit()
    return service, mfr


@pytest.mark.asyncio
async def test_same_timestamp_skips_download(db_session, tmp_path, monkeypatch):
    service, _ = await _ts_fixture(
        db_session, tmp_path, monkeypatch, fdb_ts="2026-01-01T00:00:00Z",
        local_ts="2026-01-01T00:00:00Z", local_bytes=b"whatever",
    )
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert _logo_changes(out) == {} and _CountingClient.calls == 0


@pytest.mark.asyncio
async def test_other_timestamp_downloads_and_update_stores_timestamp(db_session, tmp_path, monkeypatch):
    service, mfr = await _ts_fixture(
        db_session, tmp_path, monkeypatch, fdb_ts="2026-02-01T00:00:00Z",
        local_ts="2026-01-01T00:00:00Z", local_bytes=_PNG + b"old",
    )
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert "logo" in _logo_changes(out) and _CountingClient.calls == 1
    await service.update_linked_filaments([], [{"fdb_manufacturer_id": 5, "fields": ["logo"]}], snapshot_id="linked")
    await db_session.refresh(mfr)
    assert mfr.custom_fields["filamentdb_logo_updated_at"] == "2026-02-01T00:00:00Z"


@pytest.mark.asyncio
async def test_missing_fdb_timestamp_uses_hash_compare(db_session, tmp_path, monkeypatch):
    service, mfr = await _ts_fixture(
        db_session, tmp_path, monkeypatch, fdb_ts=None, local_ts="2026-01-01T00:00:00Z", local_bytes=_PNG,
    )
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert _logo_changes(out) == {} and _CountingClient.calls == 1
    assert mfr.custom_fields["filamentdb_logo_updated_at"] == "2026-01-01T00:00:00Z"


@pytest.mark.asyncio
async def test_same_hash_new_timestamp_backfills_timestamp(db_session, tmp_path, monkeypatch):
    service, mfr = await _ts_fixture(
        db_session, tmp_path, monkeypatch, fdb_ts="2026-03-01T00:00:00Z", local_ts=None, local_bytes=_PNG,
    )
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert _logo_changes(out) == {} and _CountingClient.calls == 1
    await db_session.refresh(mfr)
    assert mfr.custom_fields["filamentdb_logo_updated_at"] == "2026-03-01T00:00:00Z"


# ------------------------------------------------------------------ #
#  Unverknuepfte Filamente: Vorschlaege + Verknuepfen
# ------------------------------------------------------------------ #


async def _unlinked_fixture(db_session):
    mfr = Manufacturer(name="Link Mfr")
    other = Manufacturer(name="Else Mfr")
    db_session.add_all([mfr, other])
    await db_session.flush()

    def mk(m, desig, cf=None):
        return Filament(
            manufacturer_id=m.id, designation=desig, material_type="PLA",
            diameter_mm=1.75, color_mode="single", custom_fields=cf,
        )

    exact = mk(mfr, "Exact Red")
    fuzzy = mk(mfr, "Silk Gold Shiny")
    foreign = mk(other, "Exact Red")
    taken = mk(mfr, "Taken One")
    holder = mk(mfr, "Holder", {"filamentdb_id": 83, "note": "keep"})
    db_session.add_all([exact, fuzzy, foreign, taken, holder])
    await db_session.commit()
    payload = _make_sync_payload()
    payload.update(
        manufacturers=[{"id": 5, "name": "link mfr"}],
        materials=[{"id": 6, "key": "PLA"}],
        filaments=[
            {"id": 81, "manufacturer_id": 5, "material_id": 6, "designation": "exact red",
             "colors": [{"hex_code": "#FF0000", "position": 1}]},
            {"id": 82, "manufacturer_id": 5, "material_id": 6, "designation": "Silk Gold Shiny PLA"},
            {"id": 83, "manufacturer_id": 5, "material_id": 6, "designation": "Taken One"},
        ],
    )
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "unl", "data": payload})
    return FilamentDBImportService(db_session), dict(
        exact=exact, fuzzy=fuzzy, foreign=foreign, taken=taken, holder=holder
    )


@pytest.mark.asyncio
async def test_unlinked_suggestions_exact_fuzzy_foreign_and_taken(db_session):
    service, f = await _unlinked_fixture(db_session)
    out = await service.unlinked_suggestions(snapshot_id="unl")
    by = {i["local_id"]: i for i in out["items"]}
    assert f["holder"].id not in by
    assert by[f["exact"].id]["suggestion"]["fdb_id"] == 81
    assert by[f["exact"].id]["suggestion"]["score"] == 1.0
    assert by[f["exact"].id]["suggestion"]["exact"] is True
    assert by[f["exact"].id]["suggestion"]["colors"] == ["#ff0000"]
    sug = by[f["fuzzy"].id]["suggestion"]
    assert sug["fdb_id"] == 82 and sug["score"] >= 0.7
    assert sug["exact"] is False  # Teilmengen-Treffer nie vorauswaehlen
    assert by[f["foreign"].id]["suggestion"] is None
    taken = by[f["taken"].id]["suggestion"]
    assert taken["fdb_id"] == 83 and taken["already_linked_to"] == f["holder"].id
    assert by[f["exact"].id]["suggestion"]["already_linked_to"] is None


@pytest.mark.asyncio
async def test_link_filaments_sets_only_filamentdb_id_and_validates(db_session):
    service, f = await _unlinked_fixture(db_session)
    before = (f["exact"].designation, f["exact"].material_type)
    out = await service.link_filaments(
        [
            {"local_id": f["exact"].id, "fdb_id": 81},
            {"local_id": f["foreign"].id, "fdb_id": 81},
            {"local_id": f["fuzzy"].id, "fdb_id": 9999},
            {"local_id": f["holder"].id, "fdb_id": 82},
            {"local_id": f["taken"].id, "fdb_id": 83},
        ],
        snapshot_id="unl",
    )
    assert out["linked"] == 2
    assert len(out["warnings"]) == 4
    assert any("bereits mit Filament" in w for w in out["warnings"])
    await db_session.refresh(f["exact"])
    await db_session.refresh(f["foreign"])
    await db_session.refresh(f["holder"])
    assert f["exact"].custom_fields == {"filamentdb_id": 81}
    assert (f["exact"].designation, f["exact"].material_type) == before
    assert not f["foreign"].custom_fields
    assert f["holder"].custom_fields == {"filamentdb_id": 83, "note": "keep"}


def test_standard_fields_currency_only_with_price():
    from app.services.filamentdb_field_mapping import standard_filamentdb_fields

    assert "price_currency" not in standard_filamentdb_fields({"currency": "EUR"})
    assert "price_currency" not in standard_filamentdb_fields({"currency": "EUR", "price": None})
    fields = standard_filamentdb_fields({"currency": "usd", "price": 20})
    assert fields["price_currency"] == "USD"


@pytest.mark.asyncio
async def test_currency_without_price_is_neither_diffed_nor_imported(db_session):
    manufacturer = Manufacturer(name="NoPrice Manufacturer")
    db_session.add(manufacturer)
    await db_session.flush()
    db_session.add(
        Filament(
            manufacturer_id=manufacturer.id, designation="NoPrice PLA", material_type="PLA",
            diameter_mm=1.75, color_mode="single", price_currency="USD",
            custom_fields={"filamentdb_id": 81},
        )
    )
    await db_session.flush()
    record = {"id": 81, "manufacturer_id": 5, "material_id": 6, "designation": "NoPrice PLA",
              "diameter_mm": 1.75, "color_mode": "single", "currency": "EUR", "price": None}
    service = FilamentDBImportService(db_session)
    service._fetch_sync_data = AsyncMock(
        return_value=SyncSnapshot(
            snapshot_id="noprice", synced_at=None,
            data={"manufacturers": [{"id": 5, "name": manufacturer.name}],
                  "materials": [{"id": 6, "key": "PLA"}], "filaments": [record]},
        )
    )
    [result] = (await service.diff_filaments([81])).results
    assert "price_currency" not in {c["field"] for c in result["changes"]}

    other = Manufacturer(name="NoPrice Import")
    db_session.add(other)
    await db_session.flush()
    record2 = {**record, "id": 82, "designation": "NoPrice Import PLA"}
    await service._import_filaments(
        [record2], {6: "PLA"}, {5: other.id}, {}, {}, "filament", ImportResult()
    )
    await db_session.commit()
    imported = await db_session.scalar(
        select(Filament).where(Filament.designation == "NoPrice Import PLA")
    )
    assert imported.price_currency is None
    assert "currency" not in (imported.custom_fields or {})


# ------------------------------------------------------------------ #
#  Hersteller ueber feste filamentdb_id zuordnen
# ------------------------------------------------------------------ #


def _url_changes(out):
    return [c for g in out["manufacturers"] for c in g["changes"] if c["field"] == "url"]


@pytest.mark.asyncio
async def test_renamed_manufacturer_found_by_filamentdb_id(db_session):
    service, _, mfr = await _linked_fixture(db_session)
    mfr.name = "Locally Renamed"
    mfr.custom_fields = {"filamentdb_id": "5"}
    await db_session.commit()
    out = await service.diff_linked_filaments(snapshot_id="linked")
    group = next(g for g in out["manufacturers"] if g["fdb_manufacturer_id"] == 5)
    assert group["local_id"] == mfr.id and group["name"] == "Locally Renamed"
    assert _url_changes(out)


@pytest.mark.asyncio
async def test_manufacturer_found_via_linked_filaments_gets_id(db_session):
    mfr = Manufacturer(name="Totally Different")
    other = Manufacturer(name="Else")
    db_session.add_all([mfr, other])
    await db_session.flush()
    found = await find_local_manufacturer(db_session, 5, "Acme", {mfr.id})
    assert found is mfr
    assert mfr.custom_fields == {"filamentdb_id": 5} and mfr.name == "Totally Different"
    # Mehrdeutig: kein Treffer ueber Filamente
    assert await find_local_manufacturer(db_session, 6, "Nope", {mfr.id, other.id}) is None


@pytest.mark.asyncio
async def test_name_fallback_sets_filamentdb_id(db_session):
    mfr = Manufacturer(name="Name Match", custom_fields={"note": "keep"})
    db_session.add(mfr)
    await db_session.flush()
    found = await find_local_manufacturer(db_session, 7, "name match")
    assert found is mfr
    assert mfr.custom_fields == {"note": "keep", "filamentdb_id": 7}


@pytest.mark.asyncio
async def test_other_filamentdb_id_is_never_overwritten_or_matched_by_name(db_session):
    mfr = Manufacturer(name="Taken Name", custom_fields={"filamentdb_id": 99})
    db_session.add(mfr)
    await db_session.flush()
    assert await find_local_manufacturer(db_session, 7, "Taken Name") is None
    assert await find_local_manufacturer(db_session, 7, "x", {mfr.id}) is None
    assert mfr.custom_fields == {"filamentdb_id": 99}


@pytest.mark.asyncio
async def test_duplicate_filamentdb_id_uses_lowest_local_id_and_warns(db_session):
    a = Manufacturer(name="A", custom_fields={"filamentdb_id": 3})
    b = Manufacturer(name="B", custom_fields={"filamentdb_id": 3})
    db_session.add_all([a, b])
    await db_session.flush()
    warnings: list[str] = []
    assert await find_local_manufacturer(db_session, 3, "B", warnings=warnings) is a
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_import_manufacturers_backfills_id_on_existing(db_session):
    mfr = Manufacturer(name="Existing Mfr")
    db_session.add(mfr)
    await db_session.flush()
    result = ImportResult()
    service = FilamentDBImportService(db_session)
    mapping = await service._import_manufacturers([{"id": 12, "name": "existing mfr"}], result)
    assert mapping == {12: mfr.id}
    assert result.manufacturers_skipped == 1
    assert mfr.custom_fields == {"filamentdb_id": 12}
    assert mfr.name == "Existing Mfr"


@pytest.mark.asyncio
async def test_find_without_stamp_leaves_manufacturer_untouched(db_session):
    mfr = Manufacturer(name="Lookup Only")
    db_session.add(mfr)
    await db_session.flush()
    assert await find_local_manufacturer(db_session, 8, "lookup only", stamp=False) is mfr
    assert mfr.custom_fields is None


# ─── Farbbibliothek: je (Hex, Name) ein Eintrag ───────────────────────────


def _fdb_fil(fid, colors=None, **extra):
    return {
        "id": fid, "manufacturer_id": 5, "material_id": 6, "designation": f"Fil {fid}",
        "diameter_mm": 1.75, "color_mode": "single", "colors": colors or [], **extra,
    }


async def _lib(db_session):
    rows = (await db_session.execute(select(Color).order_by(Color.id))).scalars().all()
    return [(c.name, c.hex_code.upper()) for c in rows]


@pytest.mark.asyncio
async def test_import_colors_creates_entry_per_hex_and_name(db_session):
    db_session.add(Color(name="Rot", hex_code="#FF0000"))
    await db_session.commit()
    service = FilamentDBImportService(db_session)
    fils = [
        _fdb_fil(1, [{"hex_code": "#ff0000", "color_name": "Rot", "position": 1}]),  # exakt vorhanden
        _fdb_fil(2, [{"hex_code": "#FF0000FF", "color_name": "  rot ", "position": 1}]),  # case-insensitiv
        _fdb_fil(3, [{"hex_code": "#ff0000", "color_name": "Feuerrot", "position": 1}]),  # zweiter Name
        _fdb_fil(4, [{"hex_code": "#ff0000", "color_name": "Feuerrot", "position": 1}]),  # Duplikat
    ]
    result = ImportResult()
    cmap = await service._import_colors(service._extract_colors(fils), result)
    await db_session.commit()
    assert await _lib(db_session) == [("Rot", "#FF0000"), ("Feuerrot", "#FF0000")]
    assert (result.colors_created, result.colors_skipped) == (1, 1)
    assert cmap[("#FF0000", "rot")] != cmap[("#FF0000", "feuerrot")]


@pytest.mark.asyncio
async def test_import_colors_unnamed_reuses_existing_never_renames(db_session):
    db_session.add_all([Color(name="#00FF00", hex_code="#00FF00"), Color(name="Gruen", hex_code="#00ff00"),
                        Color(name="#0000FF", hex_code="#0000FF")])
    await db_session.commit()
    service = FilamentDBImportService(db_session)
    fils = [
        _fdb_fil(1, [{"hex_code": "#00ff00", "color_name": "#00ff00", "position": 1}]),  # nur Hex
        _fdb_fil(2, [{"hex_code": "#0000ff", "color_name": "Blau", "position": 1}]),  # echter Name, nur unbenannter da
        _fdb_fil(3, [{"hex_code": "#123456", "position": 1}]),  # unbekannt, ohne Namen
    ]
    cmap = await service._import_colors(service._extract_colors(fils), ImportResult())
    await db_session.commit()
    lib = await _lib(db_session)
    assert ("#0000FF", "#0000FF") in lib and ("Blau", "#0000FF") in lib  # nicht umbenannt, neu angelegt
    assert ("#123456", "#123456") in lib
    gruen = (await db_session.execute(select(Color.id).where(Color.name == "Gruen"))).scalar_one()
    assert cmap[("#00FF00", "")] == gruen  # bevorzugt der Eintrag mit echtem Namen


@pytest.mark.asyncio
async def test_mono_filament_uses_color_name_for_nameless_color(db_session):
    service = FilamentDBImportService(db_session)
    fils = [
        _fdb_fil(1, [{"hex_code": "#abcdef", "position": 1}], color_name="Eisblau"),
        _fdb_fil(2, [], hex_color="#112233", color_name="Nachtblau"),
        _fdb_fil(3, [{"hex_code": "#aa0000", "position": 1}, {"hex_code": "#00aa00", "position": 2}],
                 color_name="Mehrfarbig"),
    ]
    await service._import_colors(service._extract_colors(fils), ImportResult())
    await db_session.commit()
    lib = await _lib(db_session)
    assert ("Eisblau", "#ABCDEF") in lib and ("Nachtblau", "#112233") in lib
    assert ("#AA0000", "#AA0000") in lib and ("#00AA00", "#00AA00") in lib  # mehrfarbig: kein Rueckfall


@pytest.mark.asyncio
async def test_extract_and_preview_mark_existing_colors(db_session):
    db_session.add(Color(name="Rot", hex_code="#FF0000"))
    await db_session.commit()
    service = FilamentDBImportService(db_session)
    colors = service._extract_colors([
        _fdb_fil(1, [{"hex_code": "#ff0000", "color_name": "Rot", "position": 1}]),
        _fdb_fil(2, [{"hex_code": "#ff0000", "color_name": "Feuerrot", "position": 1}]),
    ])
    await service._mark_colors_exist(colors)
    assert [(c["name"], c["_exists"]) for c in colors] == [("Rot", True), ("Feuerrot", False)]


@pytest.mark.asyncio
async def test_create_filament_colors_points_at_matching_named_entry(db_session):
    mfr = Manufacturer(name="M")
    db_session.add_all([mfr, Color(name="Rot", hex_code="#FF0000")])
    await db_session.flush()
    fil = Filament(manufacturer_id=mfr.id, designation="X", material_type="PLA", diameter_mm=1.75, color_mode="single")
    db_session.add(fil)
    await db_session.flush()
    service = FilamentDBImportService(db_session)
    data = _fdb_fil(1, [{"hex_code": "#ff0000", "color_name": "Feuerrot", "position": 1}])
    cmap = await service._import_colors(service._extract_colors([data]), ImportResult())
    await service._create_filament_colors(fil.id, data, cmap)
    await db_session.commit()
    fc = (await db_session.execute(select(FilamentColor).where(FilamentColor.filament_id == fil.id))).scalar_one()
    color = await db_session.get(Color, fc.color_id)
    assert color.name == "Feuerrot" and fc.display_name_override == "Feuerrot"


# ─── Abgleich: Farbname je Position ───────────────────────────────────────


async def _linked_color_fixture(db_session, *, fdb_colors, local=None, **extra):
    service, linked, mfr = await _linked_fixture(db_session)
    if local:
        for pos, (name, hex_code, override) in enumerate(local, start=1):
            color = Color(name=name, hex_code=hex_code)
            db_session.add(color)
            await db_session.flush()
            db_session.add(FilamentColor(filament_id=linked.id, color_id=color.id, position=pos,
                                         display_name_override=override))
        await db_session.commit()
    snap = response_cache.get(SYNC_CACHE_KEY)
    fil = next(f for f in snap["data"]["filaments"] if f["id"] == 71)
    fil["colors"] = fdb_colors
    fil.update(extra)
    return service, linked


def _colors_change(out):
    [group] = out["manufacturers"]
    [fil] = group["filaments"]
    return next((c for c in fil["changes"] if c["field"] == "colors"), None)


@pytest.mark.asyncio
async def test_diff_colors_name_difference_is_change_with_objects(db_session):
    service, _ = await _linked_color_fixture(
        db_session,
        fdb_colors=[{"hex_code": "#FF0000", "color_name": "Feuerrot", "position": 1}],
        local=[("Rot", "#FF0000", None)],
    )
    change = _colors_change(await service.diff_linked_filaments(snapshot_id="linked"))
    assert change == {
        "field": "colors",
        "old": [{"hex_code": "#ff0000", "name": "Rot"}],
        "new": [{"hex_code": "#ff0000", "name": "Feuerrot"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fdb_name,override",
    [(None, None), ("#ff0000", None), ("ROT", None), (" Rot ", None), ("Feuerrot", "feuerrot")],
)
async def test_diff_colors_no_false_alarm(db_session, fdb_name, override):
    entry = {"hex_code": "#ff0000", "position": 1}
    if fdb_name is not None:
        entry["color_name"] = fdb_name
    service, _ = await _linked_color_fixture(
        db_session, fdb_colors=[entry], local=[("Rot", "#FF0000", override)]
    )
    assert _colors_change(await service.diff_linked_filaments(snapshot_id="linked")) is None


@pytest.mark.asyncio
async def test_diff_colors_mono_without_colors_list_uses_color_name(db_session):
    service, _ = await _linked_color_fixture(
        db_session, fdb_colors=[], local=[("Rot", "#FF0000", None)], hex_color="#ff0000", color_name="Feuerrot"
    )
    change = _colors_change(await service.diff_linked_filaments(snapshot_id="linked"))
    assert change is not None and change["new"] == [{"hex_code": "#ff0000", "name": "Feuerrot"}]


@pytest.mark.asyncio
async def test_diff_filaments_and_linked_detail_agree_on_colors(db_session):
    service, linked = await _linked_color_fixture(
        db_session,
        fdb_colors=[{"hex_code": "#FF0000", "color_name": "Feuerrot", "position": 1}],
        local=[("Rot", "#FF0000", None)],
    )
    diff = await service.diff_filaments([71], snapshot_id="linked")
    direct = next(c for c in diff.results[0]["changes"] if c["field"] == "colors")
    assert direct == _colors_change(await service.diff_linked_filaments(snapshot_id="linked"))


@pytest.mark.asyncio
async def test_apply_colors_then_rediff_is_identical(db_session):
    service, linked = await _linked_color_fixture(
        db_session,
        fdb_colors=[
            {"hex_code": "#FF0000", "color_name": "Feuerrot", "position": 1},
            {"hex_code": "#00ff00", "color_name": "#00ff00", "position": 2},
        ],
        local=[("Rot", "#FF0000", None)],
    )
    lib_before = await _lib(db_session)
    result = await service.update_linked_filaments([{"fdb_id": 71, "fields": ["colors"]}], [], snapshot_id="linked")
    assert result.filaments_updated == 1
    lib_after = await _lib(db_session)
    assert set(lib_before) <= set(lib_after) and ("Feuerrot", "#FF0000") in lib_after  # Rot unveraendert
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="linked")
    assert all(c["field"] != "colors" for g in out["manufacturers"] for f in g["filaments"] for c in f["changes"])
    diff = await FilamentDBImportService(db_session).diff_filaments([71], snapshot_id="linked")
    assert all(c["field"] != "colors" for c in diff.results[0]["changes"])


@pytest.mark.asyncio
async def test_protected_filament_colors_untouched(db_session):
    service, linked = await _linked_color_fixture(
        db_session,
        fdb_colors=[{"hex_code": "#FF0000", "color_name": "Feuerrot", "position": 1}],
        local=[("Rot", "#FF0000", None)],
    )
    linked.fdb_protected = True
    await db_session.commit()
    out = await service.diff_linked_filaments(snapshot_id="linked")
    assert out["protected"]["filaments"] == 1
    result = await service.update_linked_filaments([{"fdb_id": 71, "fields": ["colors"]}], [], snapshot_id="linked")
    assert result.filaments_updated == 0
    assert await _lib(db_session) == [("Rot", "#FF0000")]


@pytest.mark.asyncio
async def test_filtered_linked_detail_matches_unfiltered_and_skips_logos(db_session, tmp_path, monkeypatch):
    service, mfr = await _logo_fixture(db_session, tmp_path, monkeypatch, {"web/acme.png": (200, _PNG)})
    downloads: list[str] = []
    real_get = _FakeLogoClient.get

    async def counting_get(self, url):
        downloads.append(url)
        return await real_get(self, url)

    monkeypatch.setattr(_FakeLogoClient, "get", counting_get)
    full = await service._linked_detail("linked")
    assert downloads  # ungefiltert: Logo-Abgleich
    downloads.clear()
    part = await service._linked_detail("linked", only_fdb_fils={71}, only_fdb_mfrs={5}, with_logos=False)
    assert downloads == []
    strip = lambda d: [  # noqa: E731
        {**g, "changes": [c for c in g["changes"] if "logo" not in c["field"]]} for g in d["manufacturers"]
    ]
    assert strip(part) == strip(full)
    # Update ohne Logo-Feld laedt nichts herunter
    result = await service.update_linked_filaments(
        [{"fdb_id": 71, "fields": ["price"]}], [{"fdb_manufacturer_id": 5, "fields": ["url"]}], snapshot_id="linked"
    )
    assert result.filaments_updated == 1 and result.manufacturers_updated == 1
    assert downloads == []
    # Logo-Feld angefragt -> Download und Schreiben wie bisher
    result = await service.update_linked_filaments([], [{"fdb_manufacturer_id": 5, "fields": ["logo"]}], snapshot_id="linked")
    assert result.logos_downloaded == 1 and downloads
