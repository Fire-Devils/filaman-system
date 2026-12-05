"""Einzelne Felder aus der FilaMan-DB beim Verknüpfen ins lokale Filament übernehmen (Support-Ticket #10).

Die Werte holt immer der Server selbst aus dem FilaMan-DB-Eintrag. Die Abbildung auf lokale Spalten
entspricht ``FilamentDBImportService._update_existing_filament``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.filament import Filament
from app.services.bambu_idx import clear_bambu_idx_for_filament
from app.services.extra_field_validation import normalize_numeric_range
from app.services.filamentdb_import_service import _material_type_from_fdb

# Schlüssel = Feldschlüssel der Vergleichstabelle (Frontend), Wert = lokale Zielspalte.
ADOPTABLE_FIELDS: dict[str, str] = {
    "material": "material_type",
    "designation": "designation",
    "color_name": "manufacturer_color_name",
    "diameter_mm": "diameter_mm",
    "density_g_cm3": "density_g_cm3",
    "nominal_weight_g": "raw_material_weight_g",
    "temp_nozzle_min": "extruder_temp_range_c",
    "temp_nozzle_max": "extruder_temp_range_c",
    "temp_bed": "bed_temp_range_c",
    "color_mode": "color_mode",
}
MAX_ADOPT_FIELDS = 20


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", "."))
        except ValueError:
            return None
    return None


def _remote_material(remote: dict[str, Any]) -> str | None:
    nested = remote.get("material")
    if isinstance(nested, dict):
        name = _material_type_from_fdb(nested)
        return _text(name)
    for key in ("material", "material_name", "material_type"):
        text = _text(remote.get(key))
        if text:
            return text
    return None


def _remote_value(key: str, remote: dict[str, Any]) -> Any:
    if key == "material":
        return _remote_material(remote)
    if key == "designation":
        return _text(remote.get("designation")) or _text(remote.get("name"))
    if key == "color_name":
        return _text(remote.get("color_name"))
    if key == "color_mode":
        mode = _text(remote.get("color_mode"))
        return mode if mode in ("single", "multi") else None
    number = _number(remote.get(key))
    if number is None:
        return None
    if key in ("diameter_mm", "density_g_cm3", "nominal_weight_g") and number <= 0:
        return None
    return number


async def apply_adopted_fields(
    db: AsyncSession, fil: Filament, remote: dict[str, Any], keys: list[str]
) -> list[str]:
    """Setzt nur die gewählten Felder aus ``remote`` am Filament; Felder ohne DB-Wert bleiben unberührt.

    Gibt die tatsächlich übernommenen Schlüssel zurück. Kein Commit, der Aufrufer committet.
    """
    applied: list[str] = []
    nozzle: dict[str, Any] = {}
    for key in dict.fromkeys(keys):  # Reihenfolge behalten, Doppelte ignorieren
        value = _remote_value(key, remote)
        if value is None:
            continue
        if key == "material":
            if (fil.material_type or "").casefold() != value.casefold():
                await clear_bambu_idx_for_filament(db, fil.id)
            fil.material_type = value
        elif key == "designation":
            fil.designation = value
        elif key == "color_name":
            fil.manufacturer_color_name = value
        elif key == "color_mode":
            fil.color_mode = value
        elif key == "diameter_mm":
            fil.diameter_mm = float(value)
        elif key == "density_g_cm3":
            fil.density_g_cm3 = float(value)
        elif key == "nominal_weight_g":
            fil.raw_material_weight_g = float(value)
        elif key in ("temp_nozzle_min", "temp_nozzle_max"):
            nozzle[key.removeprefix("temp_nozzle_")] = value
        elif key == "temp_bed":
            fil.bed_temp_range_c = normalize_numeric_range(value)
        applied.append(key)
    if nozzle:
        current = fil.extruder_temp_range_c or {}
        merged = {"min": current.get("min"), "max": current.get("max"), **nozzle}
        if "min" in nozzle and "max" not in nozzle and current.get("max") is None:
            merged["max"] = nozzle["min"]
        if "max" in nozzle and "min" not in nozzle and current.get("min") is None:
            merged["min"] = nozzle["max"]
        fil.extruder_temp_range_c = normalize_numeric_range(merged)
    return applied
