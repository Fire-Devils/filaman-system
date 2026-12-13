"""Display API: merge of FilaMan slot assignments and optional driver live state."""


import pytest
from app.api.v1 import display as display_api
from app.core.shared_health import SharedStateStore
from app.models import (
    Filament,
    FilamentPrinterParam,
    PrinterSlotAssignment,
    SpoolPrinterParam,
)
from app.services.display_service import (
    SCHEMA_VERSION,
    ams_model,
    build_printer_display,
    compute_etag,
    normalize_driver_state,
    normalize_hex_color,
    slots_only,
)

from tests.test_devices import (
    _create_device,
    _create_filament,
    _create_manufacturer,
    _create_spool,
    _device_headers,
    _get_status,
    _register_device,
)
from tests.test_printers import _create_printer, _create_slot


async def _printer_with_spool(db_session, *, slot_index="0-1", present=True):
    printer = await _create_printer(db_session, name="P2S", driver_key="bambuddy")
    slot = await _create_slot(
        db_session, printer.id, slot_no=1, name="AMS 1 - Slot 2", custom_fields={"slot_index": slot_index}
    )
    manufacturer = await _create_manufacturer(db_session, name="SUNLU")
    filament = await _create_filament(db_session, manufacturer.id)
    filament.manufacturer_color_name = "Oak"
    status = await _get_status(db_session, "opened")
    spool = await _create_spool(
        db_session,
        filament.id,
        status.id,
        initial_total_weight_g=1250.0,
        empty_spool_weight_g=250.0,
        remaining_weight_g=500.0,
        rfid_uid="04:EF:14:10:C8:2A:81",
    )
    db_session.add(PrinterSlotAssignment(slot_id=slot.id, spool_id=spool.id, present=present))
    await db_session.commit()
    return printer, spool


BAMBUDDY_STATUS = {
    "connected": True,
    "gcode_state": "RUNNING",
    "subtask_name": "benchy.3mf",
    "mc_percent": 42,
    "layer_num": 57,
    "total_layer_num": 130,
    "mc_remaining_time": 62,
    "nozzle_temper": 219.6,
    "bed_temper": 60,
    "tray_now": 1,
    "ams": {
        "ams": [
            {
                "id": 0,
                "temp": 25.4,
                "humidity": 3,
                "tray": [
                    {"id": 0, "tray_type": "PETG", "tray_color": "0000FFFF", "remain": 80, "tag_uid": "AAAA"},
                    {"id": 1, "tray_type": "PLA", "tray_color": "F8A813FF", "remain": 20},
                    {"id": 2},
                    {"id": 3},
                ],
            },
            {"id": 128, "temp": 40.0, "humidity": 1, "tray": [{"id": 0, "tray_type": "PA", "tray_color": "111111FF"}]},
            {"id": 255, "tray": [{"id": 0}]},
        ]
    },
    "hms": [{"code": "0x0500", "msg": "Nozzle clog"}],
}


# ---------------------------------------------------------------------------
# pure functions
# ---------------------------------------------------------------------------


def test_spool_swatch_uses_manufacturer_color_name():
    """The board must show Filament.manufacturer_color_name, not Color.name."""
    from types import SimpleNamespace

    from app.services.display_service import _spool_swatch

    filament = SimpleNamespace(
        designation="PETG",
        material_type="PETG",
        manufacturer_color_name="Galaxy Blue",
        manufacturer=SimpleNamespace(name="SUNLU"),
        filament_colors=[SimpleNamespace(position=0, color=SimpleNamespace(hex_code="#456DF1", name="#456DF1"))],
        printer_params=[],
        raw_material_weight_g=1000,
    )
    spool = SimpleNamespace(
        id=91,
        filament=filament,
        remaining_weight_g=70,
        initial_total_weight_g=1250,
        empty_spool_weight_g=250,
        rfid_uid="AA",
        rfid_uid_2=None,
        last_used_at=None,
        printer_params=[],
    )
    out = _spool_swatch(spool, printer_id=1)
    assert out["color_name"] == "Galaxy Blue"
    assert out["color"] == "#456DF1"
    assert out["colors"] == ["#456DF1"]
    assert out["color_style"] == ""
    assert out["finish"] == ""

    filament.manufacturer_color_name = "  "
    assert _spool_swatch(spool, printer_id=1)["color_name"] == ""


def test_spool_swatch_multi_color_and_finish():
    """Multi mode paints every color; finish is the filament finish type."""
    from types import SimpleNamespace

    from app.services.display_service import _spool_swatch

    filament = SimpleNamespace(
        designation="Silk Quad",
        material_type="PLA",
        manufacturer_color_name="Black Grey Red Yellow",
        manufacturer=None,
        color_mode="multi",
        multi_color_style="gradient",
        finish_type="Glow",
        filament_colors=[
            SimpleNamespace(position=1, color=SimpleNamespace(hex_code="#0A0A0A")),
            SimpleNamespace(position=0, color=SimpleNamespace(hex_code="#909292ff")),
            SimpleNamespace(position=2, color=SimpleNamespace(hex_code="not-a-color")),
        ],
        printer_params=[],
        raw_material_weight_g=None,
    )
    spool = SimpleNamespace(
        id=47,
        filament=filament,
        remaining_weight_g=None,
        initial_total_weight_g=None,
        empty_spool_weight_g=None,
        rfid_uid=None,
        rfid_uid_2=None,
        last_used_at=None,
        printer_params=[],
    )
    out = _spool_swatch(spool, printer_id=12)
    assert out["colors"] == ["#909292", "#0A0A0A"]
    assert out["color"] == "#909292"
    assert out["color_style"] == "gradient"
    assert out["finish"] == "glow"

    filament.color_mode = "single"
    single = _spool_swatch(spool, printer_id=12)
    assert single["colors"] == ["#909292"]
    assert single["color_style"] == ""


def test_normalize_hex_color():
    assert normalize_hex_color("f8a813ff") == "#F8A813"
    assert normalize_hex_color("#F8A813") == "#F8A813"
    assert normalize_hex_color("") == "#202020"
    assert normalize_hex_color("nope") == "#202020"


def test_canonicalize_external_vt_ids():
    from app.services.display_service import canonicalize_slot_key

    assert canonicalize_slot_key(255, 0) == (255, 0)
    assert canonicalize_slot_key(255, 1) == (255, 1)
    assert canonicalize_slot_key(255, 254) == (255, 0)
    assert canonicalize_slot_key(255, 255) == (255, 1)
    assert canonicalize_slot_key(254, 0) == (255, 0)
    assert canonicalize_slot_key(0, 2) == (0, 2)


def test_x1c_string_temp_and_humidity_are_parsed():
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": {
                "ams": [
                    {
                        "id": "0",
                        "humidity": "4",
                        "temp": "26.5",
                        "tray": [{"id": "0", "tray_type": "PLA"}],
                    }
                ]
            },
        }
    )
    unit = live["ams"][0]
    assert unit["temperature"] == 26.5
    assert unit["humidity"] == 4


def test_x1c_prefers_humidity_raw_percent():
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [
                {"id": 0, "humidity": 4, "humidity_raw": 23, "temp": 25.0, "tray": []},
            ],
        }
    )
    unit = live["ams"][0]
    assert unit["humidity"] == 23
    assert unit["temperature"] == 25.0


def test_x1c_wrapper_climate_fills_tray_only_units():
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": {
                "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}]}],
                "humidity": "16",
                "temp": "24.2",
                "tray_now": "255",
            },
        }
    )
    unit = live["ams"][0]
    assert unit["temperature"] == 24.2
    assert unit["humidity"] == 16


def test_driver_ams_units_climate_matches_printers_page():
    """Printers page reads health.ams_units; AMS View must show those numbers."""
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}]}],
            "ams_units": [{"ams_id": 0, "humidity": 26, "temp": 23.8}],
        }
    )
    assert live["ams"][0]["humidity"] == 26
    assert live["ams"][0]["temperature"] == 23.8


def test_zero_ams_temp_is_not_a_reading():
    live = normalize_driver_state(
        {"connected": True, "ams": [{"id": 0, "temp": "0.0", "humidity": "16", "tray": []}]}
    )
    assert live["ams"][0]["temperature"] is None
    assert live["ams"][0]["humidity"] == 16


def test_h2c_humidity_percent_is_kept():
    live = normalize_driver_state(
        {"connected": True, "ams": [{"id": 0, "temp": 19.5, "humidity": 16, "tray": []}]}
    )
    assert live["ams"][0]["temperature"] == 19.5
    assert live["ams"][0]["humidity"] == 16


def test_extract_trays_accepts_dict_and_single_object():
    from app.services.display_service import extract_trays

    assert extract_trays({"tray": {"0": {"tray_type": "PLA", "tray_color": "FF0000FF"}}})[0]["tray_type"] == "PLA"
    assert extract_trays({"tray": {"id": 0, "tray_type": "PETG"}})[0]["tray_type"] == "PETG"


def test_exists_without_tray_type_is_loaded():
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [{"id": 128, "is_ams_ht": True, "tray": [{"id": 0, "state": 9, "exists": True}]}],
        }
    )
    ht = live["ams"][0]["slots"][0]
    assert ht["has_filament"] is True


def test_legacy_external_keys_collapse_to_two_bays():
    """H2C once stored both 255-0/1 and mistaken 255-254/255 — board must show Ext1/Ext2 only."""
    fm = {
        (255, 0): {"present": True, "spool_id": 10, "material": "PLA", "color": "#FF0000",
                   "color_name": "Red", "manufacturer": "X", "filament": "PLA", "remaining_percent": 40,
                   "remaining_grams": 400, "nozzle_min": None, "nozzle_max": None, "rfid": False, "last_used": None},
        (255, 1): {"present": False},
        (255, 254): {"present": False},
        (255, 255): {"present": False},
    }
    out = build_printer_display(_P(name="H2C"), fm, None)
    ext = [u for u in out["ams"] if u["kind"] == "external"]
    assert len(ext) == 1
    assert [s["label"] for s in ext[0]["slots"]] == ["Ext1", "Ext2"]
    assert ext[0]["slots"][0]["spool_id"] == 10
    assert ext[0]["slots"][1]["empty"] is True


def test_single_external_bay_is_labelled_ext():
    out = build_printer_display(_P(name="X1C"), {(255, 1): {"present": False}}, None)
    ext = [u for u in out["ams"] if u["kind"] == "external"]
    assert [s["label"] for s in ext[0]["slots"]] == ["Ext"]


async def _x1c_slots(db_session, canonical=True):
    printer = await _create_printer(db_session, name="X1C", driver_key="bambuddy")
    if canonical:
        await _create_slot(db_session, printer.id, slot_no=1001, name="Ext", custom_fields={"slot_index": "255-1"})
    await _create_slot(db_session, printer.id, slot_no=1254, name="Ext", custom_fields={"slot_index": "255-254"})
    return printer


@pytest.mark.asyncio
async def test_load_slot_spools_ignores_legacy_external_when_canonical_exists(db_session):
    from app.services.display_service import load_slot_spools

    printer = await _x1c_slots(db_session)
    assert set(await load_slot_spools(db_session, printer.id)) == {(255, 1)}


@pytest.mark.asyncio
async def test_load_slot_spools_keeps_legacy_external_without_canonical(db_session):
    from app.services.display_service import load_slot_spools

    printer = await _x1c_slots(db_session, canonical=False)
    assert set(await load_slot_spools(db_session, printer.id)) == {(255, 0)}


def test_normalize_preserves_trayless_units():
    """A thin status update must not make an already-known AMS disappear."""
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [
                {"id": 0, "temp": 25.0, "humidity": 3, "tray": []},
                {"id": 128, "is_ams_ht": True, "tray": []},
            ],
        }
    )

    assert [(u["ams_id"], u["kind"]) for u in live["ams"]] == [
        (0, "ams"),
        (128, "ams_ht"),
    ]
    assert live["ams"][0]["temperature"] == 25.0
    assert live["ams"][0]["slots"] == []
    assert live["ams"][1]["slots"] == []


def test_top_level_external_data_replaces_embedded_placeholder():
    """H2 status can contain an empty AMS entry and richer vt_tray for the same bay."""
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [{"id": 255, "tray": [{"id": 0}]}],
            "vt_tray": [
                {
                    "id": 254,
                    "tray_type": "PETG",
                    "tray_color": "FF0000FF",
                    "remain": 65,
                }
            ],
        }
    )

    [external] = [u for u in live["ams"] if u["kind"] == "external"]
    assert [s["slot"] for s in external["slots"]] == [0]
    assert external["slots"][0]["has_filament"] is True
    assert external["slots"][0]["material"] == "PETG"
    assert external["slots"][0]["color"] == "#FF0000"
    assert external["slots"][0]["remaining_percent"] == 65


def test_empty_duplicate_does_not_replace_loaded_external_data():
    """Duplicate-source ordering must not let a placeholder erase a loaded bay."""
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [
                {
                    "id": 255,
                    "tray": [
                        {
                            "id": 0,
                            "tray_type": "PLA",
                            "tray_color": "0000FFFF",
                            "remain": 80,
                        }
                    ],
                }
            ],
            "vt_tray": [{"id": 254}],
        }
    )

    [external] = [u for u in live["ams"] if u["kind"] == "external"]
    assert external["slots"][0]["has_filament"] is True
    assert external["slots"][0]["material"] == "PLA"
    assert external["slots"][0]["remaining_percent"] == 80


def test_normalize_bambuddy_status():
    live = normalize_driver_state(BAMBUDDY_STATUS)
    assert live["connected"] is True
    assert live["state"] == "RUNNING"
    assert live["job"]["name"] == "benchy.3mf"
    assert live["job"]["progress"] == 42
    assert live["job"]["layer"] == 57
    assert live["job"]["total_layers"] == 130
    assert live["job"]["remaining_seconds"] == 3720
    assert live["job"]["elapsed_seconds"] is None
    assert live["job"]["filament_grams"] is None
    assert str(live["job"]["eta"]).endswith("+00:00")
    assert live["queue"] is None
    assert live["temperatures"]["nozzle_2"] is None
    assert live["temperatures"]["nozzle_2_target"] is None
    assert live["temperatures"]["nozzle"] == 220 and live["temperatures"]["bed"] == 60
    assert live["active_tray"] == 1
    assert live["hms"] == [{"code": "0x0500", "message": "Nozzle clog"}]
    assert [u["ams_id"] for u in live["ams"]] == [0, 128, 255]
    assert [u["kind"] for u in live["ams"]] == ["ams", "ams_ht", "external"]
    tray0 = live["ams"][0]["slots"][0]
    assert tray0["color"] == "#0000FF" and tray0["rfid"] is True and tray0["remaining_percent"] == 80


def test_job_timing_queue_and_second_nozzle():
    live = normalize_driver_state(
        {
            "state": "RUNNING",
            "job": {
                "name": "box.3mf",
                "progress": 10,
                "remaining_seconds": 60,
                "elapsed_seconds": 30,
                "filament_grams": 12.5,
            },
            "queue": {
                "depth": 2,
                "next": {"name": "lid.3mf", "filament_grams": 4, "print_time_seconds": 90},
            },
            "temperatures": {"nozzle_2": 200, "nozzle_2_target": 210},
        }
    )
    assert live["job"]["elapsed_seconds"] == 30
    assert live["job"]["filament_grams"] == 12.5
    assert str(live["job"]["eta"]).endswith("+00:00")
    assert live["queue"] == {
        "depth": 2,
        "next": {"name": "lid.3mf", "filament_grams": 4.0, "print_time_seconds": 90},
    }
    assert live["temperatures"]["nozzle_2"] == 200
    assert live["temperatures"]["nozzle_2_target"] == 210


def test_profile_base_name_prefers_the_spool_and_prices_what_remains():
    from types import SimpleNamespace

    from app.services.display_service import _spool_swatch

    filament = SimpleNamespace(
        designation="PLA",
        material_type="PLA",
        material_subgroup="galaxy",
        manufacturer_color_name="",
        manufacturer=None,
        filament_colors=[],
        printer_params=[],
        raw_material_weight_g=1000,
        price=20,
        custom_fields={"bambu_profile_base_name": "Filament PLA"},
        finish_type="",
        color_mode="single",
    )
    spool = SimpleNamespace(
        id=1,
        filament=filament,
        remaining_weight_g=500,
        initial_total_weight_g=1250,
        empty_spool_weight_g=250,
        purchase_price=40,
        custom_fields={"bambu_profile_base_name": "Spool PLA"},
        rfid_uid=None,
        rfid_uid_2=None,
        last_used_at=None,
        printer_params=[],
    )
    painted = _spool_swatch(spool, 1)
    assert painted["profile_base_name"] == "Spool PLA"
    assert painted["material_subgroup"] == "galaxy"
    assert painted["remaining_cost"] == 20.0
    spool.custom_fields = {}
    assert _spool_swatch(spool, 1)["profile_base_name"] == "Filament PLA"


def test_normalize_documented_shape():
    live = normalize_driver_state(
        {
            "connected": False,
            "state": "IDLE",
            "job": {"name": "x", "progress": 5, "remaining_seconds": 90},
            "temperatures": {"nozzle": 30, "bed": 25},
            "active_tray": 254,
            "ams": [{"ams_id": 1, "slots": [{"slot": 2, "material": "TPU", "color": "#ABCDEF"}]}],
        }
    )
    assert live["connected"] is False
    assert live["job"]["remaining_seconds"] == 90
    assert live["active_tray"] is None
    assert live["ams"][0]["slots"][0]["color"] == "#ABCDEF"


def test_idle_dry_status_is_not_drying():
    """AMS 2 Pro / HT always send dry_status=0; that is idle, not a cycle."""
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [
                {
                    "id": 0,
                    "dry_status": 0,
                    "dry_time": 0,
                    "dry_target_temp": None,
                    "tray": [{"id": 0, "tray_type": "PLA"}],
                },
                {
                    "id": 128,
                    "is_ams_ht": True,
                    "dry_status": 0,
                    "dry_time": 0,
                    "tray": [{"id": 0, "tray_type": "PLA"}],
                },
            ],
        }
    )
    assert all(u["drying"] is None for u in live["ams"])


def test_active_dry_status_is_drying():
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [
                {
                    "id": 0,
                    "dry_status": 2,
                    "dry_time": 90,
                    "dry_target_temp": 55,
                    "tray": [{"id": 0, "tray_type": "PLA"}],
                }
            ],
        }
    )
    assert live["ams"][0]["drying"] == {"status": 2, "target_temp": 55.0, "time": 90}


@pytest.mark.parametrize(
    ("unit", "model"),
    [
        ({"info": "1001"}, "ams"),
        ({"info": "2002"}, "ams_lite"),
        ({"info": "10001003"}, "ams_2_pro"),
        ({"info": "2104"}, "ams_ht"),
        ({"info": "0005"}, "ams_lite"),  # AMS Lite on an N9, shown as a Lite
        ({"info": 3}, "ams_2_pro"),
        ({"module_type": "n3f"}, "ams_2_pro"),
        ({"module_type": "ams"}, "ams"),
        ({"module_type": "n3s"}, "ams_ht"),
        ({"model": "ams_ht"}, "ams_ht"),
        ({"module_type": "", "info": "1003"}, "ams_2_pro"),
        ({"info": "0000"}, None),
        ({"info": "not-hex"}, None),
        ({"module_type": "something_new"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_ams_model(unit, model):
    assert ams_model(unit) == model


def test_normalize_reports_the_model_of_each_unit():
    """Bits 0-3 of ``info`` name the hardware; the external holder has none."""
    live = normalize_driver_state(
        {
            "connected": True,
            "ams": [
                {"id": 0, "info": "1003", "tray": [{"id": 0, "tray_type": "PLA"}]},
                {"id": 1, "info": "1001", "tray": [{"id": 0, "tray_type": "PETG"}]},
                {"id": 128, "info": "1004", "tray": [{"id": 0, "tray_type": "PA"}]},
                {"id": 2, "tray": [{"id": 0}]},
            ],
            "vt_tray": [{"id": 254, "tray_type": "TPU"}],
        }
    )
    models = {u["ams_id"]: u["model"] for u in live["ams"]}
    assert models == {0: "ams_2_pro", 1: "ams", 2: None, 128: "ams_ht", 255: None}


def test_ams_units_model_reaches_a_board_without_live_trays():
    """A driver without the display hook reports the model in health().ams_units."""
    fm = {
        (0, 0): {"present": True, "material": "PLA", "color": "#111111"},
        (1, 0): {"present": True, "material": "PETG", "color": "#222222"},
    }
    out = build_printer_display(
        _P(name="X1C"),
        fm,
        {
            "connected": True,
            "ams": [],
            "ams_units": [
                {"ams_id": 0, "humidity": 16, "temp": 26.8, "module_type": "n3f"},
                {"ams_id": 1, "humidity": 20, "temp": 25.0},
            ],
        },
    )
    assert [(u["ams_id"], u["model"]) for u in out["ams"]] == [(0, "ams_2_pro"), (1, None)]
    assert slots_only(out)["ams"][0]["model"] == "ams_2_pro"


def test_normalize_ht_tray_now_is_unit_id():
    """H2D reports AMS-HT as tray_now=128, not ams*4+slot."""
    live = normalize_driver_state({"connected": True, "tray_now": 128, "ams": []})
    assert live["active_tray"] == 128


class _P:
    def __init__(self, id=11, name="P2S", driver_key="bambuddy"):
        self.id, self.name, self.driver_key = id, name, driver_key


def test_ams_units_climate_fills_filaman_only_board():
    fm = {(0, 0): {"present": True, "material": "PLA", "color": "#111111"}}
    out = build_printer_display(
        _P(name="X1C"),
        fm,
        {"connected": True, "ams": [], "ams_units": [{"ams_id": 0, "humidity": 16, "temp": 26.8}]},
    )
    assert out["ams"][0]["humidity"] == 16
    assert out["ams"][0]["temperature"] == 26.8


def test_unlinked_ht_meta_fills_empty_live_unit():
    """H2C HT often has driver tray_type in assignment.meta but no FilaMan spool.

    A thin status still lists the HT unit (climate / empty tray[]), which used
    to paint an empty HT1/HT2 while the printer page showed PLA.
    """
    fm = {
        (128, 0): {"present": True, "material": "PLA", "color": "#00FF00"},
        (129, 1): {"present": True, "material": "PETG", "color": "#0000FF"},
    }
    status = {
        "connected": True,
        "ams": [
            {"id": 128, "is_ams_ht": True, "temp": 45.0, "humidity": 2, "tray": []},
            {"id": 129, "is_ams_ht": True, "temp": 40.0, "humidity": 1, "tray": []},
        ],
    }
    out = build_printer_display(_P(name="H2C"), fm, status)
    hts = [u for u in out["ams"] if u["kind"] == "ams_ht"]
    assert [(u["label"], u["slots"][0]["material"], u["slots"][0]["empty"]) for u in hts] == [
        ("HT1", "PLA", False),
        ("HT2", "PETG", False),
    ]
    assert all(len(u["slots"]) == 1 and u["slots"][0]["slot"] == 0 for u in hts)


def test_ht_tray_now_marks_ht_bay():
    status = {
        "connected": True,
        "gcode_state": "RUNNING",
        "tray_now": 128,
        "ams": {
            "ams": [
                {"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF"}]},
                {"id": 128, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]},
            ]
        },
    }
    out = build_printer_display(_P(), {}, status)
    assert out["active"] == {"ams_id": 128, "slot": 0}
    ht = next(u for u in out["ams"] if u["ams_id"] == 128)
    assert ht["slots"][0]["active"] is True
    assert out["ams"][0]["slots"][0]["active"] is False


def test_extruder_slots_select_active_nozzle_over_slot_only_tray_now():
    """Dual-nozzle H2D tray_now is often just 0–3; Bambuddy already decoded the bay."""
    status = {
        "connected": True,
        "gcode_state": "RUNNING",
        "tray_now": 3,
        "active_extruder": 1,
        "extruder_slots": {
            "0": {"ams_id": 0, "slot_id": 3, "has_filament": True},
            "1": {"ams_id": 128, "slot_id": 0, "has_filament": True},
        },
        "ams": {
            "ams": [
                {"id": 0, "tray": [{"id": 3, "tray_type": "PLA", "tray_color": "111111FF"}]},
                {"id": 128, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]},
            ]
        },
    }
    out = build_printer_display(_P(), {}, status)
    assert out["active"] == {"ams_id": 128, "slot": 0}
    assert next(u for u in out["ams"] if u["ams_id"] == 128)["slots"][0]["active"] is True
    assert out["ams"][0]["slots"][3]["active"] is False


def test_build_without_driver_state_uses_assignments_only():
    fm = {(0, 1): {"present": True, "spool_id": 5, "material": "PLA", "color": "#F8A813", "color_name": "Orange",
                   "manufacturer": "SUNLU", "filament": "PLA Plus", "remaining_percent": 50, "remaining_grams": 500,
                   "nozzle_min": 190, "nozzle_max": 230, "rfid": True, "last_used": None}}
    out = build_printer_display(_P(), fm, None)
    assert out["connected"] is None and out["job"] is None and out["state"] == "unknown"
    assert [u["label"] for u in out["ams"]] == ["AMS A"]
    slots = out["ams"][0]["slots"]
    assert [s["label"] for s in slots] == ["A1", "A2", "A3", "A4"]
    assert slots[1]["empty"] is False and slots[1]["spool_id"] == 5 and slots[1]["remaining_source"] == "filaman"
    assert slots[0]["empty"] is True and slots[0]["color"] == "#202020"
    assert out["active"] is None


def test_build_merges_live_and_filaman_and_marks_backup():
    fm = {
        (0, 1): {"present": True, "spool_id": 5, "material": "PLA", "color": "#F8A813", "color_name": "Orange",
                 "manufacturer": "SUNLU", "filament": "PLA Plus", "remaining_percent": 50, "remaining_grams": 500,
                 "nozzle_min": None, "nozzle_max": None, "rfid": False, "last_used": None},
        (0, 3): {"present": True, "spool_id": 6, "material": "PLA", "color": "#F8A813", "color_name": "Orange",
                 "manufacturer": "SUNLU", "filament": "PLA Plus", "remaining_percent": 90, "remaining_grams": 900,
                 "nozzle_min": None, "nozzle_max": None, "rfid": False, "last_used": None},
    }
    out = build_printer_display(_P(), fm, BAMBUDDY_STATUS)
    assert out["connected"] is True and out["job"]["progress"] == 42
    assert [u["label"] for u in out["ams"]] == ["AMS A", "HT1", "External"]
    ext = out["ams"][2]
    assert ext["kind"] == "external" and [s["label"] for s in ext["slots"]] == ["Ext"] and ext["slots"][0]["empty"]
    a = out["ams"][0]["slots"]
    # slot 0: printer sees PETG, FilaMan has no spool -> non-empty, printer remaining
    assert a[0]["empty"] is False and a[0]["spool_id"] is None
    assert a[0]["material"] == "PETG" and a[0]["remaining_source"] == "printer" and a[0]["remaining_percent"] == 80
    # slot 1: FilaMan spool wins over tray data, active via tray_now
    assert a[1]["spool_id"] == 5 and a[1]["remaining_percent"] == 50 and a[1]["active"] is True
    assert out["active"] == {"ams_id": 0, "slot": 1}
    # backups: A2 and A4 share PLA orange
    assert a[1]["backup_of"] == "A4" and a[3]["backup_of"] == "A2"
    # HT unit: single slot, label HT1
    ht = out["ams"][1]
    assert ht["kind"] == "ams_ht" and [s["label"] for s in ht["slots"]] == ["HT1"]
    assert any(al["id"] == "hms-0x0500" for al in out["alerts"])


def test_slots_projection_and_etag_ignore_timestamp():
    out = build_printer_display(_P(), {}, BAMBUDDY_STATUS)
    small = slots_only(out)
    assert set(small) == {"id", "name", "connected", "state", "active", "ams"}
    assert set(small["ams"][0]["slots"][0]) == {"slot", "label", "empty", "active", "extruder", "color", "material", "remaining_percent", "spool_id"}
    a = {"schema_version": SCHEMA_VERSION, "generated_at": "t1", "printers": [out]}
    b = {"schema_version": SCHEMA_VERSION, "generated_at": "t2", "printers": [out]}
    assert compute_etag(a) == compute_etag(b)


# ---------------------------------------------------------------------------
# endpoint
# ---------------------------------------------------------------------------


class TestDisplayEndpoint:
    async def test_requires_auth(self, client):
        response = await client.get("/api/v1/display")
        assert response.status_code == 401

    async def test_unlinked_ht_assignment_meta_populates_board(self, auth_client, db_session):
        client, _ = auth_client
        printer = await _create_printer(db_session, name="H2C", driver_key="bambuddy")
        slot = await _create_slot(
            db_session,
            printer.id,
            slot_no=512,
            name="AMS HT 1 Slot 1",
            custom_fields={"slot_index": "128-0"},
        )
        slot.assignment = PrinterSlotAssignment(
            present=True,
            meta={"tray_type": "PLA", "tray_color": "00FF00FF", "nozzle_temp_min": 190, "nozzle_temp_max": 220},
        )
        db_session.add(slot.assignment)
        await db_session.commit()

        response = await client.get("/api/v1/display")
        assert response.status_code == 200, response.text
        [p] = response.json()["printers"]
        ht = next(u for u in p["ams"] if u["kind"] == "ams_ht")
        bay = ht["slots"][0]
        assert bay["empty"] is False
        assert bay["material"] == "PLA"
        assert bay["color"] == "#00FF00"
        assert bay["spool_id"] is None
        assert bay["nozzle_min"] == 190 and bay["nozzle_max"] == 220

    async def test_user_gets_board_from_assignments(self, auth_client, db_session):
        client, _ = auth_client
        printer, spool = await _printer_with_spool(db_session)

        response = await client.get("/api/v1/display")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["schema_version"] == SCHEMA_VERSION
        [p] = body["printers"]
        assert p["id"] == printer.id and p["name"] == "P2S" and p["connected"] is None
        slot = p["ams"][0]["slots"][1]
        assert slot["spool_id"] == spool.id
        assert slot["manufacturer"] == "SUNLU" and slot["color_name"] == "Oak"
        assert slot["remaining_grams"] == 500
        assert slot["remaining_percent"] == 50 and slot["rfid"] is True
        assert slot["label"] == "A2"
        assert slot["nozzle_min"] is None and slot["nozzle_max"] is None

    async def test_nozzle_temps_come_from_printer_params(self, auth_client, db_session):
        client, _ = auth_client
        printer, spool = await _printer_with_spool(db_session)
        db_session.add_all(
            [
                FilamentPrinterParam(
                    filament_id=spool.filament_id,
                    printer_id=printer.id,
                    param_key="bambu_nozzle_temp_min",
                    param_value="190",
                ),
                FilamentPrinterParam(
                    filament_id=spool.filament_id,
                    printer_id=printer.id,
                    param_key="bambu_nozzle_temp_max",
                    param_value="230",
                ),
                SpoolPrinterParam(
                    spool_id=spool.id,
                    printer_id=printer.id,
                    param_key="bambu_nozzle_temp_max",
                    param_value="240",
                ),
            ]
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert response.status_code == 200, response.text
        slot = response.json()["printers"][0]["ams"][0]["slots"][1]
        assert slot["nozzle_min"] == 190
        assert slot["nozzle_max"] == 240

    async def test_remaining_percent_falls_back_to_filament_net_weight(self, auth_client, db_session):
        client, _ = auth_client
        printer, spool = await _printer_with_spool(db_session)
        spool.initial_total_weight_g = None
        spool.remaining_weight_g = 250.0
        filament = await db_session.get(Filament, spool.filament_id)
        filament.raw_material_weight_g = 1000.0
        await db_session.commit()

        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert response.status_code == 200, response.text
        slot = response.json()["printers"][0]["ams"][0]["slots"][1]
        assert slot["remaining_percent"] == 25 and slot["remaining_grams"] == 250

    async def test_etag_304_and_slots_projection(self, auth_client, db_session):
        client, _ = auth_client
        await _printer_with_spool(db_session)

        first = await client.get("/api/v1/display", params={"fields": "slots"})
        assert first.status_code == 200
        etag = first.headers["etag"]
        assert set(first.json()["printers"][0]) == {"id", "name", "connected", "state", "active", "ams"}

        again = await client.get("/api/v1/display", params={"fields": "slots"}, headers={"If-None-Match": etag})
        assert again.status_code == 304
        assert again.headers["etag"] == etag

    async def test_driver_live_state_is_merged(self, auth_client, db_session, display_store, drivers):
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)

        class Driver:
            async def get_display_state(self):
                return BAMBUDDY_STATUS

        drivers[printer.id] = Driver()
        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert response.status_code == 200, response.text
        [p] = response.json()["printers"]
        assert p["connected"] is True and p["job"]["name"] == "benchy.3mf"
        assert p["active"] == {"ams_id": 0, "slot": 1}
        assert p["ams"][0]["slots"][1]["active"] is True

    async def test_unknown_printer_404(self, auth_client):
        client, _ = auth_client
        response = await client.get("/api/v1/display/printers/9999")
        assert response.status_code == 404

    async def test_device_token_with_scope(self, auth_client, db_session):
        client, csrf = auth_client
        await _printer_with_spool(db_session)
        await _create_device(db_session, device_code="DISP01", scopes=["display:read"])
        token, _ = await _register_device(client, "DISP01", csrf)
        client.cookies.clear()  # drop the admin session: authenticate as the device only

        response = await client.get("/api/v1/display", headers=_device_headers(token))
        assert response.status_code == 200, response.text
        assert response.json()["printers"][0]["ams"][0]["slots"][1]["spool_id"] is not None

    async def test_device_token_without_scope_is_forbidden(self, auth_client, db_session):
        client, csrf = auth_client
        await _create_device(db_session, device_code="DISP02", scopes=["spools:read"])
        token, _ = await _register_device(client, "DISP02", csrf)
        client.cookies.clear()  # drop the admin session: authenticate as the device only

        response = await client.get("/api/v1/display", headers=_device_headers(token))
        assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# drivers across workers
# ---------------------------------------------------------------------------


class _HealthOnlyDriver:
    """A driver like the Bambu Lab one: no display hook, but a health() dict."""

    driver_key = "bambulab"

    def __init__(self, connected=True):
        self._connected = connected

    def health(self):
        return {
            "driver_key": self.driver_key,
            "running": True,
            "connected": self._connected,
            "ams_units": [{"ams_id": 0, "humidity": 6, "temp": 24.4, "tray_count": 4}],
        }


@pytest.fixture
def display_store(tmp_path, monkeypatch):
    store = SharedStateStore(lambda: tmp_path / "display.json")
    monkeypatch.setattr(display_api, "shared_display_store", store)
    return store


@pytest.fixture
def drivers(monkeypatch):
    """Own the driver registry for the test, and hand back a plain dict."""
    from app.plugins.manager import plugin_manager

    registry: dict[int, object] = {}
    monkeypatch.setattr(plugin_manager, "drivers", registry)
    return registry


class TestDriverStateAcrossWorkers:
    async def test_driver_without_the_hook_still_gives_connected_and_climate(
        self, auth_client, db_session, display_store, drivers
    ):
        """health() carries both, and the display service already reads that shape."""
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)
        drivers[printer.id] = _HealthOnlyDriver()

        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert response.status_code == 200, response.text
        [p] = response.json()["printers"]
        assert p["connected"] is True
        assert p["ams"][0]["temperature"] == 24.4
        assert p["ams"][0]["humidity"] == 6

    async def test_worker_without_drivers_serves_the_snapshot(
        self, auth_client, db_session, display_store, drivers
    ):
        """The primary publishes; a worker with an empty registry still answers."""
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)

        drivers[printer.id] = _HealthOnlyDriver()
        primary = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert primary.json()["printers"][0]["connected"] is True

        display_store.publish({printer.id: drivers[printer.id].health()})
        drivers.clear()  # this worker never loaded a driver
        secondary = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert secondary.status_code == 200, secondary.text
        [p] = secondary.json()["printers"]
        assert p["connected"] is True
        assert p["ams"][0]["temperature"] == 24.4
        assert p["ams"][0]["humidity"] == 6

    async def test_stopped_driver_stops_looking_live(
        self, auth_client, db_session, display_store, drivers
    ):
        """Clearing the snapshot is what a driver stop does, on every worker."""
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)
        drivers[printer.id] = _HealthOnlyDriver()
        await client.get(f"/api/v1/display/printers/{printer.id}")

        drivers.clear()
        display_store.clear(printer.id)

        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        [p] = response.json()["printers"]
        assert p["connected"] is None
        assert p["ams"][0]["temperature"] is None
        assert p["ams"][0]["slots"][1]["spool_id"] is not None  # the board still stands

    async def test_health_only_driver_leaves_job_and_temperatures_null(
        self, auth_client, db_session, display_store, drivers
    ):
        """health() knows nothing about the job, so those stay null, not empty shells."""
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)
        drivers[printer.id] = _HealthOnlyDriver()

        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        [p] = response.json()["printers"]
        assert p["temperatures"] is None
        assert p["job"] is None

    async def test_disconnected_driver_is_reported_offline_not_unknown(
        self, auth_client, db_session, display_store, drivers
    ):
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)
        drivers[printer.id] = _HealthOnlyDriver(connected=False)

        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        assert response.json()["printers"][0]["connected"] is False

    async def test_a_throwing_driver_costs_freshness_not_contents(
        self, auth_client, db_session, display_store, drivers
    ):
        client, _ = auth_client
        printer, _ = await _printer_with_spool(db_session)
        driver = _HealthOnlyDriver()
        drivers[printer.id] = driver
        display_store.publish({printer.id: driver.health()})

        def boom():
            raise RuntimeError("driver fell over")

        driver.health = boom
        response = await client.get(f"/api/v1/display/printers/{printer.id}")
        [p] = response.json()["printers"]
        assert p["connected"] is True
        assert p["ams"][0]["temperature"] == 24.4

    async def test_a_real_board_fits_into_the_block(self, display_store):
        """Four AMS with sixteen trays must not trip the payload-size guard."""
        unit = lambda i: {
            "id": i,
            "temp": 24.4,
            "humidity": 6,
            "tray": [
                {
                    "id": t,
                    "tray_type": "PLA",
                    "tray_color": "F8A813FF",
                    "tray_sub_brands": "Matte - Charcoal (11101)",
                    "remain": 80,
                    "tag_uid": "0000000000000000",
                    "tray_uuid": "00000000000000000000000000000000",
                    "nozzle_temp_min": 190,
                    "nozzle_temp_max": 300,
                }
                for t in range(4)
            ],
        }
        state = {"connected": True, "ams": {"ams": [unit(i) for i in range(4)]}}
        display_store.publish({n: state for n in range(1, 5)})
        assert display_store.read(3) == state


async def test_display_collection_handles_driver_removed_during_await():
    from app.plugins.manager import PluginManager

    manager = PluginManager()

    class RemovedDriver:
        async def get_display_state(self):
            manager.drivers.pop(1)
            return {"connected": True}

    manager.drivers.update({1: RemovedDriver(), 2: _HealthOnlyDriver()})
    assert set(await manager.get_display_states()) == {2}


async def test_all_printer_polls_batch_snapshot_io(auth_client, db_session, display_store, drivers, monkeypatch):
    from unittest.mock import Mock

    client, _ = auth_client
    first, _ = await _printer_with_spool(db_session)
    second = await _create_printer(db_session, name="Second", driver_key="bambuddy")
    drivers.update({first.id: _HealthOnlyDriver(), second.id: _HealthOnlyDriver()})
    display_store.publish({printer_id: driver.health() for printer_id, driver in drivers.items()})
    load = Mock(wraps=display_store._load)
    write = Mock(wraps=display_store._write)
    monkeypatch.setattr(display_store, "_load", load)
    monkeypatch.setattr(display_store, "_write", write)
    response = await client.get("/api/v1/display")
    assert response.status_code == 200 and all(p["connected"] for p in response.json()["printers"])
    write.assert_not_called()
    load.assert_called_once()

    drivers.clear()
    load.reset_mock()
    write.reset_mock()
    response = await client.get("/api/v1/display")
    assert response.status_code == 200 and all(p["connected"] for p in response.json()["printers"])
    load.assert_called_once()
    write.assert_not_called()


async def test_stalled_display_driver_does_not_hide_healthy_driver(monkeypatch):
    import asyncio

    from app.plugins import manager as driver_manager

    class StalledDriver:
        async def get_display_state(self):
            await asyncio.Future()

    manager = driver_manager.PluginManager()
    manager.drivers.update({1: StalledDriver(), 2: _HealthOnlyDriver()})
    monkeypatch.setattr(driver_manager, "_DISPLAY_STATE_TIMEOUT", 0.01, raising=False)

    states = await asyncio.wait_for(manager.get_display_states(), 0.25)
    assert set(states) == {2}
    assert states[2]["connected"] is True


async def test_healthy_display_poll_does_not_wait_for_another_printer(display_store, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app.models import Printer
    from app.plugins.manager import plugin_manager

    slow_started, release = asyncio.Event(), asyncio.Event()

    async def collect(ids):
        if list(ids) == [1]:
            slow_started.set()
            await release.wait()
            return {1: {"connected": False}}
        return {2: {"connected": True}}

    build = AsyncMock()
    monkeypatch.setattr(plugin_manager, "get_display_states", collect)
    monkeypatch.setattr(display_api, "build_display", build)
    slow = asyncio.create_task(display_api._display_payload(None, [Printer(id=1)], "full"))
    try:
        await asyncio.wait_for(slow_started.wait(), 1)
        await asyncio.wait_for(display_api._display_payload(None, [Printer(id=2)], "full"), 0.1)
        assert build.call_args.args[2][2] == {"connected": True}
    finally:
        release.set()
        await slow


async def test_direct_display_poll_leaves_the_background_snapshot_intact(display_store, monkeypatch):
    from unittest.mock import AsyncMock

    from app.models import Printer
    from app.plugins.manager import plugin_manager

    display_store.publish({1: {"connected": True}})
    monkeypatch.setattr(plugin_manager, "get_display_states", AsyncMock(return_value={1: {"connected": False}}))
    build = AsyncMock()
    monkeypatch.setattr(display_api, "build_display", build)

    await display_api._display_payload(None, [Printer(id=1)], "full")

    assert build.call_args.args[2][1] == {"connected": False}
    assert display_store.read(1) == {"connected": True}


async def test_invalid_display_state_does_not_prevent_healthy_snapshot():
    from app.plugins.manager import PluginManager

    class InvalidDriver:
        async def get_display_state(self):
            return {"connected": True, "unexpected": object()}

    manager = PluginManager()
    manager.drivers.update({1: InvalidDriver(), 2: _HealthOnlyDriver()})
    assert set(await manager.get_display_states()) == {2}


async def test_cancelled_driver_does_not_stop_display_snapshot_refresh(tmp_path, monkeypatch):
    import asyncio

    from app import main
    from app.plugins.manager import PluginManager

    class CancelledDriver:
        async def get_display_state(self):
            raise asyncio.CancelledError

    manager = PluginManager()
    manager.drivers.update({1: CancelledDriver(), 2: _HealthOnlyDriver()})
    store = SharedStateStore(lambda: tmp_path / "display.json")
    monkeypatch.setattr(main, "plugin_manager", manager)
    monkeypatch.setattr(main, "shared_display_store", store)
    monkeypatch.setattr(main, "_is_primary", True)

    async def end_cycle(_interval):
        assert store.read(1) is None
        assert store.read(2)["connected"] is True
        raise asyncio.CancelledError

    monkeypatch.setattr(main.asyncio, "sleep", end_cycle)
    with pytest.raises(asyncio.CancelledError):
        await main._display_snapshot_loop()
    assert store.read(2)["connected"] is True


async def test_cancelled_display_poll_preserves_shared_getter_until_driver_stops():
    import asyncio

    from app.plugins.manager import PluginManager

    started, cleaned = asyncio.Event(), asyncio.Event()

    class PendingDriver:
        async def get_display_state(self):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()

        async def stop(self):
            assert cleaned.is_set()

    manager = PluginManager()
    manager.drivers[1] = PendingDriver()
    task = asyncio.create_task(manager.get_display_states())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not cleaned.is_set()
    await manager.stop_printer(1)
    assert cleaned.is_set()


async def test_stuck_display_getter_does_not_block_other_results_or_spawn_replacements(monkeypatch):
    import asyncio

    from app.plugins import manager as driver_manager

    release, cancelling = asyncio.Event(), asyncio.Event()
    starts = 0
    calls = []

    class StuckDriver:
        async def get_display_state(self):
            nonlocal starts
            starts += 1
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelling.set()

        async def stop(self):
            calls.append("stopped")

    manager = driver_manager.PluginManager()
    manager.drivers.update({1: StuckDriver(), 2: _HealthOnlyDriver()})
    monkeypatch.setattr(driver_manager, "_DISPLAY_STATE_TIMEOUT", 0.01)
    collecting = asyncio.create_task(manager.get_display_states())
    stopping = None
    try:
        done, _ = await asyncio.wait({collecting}, timeout=0.2)
        assert collecting in done
        assert set(collecting.result()) == {2}
        assert set(await manager.get_display_states()) == {2}
        assert starts == 1
        stopping = asyncio.create_task(manager.stop_printer(1))
        await asyncio.wait_for(cancelling.wait(), 1)
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        release.set()
        await collecting
        if stopping is not None:
            await stopping
    assert calls == ["stopped"]


async def test_timed_out_display_getter_cannot_return_late_state_to_another_poll(monkeypatch):
    import asyncio

    from app.plugins import manager as driver_manager

    started, cancelling, release = (asyncio.Event() for _ in range(3))

    class LateDriver:
        async def get_display_state(self):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()
                cancelling.set()
                await release.wait()
                return {"connected": True}

    manager = driver_manager.PluginManager()
    manager.drivers[1] = LateDriver()
    monkeypatch.setattr(driver_manager, "_DISPLAY_STATE_TIMEOUT", 0.02)
    first = asyncio.create_task(manager.get_display_states())
    await asyncio.wait_for(started.wait(), 1)
    monkeypatch.setattr(driver_manager, "_DISPLAY_STATE_TIMEOUT", 1)
    second = asyncio.create_task(manager.get_display_states())
    try:
        await asyncio.wait_for(cancelling.wait(), 1)
        assert await first == {}
    finally:
        release.set()
    assert await second == {}


async def test_display_collection_detaches_validated_state():
    from datetime import UTC, datetime

    from app.plugins.manager import PluginManager

    cached = {"connected": True}

    class CachedDriver:
        async def get_display_state(self):
            return cached

    class UpdatingDriver:
        async def get_display_state(self):
            cached["updated_at"] = datetime.now(UTC)
            return {"connected": True}

    manager = PluginManager()
    manager.drivers.update({1: CachedDriver(), 2: UpdatingDriver()})
    assert await manager.get_display_states() == {
        1: {"connected": True},
        2: {"connected": True},
    }


def _x1c_with_external(vt: dict) -> dict:
    return {"connected": True, "gcode_state": "IDLE", "ams": {"ams": []}, "vt_tray": [vt]}


def test_external_spool_entered_by_hand_has_no_fill_level():
    """Bambu sends remain 0 and a tray_uuid of 32 zeros for a spool without a chip."""
    out = build_printer_display(_P(), {}, _x1c_with_external({
        "id": 255, "tray_type": "PETG", "tray_color": "FCE300FF", "remain": 0,
        "tray_uuid": "00000000000000000000000000000000", "tag_uid": "0000000000000000",
    }))
    slot = next(u for u in out["ams"] if u["kind"] == "external")["slots"][0]
    assert slot["material"] == "PETG"
    assert slot["remaining_percent"] is None
    assert slot["remaining_source"] is None
    assert slot["rfid"] is False


def test_rfid_spool_reading_empty_stays_empty():
    out = build_printer_display(_P(), {}, _x1c_with_external({
        "id": 255, "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 0,
        "tray_uuid": "D12461A84CE04762A1B2C3D4E5F60718", "tag_uid": "15B4B7A400000000",
    }))
    slot = next(u for u in out["ams"] if u["kind"] == "external")["slots"][0]
    assert slot["remaining_percent"] == 0
    assert slot["remaining_source"] == "printer"
    assert slot["rfid"] is True


def test_a_driver_reporting_remaining_percent_is_taken_at_its_word():
    out = build_printer_display(_P(), {}, _x1c_with_external({
        "id": 255, "material": "PLA", "color": "#FFFFFF", "remaining_percent": 0,
    }))
    slot = next(u for u in out["ams"] if u["kind"] == "external")["slots"][0]
    assert slot["remaining_percent"] == 0


def test_ams_tray_without_chip_has_no_fill_level():
    status = {"connected": True, "ams": {"ams": [{"id": 0, "tray": [
        {"id": 0, "tray_type": "PLA", "tray_color": "111111FF", "remain": 0,
         "tray_uuid": "00000000000000000000000000000000"},
        {"id": 1, "tray_type": "PLA", "tray_color": "222222FF", "remain": -1},
    ]}]}}
    slots = build_printer_display(_P(), {}, status)["ams"][0]["slots"]
    assert slots[0]["remaining_percent"] is None
    assert slots[1]["remaining_percent"] is None


def test_bambuddy_shape_without_chip_has_no_fill_level():
    """Bambuddy turns zero ids into None and defaults remain to 0."""
    out = build_printer_display(_P(), {}, _x1c_with_external({
        "id": 254, "tray_type": "PETG", "tray_color": "FCE300FF", "remain": 0,
        "tray_uuid": None, "tag_uid": None,
    }))
    slot = next(u for u in out["ams"] if u["kind"] == "external")["slots"][0]
    assert slot["remaining_percent"] is None
    assert slot["rfid"] is False


def test_chip_id_forms():
    from app.services.display_service import _chip_id_present
    for absent in (None, "", 0, 0.0, "0", " 0000 ", "0" * 32, "0x0000", "00:00:00:00",
                   "00000000-0000-0000-0000-000000000000", False):
        assert _chip_id_present(absent) is False, absent
    for present in ("D12461A84CE04762", "15:B4:B7:A4", 12345):
        assert _chip_id_present(present) is True, present

def _h2d_status(extruder_slots, active_extruder=1):
    return {
        "connected": True,
        "gcode_state": "RUNNING",
        "active_extruder": active_extruder,
        "extruder_slots": extruder_slots,
        "ams": {
            "ams": [
                {"id": 0, "tray": [{"id": n, "tray_type": "PLA", "tray_color": "111111FF"} for n in range(4)]},
                {"id": 1, "tray": [{"id": n, "tray_type": "PETG", "tray_color": "FFFFFFFF"} for n in range(4)]},
            ]
        },
        "vt_tray": [{"id": 254, "tray_type": "TPU", "tray_color": "FF0000FF"}],
    }


@pytest.mark.parametrize("active_extruder", [0, 1])
def test_each_loaded_slot_names_its_hotend(active_extruder):
    """Both hotends hold filament; tray_now could only ever name one of them."""
    out = build_printer_display(_P(), {}, _h2d_status({
        "0": {"ams_id": 0, "slot_id": 2, "has_filament": True},
        "1": {"ams_id": 1, "slot_id": 0, "has_filament": True},
    }, active_extruder=active_extruder))
    ams_a, ams_b = out["ams"][0]["slots"], out["ams"][1]["slots"]
    assert ams_a[2]["extruder"] == "right"
    assert ams_b[0]["extruder"] == "left"
    assert [s["extruder"] for s in ams_a if s["slot"] != 2] == [None, None, None]
    assert out["active"] == ({"ams_id": 0, "slot": 2} if active_extruder == 0 else {"ams_id": 1, "slot": 0})


@pytest.mark.parametrize("active_extruder, active_slot", [(1, 0), (0, 1)])
def test_external_spools_name_their_hotend(active_extruder, active_slot):
    """Both holders loaded: 254 feeds the left hotend, 255 the right one."""
    out = build_printer_display(_P(), {}, _h2d_status({
        "0": {"ams_id": 255, "slot_id": 0, "has_filament": True},
        "1": {"ams_id": 254, "slot_id": 0, "has_filament": True},
    }, active_extruder=active_extruder) | {"vt_tray": [{"id": 254, "tray_type": "TPU", "tray_color": "FF0000FF"},
                      {"id": 255, "tray_type": "PLA", "tray_color": "00FF00FF"}]})
    external = next(u for u in out["ams"] if u["kind"] == "external")
    assert [(s["slot"], s["extruder"]) for s in external["slots"]] == [(0, "left"), (1, "right")]
    assert all(s["extruder"] is None for u in out["ams"] if u["kind"] == "ams" for s in u["slots"])
    assert out["active"] == {"ams_id": 255, "slot": active_slot}
    assert [s["slot"] for s in external["slots"] if s["active"]] == [active_slot]
    assert slots_only(out)["active"] == out["active"]


@pytest.mark.parametrize("sentinel", [254, 255])
def test_scalar_external_sentinel_does_not_identify_an_active_holder(sentinel):
    out = build_printer_display(_P(), {}, _h2d_status({}) | {"tray_now": sentinel})
    assert out["active"] is None
    assert not any(slot["active"] for unit in out["ams"] for slot in unit["slots"])


@pytest.mark.parametrize("slot_id", [27, 255])
def test_unresolved_external_pair_does_not_select_stale_scalar_tray(slot_id):
    status = _h2d_status({"0": {"ams_id": 255, "slot_id": slot_id, "has_filament": True}}, active_extruder=0)
    status["tray_now"] = 0
    status["vt_tray"].append({"id": 255, "tray_type": "PLA", "tray_color": "00FF00FF"})
    out = build_printer_display(_P(), {}, status)
    assert normalize_driver_state(status)["active_tray"] is None
    assert out["active"] is None
    assert all(slot["extruder"] is None for unit in out["ams"] if unit["kind"] == "external" for slot in unit["slots"])


def test_single_reported_external_holder_keeps_its_explicit_activity():
    status = _h2d_status({"0": {"ams_id": 255, "slot_id": 0, "has_filament": True}}, active_extruder=0)
    status["vt_tray"][0]["active"] = True
    status["ams"]["ams"][0]["tray"][0]["active"] = True
    out = build_printer_display(_P(), {}, status)
    assert out["active"] == {"ams_id": 255, "slot": 0}
    external = next(unit for unit in out["ams"] if unit["kind"] == "external")
    assert external["slots"][0]["extruder"] is None


@pytest.mark.parametrize("known_dual", [False, True])
def test_external_mapping_does_not_guess_from_stale_opposite_holder(known_dual):
    status = _h2d_status({"0": {"ams_id": 255, "slot_id": 0, "has_filament": True}}, active_extruder=0)
    status["vt_tray"][0]["active"] = True
    if known_dual:
        status["extruder_slots"]["1"] = {"ams_id": 254, "slot_id": 0, "has_filament": False}
    else:
        status["vt_tray"].append({"id": 255, "tray_type": "", "tray_color": ""})
    out = build_printer_display(_P(), {}, status)
    assert out["active"] is None


@pytest.mark.parametrize("evidence", ["inventory", "deputy", "second_nozzle", "second_nozzle_target", "other_external_unit"])
def test_external_flag_fallback_does_not_override_known_dual_evidence(evidence):
    status = _h2d_status({"0": {"ams_id": 255, "slot_id": 0, "has_filament": True}}, active_extruder=0)
    status["vt_tray"][0]["active"] = True
    inventory = {}
    if evidence == "inventory":
        inventory[(255, 1)] = {"spool_id": 42, "material": "TPU", "present": True}
    elif evidence == "deputy":
        status["extruder_slots"]["1"] = status["extruder_slots"].pop("0")
        status["active_extruder"] = 1
    elif evidence == "other_external_unit":
        status["ams"]["ams"].append({"id": 5, "is_external": True, "tray": [{
            "id": 0, "tray_type": "PLA", "active": True,
        }]})
        status["vt_tray"].append({"id": 255, "tray_type": "PLA"})
    else:
        key = "nozzle_2" if evidence == "second_nozzle" else "nozzle_2_target"
        status["temperatures"] = {key: 231}
    out = build_printer_display(_P(), inventory, status)
    assert out["active"] == ({"ams_id": 255, "slot": 1} if inventory or evidence == "other_external_unit" else None)
    external = next(unit for unit in out["ams"] if unit["kind"] == "external")
    assert external["slots"][0]["extruder"] is None


@pytest.mark.parametrize("ams_id, slot_id", [(130, 2), (131, 3), (134, 2), (135, 3), (130, 4)])
def test_native_ht_local_tray_ids_select_its_only_bay(ams_id, slot_id):
    status = _h2d_status({"1": {"ams_id": ams_id, "slot_id": slot_id, "has_filament": True}})
    status["ams"]["ams"].append({"id": ams_id, "tray": [{
        "id": slot_id, "tray_type": "PA", "tray_color": "333333FF",
    }]})
    out = build_printer_display(_P(), {}, status)
    ht = next(unit for unit in out["ams"] if unit["ams_id"] == ams_id)
    assert out["active"] == {"ams_id": ams_id, "slot": 0}
    assert ht["slots"][0]["extruder"] == "left"


def test_a_hotend_without_filament_marks_nothing():
    out = build_printer_display(_P(), {}, _h2d_status({
        "0": {"ams_id": 0, "slot_id": 1, "has_filament": False},
    }))
    assert out["ams"][0]["slots"][1]["extruder"] is None


def test_single_nozzle_printer_has_no_extruder():
    status = {"connected": True, "tray_now": 1,
              "ams": {"ams": [{"id": 0, "tray": [{"id": 1, "tray_type": "PLA", "tray_color": "111111FF"}]}]}}
    out = build_printer_display(_P(), {}, status)
    assert out["ams"][0]["slots"][1]["active"] is True
    assert all(s["extruder"] is None for s in out["ams"][0]["slots"])


def test_slots_projection_carries_the_extruder():
    out = build_printer_display(_P(), {}, _h2d_status({"1": {"ams_id": 0, "slot_id": 3, "has_filament": True}}))
    assert slots_only(out)["ams"][0]["slots"][3]["extruder"] == "left"


def test_ams_ht_reported_as_tray_1_names_its_hotend():
    """Legacy HT numbering: the hotend feeds (128, 1), the board shows the bay as slot 0."""
    status = _h2d_status({"0": {"ams_id": 128, "slot_id": 1, "has_filament": True}}, active_extruder=0)
    status["ams"]["ams"].append({"id": 128, "tray": [{"id": 1, "tray_type": "PETG", "tray_color": "00FF00FF"}]})
    out = build_printer_display(_P(), {}, status)
    ht = next(u for u in out["ams"] if u["kind"] == "ams_ht")
    assert ht["slots"][0]["extruder"] == "right"
    assert out["active"] == {"ams_id": 128, "slot": 0}
    assert ht["slots"][0]["active"] is True


@pytest.mark.parametrize("tray_id", [0, 1])
def test_flagged_ams_ht_below_128_names_its_hotend(tray_id):
    status = _h2d_status({"1": {"ams_id": 5, "slot_id": tray_id, "has_filament": True}}, active_extruder=1)
    status["ams"]["ams"].append({"id": 5, "is_ams_ht": True,
                                 "tray": [{"id": tray_id, "tray_type": "PA", "tray_color": "333333FF"}]})
    out = build_printer_display(_P(), {}, status)
    ht = next(u for u in out["ams"] if u["ams_id"] == 5)
    assert ht["kind"] == "ams_ht"
    assert ht["slots"][0]["extruder"] == "left"
    assert out["active"] == {"ams_id": 5, "slot": 0}
    assert ht["slots"][0]["active"] is True


@pytest.mark.parametrize("holder", [254, 255])
@pytest.mark.parametrize("scalar", [2, 130])
def test_external_tray_transition_waits_for_consistent_source_reports(holder, scalar):
    from copy import deepcopy

    # Bambu 2.12.2 retains the extruder pair on an AMS-only push, and vice versa.
    external = _h2d_status({"0": {"ams_id": holder, "slot_id": 0, "has_filament": True}}, active_extruder=0)
    external["ams"]["tray_now"] = 255
    external["vt_tray"] = [
        {"id": 254, "tray_type": "ABS", "active": True},
        {"id": 255, "tray_type": "TPU", "active": True},
    ]
    external["ams"]["ams"].append({"id": 130, "tray": [{"id": 0, "tray_type": "PA", "active": True}]})
    external["ams"]["ams"][0]["tray"][2]["active"] = True
    expected_external = {"ams_id": 255, "slot": 0 if holder == 254 else 1}
    assert build_printer_display(_P(), {}, external)["active"] == expected_external

    conflict = deepcopy(external)
    conflict["ams"]["tray_now"] = scalar
    selected = deepcopy(conflict)
    selected["extruder_slots"]["0"] = {
        "ams_id": 0 if scalar == 2 else 130, "slot_id": 2 if scalar == 2 else 0, "has_filament": True,
    }
    expected_selected = {"ams_id": 0 if scalar == 2 else 130, "slot": 2 if scalar == 2 else 0}
    assert build_printer_display(_P(), {}, selected)["active"] == expected_selected

    # Reverse transition: the extruder report arrives first, yielding the same ambiguous snapshot.
    reverse = deepcopy(selected)
    reverse["extruder_slots"] = deepcopy(external["extruder_slots"])
    assert reverse == conflict
    for pending in (conflict, reverse):
        out = build_printer_display(_P(), {}, pending)
        assert out["active"] is None
        assert slots_only(out)["active"] is None
        assert not any(slot["active"] for unit in out["ams"] for slot in unit["slots"])


@pytest.mark.asyncio
async def test_toolhead_slots_form_their_own_unit_before_ams(db_session):
    from app.services.display_service import load_slot_spools

    printer = await _create_printer(db_session, name="U1", driver_key="moonraker_filaman")
    for n in range(4):
        await _create_slot(
            db_session, printer.id, slot_no=n, name=f"Toolhead {n + 1}",
            custom_fields={"slot_index": f"0-{n}", "slot_kind": "toolhead"},
        )
    fm = await load_slot_spools(db_session, printer.id)
    assert set(fm) == {(-1, 0), (-1, 1), (-1, 2), (-1, 3)}

    out = build_printer_display(_P(driver_key="moonraker_filaman"), fm, None)
    assert [u["kind"] for u in out["ams"]] == ["toolhead"]
    unit = out["ams"][0]
    assert unit["label"] == "Toolheads"
    assert [s["label"] for s in unit["slots"]] == ["T1", "T2", "T3", "T4"]
    assert slots_only(out)["ams"][0]["kind"] == "toolhead"


def test_toolhead_count_follows_reported_slots_and_sorts_first():
    fm = {
        (-1, 0): {"present": True, "material": "PLA", "color": "#111111"},
        (-1, 1): {"present": False},
        (1, 0): {"present": True, "material": "PETG", "color": "#222222"},
    }
    out = build_printer_display(_P(driver_key="moonraker_filaman"), fm, None)
    assert [u["kind"] for u in out["ams"]] == ["toolhead", "ams"]
    assert [s["label"] for s in out["ams"][0]["slots"]] == ["T1", "T2"]
    assert out["ams"][1]["label"] == "AMS B"


def test_normalize_active_toolhead():
    assert normalize_driver_state({"active_toolhead": 2})["active_slot"] == (-1, 2)
    assert normalize_driver_state({"active_toolhead": True})["active_slot"] is None
    assert normalize_driver_state({"active_toolhead": None})["active_slot"] is None
    assert normalize_driver_state({"active_toolhead": 1, "active_tray": 0})["active_slot"] == (-1, 1)


def _toolhead_fm(present):
    return {
        (-1, n): ({"present": True, "material": "PLA", "color": "#111111"} if n in present else {"present": False})
        for n in range(4)
    }


def test_active_toolhead_marks_toolhead_slot():
    out = build_printer_display(
        _P(driver_key="moonraker_filaman"), _toolhead_fm({0, 1, 2, 3}), {"active_toolhead": 1}
    )
    slots = out["ams"][0]["slots"]
    assert [s["label"] for s in slots if s["active"]] == ["T2"]
    assert out["active"] == {"ams_id": -1, "slot": 1}


def test_active_toolhead_on_empty_toolhead_is_not_active():
    out = build_printer_display(
        _P(driver_key="moonraker_filaman"), _toolhead_fm({0, 2}), {"active_toolhead": 1}
    )
    assert out["active"] is None
    assert not any(s["active"] for u in out["ams"] for s in u["slots"])


def _h3c_raw(active_extruder=2, slots=None):
    trays = [
        {"id": str(n), "tray_type": "" if n in (5, 7) else "PLA", "tray_color": "FF0000FF"}
        for n in range(9)
    ]
    extruder_slots = {
        "2": {"ams_id": 32, "slot_id": 2, "has_filament": True},
        "1": {"ams_id": 254, "slot_id": 0, "has_filament": True},
        "7": {"ams_id": 248, "slot_id": 0, "has_filament": False},
        "5": {"ams_id": 250, "slot_id": 0, "has_filament": True},
    }
    extruder_slots.update(slots or {})
    return {
        "connected": True,
        "gcode_state": "IDLE",
        "ams": {"ams": [{"id": "32", "info": "240002006", "tray": trays}]},
        "vt_tray": [
            {"id": str(v), **({"tray_type": "TPU"} if v == 247 else {})} for v in range(247, 256)
        ],
        "extruder_slots": extruder_slots,
        "active_extruder": active_extruder,
    }


def test_h3c_ams_3h_unit_and_active_slot():
    live = normalize_driver_state(_h3c_raw())
    unit = next(u for u in live["ams"] if u["ams_id"] == 32)
    assert unit["kind"] == "ams"
    assert unit["model"] == "ams_3h"
    assert len(unit["slots"]) == 9
    assert live["active_slot"] == (32, 2)
    assert live["active_tray"] is None
    assert live["extruders"] == {}


def test_h3c_active_external_input():
    assert normalize_driver_state(_h3c_raw(active_extruder=1))["active_slot"] == (255, 0)
    raw = _h3c_raw(active_extruder=5)
    assert normalize_driver_state(raw)["active_slot"] == (255, 250)


def test_h3c_labels_and_external_order():
    out = build_printer_display(_P(name="H3C"), {}, _h3c_raw())
    ams = next(u for u in out["ams"] if u["ams_id"] == 32)
    assert ams["label"] == "AMS A"
    assert [s["label"] for s in ams["slots"]] == [f"A{n}" for n in range(1, 10)]
    ext = next(u for u in out["ams"] if u["kind"] == "external")
    assert [s["label"] for s in ext["slots"]] == [f"Ext{n}" for n in range(1, 10)]
    by_label = {s["label"]: s["slot"] for s in ext["slots"]}
    assert by_label["Ext1"] == 1  # input 255
    assert by_label["Ext2"] == 0  # input 254
    assert by_label["Ext8"] == 248
    assert by_label["Ext9"] == 247
    assert out["active"] == {"ams_id": 32, "slot": 2}


def test_h3c_second_ams_3h_letter_and_stored_external_scheme():
    from app.services.display_service import ams_label, ams_letter

    assert ams_letter(33) == "B"
    assert ams_label(33, "ams") == "AMS B"
    fm = {(255, 247): {"present": False}, (255, 1): {"present": False}, (255, 0): {"present": False}}
    out = build_printer_display(_P(name="H3C"), fm, None)
    ext = next(u for u in out["ams"] if u["kind"] == "external")
    assert [s["label"] for s in ext["slots"]] == ["Ext1", "Ext2", "Ext9"]


def test_h2d_externals_keep_old_labels():
    raw = {"connected": True, "ams": {"ams": []}, "vt_tray": [{"id": 254}, {"id": 255}]}
    out = build_printer_display(_P(name="H2D"), {}, raw)
    ext = next(u for u in out["ams"] if u["kind"] == "external")
    assert [s["label"] for s in ext["slots"]] == ["Ext1", "Ext2"]
    assert [s["slot"] for s in ext["slots"]] == [0, 1]


def test_ams_3h_stored_slots_without_live_data_have_nine_bays():
    fm = {(32, 0): {"present": False}, (32, 6): {"present": False}}
    out = build_printer_display(_P(name="H3C"), fm, None)
    ams = next(u for u in out["ams"] if u["ams_id"] == 32)
    assert [s["label"] for s in ams["slots"]] == [f"A{n}" for n in range(1, 10)]


def _p3c_raw():
    trays = [{"id": str(n), "tray_type": "PLA", "tray_color": "FF0000FF"} for n in range(7)]
    return {
        "connected": True,
        "gcode_state": "IDLE",
        "ams": {"ams": [{"id": "33", "info": "140001007", "tray": trays}]},
        "vt_tray": [{"id": str(v)} for v in range(249, 256)],
        "extruder_slots": {},
        "active_extruder": 0,
    }


def test_p3c_ams_3p_model_bays_and_unit_letter():
    live = normalize_driver_state(_p3c_raw())
    unit = next(u for u in live["ams"] if u["ams_id"] == 33)
    assert unit["model"] == "ams_3p"
    out = build_printer_display(_P(name="P3C"), {}, _p3c_raw())
    ams = next(u for u in out["ams"] if u["ams_id"] == 33)
    assert ams["label"] == "AMS A"
    assert [s["label"] for s in ams["slots"]] == [f"A{n}" for n in range(1, 8)]


def test_p3c_external_inputs_ext1_to_ext7():
    out = build_printer_display(_P(name="P3C"), {}, _p3c_raw())
    ext = next(u for u in out["ams"] if u["kind"] == "external")
    assert [s["label"] for s in ext["slots"]] == [f"Ext{n}" for n in range(1, 8)]
    by_label = {s["label"]: s["slot"] for s in ext["slots"]}
    assert by_label["Ext1"] == 1  # input 255
    assert by_label["Ext7"] == 249


def test_ams_3p_stored_slots_without_live_data_have_seven_bays():
    from app.services.display_service import ams_label, ams_letter

    assert ams_letter(33, "ams_3p") == "A"
    assert ams_label(34, "ams", "ams_3p") == "AMS B"
    assert ams_letter(33) == "B"  # unknown model keeps the H3C numbering
