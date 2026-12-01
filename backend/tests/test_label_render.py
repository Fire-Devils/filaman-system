import hashlib
import struct
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageStat
from sqlalchemy import event, select

from app.api.v1.labels import _mono1
from app.core.security import generate_token_secret, hash_token
from app.main import app
from app.models import (
    AppSettings,
    Color,
    Device,
    Filament,
    FilamentColor,
    LabelAsset,
    LabelPreset,
    LabelPrintRequest,
    Manufacturer,
    Spool,
    SpoolStatus,
    UserApiKey,
)
from app.models.label_preset import label_preset_name_key
from app.services.label_preset_v1 import convert_label_preset_data


@pytest.mark.asyncio
@pytest.mark.parametrize(("currency", "qr_base_url", "public_url", "expected_qr_base"), [
    (None, None, "https://fila.example/proxy", "https://fila.example/proxy"),
    (None, None, "https://fila.example/" + "a" * 1500, ""),
    (None, None, "https://fila.example/base?query=value", ""),
    ("USD", "http://192.168.1.50:8080/fila", "https://fila.example/" + "a" * 1500, "http://192.168.1.50:8080/fila"),
])
async def test_label_payload_includes_installation_settings(
    auth_client, db_session, monkeypatch, currency, qr_base_url, public_url, expected_qr_base,
):
    from app.api.v1 import labels

    client, _ = auth_client
    monkeypatch.setattr(labels.settings, "public_url", public_url)
    settings = await db_session.get(AppSettings, 1)
    if settings:
        await db_session.delete(settings)
        await db_session.flush()
    if currency:
        db_session.add(AppSettings(id=1, currency=currency, label_qr_base_url=qr_base_url))
    manufacturer = Manufacturer(name="Currency")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(manufacturer_id=manufacturer.id, designation="PLA", material_type="PLA", diameter_mm=1.75)
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id, purchase_price=12.5)
    db_session.add(spool)
    await db_session.commit()
    image = BytesIO()
    Image.new("RGB", (480, 320), "white").save(image, format="PNG")
    renderer = AsyncMock(return_value=image.getvalue())
    monkeypatch.setattr(labels, "render_svg_png", renderer)
    response = await client.get(f"/api/v1/labels/spool/{spool.id}/render?width=480&preset_id=0")
    assert response.status_code == 200
    payload = renderer.call_args.args[0]
    assert payload["purchaseCurrency"] == (currency or "EUR")
    assert payload["qrBaseUrl"] == expected_qr_base
    browser_settings = await client.get("/api/v1/labels/qr-settings")
    assert browser_settings.json()["effective_base_url"] == expected_qr_base
    assert payload["spool"]["web_url"] == f"{public_url}/spools/{spool.id}"
    assert payload["spool"]["purchase_price"] == 12.5


def test_mono1_pads_partial_row_with_white():
    image = Image.new("RGB", (9, 1), "white")
    image.putpixel((0, 0), (0, 0, 0))
    assert _mono1(image) == b"\x80\x00"


def test_mono1_threshold_is_clean_and_adjustable():
    image = Image.new("L", (9, 2), 199)
    assert _mono1(image) == b"\xff\x80" * 2
    assert _mono1(image, 199) == bytes(4)
    row = Image.new("L", (3, 1))
    row.putdata([199, 200, 201])
    assert _mono1(row) == b"\x80"


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [-1, 256])
async def test_threshold_validation(auth_client, threshold):
    client, _ = auth_client
    response = await client.get(f"/api/v1/labels/spool/999999/render?threshold={threshold}")
    assert response.status_code == 422


def test_render_openapi_describes_binary_responses():
    content = app.openapi()["paths"]["/api/v1/labels/spool/{spool_id}/render"]["get"]["responses"]["200"]["content"]
    assert set(content) == {"image/png", "application/octet-stream"}


@pytest.mark.parametrize("kind", ["spool", "filament"])
def test_render_contract_has_no_renderer_selection(kind):
    operation = app.openapi()["paths"][f"/api/v1/labels/{kind}/{{{kind}_id}}/render"]["get"]
    assert "renderer" not in {parameter["name"] for parameter in operation["parameters"]}


@pytest.mark.asyncio
async def test_svg_preserves_wire_finishing(auth_client, db_session):
    client, _ = auth_client
    manufacturer = Manufacturer(name='SVG labels')
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(manufacturer_id=manufacturer.id, designation='Grüße', material_type='PLA', diameter_mm=1.75)
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == 'active'))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    await db_session.commit()
    path = f'/api/v1/labels/spool/{spool.id}/render?width=481&preset_id=0'
    response = await client.get(path)
    assert response.status_code == 200, response.text
    assert 'x-renderer' not in response.headers
    assert struct.unpack('>II', response.content[16:24]) == (481, 321)
    for threshold in (0, 150, 200, 255):
        response = await client.get(path + f'&format=mono1&threshold={threshold}&align=right')
        assert response.status_code == 200, response.text
        assert len(response.content) == 61 * 321
        assert all(value & 127 == 0 for value in response.content[60::61])
        assert 'no-store' in response.headers['cache-control']
        if threshold == 0:
            assert not any(response.content)
    for orientation in ('portrait', 'landscape'):
        response = await client.get(path + f'&dpi=100&orientation={orientation}')
        assert response.status_code == 200, response.text


@pytest.mark.usefixtures("label_render_runtime")
@pytest.mark.asyncio
async def test_spool_label_render_formats(auth_client, db_session):
    client, _ = auth_client
    manufacturer = Manufacturer(name="Test Labels")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="Bright PLA",
        material_type="PLA",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    await db_session.commit()

    path = f"/api/v1/labels/spool/{spool.id}/render?width=480"
    png = await client.get(path + "&format=png")
    mono = await client.get(path + "&format=mono1")

    assert png.status_code == mono.status_code == 200
    assert "x-renderer" not in png.headers and "x-renderer" not in mono.headers
    assert png.headers["content-type"] == "image/png"
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png.content[16:24]) == (480, 320)
    assert mono.headers["content-type"] == "application/octet-stream"
    assert mono.headers["x-image-width"] == "480"
    assert mono.headers["x-image-height"] == "320"
    assert mono.headers["x-row-bytes"] == "60"
    assert mono.headers["x-bit-order"] == "msb-black-1"
    assert len(mono.content) == 60 * 320
    assert any(mono.content)

    assert (await client.get(path.replace(str(spool.id), "999999") + "&format=png")).status_code == 404
    assert (await client.get(path + "&format=mono1&width=99999")).status_code == 422


@pytest.mark.asyncio
async def test_spool_label_render_requires_auth(client):
    response = await client.get("/api/v1/labels/spool/1/render?format=mono1&width=576")
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_spool_label_render_errors_are_not_cached(auth_client):
    client, _ = auth_client
    responses = [
        await client.get("/api/v1/labels/spool/999999/render"),
        await client.get("/api/v1/labels/spool/999999/render?width=1"),
    ]

    assert [response.status_code for response in responses] == [404, 422]
    assert all(response.headers["cache-control"] == "no-store" for response in responses)


@pytest.mark.asyncio
async def test_unhandled_spool_label_render_errors_are_not_cached(
    auth_client, db_session, monkeypatch,
):
    from app.api.v1 import labels

    client, _ = auth_client
    manufacturer = Manufacturer(name="Broken Label")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="PLA",
        material_type="PLA",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    await db_session.commit()
    monkeypatch.setattr(
        labels,
        "render_svg_png",
        AsyncMock(side_effect=RuntimeError("broken")),
    )

    response = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?preset_id=0"
    )

    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_scale_device_needs_spool_read_scope(client, db_session):
    secret = generate_token_secret()
    device = Device(name="Scale", device_type="scale", token_hash=hash_token(secret), scopes=[])
    db_session.add(device)
    await db_session.commit()
    headers = {"Authorization": f"Device dev.{device.id}.{secret}"}
    path = "/api/v1/labels/spool/999/render?format=mono1&width=576"

    assert (await client.get(path, headers=headers)).status_code == 403
    device.scopes = ["spools:read"]
    await db_session.commit()
    from app.core.middleware import invalidate_auth_caches
    invalidate_auth_caches()
    assert (await client.get(path, headers=headers)).status_code == 404
    assert (await client.get("/api/v1/labels/presets", headers=headers)).status_code == 403
    assert (
        await client.put(
            "/api/v1/me/label-presets/selection",
            json={"preset_id": None},
            headers=headers,
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_pc_print_request_is_claimed_once(
    auth_client, db_session, db_engine, admin_user,
):
    client, csrf_token = auth_client
    manufacturer = Manufacturer(name="PC Print")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="Print Me",
        material_type="PETG",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    await db_session.commit()

    pending_path = "/api/v1/labels/print-requests/pending"
    assert (await client.get(pending_path)).json() is None
    response = await client.post(
        f"/api/v1/labels/spool/{spool.id}/print-request",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert response.status_code == 201
    request_id = response.json()["id"]
    assert (await client.get(pending_path)).json() == {**response.json(), "has_more": False}

    # Claiming stays portable by relying only on DELETE rowcount.
    @event.listens_for(db_engine.sync_engine, "before_cursor_execute")
    def portable_claim_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("DELETE FROM label_print_requests"):
            assert "RETURNING" not in statement.upper()

    claim_path = f"/api/v1/labels/print-requests/{request_id}/claim"
    assert (await client.post(claim_path, headers={"X-CSRF-Token": csrf_token})).status_code == 204
    assert (await client.post(claim_path, headers={"X-CSRF-Token": csrf_token})).status_code == 409
    assert (await client.get(pending_path)).json() is None

    assert await db_session.get(LabelPrintRequest, request_id) is None
    expired = LabelPrintRequest(
        spool_id=spool.id,
        user_id=admin_user.id,
        created_at=datetime.now(UTC) - timedelta(minutes=61),
    )
    db_session.add(expired)
    await db_session.commit()
    assert (await client.post(
        f"/api/v1/labels/print-requests/{expired.id}/claim",
        headers={"X-CSRF-Token": csrf_token},
    )).status_code == 409


@pytest.mark.asyncio
async def test_pc_print_request_uses_selected_preset_when_omitted(
    auth_client, db_session, admin_user,
):
    client, csrf_token = auth_client
    manufacturer = Manufacturer(name="Selected PC Print")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="Print Me",
        material_type="PLA",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    preset = LabelPreset(
        user_id=admin_user.id,
        preset_type="spool",
        name="Selected",
        name_key=label_preset_name_key("Selected"),
        data={"version": 1, "settings": {}},
        selected=True,
    )
    preset.data = convert_label_preset_data(preset.data, "spool")
    db_session.add_all([spool, preset])
    await db_session.commit()

    response = await client.post(
        f"/api/v1/labels/spool/{spool.id}/print-request",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 201
    assert response.json()["preset_id"] == preset.id

    default_response = await client.post(
        f"/api/v1/labels/spool/{spool.id}/print-request?preset_id=0",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert default_response.status_code == 201
    assert default_response.json()["preset_id"] is None


@pytest.mark.usefixtures("label_render_runtime")
@pytest.mark.asyncio
async def test_scale_lists_users_designer_presets_and_selects_one(
    auth_client, db_session, admin_user, normal_user
):
    client, csrf_token = auth_client
    manufacturer = Manufacturer(name="Preset Labels")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="Preset PLA",
        material_type="PLA",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    color = Color(name="Red", hex_code="#FF0000")
    db_session.add(color)
    await db_session.flush()
    db_session.add(FilamentColor(filament_id=filament.id, color_id=color.id, position=1))
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    preset = LabelPreset(
        user_id=admin_user.id,
        preset_type="spool",
        name="Small",
        name_key=label_preset_name_key("Small"),
        data={"settings": {
            "label": {"width": 50, "height": 25},
            "title": {"template": "{filament.name}"},
            "info": {"template": "{filament.type}\\n{color_swatch[8]}"},
            "qr": {"linkMode": "url", "urlTemplate": "https://labels.example/base/"},
        }},
    )
    preset.data = convert_label_preset_data(preset.data, "spool")
    db_session.add(preset)
    await db_session.commit()

    presets = await client.get("/api/v1/labels/presets")
    assert presets.status_code == 200
    assert presets.json() == [{"id": preset.id, "name": "Small", "selected": False, "width_mm": 50, "height_mm": 25}]
    secret = generate_token_secret()
    api_key = UserApiKey(user_id=admin_user.id, name="Scale", key_hash=hash_token(secret), scopes=["spools:read"])
    db_session.add(api_key)
    await db_session.commit()
    headers = {"Authorization": f"ApiKey uak.{api_key.id}.{secret}"}
    assert (await client.get("/api/v1/labels/presets", headers=headers)).json() == presets.json()
    print_request = await client.post(
        f"/api/v1/labels/spool/{spool.id}/print-request?preset_id={preset.id}",
        headers={**headers, "X-CSRF-Token": csrf_token},
    )
    assert print_request.status_code == 201
    assert print_request.json()["preset_id"] == preset.id
    assert (await client.get("/api/v1/labels/print-requests/pending")).json()["preset_id"] == preset.id
    rendered = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=png&width=500&preset_id={preset.id}"
    )
    assert rendered.status_code == 200
    assert struct.unpack(">II", rendered.content[16:24]) == (500, 250)
    physical = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&width=576&dpi=203&align=right&preset_id={preset.id}"
    )
    assert physical.status_code == 200
    assert physical.headers["x-image-height"] == "200"  # 25 mm at 203 DPI
    assert physical.headers["x-content-width"] == "400"
    assert physical.headers["x-rotated"] == "0"
    assert len(physical.content) == 72 * 200
    assert all(physical.content[row * 72:(row * 72) + 22] == bytes(22) for row in range(200))
    assert any(physical.content)
    portrait_physical = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&width=576&dpi=203&align=right&orientation=portrait&preset_id={preset.id}"
    )
    assert portrait_physical.status_code == 200
    assert portrait_physical.headers["x-image-height"] == "400"
    assert portrait_physical.headers["x-content-width"] == "200"
    assert portrait_physical.headers["x-rotated"] == "1"
    narrow_portrait = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&width=384&dpi=203&orientation=portrait&preset_id={preset.id}"
    )
    assert narrow_portrait.status_code == 200
    assert narrow_portrait.headers["x-content-width"] == "200"
    assert narrow_portrait.headers["x-image-height"] == "400"
    assert len(narrow_portrait.content) == 48 * 400
    portrait = LabelPreset(
        user_id=admin_user.id, preset_type="spool", name="Portrait",
        name_key=label_preset_name_key("Portrait"),
        data={"settings": {"label": {"width": 30, "height": 40}}},
    )
    portrait.data = convert_label_preset_data(portrait.data, "spool")
    db_session.add(portrait)
    await db_session.commit()
    rotated = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&width=576&dpi=203&align=right&orientation=landscape&preset_id={portrait.id}"
    )
    assert rotated.status_code == 200
    assert rotated.headers["x-image-height"] == "240"
    assert rotated.headers["x-content-width"] == "320"
    assert rotated.headers["x-rotated"] == "1"
    assert len(rotated.content) == 72 * 240
    assert any(rotated.content)
    assert all(rotated.content[row * 72:(row * 72) + 32] == bytes(32) for row in range(240))
    colored = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=png&width=500&preset_id={preset.id}&color=color",
        headers=headers,
    )
    assert colored.status_code == 200
    mono_mean = ImageStat.Stat(Image.open(BytesIO(rendered.content)).convert("RGB")).mean
    color_mean = ImageStat.Stat(Image.open(BytesIO(colored.content)).convert("RGB")).mean
    assert mono_mean[0] == mono_mean[1] == mono_mean[2]
    assert color_mean[0] > color_mean[1]
    assert (await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&color=color",
        headers=headers,
    )).status_code == 422
    assert (await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=png&preset_id=999999"
    )).status_code == 404
    other_secret = generate_token_secret()
    other_key = UserApiKey(user_id=normal_user.id, name="Other scale", key_hash=hash_token(other_secret), scopes=["spools:read"])
    db_session.add(other_key)
    await db_session.commit()
    client.cookies.clear()
    other_headers = {"Authorization": f"ApiKey uak.{other_key.id}.{other_secret}"}
    assert (await client.get("/api/v1/labels/print-requests/pending", headers=other_headers)).json() is None
    assert (await client.get(f"/api/v1/labels/spool/{spool.id}/render?preset_id={preset.id}", headers=other_headers)).status_code == 404


@pytest.mark.asyncio
async def test_scale_preset_list_exposes_selected_preset(
    auth_client, db_session, admin_user
):
    client, _ = auth_client
    unselected = LabelPreset(
        user_id=admin_user.id,
        preset_type="spool",
        name="Other",
        name_key=label_preset_name_key("Other"),
        data={},
    )
    selected = LabelPreset(
        user_id=admin_user.id,
        preset_type="spool",
        name="Selected",
        name_key=label_preset_name_key("Selected"),
        data={},
        selected=True,
    )
    db_session.add_all([unselected, selected])
    await db_session.commit()

    assert (await client.get("/api/v1/labels/presets")).json() == [
        {"id": unselected.id, "name": "Other", "selected": False, "width_mm": None, "height_mm": None},
        {"id": selected.id, "name": "Selected", "selected": True, "width_mm": None, "height_mm": None},
    ]


@pytest.mark.asyncio
async def test_preset_dimensions_match_render_policy_and_isolate_bad_records(auth_client, db_session, admin_user):
    client, _ = auth_client
    cases = [
        ({"settings": {"label": {"width": 40, "height": 30}}}, (40, 30)),
        ({"version": 2, "design": {"version": 2, "label": {"widthMm": 40, "heightMm": 30}, "elements": []}}, (40, 30)),
        ({"version": 2, "design": {"label": {"widthMm": 40, "heightMm": 30}}}, (None, None)),
        ({"settings": {"label": {"width": None, "height": ""}}}, (20, 10)),
        ({"settings": {}}, (60, 40)),
        ({"version": 2, "design": {"version": 2, "label": {"widthMm": "40", "heightMm": 30}, "elements": []}}, (None, None)),
        ({"version": 2, "design": []}, (None, None)),
        ({"settings": {"label": []}}, (None, None)),
        ({"settings": {"label": {"width": 10**400, "height": 30}}}, (60, 30)),
        ({"version": 2, "design": {"version": 2, "label": {"widthMm": 10**400, "heightMm": 30}, "elements": []}}, (None, None)),
        (None, (None, None)),
    ]
    for index, (data, _) in enumerate(cases):
        name = f"{index:02d}"
        db_session.add(LabelPreset(user_id=admin_user.id, preset_type="spool", name=name, name_key=label_preset_name_key(name), data=convert_label_preset_data(data, "spool")))
    await db_session.commit()
    response = await client.get("/api/v1/labels/presets")
    assert response.status_code == 200
    assert [(row["width_mm"], row["height_mm"]) for row in response.json()] == [size for _, size in cases]


@pytest.mark.usefixtures("label_render_runtime")
@pytest.mark.asyncio
async def test_scale_render_uses_active_preset_when_id_is_omitted(
    auth_client, db_session, admin_user
):
    client, _ = auth_client
    manufacturer = Manufacturer(name="Selected Label")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="Selected PLA",
        material_type="PLA",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    preset = LabelPreset(
        user_id=admin_user.id,
        preset_type="spool",
        name="Active 40 x 30",
        name_key=label_preset_name_key("Active 40 x 30"),
        data={"settings": {"label": {"width": 40, "height": 30}}},
        selected=True,
    )
    preset.data = convert_label_preset_data(preset.data, "spool")
    db_session.add_all([spool, preset])
    await db_session.commit()

    response = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&width=576&dpi=203"
    )

    assert response.status_code == 200
    assert response.headers["x-preset-id"] == str(preset.id)
    assert response.headers["x-content-width"] == "320"
    assert response.headers["x-image-height"] == "240"

    default = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=mono1&width=576&dpi=203&preset_id=0"
    )
    assert default.status_code == 200
    assert default.headers["x-preset-id"] == "0"
    assert default.headers["x-content-width"] == "480"
    assert default.headers["x-image-height"] == "320"
    selected = await client.get(f"/api/v1/labels/spool/{spool.id}/render")
    assert selected.headers["x-preset-id"] == str(preset.id)


@pytest.mark.usefixtures("label_render_runtime")
@pytest.mark.asyncio
async def test_scale_renders_version_two_designer_preset(auth_client, db_session, admin_user):
    client, _ = auth_client
    manufacturer = Manufacturer(name="V2 Labels")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="PLA for V2",
        material_type="PLA",
        diameter_mm=1.75,
    )
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    preset = LabelPreset(
        user_id=admin_user.id, preset_type="spool", name="V2 layout",
        name_key=label_preset_name_key("V2 layout"),
        data={"version": 2, "design": {
            "version": 2,
            "label": {"widthMm": 40, "heightMm": 30, "marginMm": 0, "border": False},
            "elements": [
                {"id": "band", "type": "shape", "x": 1, "y": 1, "w": 38, "h": 5,
                 "z": 0, "shape": "rectangle", "fill": "#000000", "stroke": "",
                 "strokeWidthMm": 0, "radiusMm": 0},
                {"id": "name", "type": "text", "x": 1, "y": 8, "w": 28, "h": 10,
                 "z": 1, "template": "{filament.name}\n{filament.type}", "fontFamily": "Roboto Condensed",
                 "fontSizeMm": 3, "fontWeight": 400, "italic": False,
                 "underline": False, "align": "left", "color": "#000000", "wrap": True,
                 "fitToWidth": True},
            ],
        }},
    )
    preset.data = convert_label_preset_data(preset.data, "spool")
    db_session.add(preset)
    await db_session.commit()

    response = await client.get(
        f"/api/v1/labels/spool/{spool.id}/render?format=png&width=576&dpi=203"
        f"&align=right&preset_id={preset.id}"
    )
    assert response.status_code == 200
    assert response.headers["x-content-width"] == "320"
    image = Image.open(BytesIO(response.content)).convert("RGB")
    assert image.size == (576, 240)
    assert image.getpixel((268, 16)) == (0, 0, 0)
    assert image.getpixel((10, 16)) == (255, 255, 255)
    assert min(image.getpixel((x, y))[0] for y in range(64, 112) for x in range(264, 450)) < 128

    clipped = dict(preset.data["design"]["elements"][0], x=-2)
    preset.data = {"version": 2, "design": {**preset.data["design"], "elements": [clipped]}}
    await db_session.commit()
    clipped_response = await client.get(f"/api/v1/labels/spool/{spool.id}/render?width=576&dpi=203&align=right&preset_id={preset.id}")
    assert clipped_response.status_code == 200
    assert Image.open(BytesIO(clipped_response.content)).convert("RGB").getpixel((260, 16)) == (0, 0, 0)

@pytest.mark.usefixtures("label_render_runtime")
@pytest.mark.asyncio
async def test_scale_renders_version_two_uploaded_image(auth_client, db_session, admin_user):
    client, _ = auth_client
    manufacturer = Manufacturer(name="Image Labels")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(manufacturer_id=manufacturer.id, designation="PLA", material_type="PLA", diameter_mm=1.75)
    db_session.add(filament)
    await db_session.flush()
    status = await db_session.scalar(select(SpoolStatus).where(SpoolStatus.key == "active"))
    spool = Spool(filament_id=filament.id, status_id=status.id)
    db_session.add(spool)
    source = BytesIO()
    Image.new("RGB", (8, 8), "black").save(source, format="PNG")
    content = source.getvalue()
    asset_id = "12345678-1234-1234-1234-123456789abc"
    db_session.add(LabelAsset(
        id=asset_id, user_id=admin_user.id, display_name="Black.png",
        sha256=hashlib.sha256(content).hexdigest(), media_type="image/png",
        width=8, height=8, byte_size=len(content), content=content,
    ))
    preset = LabelPreset(
        user_id=admin_user.id, preset_type="spool", name="Image V2",
        name_key=label_preset_name_key("Image V2"), data={"version": 2, "design": {
            "version": 2, "label": {"widthMm": 40, "heightMm": 30},
            "elements": [{"id": "image", "type": "image", "x": 0, "y": 0, "w": 10, "h": 10,
                          "z": 0, "assetId": asset_id, "objectFit": "contain"}],
        }},
    )
    preset.data = convert_label_preset_data(preset.data, "spool")
    db_session.add(preset)
    await db_session.commit()

    response = await client.get(f"/api/v1/labels/spool/{spool.id}/render?width=400&preset_id={preset.id}")
    assert response.status_code == 200
    assert Image.open(BytesIO(response.content)).convert("RGB").getpixel((50, 50)) == (0, 0, 0)

    cropped = dict(preset.data["design"]["elements"][0], crop={"x": 0, "y": 0, "w": 0.01, "h": 0.01})
    preset.data = {"version": 2, "design": {**preset.data["design"], "elements": [cropped]}}
    await db_session.commit()
    crop_response = await client.get(f"/api/v1/labels/spool/{spool.id}/render?width=400&preset_id={preset.id}")
    assert crop_response.status_code == 200
    assert Image.open(BytesIO(crop_response.content)).convert("RGB").getpixel((50, 50)) == (0, 0, 0)

    preset.data = {"version": 2, "design": {**preset.data["design"], "elements": [
        {**preset.data["design"]["elements"][0], "assetId": "missing"},
    ]}}
    await db_session.commit()
    missing = await client.get(f"/api/v1/labels/spool/{spool.id}/render?width=400&preset_id={preset.id}")
    assert missing.status_code == 422


def test_pc_print_json_contract_is_available_to_api_clients():
    schema = app.openapi()
    paths = schema["paths"]
    response = paths["/api/v1/labels/spool/{spool_id}/print-request"]["post"]["responses"]["201"]["content"]["application/json"]["schema"]
    model = schema["components"]["schemas"][response["$ref"].split("/")[-1]]
    assert model["properties"]["id"]["type"] == "integer"
    assert model["properties"]["spool_id"]["type"] == "integer"
    assert {entry["type"] for entry in model["properties"]["preset_id"]["anyOf"]} == {"integer", "null"}
    pending = paths["/api/v1/labels/print-requests/pending"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert {"type": "null"} in pending["anyOf"]
    filament = paths["/api/v1/labels/filament/{filament_id}/print-request"]["post"]["responses"]["201"]["content"]["application/json"]["schema"]
    filament_model = schema["components"]["schemas"][filament["$ref"].split("/")[-1]]
    assert set(filament_model["properties"]) == {"id", "filament_id", "preset_id", "created_at", "expires_at"}
    assert filament_model["properties"]["filament_id"]["type"] == "integer"
    pending_models = [schema['components']['schemas'][entry['$ref'].split('/')[-1]] for entry in pending['anyOf'] if '$ref' in entry]
    assert all(model['properties']['has_more']['type'] == 'boolean' for model in pending_models)
    assert any('filament_id' in model['properties'] for model in pending_models)
    presets = paths["/api/v1/labels/presets"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert presets["type"] == "array"
    preset = schema["components"]["schemas"][presets["items"]["$ref"].split("/")[-1]]
    assert preset["properties"]["selected"]["type"] == "boolean"
