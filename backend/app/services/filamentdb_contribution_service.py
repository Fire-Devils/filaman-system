"""Beiträge an die FilaMan-DB: Payload bauen, prüfen, senden, Freigabe abgleichen.

Gesendet werden ausschließlich Stammdaten (Hersteller, Filament, Druckermodell,
Druckprofil). Spulen, Lagerorte, Bestände, Preise und lokale IDs verlassen die
Instanz nie; nur die FilaMan-DB-IDs gehen mit.

Ablauf je lokalem Objekt (Tabelle ``filamentdb_contributions``, eine Zeile je
Typ + lokale ID):

* ``build``  : Payload + fehlende Voraussetzungen (Abhängigkeiten) + Blocker.
* ``submit`` : sendet oder wartet (``waiting``), bis Abhängigkeiten freigegeben sind.
* ``refresh``: holt den Stand der Einreichungen, verknüpft freigegebene Objekte
  lokal und sendet wartende Beiträge nach.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_secret import AppSecretError, decrypt_app_secret
from app.core.config import settings
from app.models import (
    Color,
    Filament,
    FilamentColor,
    FilamentDBContribution,
    FilamentPrinterProfile,
    Manufacturer,
    Printer,
    User,
)
from app.services.fdb_protection import protected_filament_ids, protected_manufacturer_ids
from app.services import filamentdb_contrib_client as _client
from app.services.filamentdb_contrib_client import FilamentDBError, fdb_request
from app.services.print_profile_validation import (
    FILAMENT_PAYLOAD_RANGES,
    find_implausible_values,
)

logger = logging.getLogger(__name__)

ENTITY_TYPES = ("manufacturer", "filament", "printer_model", "print_profile")
ACTIVE_STATUSES = ("waiting", "pending", "approved", "published", "linked", "changes_requested")
# Ab diesem Score gilt ein Hersteller-Treffer als derselbe Hersteller (Abhängigkeit).
AUTO_LINK_SCORE = 0.99

PROFILE_FIELDS = (
    "nozzle_diameter_mm",
    "extruder_type",
    "nozzle_temp_c",
    "bed_temp_c",
    "chamber_temp_c",
    "print_speed_mm_s",
    "travel_speed_mm_s",
    "first_layer_speed_mm_s",
    "max_volumetric_flow_mm3_s",
    "flowrate_percent",
    "extrusion_multiplier",
    "pressure_advance_k",
    "linear_advance_k",
    "retraction_mm",
    "retraction_speed_mm_s",
    "deretraction_speed_mm_s",
    "retraction_extra_prime_mm3",
    "fan_percent_min",
    "fan_percent_max",
    "fan_first_layer_percent",
    "z_hop_mm",
    "z_hop_only_when_retracting",
    "bridge_flow_percent",
    "bridge_fan_percent",
    "build_plate",
    "material_notes",
)

# Werte, die bei einem verknüpften Filament als Edit an die DB gehen.
FILAMENT_EDIT_KEYS = (
    "density_g_cm3",
    "temp_nozzle_min",
    "temp_nozzle_max",
    "temp_bed",
    "fan_speed_min",
    "fan_speed_max",
    "chamber_temp",
    "max_volumetric_speed",
    "flow_ratio",
    "k_value",
    "softening_temp",
    "dry_temp",
    "dry_time_hours",
)


# Zusaetzlich zu FILAMENT_EDIT_KEYS: Name, SKU und Farbfelder werden verglichen und nur bei Abweichung gesendet.
FILAMENT_EDIT_EXTRA_KEYS = ("designation", "sku")
FILAMENT_COLOR_KEYS = ("color_name", "color_mode", "multi_color_style", "hex_color", "colors")
MAX_DB_COLORS = 20


# ── Sperren gegen Doppelklick / parallele Anfragen ───────────────────────

# Je Event-Loop und (Typ, lokale ID) ein asyncio.Lock mit Referenzzähler. Eintraege verschwinden, sobald
# niemand mehr hält oder wartet (Speicher bleibt begrenzt); die Loop-Bindung (Tests mit mehreren Loops)
# löst das schwache Dictionary je Loop.
# Deadlock-frei, weil immer nur EINE Sperre gleichzeitig gehalten wird: sie liegt nur auf der obersten
# Ebene (submit, link, unlink, Senden einer wartenden Zeile in advance_waiting), nie verschachtelt
# und nicht in den Abhängigkeitsketten darunter. Doppelte Abhängigkeitszeilen fängt der
# Unique-Constraint (IntegrityError -> 409 already_submitted) ab.
_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int], list[Any]]]" = (
    weakref.WeakKeyDictionary()
)


@asynccontextmanager
async def entity_lock(entity_type: str, local_id: int) -> AsyncIterator[None]:
    per_loop = _locks.setdefault(asyncio.get_running_loop(), {})
    key = (entity_type, local_id)
    entry = per_loop.get(key)
    if entry is None:
        entry = per_loop[key] = [asyncio.Lock(), 0]
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] <= 0 and per_loop.get(key) is entry:
            del per_loop[key]


def _clean_shown_matches(raw: Any) -> list[dict[str, Any]]:
    """Nur {type, id, score} mit str/int/float übernehmen, ungültige verwerfen, höchstens 20."""
    out: list[dict[str, Any]] = []
    for m in raw if isinstance(raw, list) else []:
        if not isinstance(m, dict):
            continue
        type_, id_, score = m.get("type"), m.get("id"), m.get("score")
        if (
            isinstance(type_, str)
            and isinstance(id_, int)
            and not isinstance(id_, bool)
            and isinstance(score, (int, float))
            and not isinstance(score, bool)
        ):
            out.append({"type": type_[:50], "id": id_, "score": float(score)})
        if len(out) >= 20:
            break
    return out


@dataclass
class Build:
    entity_type: str
    local_id: int
    mode: str = "create"  # create | edit (Filament-Basiswerte) | update (Profil per PUT)
    payload: dict[str, Any] = field(default_factory=dict)
    entity_id: int | None = None
    # Voraussetzungen, die zuerst an die DB müssen: (Typ, lokale ID, Bezeichnung)
    dependencies: list[tuple[str, int, str]] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    can_check: bool = False
    # Lesbare Namen zu IDs im Payload, nur für die Anzeige
    display: dict[str, str] = field(default_factory=dict)
    # Filament-Edit: sind alle lokalen Farben als gueltiger Hex darstellbar (<= 20)?
    colors_complete: bool = True


def _err(status: int, code: str, message: str, **extra: Any) -> FilamentDBError:
    return FilamentDBError(status, code, message, extra)


# ── Token ────────────────────────────────────────────────────────────────


async def get_user(db: AsyncSession, user_id: int | None) -> User | None:
    if user_id is None:
        return None
    return await db.get(User, user_id)


def _decrypt_user_token(user: User) -> str | None:
    if not user.filamentdb_token_enc:
        return None
    try:
        return decrypt_app_secret(user.filamentdb_token_enc)
    except AppSecretError as exc:
        raise _err(
            400,
            "filamentdb_token_undecryptable",
            "The stored token cannot be decrypted, please enter it again",
        ) from exc


async def get_token(db: AsyncSession, user_id: int | None) -> str | None:
    """Klartext-Token des Users oder ``None``. Nicht entschlüsselbar → eigene Fehlermeldung."""
    user = await get_user(db, user_id)
    if user is None:
        return None
    return _decrypt_user_token(user)


async def require_token(db: AsyncSession, user_id: int | None) -> str:
    token = await get_token(db, user_id)
    if not token:
        raise _err(400, "filamentdb_token_missing", "No FilaMan-DB token saved")
    return token


# ── Lokale Objekte ───────────────────────────────────────────────────────


def _cf_id(custom_fields: dict[str, Any] | None) -> int | None:
    raw = (custom_fields or {}).get("filamentdb_id")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None and v != ""}


def _int(value: Any) -> int | None:
    return None if value is None else int(round(value))


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


async def _get_manufacturer(db: AsyncSession, local_id: int) -> Manufacturer:
    obj = await db.get(Manufacturer, local_id)
    if obj is None:
        raise _err(404, "not_found", "Manufacturer not found")
    return obj


async def _get_filament(db: AsyncSession, local_id: int) -> Filament:
    obj = await db.get(Filament, local_id)
    if obj is None:
        raise _err(404, "not_found", "Filament not found")
    return obj


async def _get_printer(db: AsyncSession, local_id: int) -> Printer:
    obj = await db.get(Printer, local_id)
    if obj is None or obj.deleted_at is not None:
        raise _err(404, "not_found", "Printer not found")
    return obj


async def _get_model_source(db: AsyncSession, local_id: int) -> Printer | FilamentPrinterProfile:
    """Quelle eines printer_model-Beitrags.

    local_id > 0: Drucker (wie bisher). local_id < 0: Druckprofil mit der ID -local_id,
    denn ein Profil trägt sein Modell selbst und braucht keinen Drucker.
    """
    if local_id < 0:
        return await _get_profile(db, -local_id)
    return await _get_printer(db, local_id)


async def _get_profile(db: AsyncSession, local_id: int) -> FilamentPrinterProfile:
    obj = await db.get(FilamentPrinterProfile, local_id)
    if obj is None:
        raise _err(404, "not_found", "Print profile not found")
    return obj


async def get_row(db: AsyncSession, entity_type: str, local_id: int) -> FilamentDBContribution | None:
    return await db.scalar(
        select(FilamentDBContribution).where(
            FilamentDBContribution.entity_type == entity_type,
            FilamentDBContribution.local_id == local_id,
        )
    )


FDB_MAX_PAGE_SIZE = 200  # die FilaMan-DB lehnt page_size > 200 ab
_FDB_MAX_PAGES = 50


async def _fetch_all_items(path: str) -> list[dict[str, Any]]:
    """Alle Seiten einer paginierten FilaMan-DB-Liste einsammeln."""
    collected: list[dict[str, Any]] = []
    for page in range(1, _FDB_MAX_PAGES + 1):
        data = await fdb_request(
            "GET", path, params={"page": page, "page_size": FDB_MAX_PAGE_SIZE}
        )
        if not isinstance(data, dict):
            break
        items = [i for i in (data.get("items") or []) if isinstance(i, dict)]
        collected.extend(items)
        total = data.get("total")
        if len(items) < FDB_MAX_PAGE_SIZE or (
            isinstance(total, int) and len(collected) >= total
        ):
            break
    return collected


_MATERIALS_TTL = 10 * 60.0
# (Zeitpunkt, FilaMan-DB-URL, Transport, Liste). URL und Transport gehören zum Schlüssel: ein anderer
# Server (oder in Tests ein anderer MockTransport) bekommt nie eine fremde Liste.
_materials_cache: tuple[float, str, Any, list[dict[str, Any]]] | None = None


def clear_materials_cache() -> None:
    global _materials_cache
    _materials_cache = None


async def _materials() -> list[dict[str, Any]]:
    """Materialliste der FilaMan-DB, 10 Minuten im Speicher; Fehler werden nie gecacht."""
    global _materials_cache
    url = settings.filamentdb_url
    cached = _materials_cache
    if (
        cached is not None
        and cached[1] == url
        and cached[2] is _client._TRANSPORT
        and time.monotonic() - cached[0] < _MATERIALS_TTL
    ):
        return cached[3]
    items = await _fetch_all_items("/materials")  # wirft bei Fehlern, dann bleibt der Cache unberührt
    _materials_cache = (time.monotonic(), url, _client._TRANSPORT, items)
    return items


async def _resolve_material_id(material_type: str) -> int | None:
    items = await _materials()
    wanted = _norm(material_type)
    for item in items:
        if wanted and wanted in (_norm(item.get("name")), _norm(item.get("key"))):
            return item.get("id")
    return None


# ── Payload ──────────────────────────────────────────────────────────────

_HEX_NAME_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


def is_hex_only_name(name: str | None) -> bool:
    """True, wenn ein Farbname nur ein Hex-Code ist (3, 6 oder 8 Stellen, optional mit #)."""
    return bool(name) and bool(_HEX_NAME_RE.match(name.strip()))


def _real_color_name(name: str | None) -> str | None:
    return None if is_hex_only_name(name) else name


_HEX_RGBA_RE = re.compile(r"[0-9a-f]{8}")


def _fdb_hex(raw: str) -> str | None:
    """Hex-Wert ohne ``#`` in der Schreibweise der FilaMan-DB: ``#rrggbb`` oder ``#rrggbbaa``.

    Alpha ``ff`` (deckend) und alles andere als 8 gueltige Stellen ergeben die ersten 6 Stellen.
    """
    raw = raw.lower()
    if _HEX_RGBA_RE.fullmatch(raw) and raw[6:] != "ff":
        return "#" + raw
    return "#" + raw[:6] if len(raw) >= 6 else None


async def _filament_payload(db: AsyncSession, fil: Filament) -> dict[str, Any]:
    color_rows = (
        await db.execute(
            select(FilamentColor, Color)
            .join(Color, Color.id == FilamentColor.color_id)
            .where(FilamentColor.filament_id == fil.id)
            .order_by(FilamentColor.position)
        )
    ).all()
    # Die DB erwartet "#rrggbb" bzw. "#rrggbbaa" und Positionen 1..20 (FilamentColorItem).
    valid_colors = [
        (fc, color, hex_code)
        for fc, color in color_rows
        if color.hex_code and (hex_code := _fdb_hex(color.hex_code.lstrip("#")))
    ][:20]
    colors = [
        _clean(
            {
                "hex_code": hex_code,
                "color_name": _real_color_name(fc.display_name_override or color.name),
                "position": position,
            }
        )
        for position, (fc, color, hex_code) in enumerate(valid_colors, start=1)
    ]
    nozzle = fil.extruder_temp_range_c or {}
    bed = fil.bed_temp_range_c or {}
    fan = fil.cooling_fan_range_percent or {}
    data = {
        "designation": fil.designation,
        "material_subtype": fil.material_subgroup,
        "color_name": _real_color_name(fil.manufacturer_color_name),
        "color_mode": fil.color_mode,
        "multi_color_style": fil.multi_color_style,
        "hex_color": colors[0]["hex_code"] if colors else None,
        "colors": colors or None,
        "diameter_mm": fil.diameter_mm,
        "density_g_cm3": fil.density_g_cm3,
        "temp_nozzle_min": _int(nozzle.get("min")),
        "temp_nozzle_max": _int(nozzle.get("max")),
        "temp_bed": _int(bed.get("min") if bed.get("min") is not None else bed.get("max")),
        "fan_speed_min": _int(fan.get("min")),
        "fan_speed_max": _int(fan.get("max")),
        "chamber_temp": _int(fil.chamber_temp_c),
        "max_volumetric_speed": fil.max_volumetric_speed_mm3_s,
        "flow_ratio": fil.flow_ratio,
        "k_value": fil.pressure_advance_k,
        "softening_temp": _int(fil.softening_temp_c),
        "dry_temp": _int(fil.drying_temp_c),
        "dry_time_hours": _int(fil.drying_time_hours),
        "nominal_weight_g": _int(fil.raw_material_weight_g),
        "sku": fil.manufacturer_sku,
        "datasheet_url": fil.datasheet_url,
        "discontinued": bool(fil.is_discontinued),
        "ams_compatible": ", ".join(fil.ams_compatibility) if fil.ams_compatibility else None,
        "build_plates": (
            ", ".join(fil.build_plate_compatibility) if fil.build_plate_compatibility else None
        ),
    }
    return _clean(data)


def manufacturer_fingerprint(name: str | None, url: str | None) -> str:
    raw = json.dumps({"name": name, "url": url}, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def record_manufacturer_baseline(
    db: AsyncSession,
    mfr: Manufacturer,
    old_name: str | None,
    old_url: str | None,
    user_id: int | None,
) -> None:
    """Beitragszeile mit dem ALTEN Stand anlegen, damit eine lokale Aenderung als Update sendbar ist.

    Nur wenn noch keine Zeile existiert. Die Herstelleraenderung wird vorab ausserhalb des Savepoints
    geflusht, damit echte Fehler (z. B. IntegrityError) normal hochkommen; nur die Baseline selbst
    schlaegt nie nach aussen fehl.
    """
    await db.flush()
    try:
        async with db.begin_nested():
            if await get_row(db, "manufacturer", mfr.id) is not None:
                return
            db.add(
                FilamentDBContribution(
                    entity_type="manufacturer",
                    local_id=mfr.id,
                    status="linked",
                    remote_entity_id=_cf_id(mfr.custom_fields),
                    created_by=user_id,
                    payload_hash=manufacturer_fingerprint(old_name, old_url),
                )
            )
            await db.flush()
    except Exception:  # noqa: BLE001
        logger.warning("Manufacturer baseline for %s failed", mfr.id, exc_info=True)


async def local_fingerprint(db: AsyncSession, entity_type: str, local_id: int) -> str:
    """SHA-256 der lokalen Werte, die gesendet würden (ohne Netzwerkzugriff)."""
    if entity_type == "manufacturer":
        mfr = await _get_manufacturer(db, local_id)
        return manufacturer_fingerprint(mfr.name, mfr.url)
    elif entity_type == "printer_model":
        printer = await _get_model_source(db, local_id)
        data = {
            "printer_manufacturer": printer.printer_manufacturer,
            "printer_model": printer.printer_model,
            "nozzle_diameter_mm": printer.nozzle_diameter_mm,
        }
    elif entity_type == "filament":
        fil = await _get_filament(db, local_id)
        data = {
            "payload": await _filament_payload(db, fil),
            "material_type": fil.material_type,
            "manufacturer_id": fil.manufacturer_id,
        }
    else:
        profile = await _get_profile(db, local_id)
        data = {name: getattr(profile, name) for name in PROFILE_FIELDS}
        data["filament_id"] = profile.filament_id
        data["printer_model_id"] = profile.filamentdb_printer_model_id
        data["printer_manufacturer"] = profile.printer_manufacturer
        data["printer_model"] = profile.printer_model
    raw = json.dumps(data, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _model_blocker_info(source: Printer | FilamentPrinterProfile) -> dict[str, Any]:
    """Strukturierte Angaben, damit das Frontend zur richtigen Stelle verlinken kann."""
    if isinstance(source, FilamentPrinterProfile):
        info: dict[str, Any] = {
            "profile_id": source.id,
            "filament_id": source.filament_id,
            "printer_id": source.printer_id,
        }
        return {k: v for k, v in info.items() if v is not None}
    return {"printer_id": source.id}


async def _stamp(db: AsyncSession, row: FilamentDBContribution) -> None:
    row.payload_hash = await local_fingerprint(db, row.entity_type, row.local_id)


async def mark_in_sync(db: AsyncSession, entity_type: str, local_id: int) -> None:
    """Beitragszeile als synchron markieren, nachdem Werte AUS der FilaMan-DB lokal übernommen wurden.

    Ohne Beitragszeile passiert nichts. Kein Commit, der Aufrufer committet.
    """
    row = await get_row(db, entity_type, local_id)
    if row is None:
        return
    try:
        await _stamp(db, row)
    except FilamentDBError:
        pass  # lokales Objekt gelöscht


async def build(db: AsyncSession, entity_type: str, local_id: int) -> Build:
    """Baut genau den Payload, der gesendet würde, samt Voraussetzungen und Blockern."""
    if entity_type not in ENTITY_TYPES:
        raise _err(422, "invalid_type", f"Unknown type {entity_type}")
    result = Build(entity_type, local_id)
    row = await get_row(db, entity_type, local_id)

    if entity_type == "manufacturer":
        mfr = await _get_manufacturer(db, local_id)
        remote_id = _cf_id(mfr.custom_fields)
        result.payload = _clean({"name": mfr.name, "website": mfr.url})
        if remote_id:
            # Verknuepft: lokale Aenderungen gehen als Update (die DB reicht nur abweichende Felder ein).
            result.mode = "edit"
            result.entity_id = remote_id
        else:
            result.can_check = True

    elif entity_type == "printer_model":
        printer = await _get_model_source(db, local_id)
        if printer.filamentdb_printer_model_id:
            result.blockers.append(
                {"code": "already_linked", "message": "Printer model is already linked"}
            )
        if not (printer.printer_manufacturer and printer.printer_model):
            result.blockers.append(
                {
                    "code": "printer_model_missing",
                    "message": "Printer needs a manufacturer and a model name",
                    **_model_blocker_info(printer),
                }
            )
        result.payload = _clean(
            {
                "manufacturer": printer.printer_manufacturer,
                "model": printer.printer_model,
                "default_nozzle_mm": printer.nozzle_diameter_mm,
            }
        )
        result.can_check = True

    elif entity_type == "filament":
        fil = await _get_filament(db, local_id)
        payload = await _filament_payload(db, fil)
        remote_id = _cf_id(fil.custom_fields)
        if remote_id:
            result.mode = "edit"
            result.entity_id = remote_id
            keep = FILAMENT_EDIT_KEYS + FILAMENT_EDIT_EXTRA_KEYS + FILAMENT_COLOR_KEYS
            result.payload = {k: v for k, v in payload.items() if k in keep}
            color_total = await db.scalar(
                select(func.count()).select_from(FilamentColor).where(FilamentColor.filament_id == fil.id)
            )
            result.colors_complete = (color_total or 0) == len(payload.get("colors") or [])
            if not result.payload:
                result.blockers.append(
                    {"code": "nothing_to_send", "message": "No base values to send"}
                )
        else:
            mfr = await _get_manufacturer(db, fil.manufacturer_id)
            mfr_remote = _cf_id(mfr.custom_fields)
            if mfr_remote:
                payload["manufacturer_id"] = mfr_remote
                result.display["manufacturer_id"] = mfr.name
            else:
                result.dependencies.append(("manufacturer", mfr.id, mfr.name))
            material_id = await _resolve_material_id(fil.material_type)
            if material_id is None:
                material_name = (fil.material_type or "").strip()
                if material_name:
                    # Unknown in the FilaMan-DB: propose it as a new material.
                    payload["new_material"] = {"name": material_name}
                    result.display["new_material"] = material_name
                else:
                    result.blockers.append(
                        {
                            "code": "material_missing",
                            "message": "The filament has no material type",
                        }
                    )
            else:
                payload["material_id"] = material_id
                result.display["material_id"] = fil.material_type
            result.payload = payload
            result.can_check = bool(mfr_remote)
        for problem in find_implausible_values(result.payload or {}, FILAMENT_PAYLOAD_RANGES):
            result.blockers.append(
                {
                    "code": "implausible_value",
                    "message": f"{problem['field']} must be between {problem['min']} and {problem['max']}",
                    **problem,
                }
            )

    else:  # print_profile
        profile = await _get_profile(db, local_id)
        fil = await _get_filament(db, profile.filament_id)
        payload = _clean({name: getattr(profile, name) for name in PROFILE_FIELDS})
        fil_remote = _cf_id(fil.custom_fields)
        if fil_remote:
            payload["filament_id"] = fil_remote
            result.display["filament_id"] = fil.designation
        else:
            result.dependencies.append(("filament", fil.id, fil.designation))
        if profile.filamentdb_printer_model_id:
            payload["printer_model_id"] = profile.filamentdb_printer_model_id
            result.display["printer_model_id"] = " ".join(
                x for x in (profile.printer_manufacturer, profile.printer_model) if x
            ) or str(profile.filamentdb_printer_model_id)
        elif profile.printer_manufacturer and profile.printer_model:
            # Freitext-Modell: erst als printer_model einreichen (local_id = -Profil-ID).
            result.dependencies.append(
                (
                    "printer_model",
                    -profile.id,
                    f"{profile.printer_manufacturer} {profile.printer_model}",
                )
            )
        else:
            result.blockers.append(
                {
                    "code": "printer_model_missing",
                    "message": "Print profile needs a printer model (manufacturer and model)",
                    **_model_blocker_info(profile),
                }
            )
        if payload.get("nozzle_diameter_mm") is None:
            result.blockers.append(
                {
                    "code": "nozzle_required",
                    "message": "Nozzle diameter is required",
                    "field": "nozzle_diameter_mm",
                }
            )
        for problem in find_implausible_values(payload):
            result.blockers.append(
                {
                    "code": "implausible_value",
                    "message": f"{problem['field']} must be between {problem['min']} and {problem['max']}",
                    **problem,
                }
            )
        result.payload = payload
        if row is not None and row.status == "published" and row.remote_entity_id:
            result.mode = "update"
            result.entity_id = row.remote_entity_id
            # PUT ändert nur gesetzte Felder: lokal geleerte Werte müssen explizit als null mit, sonst
            # bleibt der alte Wert in der DB. Pflichtfeld nozzle_diameter_mm nie null (Blocker oben).
            for name in PROFILE_FIELDS:
                if name != "nozzle_diameter_mm" and name not in payload:
                    payload[name] = None
        result.can_check = (
            result.mode == "create" and "filament_id" in payload and "printer_model_id" in payload
        )

    return result


# ── Vorschau ─────────────────────────────────────────────────────────────


async def check_matches(db: AsyncSession, b: Build, token: str) -> list[dict[str, Any]]:
    if not b.can_check or b.mode != "create":
        return []
    data = await fdb_request(
        "POST", "/contribute/check", token=token, json={"type": b.entity_type, "data": b.payload}
    )
    matches = data.get("matches", []) if isinstance(data, dict) else []
    # Nur Treffer mit echter, positiver Integer-ID übernehmen (Daten aus der DB
    # landen später in HTML-Attributen und in lokalen Verknüpfungen).
    return [
        m
        for m in matches
        if isinstance(m, dict)
        and isinstance(m.get("id"), int)
        and not isinstance(m.get("id"), bool)
        and m["id"] > 0
    ]


async def preview(
    db: AsyncSession, user_id: int | None, entity_type: str, local_id: int
) -> dict[str, Any]:
    token = await require_token(db, user_id)
    b = await build(db, entity_type, local_id)
    matches = await check_matches(db, b, token) if not b.blockers else []
    if b.mode == "edit" and b.entity_type in ("filament", "manufacturer") and not b.blockers:
        state = await narrow_edit(b, db)
        if state == "dead":
            b.blockers.append(
                {"code": "link_dead", "message": "The linked FilamentDB entry no longer exists"}
            )
        elif not b.payload:
            b.blockers.append({"code": "no_changes", "message": "Nothing differs from the FilamentDB"})
    return {
        "type": entity_type,
        "local_id": local_id,
        "mode": b.mode,
        "payload": b.payload,
        "display": b.display,
        "matches": matches,
        "blockers": b.blockers,
        "dependencies": [
            {"type": t, "local_id": lid, "label": label} for t, lid, label in b.dependencies
        ],
    }


def _norm_hex(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _fdb_hex(value.strip().lstrip("#"))


def _remote_colors(remote: dict[str, Any]) -> list[dict[str, Any]]:
    """Farbliste des FDB-Eintrags in Positionsreihenfolge; ohne Liste zaehlt hex_color als Einzelfarbe."""
    items = [c for c in (remote.get("colors") or []) if isinstance(c, dict)]
    items.sort(key=lambda c: c.get("position") or 0)
    out = [
        {"hex": _norm_hex(c.get("hex_code")), "name": c.get("color_name")}
        for c in items
        if _norm_hex(c.get("hex_code"))
    ]
    if not out and _norm_hex(remote.get("hex_color")):
        out = [{"hex": _norm_hex(remote.get("hex_color")), "name": remote.get("color_name")}]
    return out


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _keep_remote_alpha(
    local_colors: list[dict[str, Any]], remote_colors: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Deckende lokale Farben bekommen das Alpha der FDB-Farbe an derselben Position (gleiches RGB).

    Viele Installationen haben die Farbe noch ohne Alpha uebernommen; das ist kein Unterschied.
    """
    out = []
    for index, color in enumerate(local_colors):
        item = dict(color)
        local_hex = item.get("hex_code")
        remote_hex = remote_colors[index]["hex"] if index < len(remote_colors) else None
        if local_hex and len(local_hex) == 7 and remote_hex and remote_hex[:7] == local_hex:
            item["hex_code"] = remote_hex
        out.append(item)
    return out


def _remote_color_name(
    hex_code: str, index: int, remote_colors: list[dict[str, Any]]
) -> str | None:
    """FDB-Farbname: exakter Hexwert, sonst gleiche Position mit gleichem RGB, sonst eindeutiges RGB."""
    by_hex = {c["hex"]: c["name"] for c in remote_colors if c["name"]}
    if hex_code in by_hex:
        return by_hex[hex_code]
    rgb = hex_code[:7]
    if index < len(remote_colors) and remote_colors[index]["hex"][:7] == rgb:
        if remote_colors[index]["name"]:
            return remote_colors[index]["name"]
    same_rgb = [c for c in remote_colors if c["hex"][:7] == rgb]
    return same_rgb[0]["name"] if len(same_rgb) == 1 else None


def _narrow_filament_edit(b: Build, remote: dict[str, Any]) -> dict[str, Any]:
    """Edit-Payload auf echte Unterschiede zum FDB-Eintrag kuerzen (gleiche Semantik wie die DB)."""
    local = b.payload
    out: dict[str, Any] = {}
    for key in FILAMENT_EDIT_KEYS + FILAMENT_EDIT_EXTRA_KEYS:
        if key in local and not _same_value(local[key], remote.get(key)):
            out[key] = local[key]

    remote_colors = _remote_colors(remote)
    local_colors = _keep_remote_alpha(
        [c for c in (local.get("colors") or []) if isinstance(c, dict)], remote_colors
    )
    local_hex = [c.get("hex_code") for c in local_colors]
    can_send_colors = b.colors_complete and bool(local_hex) and len(local_hex) <= MAX_DB_COLORS
    colors_changed = can_send_colors and local_hex != [c["hex"] for c in remote_colors]

    mode = local.get("color_mode")
    if mode and _text(mode) != (_text(remote.get("color_mode")) or "single"):
        out["color_mode"] = mode
    style = local.get("multi_color_style")
    if style and _text(style) != _text(remote.get("multi_color_style")):
        out["multi_color_style"] = style

    name = local.get("color_name")
    name_changed = bool(name) and _text(name) != _text(remote.get("color_name"))

    if colors_changed:
        items = []
        for index, c in enumerate(local_colors):
            item = dict(c)
            remote_name = _remote_color_name(c["hex_code"], index, remote_colors)
            if remote_name:
                item["color_name"] = remote_name
            items.append(item)
        if name_changed and len(items) == 1:
            items[0]["color_name"] = name
        out["colors"] = items
        out["hex_color"] = items[0]["hex_code"]
        if name_changed:
            out["color_name"] = name
    elif name_changed:
        if len(local_colors) <= 1 and can_send_colors:
            # Einfarbig: Name steckt in colors[1], sonst ueberschreibt die DB ihn aus der Farbliste.
            first = dict(local_colors[0])
            first["color_name"] = name
            out["colors"] = [first]
            out["hex_color"] = first["hex_code"]
            out["color_name"] = name
        elif len(local_colors) > 1:
            out["color_name"] = name
        elif not remote_colors:
            out["color_name"] = name
    return out


def _narrow_manufacturer_edit(b: Build, remote: dict[str, Any]) -> dict[str, Any]:
    """Hersteller-Edit: leer ohne Unterschied; sonst immer ``name`` (die DB verlangt ihn), ``website`` nur bei Abweichung."""
    local = b.payload
    website_differs = "website" in local and not _same_value(local["website"], remote.get("website"))
    name_differs = "name" in local and not _same_value(local["name"], remote.get("name"))
    if not (website_differs or name_differs):
        return {}
    out: dict[str, Any] = {}
    if "name" in local:
        out["name"] = local["name"]
    if website_differs:
        out["website"] = local["website"]
    return out


MAX_MERGE_HOPS = 3


async def _follow_manufacturer_merge(
    db: AsyncSession, b: Build, stored_id: int, target: int
) -> bool:
    """Darf der lokale Hersteller dem Merge auf ``target`` folgen (Ziel nicht anderweitig belegt)?

    Nur lesend: Senden verlangt kein ``manufacturers:update``. Umgehaengt wird die lokale
    Verknuepfung beim naechsten Abgleich.
    """
    from app.services.filamentdb_import_service import apply_manufacturer_redirects

    result = await apply_manufacturer_redirects(db, {stored_id: target}, write=False)
    return any(item["local_id"] == b.local_id for item in result["relinked"])


async def narrow_edit(b: Build, db: AsyncSession | None = None) -> str:
    """Kuerzt b.payload eines Filament-/Hersteller-Edits per GET beim FDB-Eintrag.

    Rueckgabe: "ok" (gekuerzt, ggf. leer = keine Unterschiede), "dead" (404, nichts sendbar),
    "unknown" (GET gescheitert: Filament ohne Farbfelder, Hersteller ungekuerzt; die DB filtert).

    Mit ``db`` wird ein zusammengefuehrter Hersteller (404 ``manufacturer_merged`` mit
    ``merged_into``) ueber den Nachfolger geprueft (hoechstens ``MAX_MERGE_HOPS`` Spruenge).
    ``b.entity_id`` zeigt dann auf die neue ID; die lokale Verknuepfung bleibt unveraendert.
    """
    if b.entity_type not in ("filament", "manufacturer") or b.mode != "edit" or not b.entity_id:
        return "ok"
    is_filament = b.entity_type == "filament"

    def _unknown() -> str:
        if is_filament:
            b.payload = {k: v for k, v in b.payload.items() if k not in FILAMENT_COLOR_KEYS}
        return "unknown"

    stored_id = b.entity_id
    hops = 0
    while True:
        path = f"/filaments/{b.entity_id}" if is_filament else f"/manufacturers/{b.entity_id}"
        try:
            remote = await fdb_request("GET", path)
        except FilamentDBError as exc:
            if exc.status_code == 404:
                target = exc.merged_into
                if (
                    db is not None
                    and not is_filament
                    and target is not None
                    and target != b.entity_id
                    and hops < MAX_MERGE_HOPS
                    and await _follow_manufacturer_merge(db, b, stored_id, target)
                ):
                    hops += 1
                    b.entity_id = target
                    continue
                b.payload = {}
                return "dead"
            return _unknown()
        except Exception:  # noqa: BLE001
            return _unknown()
        break
    if not isinstance(remote, dict):
        return _unknown()
    b.payload = _narrow_filament_edit(b, remote) if is_filament else _narrow_manufacturer_edit(b, remote)
    return "ok"


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _same_value(new: Any, old: Any) -> bool:
    """Wie in der FilaMan-DB: Zahlen numerisch (1.25 == "1.250"), Texte ohne Randleerzeichen."""
    if new is None or old is None:
        return new is None and old is None
    a, b = _as_number(new), _as_number(old)
    if a is not None and b is not None:
        return abs(a - b) < 1e-9
    if isinstance(new, str) and isinstance(old, str):
        return new.strip() == old.strip()
    return new == old


async def is_sendable(
    db: AsyncSession, entity_type: str, local_id: int, user_id: int | None = None
) -> bool:
    """Gibt es lokal etwas, das an die FilaMan-DB gesendet werden könnte?

    Verknüpfte Druckmodelle: nie. Verknüpfte Filamente und Hersteller: nur bei Abweichung
    vom Stand in der DB (gleicher Helfer ``narrow_edit`` wie Vorschau und Senden; ein zusammengefuehrter Hersteller
    zaehlt als erreichbar, umgehaengt wird beim Abgleich); bei Gleichheit
    wird eine Beitragszeile (linked/approved) als synchron gestempelt. Verknüpfte Hersteller
    ohne Beitragszeile (Baseline) gelten nie als eigene Änderung, tote Verknüpfungen (404) nie
    als sendbar, wirksam geschützte Einträge nie. Netzwerkfehler und sonstige Fehler zählen als „sendbar“.
    """
    try:
        b = await build(db, entity_type, local_id)
    except FilamentDBError:
        return True
    if entity_type == "printer_model":
        return not any(x.get("code") == "already_linked" for x in b.blockers)
    if entity_type in ("filament", "manufacturer"):
        foreign = await get_row(db, entity_type, local_id)
        if foreign is not None and await _foreign_active_owner(db, foreign, user_id):
            return False  # offene Einreichung eines anderen Users (mit Token): nicht uebernehmbar
    if entity_type not in ("filament", "manufacturer") or b.mode != "edit" or not b.entity_id:
        return True
    if await is_protected(db, entity_type, local_id):
        return False
    row = await get_row(db, entity_type, local_id)
    if row is not None and row.status in ("pending", "waiting"):
        return True  # Einreichung steht aus, nicht doppelt senden lassen
    if entity_type == "manufacturer" and row is None:
        return False  # keine Baseline: Importiertes gilt nie als eigene Aenderung
    state = await narrow_edit(b, db)  # nur lesen: bei Merge "sendbar" statt "dead", kein Schreiben
    if state == "dead":
        return False  # tote ID: erst neu verknuepfen/trennen
    if state == "unknown":
        return bool(b.payload)
    if b.payload:
        return True
    if row is not None and row.status in ("linked", "approved"):
        await _stamp(db, row)
        await db.commit()
    return False


async def is_protected(db: AsyncSession, entity_type: str, local_id: int) -> bool:
    """Wirksam vor dem FilaMan-DB-Abgleich geschützt (Hersteller: eigenes Flag; Filament: gemeinsame Regel)."""
    if entity_type == "manufacturer":
        return bool(await db.scalar(select(Manufacturer.fdb_protected).where(Manufacturer.id == local_id)))
    if entity_type == "filament":
        return bool(await protected_filament_ids(db, [local_id]))
    return False


# ── Massenabgleich ───────────────────────────────────────────────────────



_RATE_LIMIT_BLOCKER = {
    "code": "filamentdb_rate_limited",
    "message": "FilamentDB rate limit reached, not checked. Please try again later",
}


def _bulk_matches(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in raw:
        score = m.get("score")
        score = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else 0.0
        label = m.get("label") or m.get("name")
        # Zusatzfelder der DB (Hersteller, Material, Farbe, Durchmesser …) für die Detailzeile:
        # nur einfache Werte, Strings gekürzt. Die Oberfläche gibt sie ausschließlich escaped aus.
        details = {
            k: (v[:200] if isinstance(v, str) else v)
            for k, v in m.items()
            if k not in ("type", "id", "label", "name", "score")
            and isinstance(k, str)
            and isinstance(v, (str, int, float))
            and not isinstance(v, bool)
        }
        out.append(
            {
                "type": m.get("type"),
                "id": m["id"],
                "label": label if isinstance(label, str) else None,
                "score": score,
                "details": details,
            }
        )
    out.sort(key=lambda m: m["score"], reverse=True)
    return out


async def _local_summary(db: AsyncSession, entity_type: str, local_id: int) -> dict[str, Any]:
    """Lokale Vergleichsdaten für die Detailzeile im Massenabgleich."""
    if entity_type == "manufacturer":
        mfr = await db.get(Manufacturer, local_id)
        return {"manufacturer": mfr.name} if mfr else {}
    fil = await db.get(Filament, local_id)
    if fil is None:
        return {}
    mfr = await db.get(Manufacturer, fil.manufacturer_id)
    link = await db.scalar(
        select(FilamentColor)
        .where(FilamentColor.filament_id == fil.id)
        .order_by(FilamentColor.position)
        .limit(1)
    )
    color = await db.get(Color, link.color_id) if link else None
    return {
        "manufacturer": mfr.name if mfr else None,
        "material": fil.material_type,
        "name": fil.designation,
        "color_name": (link.display_name_override if link and link.display_name_override else None)
        or fil.manufacturer_color_name
        or (color.name if color else None),
        "color_hex": color.hex_code if color else None,
        "diameter_mm": fil.diameter_mm,
        "density_g_cm3": fil.density_g_cm3,
        "nominal_weight_g": fil.raw_material_weight_g,
        "temp_nozzle_min": (fil.extruder_temp_range_c or {}).get("min"),
        "temp_nozzle_max": (fil.extruder_temp_range_c or {}).get("max"),
        "temp_bed": (fil.bed_temp_range_c or {}).get("min"),
        "color_mode": fil.color_mode,
    }


BULK_BATCH_MAX = 25
RATE_LIMIT_MAX_WAIT = 10.0  # höchstens so lange (Sekunden) auf Retry-After warten
RATE_LIMIT_DEFAULT_WAIT = 1.0


def _is_rate_limited(exc: FilamentDBError) -> bool:
    return exc.status_code == 429 and exc.code in ("filamentdb_rate_limited", "filamentdb_error")


async def _check_with_retry(db: AsyncSession, b: Build, token: str) -> list[dict[str, Any]]:
    """``check_matches``; bei 429 einmal nach Retry-After (höchstens 10 s) wiederholen."""
    try:
        return await check_matches(db, b, token)
    except FilamentDBError as exc:
        if not _is_rate_limited(exc):
            raise
        wait = exc.retry_after if exc.retry_after is not None else RATE_LIMIT_DEFAULT_WAIT
        await asyncio.sleep(min(wait, RATE_LIMIT_MAX_WAIT))
        return await check_matches(db, b, token)


async def bulk_candidates(db: AsyncSession, user_id: int | None, entity_type: str) -> dict[str, Any]:
    """Lokal unverknüpfte Hersteller bzw. Filamente (ohne Aufruf an die FilaMan-DB).

    Kandidat: kein ``custom_fields.filamentdb_id`` und keine Einreichung in ACTIVE_STATUSES.
    Der Token wird früh geprüft, damit das Frontend Token-Fehler vor dem ersten Paket sieht.
    """
    if entity_type not in ("manufacturer", "filament"):
        raise _err(422, "invalid_type", f"Bulk check is not available for {entity_type}")
    await require_token(db, user_id)
    ids = await _candidate_ids(db, entity_type)
    return {"type": entity_type, "ids": ids, "total": len(ids)}


async def _candidate_ids(db: AsyncSession, entity_type: str) -> list[int]:
    model = Manufacturer if entity_type == "manufacturer" else Filament
    busy = set(
        await db.scalars(
            select(FilamentDBContribution.local_id).where(
                FilamentDBContribution.entity_type == entity_type,
                FilamentDBContribution.status.in_(ACTIVE_STATUSES),
            )
        )
    )
    # Wirksam geschützte Einträge werden gar nicht erst angeboten (weder prüfen noch vorschlagen).
    protected = (
        await protected_manufacturer_ids(db) if entity_type == "manufacturer" else await protected_filament_ids(db)
    )
    objs = (await db.scalars(select(model).order_by(model.id))).all()
    return [o.id for o in objs if not _cf_id(o.custom_fields) and o.id not in busy and o.id not in protected]


async def bulk_check(
    db: AsyncSession,
    user_id: int | None,
    entity_type: str,
    *,
    auto_link_exact: bool,
    ids: list[int],
) -> dict[str, Any]:
    """Prüft ein Paket (max. ``BULK_BATCH_MAX``) unverknüpfter Objekte gegen die FilaMan-DB.

    Ids, die inzwischen verknüpft, aktiv eingereicht oder gelöscht sind, werden still
    übersprungen und nicht in ``total`` gezählt. Je Objekt sequenziell ``build`` +
    ``check_matches``; ein Fehler eines Objekts ergibt Kategorie ``blocked``, nur ein
    ungültiger Token bricht den Lauf ab.
    """
    if entity_type not in ("manufacturer", "filament"):
        raise _err(422, "invalid_type", f"Bulk check is not available for {entity_type}")
    if not ids or len(ids) > BULK_BATCH_MAX:
        raise _err(422, "invalid_ids", f"ids must contain 1 to {BULK_BATCH_MAX} entries")
    token = await require_token(db, user_id)

    still_open = set(await _candidate_ids(db, entity_type))
    candidates = [i for i in dict.fromkeys(ids) if i in still_open]

    items: list[dict[str, Any]] = []
    rate_limited = False
    for local_id in candidates:
        if rate_limited:
            # Nach einem Limit der DB die restlichen Einträge nicht prüfen, aber klar kennzeichnen.
            items.append(
                {
                    "local_id": local_id,
                    "label": await _label(db, entity_type, local_id) or f"#{local_id}",
                    "category": "blocked",
                    "matches": [],
                    "blockers": [_RATE_LIMIT_BLOCKER],
                    "local": await _local_summary(db, entity_type, local_id),
                }
            )
            continue
        item: dict[str, Any] = {
            "local_id": local_id,
            "label": await _label(db, entity_type, local_id) or f"#{local_id}",
            "category": "none",
            "matches": [],
            "blockers": [],
            "local": await _local_summary(db, entity_type, local_id),
        }
        try:
            b = await build(db, entity_type, local_id)
            if b.blockers:
                item["category"] = "blocked"
                item["blockers"] = b.blockers
            else:
                item["matches"] = _bulk_matches(await _check_with_retry(db, b, token))
                best = item["matches"][0] if item["matches"] else None
                protected = await is_protected(db, entity_type, local_id)
                if protected:
                    item["protected"] = True  # nie automatisch verknuepfen, nur Vorschlaege
                if auto_link_exact and not protected and best and best["score"] >= AUTO_LINK_SCORE:
                    async with entity_lock(entity_type, local_id):
                        await link(db, user_id, entity_type, local_id, best["id"])
                    item["category"] = "linked"
                    item["linked_remote_id"] = best["id"]
                elif item["matches"]:
                    item["category"] = "suggested"
                if b.dependencies:
                    item["dependencies"] = [
                        {"type": t, "local_id": lid, "label": lb} for t, lid, lb in b.dependencies
                    ]
        except FilamentDBError as exc:
            if exc.status_code == 401 or exc.code in ("invalid_token", "filamentdb_token_invalid"):
                raise
            await db.rollback()
            if _is_rate_limited(exc):
                if not items:
                    # Gleich der erste Eintrag: Lauf abbrechen (das Frontend stoppt bei diesem Code).
                    raise _err(429, "filamentdb_rate_limited", _RATE_LIMIT_BLOCKER["message"]) from exc
                rate_limited = True
                item["category"] = "blocked"
                item["matches"] = []
                item["blockers"] = [_RATE_LIMIT_BLOCKER]
                items.append(item)
                continue
            item["category"] = "blocked"
            item["matches"] = []
            item["blockers"] = [{"code": exc.code, "message": exc.message}]
        except Exception as exc:  # noqa: BLE001 - ein Objekt darf den Lauf nicht beenden
            logger.warning("Bulk check failed for %s %s: %s", entity_type, local_id, exc)
            await db.rollback()
            item["category"] = "blocked"
            item["matches"] = []
            item["blockers"] = [{"code": "check_failed", "message": str(exc)}]
        items.append(item)

    counts = {c: 0 for c in ("linked", "suggested", "none", "blocked")}
    for item in items:
        counts[item["category"]] += 1
    result: dict[str, Any] = {
        "type": entity_type,
        "items": items,
        "counts": counts,
        "total": len(items),
    }
    if rate_limited:
        result["rate_limited"] = True  # additiv: Rest des Pakets wurde nicht geprüft
    return result


async def unlink(
    db: AsyncSession, entity_type: str, local_id: int
) -> None:
    """Entfernt nur ``custom_fields.filamentdb_id``; übrige Custom-Fields bleiben unverändert.

    Eine reine Verknüpfungs-/Freigabezeile (Status ``linked``/``approved``) wird gelöscht, damit das Objekt wieder
    als Kandidat gilt. Echte Einreichungen bleiben unangetastet.
    """
    if entity_type not in ("manufacturer", "filament"):
        raise _err(422, "invalid_type", f"Unlink is not available for {entity_type}")
    async with entity_lock(entity_type, local_id):
        obj = (
            await _get_manufacturer(db, local_id)
            if entity_type == "manufacturer"
            else await _get_filament(db, local_id)
        )
        cf = dict(obj.custom_fields or {})
        cf.pop("filamentdb_id", None)
        obj.custom_fields = cf or None
        row = await get_row(db, entity_type, local_id)
        if row is not None and row.status in ("linked", "approved"):
            await db.delete(row)
        await db.commit()


# ── Lokale Verknüpfung ───────────────────────────────────────────────────


def _with_cf(custom_fields: dict[str, Any] | None, remote_id: int) -> dict[str, Any]:
    merged = dict(custom_fields or {})
    merged["filamentdb_id"] = remote_id
    return merged


async def _apply_link(
    db: AsyncSession, entity_type: str, local_id: int, remote_id: int
) -> None:
    if entity_type == "manufacturer":
        mfr = await _get_manufacturer(db, local_id)
        mfr.custom_fields = _with_cf(mfr.custom_fields, remote_id)
    elif entity_type == "filament":
        fil = await _get_filament(db, local_id)
        fil.custom_fields = _with_cf(fil.custom_fields, remote_id)
    elif entity_type == "printer_model":
        printer = await _get_model_source(db, local_id)
        printer.filamentdb_printer_model_id = remote_id
        if printer.printer_manufacturer and printer.printer_model:
            # Profil-Quelle (local_id < 0) läuft unter filaments:update, darf also keine Drucker ändern.
            tables = (FilamentPrinterProfile,) if local_id < 0 else (Printer, FilamentPrinterProfile)
            for table in tables:
                same = await db.scalars(
                    select(table).where(
                        func.lower(table.printer_manufacturer) == printer.printer_manufacturer.lower(),
                        func.lower(table.printer_model) == printer.printer_model.lower(),
                        table.filamentdb_printer_model_id.is_(None),
                        *((table.deleted_at.is_(None),) if table is Printer else ()),
                    )
                )
                for other in same:
                    other.filamentdb_printer_model_id = remote_id
        from app.api.v1.filamentdb_proxy import clear_printer_models_cache

        clear_printer_models_cache()
    # print_profile: keine lokale Spalte, der Stand steht in der Beitragszeile.


async def _upsert_row(
    db: AsyncSession, entity_type: str, local_id: int, user_id: int | None
) -> FilamentDBContribution:
    row = await get_row(db, entity_type, local_id)
    if row is None:
        row = FilamentDBContribution(
            entity_type=entity_type, local_id=local_id, status="draft", created_by=user_id
        )
        try:
            # Savepoint: ein zweiter, paralleler Worker scheitert am Unique-Constraint, ohne die Session zu vergiften.
            async with db.begin_nested():
                db.add(row)
                await db.flush()
        except IntegrityError as exc:
            raise _err(
                409,
                "already_submitted",
                "This object is already being submitted",
            ) from exc
        _new_drafts(db).append(row.id)
    return row


def _new_drafts(db: AsyncSession) -> list[int]:
    """IDs der in diesem Ablauf neu angelegten Entwurfszeilen (je Session)."""
    return db.sync_session.info.setdefault("fdb_new_drafts", [])


async def _discard_new_drafts(db: AsyncSession) -> None:
    """Entwurfszeilen entfernen, die dieser Ablauf angelegt hat und die nie gesendet wurden.

    Zwischen-Commits nach erfolgreichen Sendungen schreiben auch die noch nicht gesendeten
    abhaengigen Zeilen (``draft``) fest; scheitert der Ablauf danach, duerfen sie nicht als
    halber Zustand stehen bleiben.
    """
    ids = list(_new_drafts(db))
    _new_drafts(db).clear()
    if not ids:
        return
    await db.execute(
        update(FilamentDBContribution)
        .where(FilamentDBContribution.depends_on_id.in_(ids))
        .values(depends_on_id=None)
    )
    await db.execute(
        delete(FilamentDBContribution).where(
            FilamentDBContribution.id.in_(ids),
            FilamentDBContribution.status == "draft",
            FilamentDBContribution.remote_submission_id.is_(None),
            FilamentDBContribution.remote_entity_id.is_(None),
        )
    )


async def _foreign_active_owner(
    db: AsyncSession, row: FilamentDBContribution, user_id: int | None
) -> bool:
    """Gehoert eine offene Einreichung (pending/waiting) einem anderen User, der sie noch pflegen kann?

    Ja, wenn ``created_by`` ein anderer, noch existierender User mit gespeichertem FilaMan-DB-Token ist.
    """
    if user_id is None or row.created_by is None or row.created_by == user_id:
        return False
    if row.status not in ("pending", "waiting"):
        return False
    owner = await get_user(db, row.created_by)
    return owner is not None and bool(owner.filamentdb_token_enc)


async def _guard_foreign_active(
    db: AsyncSession, row: FilamentDBContribution, user_id: int | None
) -> None:
    if await _foreign_active_owner(db, row, user_id):
        raise _err(
            409,
            "already_submitted",
            "This object was already submitted by another user and is still waiting for review",
        )


async def _take_over(db: AsyncSession, row: FilamentDBContribution, user_id: int | None) -> None:
    """Sendet ein anderer User erneut, ist das eine neue Einreichung unter seinem Konto.

    Verknüpfte und freigegebene Zeilen bleiben unverändert (die DB-Daten stehen
    schon). Offene Einreichungen (pending/waiting) eines anderen Users, der noch existiert und
    einen Token hat, werden nicht übernommen (409 ``already_submitted``). Bei allen anderen werden
    die alten Remote-IDs verworfen, damit der Abgleich nicht mit dem Token des neuen Users nach
    fremden Einreichungen fragt.
    """
    if user_id is None or row.created_by == user_id:
        return
    if row.status in ("linked", "approved"):
        return
    await _guard_foreign_active(db, row, user_id)
    row.created_by = user_id
    if row.remote_submission_id is not None:
        row.remote_submission_id = None
        row.remote_entity_id = None
        row.last_checked_at = None


async def _adopt_remote_fields(db: AsyncSession, local_id: int, match_id: int, keys: list[str]) -> None:
    """Gewählte Felder des FilaMan-DB-Eintrags ins lokale Filament übernehmen (Werte holt der Server selbst)."""
    from app.services.filamentdb_adopt import ADOPTABLE_FIELDS, apply_adopted_fields

    unknown = [k for k in keys if k not in ADOPTABLE_FIELDS]
    if unknown:
        raise _err(422, "adopt_field_invalid", f"Field cannot be adopted: {unknown[0]}")
    if await is_protected(db, "filament", local_id):
        raise _err(409, "filament_protected", "This filament is protected from FilaMan-DB sync")
    fil = await _get_filament(db, local_id)
    remote = await fdb_request("GET", f"/filaments/{match_id}")
    if not isinstance(remote, dict):
        raise _err(502, "filamentdb_invalid_response", "FilaMan-DB returned an invalid filament")
    try:
        await apply_adopted_fields(db, fil, remote, keys)
    except ValueError as exc:
        raise _err(422, "adopt_value_invalid", f"The FilaMan-DB value cannot be adopted: {exc}") from exc


async def link(
    db: AsyncSession,
    user_id: int | None,
    entity_type: str,
    local_id: int,
    match_id: int,
    adopt_fields: list[str] | None = None,
) -> FilamentDBContribution:
    await build(db, entity_type, local_id)  # prüft, dass das lokale Objekt existiert
    existing = await get_row(db, entity_type, local_id)
    if existing is not None:
        # Offene Einreichung eines anderen Users nicht verwaisen lassen (wie beim Senden).
        await _guard_foreign_active(db, existing, user_id)
    if adopt_fields:
        if entity_type != "filament":
            raise _err(422, "adopt_not_allowed", "Fields can only be adopted for filaments")
        await _adopt_remote_fields(db, local_id, match_id, adopt_fields)
    await _apply_link(db, entity_type, local_id, match_id)
    row = await _upsert_row(db, entity_type, local_id, user_id)
    row.status = "linked"
    row.remote_entity_id = match_id
    row.remote_submission_id = None
    row.depends_on_id = None
    row.payload = None
    row.last_error = None
    await _stamp(db, row)
    await db.commit()
    await db.refresh(row)
    return row


# ── Senden ───────────────────────────────────────────────────────────────


def _raise_blockers(b: Build) -> None:
    first = b.blockers[0]
    extra = {k: v for k, v in first.items() if k not in ("code", "message")}
    extra["blockers"] = b.blockers
    status = 422 if first["code"] == "implausible_value" else 409
    raise _err(status, first["code"], first["message"], **extra)


async def _ensure_dependency(
    db: AsyncSession, token: str, user_id: int | None, entity_type: str, local_id: int
) -> FilamentDBContribution:
    row = await get_row(db, entity_type, local_id)
    if row is not None and row.status in ACTIVE_STATUSES + ("rejected",):
        return row
    return await _submit_row(db, token, user_id, entity_type, local_id, as_dependency=True)


async def _submit_row(
    db: AsyncSession,
    token: str,
    user_id: int | None,
    entity_type: str,
    local_id: int,
    *,
    shown_matches: list[dict[str, Any]] | None = None,
    as_dependency: bool = False,
) -> FilamentDBContribution:
    b = await build(db, entity_type, local_id)
    if b.blockers:
        _raise_blockers(b)
    row = await _upsert_row(db, entity_type, local_id, user_id)
    # Eigene, vom Prüfer zur Überarbeitung zurückgegebene Einreichung: dieselbe Einreichung wird überarbeitet.
    # Vor _take_over auswerten: eine fremde, übernommene Zeile verliert dort ihre Remote-ID.
    replaces = (
        row.remote_submission_id
        if not as_dependency
        and row.status == "changes_requested"
        and row.remote_submission_id is not None
        and user_id is not None
        and row.created_by == user_id
        else None
    )
    await _take_over(db, row, user_id)
    if b.mode == "edit" and user_id is not None and row.created_by != user_id:
        # Update eines verknuepften Objekts: die Freigabe wird mit dem Token des Senders abgefragt.
        # Eine offene Einreichung eines anderen Users bleibt dabei geschuetzt.
        await _guard_foreign_active(db, row, user_id)
        row.created_by = user_id

    if as_dependency and entity_type == "manufacturer":
        # Derselbe Hersteller existiert schon in der DB: verknüpfen statt einreichen. Das gilt auch
        # für einen geschützten Hersteller: gesetzt wird nur die Verknüpfung (sonst entstünde eine
        # doppelte Hersteller-Einreichung); Felder werden dabei nicht verändert.
        matches = await check_matches(db, b, token)
        if matches and float(matches[0].get("score") or 0) >= AUTO_LINK_SCORE:
            await _apply_link(db, entity_type, local_id, int(matches[0]["id"]))
            row.status = "linked"
            row.remote_entity_id = int(matches[0]["id"])
            row.last_error = None
            await _stamp(db, row)
            await db.flush()
            return row
        shown_matches = [
            {"type": m.get("type"), "id": m.get("id"), "score": m.get("score")} for m in matches
        ]

    await _send_or_wait(db, token, user_id, row, b, shown_matches, replaces=replaces)
    return row


async def _mark_no_changes(db: AsyncSession, row: FilamentDBContribution) -> None:
    """DB hat schon dieselben Werte: als synchron markieren, kein Fehlerstatus."""
    if row.status in ("draft", "error"):
        row.status = "linked"
    row.last_error = None
    await _stamp(db, row)
    row._no_changes = True  # type: ignore[attr-defined]  # nur für die Antwort, nicht persistiert
    await db.flush()


async def _send_or_wait(
    db: AsyncSession,
    token: str,
    user_id: int | None,
    row: FilamentDBContribution,
    b: Build,
    shown_matches: list[dict[str, Any]] | None = None,
    *,
    replaces: int | None = None,
) -> None:
    if b.dependencies:
        dep_rows = [
            await _ensure_dependency(db, token, user_id, t, lid) for t, lid, _label in b.dependencies
        ]
        await db.flush()
        # Hersteller war schon in der DB und wurde verknüpft: dann geht es gleich weiter.
        rebuilt = await build(db, b.entity_type, b.local_id)
        if rebuilt.dependencies or rebuilt.blockers:
            row.status = "waiting"
            row.depends_on_id = dep_rows[0].id
            row.payload = b.payload
            row.last_error = None
            await _stamp(db, row)
            await db.flush()
            return
        b = rebuilt

    if b.mode == "edit" and b.entity_type in ("filament", "manufacturer"):
        state = await narrow_edit(b, db)  # Merge: an die neue ID senden, lokal nichts umhaengen
        if state == "dead":
            raise _err(409, "link_dead", "The linked FilamentDB entry no longer exists")
        if not b.payload:
            await _mark_no_changes(db, row)
            return
    row.payload = b.payload
    row.last_error = None
    row.depends_on_id = None
    client_ref = f"filaman-{b.entity_type}-{b.local_id}"
    if b.mode == "update":
        try:
            await fdb_request(
                "PUT", f"/print-profiles/{b.entity_id}", token=token, json=b.payload
            )
        except FilamentDBError as exc:
            if exc.code != "no_changes":
                raise
            await _mark_no_changes(db, row)
            return
        row.status = "published"
    else:
        body: dict[str, Any] = {
            "type": b.entity_type,
            "entity_id": b.entity_id,
            "data": b.payload,
            "client_ref": client_ref,
            "shown_matches": _clean_shown_matches(shown_matches),
        }
        if replaces is not None and b.entity_type != "print_profile":
            body["replaces_submission_id"] = replaces
        try:
            resp = await fdb_request("POST", "/contribute", token=token, json=body)
        except FilamentDBError as exc:
            if exc.code != "no_changes" or b.mode != "edit":
                raise
            await _mark_no_changes(db, row)
            return
        resp = resp if isinstance(resp, dict) else {}
        if b.entity_type == "print_profile":
            row.status = "published"
            row.remote_entity_id = resp.get("print_profile_id")
            row.remote_submission_id = None
        else:
            row.status = "pending"
            row.remote_submission_id = resp.get("submission_id")
            # EDIT: Ziel ist der bestehende FDB-Eintrag; CREATE: kein alter Wert bleibt stehen.
            row.remote_entity_id = b.entity_id if b.mode == "edit" and b.entity_id else None
    await _commit_sent(db, row)


async def _commit_sent(db: AsyncSession, row: FilamentDBContribution) -> None:
    """Nach erfolgreichem POST/PUT die Zeile sofort dauerhaft speichern (Status, IDs, Stempel).

    Scheitert ein spaeterer Schritt einer Abhaengigkeitskette, geht die Zeile einer schon
    gesendeten Einreichung sonst verloren und das Objekt wuerde doppelt eingereicht.
    """
    try:
        await _stamp(db, row)
    except FilamentDBError:
        logger.warning("Could not stamp contribution %s after sending", row.id)
    await db.commit()
    db.sync_session.info["fdb_committed"] = True


async def submit(
    db: AsyncSession,
    user_id: int | None,
    entity_type: str,
    local_id: int,
    *,
    action: str,
    match_id: int | None = None,
    shown_matches: list[dict[str, Any]] | None = None,
    adopt_fields: list[str] | None = None,
) -> FilamentDBContribution:
    # Eine Sperre je (Typ, lokale ID): Doppelklick oder parallele Anfragen laufen nacheinander.
    async with entity_lock(entity_type, local_id):
        return await _submit_locked(
            db,
            user_id,
            entity_type,
            local_id,
            action=action,
            match_id=match_id,
            shown_matches=shown_matches,
            adopt_fields=adopt_fields,
        )


async def _existing_unchanged_pending(
    db: AsyncSession, user_id: int | None, entity_type: str, local_id: int
) -> FilamentDBContribution | None:
    """Eigene offene Einreichung (CREATE) mit unverändertem Stand: gibt es schon, nicht noch einmal senden."""
    row = await get_row(db, entity_type, local_id)
    if (
        row is None
        or user_id is None
        or row.created_by != user_id
        or row.status != "pending"
        or row.remote_submission_id is None
        or row.payload_hash is None
    ):
        return None
    await db.refresh(row)  # frisch laden: eine parallele Anfrage hat evtl. gerade erst gesendet
    if row.status != "pending" or row.remote_submission_id is None or row.payload_hash is None:
        return None
    b = await build(db, entity_type, local_id)
    if b.mode != "create" or b.blockers:
        return None
    try:
        current = await local_fingerprint(db, entity_type, local_id)
    except FilamentDBError:
        return None
    return row if row.payload_hash == current else None


async def _submit_locked(
    db: AsyncSession,
    user_id: int | None,
    entity_type: str,
    local_id: int,
    *,
    action: str,
    match_id: int | None = None,
    shown_matches: list[dict[str, Any]] | None = None,
    adopt_fields: list[str] | None = None,
) -> FilamentDBContribution:
    if action == "link":
        if not match_id:
            raise _err(422, "match_required", "match_id is required to link")
        # match_id kommt vom Client: nur übernehmen, was die DB für genau dieses Objekt vorschlägt.
        token = await require_token(db, user_id)
        b = await build(db, entity_type, local_id)
        matches = await check_matches(db, b, token)
        if match_id not in {m["id"] for m in matches}:
            raise _err(400, "filamentdb_match_invalid", "match_id is not a match for this object")
        return await link(db, user_id, entity_type, local_id, match_id, adopt_fields)
    token = await require_token(db, user_id)
    existing = await _existing_unchanged_pending(db, user_id, entity_type, local_id)
    if existing is not None:
        return existing
    db.sync_session.info.pop("fdb_committed", None)
    _new_drafts(db).clear()
    try:
        row = await _submit_row(
            db, token, user_id, entity_type, local_id, shown_matches=shown_matches
        )
    except Exception:
        if db.sync_session.info.get("fdb_committed"):
            # Schon gesendete Schritte sind committet; Halbfertiges zurueckrollen, die dabei
            # mitgeschriebenen Entwuerfe entfernen. Ohne Zwischen-Commit rollt die Session ohnehin zurueck.
            await db.rollback()
            await _discard_new_drafts(db)
            await db.commit()
        raise
    _new_drafts(db).clear()
    await db.commit()
    await db.refresh(row)
    return row


# ── Abgleich ─────────────────────────────────────────────────────────────

_REMOTE_STATUS = {
    "pending": "pending",
    "in_review": "pending",
    "changes_requested": "changes_requested",
    "approved": "approved",
    "rejected": "rejected",
}


_TRANSIENT_CODES = frozenset(
    {
        "filamentdb_timeout",
        "filamentdb_unreachable",
        "filamentdb_rate_limited",
        "daily_limit_reached",
        "filamentdb_token_invalid",
        "filamentdb_token_missing",
        "filamentdb_token_undecryptable",
        "invalid_token",
    }
)


def is_transient_error(exc: FilamentDBError) -> bool:
    """Vorübergehender Fehler (Timeout, 5xx, nicht erreichbar, 429/Tageslimit, Token): später erneut versuchen."""
    return exc.status_code in (401, 429) or exc.status_code >= 500 or exc.code in _TRANSIENT_CODES


async def _advance_row(db: AsyncSession, token: str, row: FilamentDBContribution) -> str:
    """Eine wartende Zeile senden. Ergebnis: ``progressed``, ``idle`` oder ``stop`` (vorübergehender Fehler)."""
    dep = await db.get(FilamentDBContribution, row.depends_on_id) if row.depends_on_id else None
    if dep is not None and dep.status in ("rejected", "error"):
        row.status = "error"
        row.last_error = f"Dependency was {dep.status}: {dep.entity_type} #{dep.local_id}"
        return "progressed"
    saved_dependency = row.depends_on_id
    try:
        b = await build(db, row.entity_type, row.local_id)
        if b.blockers:
            row.status = "error"
            row.last_error = b.blockers[0]["message"]
            return "progressed"
        await _send_or_wait(db, token, row.created_by, row, b)
    except FilamentDBError as exc:
        await _discard_new_drafts(db)
        if is_transient_error(exc):
            row.status = "waiting"
            row.depends_on_id = saved_dependency
            row.last_error = exc.message
            await db.flush()
            return "stop"
        row.status = "error"
        row.last_error = exc.message
        return "progressed"
    except Exception:
        # Lokales Objekt gelöscht o. Ä.: Beitrag verwerfen statt ewig warten.
        logger.exception("Waiting contribution %s failed", row.id)
        await _discard_new_drafts(db)
        row.status = "error"
        row.last_error = "Local object no longer available"
        return "progressed"
    return "progressed" if row.status != "waiting" else "idle"


async def advance_waiting(db: AsyncSession, token: str, user_id: int) -> None:
    """Sendet wartende Beiträge dieses Users, deren Voraussetzungen erfüllt sind.

    Vorübergehende Fehler (siehe ``is_transient_error``) lassen die Zeile auf ``waiting`` (nur
    ``last_error`` wird gesetzt) und beenden den Durchlauf für diesen User; endgültige Fehler
    setzen ``error``.
    """
    for _ in range(4):
        waiting = (
            await db.scalars(
                select(FilamentDBContribution).where(
                    FilamentDBContribution.status == "waiting",
                    FilamentDBContribution.created_by == user_id,
                )
            )
        ).all()
        progressed = False
        for row in waiting:
            # Pro Zeile gesperrt (wie submit), die Zeile frisch laden: nur senden, wenn sie noch wartet.
            async with entity_lock(row.entity_type, row.local_id):
                try:
                    await db.refresh(row)
                except Exception:  # noqa: BLE001 - Zeile inzwischen gelöscht
                    continue
                if row.status != "waiting" or row.created_by != user_id:
                    continue
                outcome = await _advance_row(db, token, row)
            if outcome == "stop":
                return
            progressed = progressed or outcome == "progressed"
        await db.flush()
        if not progressed:
            break


SUBMISSIONS_CHUNK = 100  # die FilaMan-DB lehnt mehr als 200 IDs je Abfrage ab


async def _drop_unlinked_edit_row(db: AsyncSession, row: FilamentDBContribution) -> None:
    """Zeile löschen (Objekt wird wieder Kandidat); Verweise anderer Zeilen darauf lösen."""
    await db.execute(
        update(FilamentDBContribution)
        .where(FilamentDBContribution.depends_on_id == row.id)
        .values(depends_on_id=None)
    )
    await db.delete(row)
    await db.flush()


WITHDRAWABLE_STATUSES = ("pending", "waiting", "changes_requested")


async def _object_linked(db: AsyncSession, row: FilamentDBContribution) -> int | None:
    """Verknüpfungs-ID des lokalen Objekts (0 = verknüpft ohne bekannte ID), sonst ``None``."""
    try:
        if row.entity_type in ("manufacturer", "filament"):
            obj = await db.get(Manufacturer if row.entity_type == "manufacturer" else Filament, row.local_id)
            return (_cf_id(obj.custom_fields) or None) if obj is not None else None
        if row.entity_type == "printer_model":
            source = await _get_model_source(db, row.local_id)
            return source.filamentdb_printer_model_id or None
    except FilamentDBError:
        return None
    return None


async def _reset_or_drop(db: AsyncSession, row: FilamentDBContribution) -> None:
    """Zurückgezogene Einreichung lokal entfernen.

    Ist das Objekt noch verknüpft (Update-Einreichung), geht die Zeile auf ``linked`` zurück; der
    Hash wird geleert, damit sie als lokal geändert gilt und das Update erneut gesendet werden kann.
    Sonst entfällt die Zeile, das Objekt ist wieder Kandidat.
    """
    linked_id = await _object_linked(db, row)
    if linked_id:
        row.status = "linked"
        row.remote_submission_id = None
        row.depends_on_id = None
        row.last_error = None
        row.payload = None
        row.payload_hash = None
        row.remote_entity_id = row.remote_entity_id or linked_id
        await db.execute(
            update(FilamentDBContribution)
            .where(FilamentDBContribution.depends_on_id == row.id)
            .values(depends_on_id=None)
        )
        await db.flush()
    else:
        await _drop_unlinked_edit_row(db, row)


async def _remove_withdrawn(db: AsyncSession, row: FilamentDBContribution, user_id: int) -> list[int]:
    """Zeile (Aufrufer hält deren entity_lock) und davon abhängige wartende Zeilen desselben Users entfernen.

    Sonst würde ``advance_waiting`` die zurückgezogene Abhängigkeit über ``_ensure_dependency``
    stillschweigend erneut senden. Verweise anderer Zeilen auf die Hauptzeile löst erst
    ``_reset_or_drop`` der Hauptzeile.

    Locks: Vor dem Warten auf einen Lock gibt es keine offene Schreibtransaktion (Anfang: Commit,
    Sammeln nur lesend, je abhängiger Zeile Lock -> Änderung -> Commit im Lock). Sonst blockiert ein
    Halter von submit/advance_waiting, der schreiben will, an der SQLite-Sperre. Die Locks der
    abhängigen Zeilen werden nacheinander gehalten, nie verschachtelt untereinander. Ein Abbruch
    zwischen den Commits ist harmlos: ein Wiederholen findet nur noch die übrigen Zeilen.
    Das Ergebnis gilt für die Hauptzeile erst nach dem Commit des Aufrufers.
    """
    await db.commit()
    row_id = row.id
    dependents: list[int] = []
    seen = {row_id}
    frontier = [row_id]
    while frontier:
        deps = (
            await db.scalars(
                select(FilamentDBContribution).where(FilamentDBContribution.depends_on_id.in_(frontier))
            )
        ).all()
        frontier = []
        for dep in deps:
            if dep.id in seen:
                continue
            seen.add(dep.id)
            if dep.status == "waiting" and dep.created_by == user_id:
                dependents.append(dep.id)
                frontier.append(dep.id)
    removed: list[int] = []
    for dep_id in reversed(dependents):  # tiefste Abhängigkeit zuerst
        dep = await db.get(FilamentDBContribution, dep_id)
        if dep is None:
            continue
        async with entity_lock(dep.entity_type, dep.local_id):
            try:
                await db.refresh(dep)
            except Exception:  # noqa: BLE001 - inzwischen gelöscht
                continue
            if dep.status != "waiting" or dep.created_by != user_id:
                continue
            await _reset_or_drop(db, dep)
            await db.commit()
            removed.append(dep_id)
    await _reset_or_drop(db, row)
    removed.append(row_id)
    return removed


async def withdraw(db: AsyncSession, user_id: int | None, contribution_id: int) -> dict[str, Any]:
    """Eigene, noch nicht entschiedene Einreichung zurückziehen (FilaMan-DB und lokal)."""
    not_found = _err(404, "contribution_not_found", "Contribution not found")
    row = await db.get(FilamentDBContribution, contribution_id)
    if row is None or user_id is None or row.created_by != user_id:
        raise not_found  # fremde Zeilen auch für Admins: der Token gehört dem Einreicher
    decided = False
    removed: list[int] = []
    async with entity_lock(row.entity_type, row.local_id):
        try:
            await db.refresh(row)
        except Exception as exc:  # noqa: BLE001 - Zeile inzwischen gelöscht
            raise not_found from exc
        if row.created_by != user_id:
            raise not_found
        if row.status not in WITHDRAWABLE_STATUSES:
            raise _err(409, "contribution_not_withdrawable", "This contribution can no longer be withdrawn")
        if row.remote_submission_id is not None:
            # Auch eine wartende Zeile kann noch die ID einer früheren, offenen Einreichung tragen
            # (zurückgegebene Einreichung, die auf eine Abhängigkeit wartet).
            token = await require_token(db, user_id)
            try:
                await fdb_request("POST", f"/me/submissions/{row.remote_submission_id}/withdraw", token=token)
            except FilamentDBError as exc:
                if exc.status_code == 404 and exc.code == "submission_not_found":
                    pass  # DB kennt sie nicht mehr: lokal entfernen
                elif exc.status_code == 404:
                    raise _err(
                        400,
                        "filamentdb_withdraw_unsupported",
                        "The FilaMan-DB server does not support withdrawing yet",
                    ) from exc
                elif exc.status_code == 409 and exc.code == "invalid_status":
                    # Eine wartende Zeile wurde nie neu gesendet: die alte, schon entschiedene
                    # Einreichung betrifft sie nicht, lokal zurückziehen ist richtig.
                    if row.status != "waiting":
                        decided = True
                else:
                    raise
        if not decided:
            removed = await _remove_withdrawn(db, row, user_id)
            await db.commit()
    if decided:
        # Außerhalb des Locks: der Abgleich nimmt Locks wartender Zeilen (auch dieser).
        try:
            await _refresh_user(db, user_id, token)
        except FilamentDBError:
            pass
        await db.commit()
        raise _err(409, "contribution_already_decided", "The submission was already decided")
    return {"withdrawn": True, "id": contribution_id, "removed_ids": removed}


STALE_AFTER = timedelta(days=14)
STALE_ERROR = "Submission no longer known to FilamentDB"


def _is_stale(row: FilamentDBContribution, now: datetime) -> bool:
    """Seit 14 Tagen angelegt. ``updated_at`` und ``last_checked_at`` ändern sich bei jedem Abgleich, taugen also nicht."""
    created = row.created_at
    if created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return now - created > STALE_AFTER


async def _expire_stuck_rows(db: AsyncSession, user_id: int, now: datetime) -> None:
    """Offene Zeilen ohne Remote-ID: die DB kennt sie nie, nach 14 Tagen als Fehler markieren."""
    stuck = (
        await db.scalars(
            select(FilamentDBContribution).where(
                FilamentDBContribution.created_by == user_id,
                FilamentDBContribution.status == "pending",
                FilamentDBContribution.remote_submission_id.is_(None),
            )
        )
    ).all()
    for row in stuck:
        if _is_stale(row, now):
            row.status = "error"
            row.last_error = STALE_ERROR


async def _apply_remote_withdrawals(
    db: AsyncSession,
    user_id: int,
    withdrawn: list[tuple[int, Any, str, int]],
    kept: list[FilamentDBContribution],
) -> list[FilamentDBContribution]:
    """Auf der Webseite zurückgezogene Zeilen lokal entfernen, je Zeile gesperrt und frisch geladen.

    Nur wenn die Zeile noch dem User gehört, offen ist und dieselbe Remote-ID trägt (sonst wurde sie
    inzwischen neu eingereicht oder anders behandelt und bleibt unberührt).
    """
    await db.commit()  # keine offenen Änderungen beim Warten auf Locks
    gone: set[int] = set()
    for row_id, remote_id, entity_type, local_id in withdrawn:
        async with entity_lock(entity_type, local_id):
            row = await db.get(FilamentDBContribution, row_id)
            if row is None:
                gone.add(row_id)
                continue
            try:
                await db.refresh(row)
            except Exception:  # noqa: BLE001 - inzwischen gelöscht
                gone.add(row_id)
                continue
            if (
                row.created_by != user_id
                or row.status not in ("pending", "changes_requested")
                or row.remote_submission_id != remote_id
            ):
                continue
            gone.update(await _remove_withdrawn(db, row, user_id))
            await db.commit()
    return [r for r in kept if r.id not in gone]


async def _refresh_user(db: AsyncSession, user_id: int, token: str) -> list[FilamentDBContribution]:
    await _expire_stuck_rows(db, user_id, datetime.now(UTC))
    open_rows = (
        await db.scalars(
            select(FilamentDBContribution).where(
                FilamentDBContribution.created_by == user_id,
                FilamentDBContribution.status.in_(("pending", "changes_requested")),
                FilamentDBContribution.remote_submission_id.is_not(None),
            )
        )
    ).all()
    now = datetime.now(UTC)
    kept: list[FilamentDBContribution] = list(open_rows)
    first_error: FilamentDBError | None = None
    withdrawn: list[tuple[int, Any, str, int]] = []
    if open_rows:
        by_id: dict[Any, dict[str, Any]] = {}
        failed: set[int] = set()
        for start in range(0, len(open_rows), SUBMISSIONS_CHUNK):
            chunk = open_rows[start : start + SUBMISSIONS_CHUNK]
            ids = ",".join(str(r.remote_submission_id) for r in chunk)
            try:
                data = await fdb_request(
                    "GET", "/me/submissions", token=token, params={"ids": ids, "include_withdrawn": "true"}
                )
            except FilamentDBError as exc:
                first_error = first_error or exc
                failed.update(r.id for r in chunk)
                continue
            for item in data if isinstance(data, list) else []:
                if isinstance(item, dict):
                    by_id[item.get("submission_id")] = item
        for row in open_rows:
            if row.id in failed:
                continue
            row.last_checked_at = now
            item = by_id.get(row.remote_submission_id)
            if item is not None and item.get("status") == "withdrawn":
                # Auf der Webseite zurückgezogen: nach der Schleife (ohne offene Änderungen) behandeln.
                withdrawn.append((row.id, row.remote_submission_id, row.entity_type, row.local_id))
                continue
            if item is None:
                # Der Server hat in einer erfolgreichen Abfrage nichts zu dieser ID geliefert.
                if _is_stale(row, now):
                    row.status = "error"
                    row.last_error = STALE_ERROR
                continue
            status = _REMOTE_STATUS.get(item.get("status"), row.status)
            row.status = status
            row.last_error = item.get("reviewer_comment") if status in ("rejected", "changes_requested") else None
            obj = None
            if status == "approved" and row.entity_type in ("manufacturer", "filament"):
                obj = await db.get(Manufacturer if row.entity_type == "manufacturer" else Filament, row.local_id)
            current_link = _cf_id(obj.custom_fields) if obj is not None else None
            if (
                status == "approved"
                and row.entity_type in ("manufacturer", "filament")
                and row.remote_entity_id is not None
                and not current_link
            ):
                # Freigabe eines Updates, das lokale Objekt wurde inzwischen getrennt: nicht neu
                # verknuepfen, die Zeile entfaellt und das Objekt ist wieder Kandidat.
                await _drop_unlinked_edit_row(db, row)
                kept.remove(row)
                continue
            if status == "approved" and current_link:
                # Freigabe eines Updates: bestehende Verknuepfung weder loesen noch umbiegen.
                row.remote_entity_id = current_link
                try:
                    if row.payload_hash is None:
                        await _stamp(db, row)
                except FilamentDBError:
                    pass
            elif status == "approved" and item.get("entity_id"):
                row.remote_entity_id = int(item["entity_id"])
                try:
                    try:
                        before = await local_fingerprint(db, row.entity_type, row.local_id)
                    except FilamentDBError:
                        before = None
                    await _apply_link(db, row.entity_type, row.local_id, row.remote_entity_id)
                    # Hash neu setzen, wenn er vorher zum lokalen Stand passte (oder fehlte):
                    # _apply_link ändert eigene Werte, echte lokale Änderungen bleiben sichtbar.
                    if row.payload_hash is None or (before is not None and row.payload_hash == before):
                        await _stamp(db, row)
                except FilamentDBError as exc:
                    row.last_error = exc.message
    if withdrawn:
        kept = await _apply_remote_withdrawals(db, user_id, withdrawn, kept)
    if first_error is not None:
        # Ergebnisse der erfolgreichen Blöcke behalten, den Fehler danach weiterreichen.
        await db.commit()
        raise first_error
    await advance_waiting(db, token, user_id)
    return kept


async def refresh(db: AsyncSession, user_id: int | None) -> list[FilamentDBContribution]:
    """Stand der offenen Einreichungen eines Users abfragen, wartende nachsenden.

    Ohne ``user_id`` (Hintergrund-Job) wird jeder User mit eigenen Beiträgen mit
    seinem eigenen Token abgeglichen; wer keinen (lesbaren) Token hat, wird
    übersprungen.
    """
    if user_id is not None:
        token = await get_token(db, user_id)
        if not token:
            return []
        rows = await _refresh_user(db, user_id, token)
        await db.commit()
        return rows

    owners = (
        await db.scalars(
            select(FilamentDBContribution.created_by)
            .where(
                FilamentDBContribution.created_by.is_not(None),
                FilamentDBContribution.status.in_(("pending", "changes_requested", "waiting")),
            )
            .distinct()
        )
    ).all()
    result: list[FilamentDBContribution] = []
    for owner_id in owners:
        try:
            token = await get_token(db, owner_id)
        except FilamentDBError as exc:
            logger.info("FilaMan-DB refresh skipped for user %s: %s", owner_id, exc.message)
            continue
        if not token:
            logger.info("FilaMan-DB refresh skipped for user %s: no token saved", owner_id)
            continue
        try:
            result.extend(await _refresh_user(db, owner_id, token))
            await db.commit()
        except FilamentDBError as exc:
            await db.rollback()
            logger.info("FilaMan-DB refresh for user %s failed: %s", owner_id, exc.message)
    return result


async def run_refresh_once() -> None:
    """Hintergrund-Job (alle 30 min): eigene Session, jeder User mit seinem Token."""
    from app.core.database import async_session_maker

    async with async_session_maker() as db:
        try:
            await refresh(db, None)
        except FilamentDBError as exc:
            await db.rollback()
            logger.info("FilaMan-DB refresh skipped: %s", exc.message)


# ── Liste ────────────────────────────────────────────────────────────────


async def _label_and_target(
    db: AsyncSession, entity_type: str, local_id: int
) -> tuple[str | None, dict[str, Any] | None]:
    """Anzeigename und Link-Ziel (lokales Objekt) in einem Durchgang; (None, None) wenn gelöscht."""
    if entity_type == "manufacturer":
        obj = await db.get(Manufacturer, local_id)
        if obj is None:
            return None, None
        return obj.name, {"type": "manufacturer", "id": obj.id}
    if entity_type == "filament":
        fil = await db.get(Filament, local_id)
        if fil is None:
            return None, None
        mfr = await db.get(Manufacturer, fil.manufacturer_id)
        label = f"{mfr.name} {fil.designation}" if mfr else fil.designation
        return label, {"type": "filament", "id": fil.id}
    if entity_type == "printer_model":
        target: dict[str, Any] | None
        if local_id < 0:
            source = await db.get(FilamentPrinterProfile, -local_id)
            target = {"type": "filament", "id": source.filament_id} if source else None
        else:
            source = await db.get(Printer, local_id)
            target = {"type": "printer", "id": source.id} if source else None
        if source is None:
            return None, None
        label = (
            " ".join(filter(None, [source.printer_manufacturer, source.printer_model]))
            or getattr(source, "name", None)
            or source.profile_name
        )
        return label, target
    profile = await db.get(FilamentPrinterProfile, local_id)
    if profile is None:
        return None, None
    fil = await db.get(Filament, profile.filament_id)
    label = f"{profile.profile_name} ({fil.designation})" if fil else profile.profile_name
    return label, ({"type": "filament", "id": fil.id} if fil else None)


async def _label(db: AsyncSession, entity_type: str, local_id: int) -> str | None:
    return (await _label_and_target(db, entity_type, local_id))[0]


async def _user_label(db: AsyncSession, user_id: int | None) -> str | None:
    user = await get_user(db, user_id)
    if user is None:
        return None
    return user.display_name or user.email


async def user_labels(db: AsyncSession, user_ids: set[int | None]) -> dict[int, str | None]:
    """Anzeigenamen gesammelt laden (statt je Zeile eine Abfrage)."""
    ids = {i for i in user_ids if i is not None}
    if not ids:
        return {}
    rows = (await db.execute(select(User.id, User.display_name, User.email).where(User.id.in_(ids)))).all()
    return {uid: (name or email) for uid, name, email in rows}


async def serialize(
    db: AsyncSession,
    row: FilamentDBContribution,
    *,
    user_names: dict[int, str | None] | None = None,
) -> dict[str, Any]:
    dep = await db.get(FilamentDBContribution, row.depends_on_id) if row.depends_on_id else None
    try:
        current = await local_fingerprint(db, row.entity_type, row.local_id)
        changed = row.payload_hash is None or row.payload_hash != current
        # build() blockt verknuepfte Druckermodelle immer (already_linked): dort kann nie
        # etwas gesendet werden, also gilt es nie als geaendert.
        if changed and row.entity_type in ("manufacturer", "filament"):
            obj = await db.get(Manufacturer if row.entity_type == "manufacturer" else Filament, row.local_id)
            if obj is not None and _cf_id(obj.custom_fields) and await is_protected(db, row.entity_type, row.local_id):
                changed = False  # verknuepft + geschuetzt: nie sendbar
        if changed:
            if row.entity_type == "printer_model":
                source = await _get_model_source(db, row.local_id)
                if source.filamentdb_printer_model_id:
                    changed = False
    except FilamentDBError:
        changed = False  # lokales Objekt gelöscht
    label, target = await _label_and_target(db, row.entity_type, row.local_id)
    return {
        "id": row.id,
        "entity_type": row.entity_type,
        "local_id": row.local_id,
        "label": label,
        "target": target,
        "status": row.status,
        "changed": changed,
        "no_changes": bool(getattr(row, "_no_changes", False)),
        "remote_submission_id": row.remote_submission_id,
        "remote_entity_id": row.remote_entity_id,
        "depends_on": (
            {
                "id": dep.id,
                "entity_type": dep.entity_type,
                "local_id": dep.local_id,
                "label": await _label(db, dep.entity_type, dep.local_id),
                "status": dep.status,
            }
            if dep
            else None
        ),
        "created_by": row.created_by,
        "created_by_name": (
            (user_names or {}).get(row.created_by) if user_names is not None else await _user_label(db, row.created_by)
        ),
        "last_error": row.last_error,
        "last_checked_at": row.last_checked_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


# ── Community-Profile übernehmen ─────────────────────────────────────────


def _text_or_none(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _integer_profile_columns() -> set[str]:
    from sqlalchemy import Integer

    return {
        c.name
        for c in FilamentPrinterProfile.__table__.columns
        if isinstance(c.type, Integer) and c.name in PROFILE_FIELDS
    }


async def imported_printer_ids(
    db: AsyncSession, filament_id: int, remote_ids: list[int]
) -> dict[int, list[int | None]]:
    """Je Community-ID die printer_ids lokaler Profile dieses Filaments, die daraus stammen."""
    if not remote_ids:
        return {}
    rows = (
        await db.execute(
            select(FilamentDBContribution.remote_entity_id, FilamentPrinterProfile.printer_id)
            .join(
                FilamentPrinterProfile,
                FilamentPrinterProfile.id == FilamentDBContribution.local_id,
            )
            .where(
                FilamentDBContribution.entity_type == "print_profile",
                FilamentDBContribution.status == "linked",
                FilamentDBContribution.remote_entity_id.in_(remote_ids),
                FilamentPrinterProfile.filament_id == filament_id,
            )
        )
    ).all()
    result: dict[int, list[int | None]] = {}
    for remote_id, printer_id in rows:
        bucket = result.setdefault(remote_id, [])
        if printer_id not in bucket:
            bucket.append(printer_id)
    return result


async def import_community_profile(
    db: AsyncSession,
    user_id: int | None,
    remote_profile_id: int,
    filament_id: int,
    printer_id: int | None = None,
    duplicate: bool = False,
) -> FilamentPrinterProfile:
    remote = await fdb_request("GET", f"/print-profiles/{remote_profile_id}")
    if not isinstance(remote, dict):
        raise _err(502, "filamentdb_error", "Unexpected answer from FilaMan-DB")
    await _get_filament(db, filament_id)
    printer = await _get_printer(db, printer_id) if printer_id else None
    existing = None if duplicate else (
        await db.execute(
            select(FilamentDBContribution.id)
            .join(
                FilamentPrinterProfile,
                FilamentPrinterProfile.id == FilamentDBContribution.local_id,
            )
            .where(
                FilamentDBContribution.entity_type == "print_profile",
                FilamentDBContribution.status == "linked",
                FilamentDBContribution.remote_entity_id == remote_profile_id,
                FilamentPrinterProfile.filament_id == filament_id,
                (
                    FilamentPrinterProfile.printer_id.is_(None)
                    if printer_id is None
                    else FilamentPrinterProfile.printer_id == printer_id
                ),
            )
            .limit(1)
        )
    ).first()
    if existing is not None:
        raise _err(
            409,
            "already_imported",
            "This community profile was already imported for this filament and printer",
        )
    model_id = _int(remote.get("printer_model_id"))
    if not model_id and printer is not None:
        model_id = printer.filamentdb_printer_model_id
    remote_model = remote.get("printer_model")
    if isinstance(remote_model, dict):
        # Die FilaMan-DB liefert das Modell verschachtelt (PrinterModelRef).
        remote_manufacturer = remote_model.get("manufacturer")
        remote_model_name = remote_model.get("model")
        model_id = model_id or _int(remote_model.get("id"))
    else:
        remote_manufacturer = remote.get("printer_manufacturer")
        remote_model_name = remote_model
    manufacturer = _text_or_none(remote_manufacturer) or (printer.printer_manufacturer if printer else None)
    model_name = _text_or_none(remote_model_name) or (printer.printer_model if printer else None)
    if not (model_id or (manufacturer and model_name)):
        raise _err(
            422, "printer_model_required", "The profile has no printer model; choose a printer with a model"
        )

    integers = _integer_profile_columns()
    values: dict[str, Any] = {}
    for name in PROFILE_FIELDS:
        value = remote.get(name)
        if value is None:
            continue
        values[name] = _int(value) if name in integers else value
    problems = find_implausible_values(values)
    if problems:
        first = problems[0]
        raise _err(
            422,
            "implausible_value",
            f"{first['field']} must be between {first['min']} and {first['max']}",
            **first,
        )
    author = remote.get("author_display_name") or "FilaMan-DB"
    profile = FilamentPrinterProfile(
        filament_id=filament_id,
        printer_id=printer_id,
        filamentdb_printer_model_id=model_id,
        printer_manufacturer=manufacturer,
        printer_model=model_name,
        profile_name=f"{author} (FilaMan-DB)"[:255],
        **values,
    )
    db.add(profile)
    await db.flush()
    row = await _upsert_row(db, "print_profile", profile.id, user_id)
    row.status = "linked"
    row.remote_entity_id = remote_profile_id
    await _stamp(db, row)
    await db.commit()
    await db.refresh(profile)
    return profile
