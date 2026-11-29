"""FilamentDB-Import-Service: Daten aus der FilamentDB importieren."""

import asyncio
import copy
import functools
import hashlib
import logging
import os
import tempfile
import time
import weakref
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal
from uuid import uuid4

import httpx
from sqlalchemy import String, cast, delete, func, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from app.core.cache import response_cache
from app.core.fdb_http import fdb_headers
from app.models.filament import Color, Filament, FilamentColor, Manufacturer
from app.models.filamentdb_contribution import FilamentDBContribution
from app.services.bambu_idx import clear_bambu_idx_for_filament
from app.services.filamentdb_contribution_service import _same_value, mark_in_sync
from app.services.extra_field_validation import normalize_numeric_range
from app.services.fdb_color_library import (
    ColorLibrary,
    color_key,
    colors_diff,
    fdb_color_entries,
    fdb_color_entries_ordered,
    hex_key,
    real_name,
)
from app.services.fdb_protection import (
    filament_is_protected,
    protected_filament_ids,
    protected_manufacturer_ids,
)
from app.services.filamentdb_field_mapping import standard_filamentdb_fields
from app.services.material_presets import apply_defaults_to_new_filament
from app.services.spoolman_projection import catalog_promotion_aliases
from app.utils.search import FUZZY_MATCH_THRESHOLD, fuzzy_token_score

logger = logging.getLogger(__name__)

# Feste FilamentDB-URL (nicht konfigurierbar)
FILAMENTDB_URL = "https://db.filaman.app"

# Standard-Timeout fuer HTTP-Requests
HTTP_TIMEOUT = 30.0

# Sync-Snapshot-Cache: ein einziger Slot, wird bei jedem neuen Preview ersetzt.
# Verhindert wiederholte HTTP-Requests innerhalb eines mehrstufigen Import-Flows.
SYNC_CACHE_KEY = "filamentdb_import:sync_snapshot"
SYNC_CACHE_TTL_SECONDS = 300

# Uploads-Verzeichnis fuer Hersteller-Logos (persistenter Pfad)
from app.core.config import MANUFACTURER_LOGO_DIR as LOGO_DIR

LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
LOGO_CONCURRENCY = 5

# Asyncio-Locks sind an eine Event-Loop gebunden; Tests und Reloads nutzen mehrere Loops.
# Deshalb ein Lock je (Name, laufender Loop), automatisch freigegeben mit der Loop.
_loop_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _loop_lock(name: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    return _loop_locks.setdefault(loop, {}).setdefault(name, asyncio.Lock())


def _annotatable(rows: list[Any]) -> list[Any]:
    """Flache Kopie je Zeile statt tiefer Kopie des Katalogs: nur Top-Level-Schluessel
    (``_exists`` usw.) werden gesetzt, verschachtelte Daten bleiben geteilt und werden nie veraendert."""
    return [dict(r) if isinstance(r, dict) else r for r in rows]


def _serialized_write(fn):
    """Schreibpfade (Import, Aktualisieren, Verknuepfen) laufen nacheinander, nie parallel."""

    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        async with _loop_lock("fdb_write"):
            return await fn(self, *args, **kwargs)

    return wrapper


# Schwellwert fuer Fuzzy-Matching (75%)
FUZZY_THRESHOLD = FUZZY_MATCH_THRESHOLD


def _material_type_from_fdb(mat: dict[str, Any]) -> str:
    """material_type aus einem FilamentDB-Material: Anzeigename (z.B. "PLA+/Pro"),
    nicht der Slug ("pla-plus")."""
    name = (mat.get("name") or "").strip()
    if name:
        return name
    return (mat.get("key") or "").upper() or "PLA"


def _material_type_aliases(name: str, legacy_key: str | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value.strip().lower() for value in (name, legacy_key) if value and value.strip()))


def _resolve_mfr_id(fil: dict[str, Any]) -> int | None:
    """FilamentDB-Manufacturer-ID aus einem Filament-Dict auflösen."""
    mfr_id = fil.get("manufacturer_id")
    if mfr_id:
        return mfr_id
    mfr_nested = fil.get("manufacturer")
    if isinstance(mfr_nested, dict):
        return mfr_nested.get("id")
    return None


def _resolve_spool_profile(data: dict[str, Any], profiles: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    nested = data.get('spool_profile')
    profile_id = nested.get('id') if isinstance(nested, dict) else data.get('spool_profile_id')
    profile = profiles.get(profile_id) if isinstance(profile_id, int) else None
    return profile if profile is not None else nested if isinstance(nested, dict) else None


def _fdb_match_keys(
    fdb_f: dict[str, Any],
    fdb_mfr_map: dict[int, str],
    mat_map: dict[int, str],
    mat_legacy_map: dict[int, str],
) -> tuple[str, str, tuple[str, ...]]:
    """Abgleich-Schluessel eines FDB-Filaments: (Hersteller lower, Bezeichnung lower, Materialien)."""
    mfr_id_fdb = _resolve_mfr_id(fdb_f)
    mfr_name = fdb_mfr_map.get(mfr_id_fdb, "").lower() if mfr_id_fdb else ""
    designation = (fdb_f.get("designation") or "").lower()
    mat_id = fdb_f.get("material_id")
    mat_nested = fdb_f.get("material")
    if not mat_id and isinstance(mat_nested, dict):
        mat_id = mat_nested.get("id")
    material = mat_map.get(mat_id, "PLA").lower()
    if material == "pla" and isinstance(mat_nested, dict):
        material = _material_type_from_fdb(mat_nested).lower()
    # Aeltere Importe speicherten den Key (z.B. PLA-PLUS) statt des Namens
    legacy = mat_legacy_map.get(mat_id)
    if legacy is None and isinstance(mat_nested, dict):
        legacy = mat_nested.get("key")
    return mfr_name, designation, _material_type_aliases(material, legacy)


def _best_fuzzy(designation: str, candidates: list[tuple[str, Any]]) -> tuple[Any, float]:
    """Bester Fuzzy-Treffer (Bezeichnung, Objekt) -> (Objekt, Score); erster Maximalwert gewinnt."""
    best_score = 0.0
    best: Any = None
    for cand_desig, obj in candidates:
        score = fuzzy_token_score(cand_desig, designation)
        if score > best_score:
            best_score = score
            best = obj
    return best, best_score


class FilamentDBImportError(Exception):
    """Fehler beim FilamentDB-Import."""

    def __init__(self, message: str, code: str = "import_error"):
        super().__init__(message)
        self.code = code


def _fdb_id_of(mfr: Manufacturer) -> int | None:
    """Gespeicherte filamentdb_id eines Herstellers (int) oder None."""
    cf = mfr.custom_fields
    raw = cf.get("filamentdb_id") if isinstance(cf, dict) else None
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def stamp_filamentdb_id(mfr: Manufacturer, fdb_id: int | None) -> bool:
    """filamentdb_id nachtragen, nie eine vorhandene ueberschreiben."""
    if not fdb_id or _fdb_id_of(mfr) is not None:
        return False
    new_cf = dict(mfr.custom_fields or {})
    new_cf["filamentdb_id"] = fdb_id
    mfr.custom_fields = new_cf
    return True


def _is_active(row: dict[str, Any]) -> bool:
    """FilamentDB-Eintrag aktiv? Aeltere Server liefern kein Feld (= aktiv)."""
    return row.get("is_active", True) is not False


def parse_manufacturer_redirects(data: dict[str, Any]) -> dict[int, int]:
    """``manufacturer_redirects`` aus dem Sync-Payload als {from_id: to_id}.

    Optional (aeltere Server ohne Feld ergeben ein leeres Dict); Ketten werden
    defensiv aufgeloest, ungueltige Eintraege ignoriert.
    """
    raw = data.get("manufacturer_redirects") if isinstance(data, dict) else None
    direct: dict[int, int] = {}
    for item in raw if isinstance(raw, list) else []:
        try:
            src, dst = int(item["from_id"]), int(item["to_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if src != dst:
            direct[src] = dst
    resolved: dict[int, int] = {}
    for src, dst in direct.items():
        seen = {src}
        while dst in direct and dst not in seen:
            seen.add(dst)
            dst = direct[dst]
        if dst not in seen:
            resolved[src] = dst
    return resolved


async def apply_manufacturer_redirects(
    db: AsyncSession,
    redirects: dict[int, int],
    manufacturers: list[Manufacturer] | None = None,
    *,
    write: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Gespeicherte Hersteller-IDs auf den Nachfolger umstellen (Merge in der FilamentDB).

    Pro lokalem Hersteller mit gespeicherter ID == from_id wird auf to_id
    umgeschrieben, sofern kein anderer lokaler Hersteller to_id haelt und kein
    zweiter lokaler Hersteller auf dasselbe to_id zeigt; sonst bleibt alles
    unveraendert und es entsteht ein Konflikteintrag. Mit ``write=False`` wird
    nur aufgeloest (kein Schreiben). Der Aufrufer committet.

    Returns ``{"relinked": [...], "conflicts": [...]}``.
    """
    out: dict[str, list[dict[str, Any]]] = {"relinked": [], "conflicts": []}
    if not redirects:
        return out
    if manufacturers is None:
        manufacturers = list((await db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())
    stored = {m.id: _fdb_id_of(m) for m in manufacturers}
    for mfr in manufacturers:
        from_id = stored[mfr.id]
        to_id = redirects.get(from_id) if from_id is not None else None
        if to_id is None:
            continue
        clash = next(
            (
                o
                for o in manufacturers
                if o.id != mfr.id
                and (stored[o.id] == to_id or (stored[o.id] is not None and redirects.get(stored[o.id]) == to_id))
            ),
            None,
        )
        if clash is not None:
            out["conflicts"].append(
                {
                    "local_id": mfr.id,
                    "name": mfr.name,
                    "from_id": from_id,
                    "to_id": to_id,
                    "conflict_local_id": clash.id,
                    "conflict_local_name": clash.name,
                }
            )
            continue
        out["relinked"].append({"local_id": mfr.id, "name": mfr.name, "from_id": from_id, "to_id": to_id})
        if not write:
            continue
        new_cf = dict(mfr.custom_fields or {})
        new_cf["filamentdb_id"] = to_id
        sources = new_cf.get("catalog_sources")
        if isinstance(sources, dict) and isinstance(sources.get("filamentdb"), dict):
            new_cf["catalog_sources"] = {**sources, "filamentdb": {**sources["filamentdb"], "id": to_id}}
        mfr.custom_fields = new_cf
        stored[mfr.id] = to_id
        rows = await db.execute(
            select(FilamentDBContribution).where(
                FilamentDBContribution.entity_type == "manufacturer",
                FilamentDBContribution.local_id == mfr.id,
                FilamentDBContribution.remote_entity_id == from_id,
            )
        )
        for row in rows.scalars():
            row.remote_entity_id = to_id
    if write and out["relinked"]:
        await db.flush()
    return out


async def collect_link_issues(
    db: AsyncSession,
    all_mfrs: list[Manufacturer],
    *,
    fil_active: dict[int, bool],
    mfr_active: dict[int, bool],
    mfr_names: dict[int, str],
    conflicted: dict[int, dict[str, Any]],
    check_fils: bool,
    check_mfrs: bool,
) -> list[dict[str, Any]]:
    """Tote/inaktive/konfliktbehaftete Verknuepfungen lokaler Filamente und Hersteller.

    ``check_fils``/``check_mfrs``: Absicherung gegen kaputte Payloads (leere Liste
    macht nie alles zu "missing"). Reine Lesefunktion.
    """
    link_issues: list[dict[str, Any]] = []
    # All rows, not just the one per ID in ``linked``: several may share a dead ID.
    linked_rows = await db.execute(
        select(Filament.id, Filament.designation, Filament.custom_fields, Manufacturer.name)
        .outerjoin(Manufacturer, Manufacturer.id == Filament.manufacturer_id)
        .where(Filament.custom_fields.isnot(None))
        .order_by(Filament.id)
    )
    for fil_id, designation, fil_cf, mfr_name in linked_rows.all():
        raw = fil_cf.get("filamentdb_id") if isinstance(fil_cf, dict) else None
        try:
            fdb_id = int(raw)
        except (TypeError, ValueError):
            continue
        reason = None
        if check_fils and fdb_id not in fil_active:
            reason = "missing"
        elif fdb_id in fil_active and not fil_active[fdb_id]:
            reason = "inactive"
        if reason:
            link_issues.append(
                {
                    "entity": "filament",
                    "local_id": fil_id,
                    "name": designation or "",
                    "manufacturer_name": mfr_name or "",
                    "fdb_id": fdb_id,
                    "reason": reason,
                }
            )
    for mfr in all_mfrs:
        stored_id = _fdb_id_of(mfr)
        if stored_id is None:
            continue
        issue: dict[str, Any] | None = None
        if mfr.id in conflicted:
            c = conflicted[mfr.id]
            issue = {
                "reason": "merge_conflict",
                "target_fdb_id": c["to_id"],
                "target_name": (mfr_names.get(c["to_id"]) or None),
                "conflict_local_id": c["conflict_local_id"],
                "conflict_local_name": c["conflict_local_name"],
            }
        elif check_mfrs and stored_id not in mfr_active:
            issue = {"reason": "missing"}
        elif stored_id in mfr_active and not mfr_active[stored_id]:
            issue = {"reason": "inactive"}
        if issue:
            link_issues.append(
                {"entity": "manufacturer", "local_id": mfr.id, "name": mfr.name, "fdb_id": stored_id, **issue}
            )
    return link_issues


async def find_local_manufacturer(
    db: AsyncSession,
    fdb_mfr_id: int | None,
    name: str,
    linked_mfr_ids: set[int] | None = None,
    warnings: list[str] | None = None,
    manufacturers: list[Manufacturer] | None = None,
    stamp: bool = True,
    fdb_mfr_ids_by_local: dict[int, set[int]] | None = None,
) -> Manufacturer | None:
    """Lokalen Hersteller zu einer FDB-Hersteller-ID finden.

    Reihenfolge: gespeicherte filamentdb_id, Hersteller mit exakt gleichem Namen
    (casefold), eindeutiger Hersteller der verknuepften Filamente. Ein Hersteller
    mit einer anderen filamentdb_id wird nie ueber Filamente oder Namen genommen.
    Die Filament-Stufe findet umbenannte Hersteller, nimmt aber keinen
    Sammelhersteller: ``fdb_mfr_ids_by_local`` (lokaler Hersteller -> FDB-Hersteller
    seiner verknuepften Filamente) schliesst Hersteller aus, die Filamente eines
    anderen FDB-Herstellers enthalten. Bei Treffern ueber Filamente/Name wird die ID
    nachgetragen (nur mit ``stamp=True``; Aufrufer ohne Hersteller-Schreibrecht
    uebergeben False).
    """
    if manufacturers is None:
        manufacturers = list((await db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())
    if fdb_mfr_id:
        by_id = [m for m in manufacturers if _fdb_id_of(m) == fdb_mfr_id]
        if by_id:
            if len(by_id) > 1 and warnings is not None:
                ids = ", ".join(str(m.id) for m in by_id)
                warnings.append(
                    f"FilamentDB-Hersteller {fdb_mfr_id} ist mehreren lokalen Herstellern zugeordnet ({ids}); "
                    f"nutze {by_id[0].id}."
                )
            return by_id[0]

    def _usable(m: Manufacturer) -> bool:
        other = _fdb_id_of(m)
        return other is None or other == fdb_mfr_id

    found: Manufacturer | None = None
    if name and name.strip():
        key = name.strip().casefold()
        found = next((m for m in manufacturers if (m.name or "").strip().casefold() == key and _usable(m)), None)
    if found is None and linked_mfr_ids and len(linked_mfr_ids) == 1:
        only = next(iter(linked_mfr_ids))
        mixed = bool((fdb_mfr_ids_by_local or {}).get(only, set()) - {fdb_mfr_id})
        if not mixed:
            found = next((m for m in manufacturers if m.id == only and _usable(m)), None)
    if found is not None and stamp and not found.fdb_protected:
        stamp_filamentdb_id(found, fdb_mfr_id)
    return found


def local_manufacturer_ids_by_fdb(
    fdb_manufacturers: list[dict[str, Any]], local: list[Manufacturer]
) -> dict[int, int]:
    """FDB-Hersteller-ID -> lokale Hersteller-ID, gleiche Reihenfolge wie der Import.

    Zuerst die gespeicherte filamentdb_id, Name (casefold) nur als Rueckfall: bevorzugt ein
    Hersteller ohne fremde ID, sonst irgendein gleichnamiger (der Import verwendet ihn ebenfalls).
    """
    by_id: dict[int, int] = {}
    by_name: dict[str, list[Manufacturer]] = defaultdict(list)
    for m in local:
        fid = _fdb_id_of(m)
        if fid is not None:
            by_id.setdefault(fid, m.id)
        by_name[(m.name or "").strip().casefold()].append(m)
    out: dict[int, int] = {}
    for fm in fdb_manufacturers:
        if not isinstance(fm, dict) or not fm.get("id"):
            continue
        fdb_id = fm["id"]
        if fdb_id in by_id:
            out[fdb_id] = by_id[fdb_id]
            continue
        same = by_name.get((fm.get("name") or "").strip().casefold(), [])
        usable = [m for m in same if _fdb_id_of(m) in (None, fdb_id)]
        pick = (usable or same or [None])[0]
        if pick is not None:
            out[fdb_id] = pick.id
    return out


def pick_linked_row(rows: list[Filament], fdb_mfr_id: int | None, fdb_mfr_name: str) -> Filament | None:
    """Zeile im passenden Hersteller: gespeicherte FDB-Hersteller-ID, sonst gleicher Name.

    ``rows`` sind nach lokaler ID sortiert; ohne Treffer ``None`` (Aufrufer nimmt ``rows[0]``).
    """
    if fdb_mfr_id:
        for fil in rows:
            if fil.manufacturer is not None and _fdb_id_of(fil.manufacturer) == fdb_mfr_id:
                return fil
    name = (fdb_mfr_name or "").strip().casefold()
    if name:
        for fil in rows:
            if fil.manufacturer is not None and (fil.manufacturer.name or "").strip().casefold() == name:
                return fil
    return None


@dataclass
class ImportPreview:
    """Vorschau der zu importierenden Daten."""

    snapshot_id: str | None = None
    manufacturers: list[dict[str, Any]] = field(default_factory=list)
    materials: list[dict[str, Any]] = field(default_factory=list)
    filaments: list[dict[str, Any]] = field(default_factory=list)
    spool_profiles: list[dict[str, Any]] = field(default_factory=list)
    colors: list[dict[str, str]] = field(default_factory=list)

    @property
    def summary(self) -> dict[str, int]:
        return {
            "manufacturers": len(self.manufacturers),
            "materials": len(self.materials),
            "filaments": len(self.filaments),
            "spool_profiles": len(self.spool_profiles),
            "colors": len(self.colors),
        }


@dataclass
class ManufacturerPreview:
    """Leichtgewichtige Vorschau — nur Hersteller + Materialien (keine Filamente)."""

    snapshot_id: str | None = None
    manufacturers: list[dict[str, Any]] = field(default_factory=list)
    materials: list[dict[str, Any]] = field(default_factory=list)
    total_filaments: int = 0

    @property
    def summary(self) -> dict[str, int]:
        return {
            "manufacturers": len(self.manufacturers),
            "materials": len(self.materials),
            "filaments": self.total_filaments,
        }


@dataclass
class FilamentsByManufacturer:
    """Filamente + Farben fuer ausgewaehlte Hersteller."""

    snapshot_id: str | None = None
    filaments: list[dict[str, Any]] = field(default_factory=list)
    colors: list[dict[str, str]] = field(default_factory=list)


@dataclass
class SyncSnapshot:
    """Kurzlebige, wiederverwendbare Momentaufnahme des FilamentDB Sync-Endpoints."""

    snapshot_id: str
    synced_at: str | None
    data: dict[str, Any]


@dataclass
class DiffResult:
    """Ergebnis eines Filament-Diffs inkl. resolved Snapshot-ID."""

    snapshot_id: str | None = None
    results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ImportResult:
    """Ergebnis des Imports."""

    manufacturers_created: int = 0
    manufacturers_skipped: int = 0
    colors_created: int = 0
    colors_skipped: int = 0
    filaments_created: int = 0
    filaments_skipped: int = 0
    filaments_updated: int = 0
    manufacturers_updated: int = 0
    logos_downloaded: int = 0
    logos_failed: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    snapshot_id: str | None = None


def _temperature_ranges(
    data: dict[str, Any],
) -> tuple[dict[str, dict[str, int | float | None]], set[str]]:
    ranges: dict[str, dict[str, int | float | None]] = {}
    migrated: set[str] = set()
    nozzle = {
        "min": data.get("temp_nozzle_min"),
        "max": data.get("temp_nozzle_max"),
    }
    if nozzle != {"min": None, "max": None}:
        try:
            ranges["extruder_temp_range_c"] = normalize_numeric_range(nozzle)
        except ValueError:
            pass
        else:
            migrated.update(
                key
                for key in ("temp_nozzle_min", "temp_nozzle_max")
                if data.get(key) is not None
            )
    if data.get("temp_bed") is not None:
        try:
            ranges["bed_temp_range_c"] = normalize_numeric_range(data["temp_bed"])
        except ValueError:
            pass
        else:
            migrated.add("temp_bed")
    return ranges, migrated


class FilamentDBImportService:
    """Service fuer den Import aus der FilamentDB."""

    def __init__(self, db: AsyncSession):
        self._color_lib: ColorLibrary | None = None
        self.db = db

    # ------------------------------------------------------------------ #
    #  Verbindungstest
    # ------------------------------------------------------------------ #

    async def test_connection(self) -> dict[str, Any]:
        """Verbindung zur FilamentDB testen.

        Ruft den Sync-Endpoint mit einem kuerzlichen Datum auf, um die
        Erreichbarkeit zu pruefen.
        """
        async with httpx.AsyncClient(timeout=10.0, headers=fdb_headers()) as client:
            try:
                resp = await client.get(
                    f"{FILAMENTDB_URL}/api/v1/sync",
                    params={"since": "2099-01-01T00:00:00Z"},
                )
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        data = None
                    if not isinstance(data, dict):
                        raise FilamentDBImportError(
                            "FilamentDB lieferte keine gueltige JSON-Antwort", code="sync_failed"
                        )
                    return {
                        "ok": True,
                        "synced_at": data.get("synced_at"),
                    }
                raise FilamentDBImportError(
                    f"FilamentDB antwortete mit Status {resp.status_code}",
                    code="connection_failed",
                )
            except httpx.RequestError as e:
                raise FilamentDBImportError(
                    f"Verbindung zur FilamentDB fehlgeschlagen: {e}",
                    code="connection_failed",
                ) from e

    # ------------------------------------------------------------------ #
    #  Sync-Daten holen
    # ------------------------------------------------------------------ #

    async def _fetch_sync_data(
        self,
        snapshot_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> SyncSnapshot:
        """Sync-Daten von der FilamentDB laden oder aus dem Cache holen.

        Die Import-UI arbeitet in mehreren Schritten (Preview, Filament-Auswahl,
        Diff, Execute). Ohne Snapshot-Reuse wurde bei jedem Schritt die komplette
        Sync-Antwort erneut von FilamentDB geladen, was die UI bei grossen
        Datenmengen deutlich verlangsamt hat.

        Es gibt genau **einen** Cache-Slot (``SYNC_CACHE_KEY``).  Ein neuer
        Preview ersetzt den alten Snapshot; nachfolgende Schritte lesen ihn.
        Shared data is read-only internally; consumers copy returned or annotated rows.
        """
        # -- Versuch aus Cache zu lesen (sofern kein force_refresh) --
        if not force_refresh:
            hit = self._cached_snapshot(snapshot_id)
            if hit is not None:
                return hit

        # Single-Flight: parallele Cache-Misses laden den Katalog nur einmal.
        async with _loop_lock("fdb_sync_fetch"):
            if not force_refresh:
                hit = self._cached_snapshot(snapshot_id)
                if hit is not None:
                    return hit
            return await self._fetch_sync_data_uncached()

    @staticmethod
    def _cached_snapshot(snapshot_id: str | None) -> "SyncSnapshot | None":
        cached = response_cache.get(SYNC_CACHE_KEY)
        if isinstance(cached, dict) and isinstance(cached.get("data"), dict):
            cached_id = cached.get("snapshot_id", "")
            # Treffer wenn keine bestimmte ID verlangt oder die ID stimmt
            if not snapshot_id or snapshot_id == cached_id:
                return SyncSnapshot(
                    snapshot_id=cached_id,
                    synced_at=cached.get("synced_at"),
                    data=cached["data"],
                )
        return None

    async def _fetch_sync_data_uncached(self) -> "SyncSnapshot":
        """Katalog frisch von der FilamentDB laden und im Cache-Slot ablegen."""
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=fdb_headers()) as client:
            try:
                resp = await client.get(
                    f"{FILAMENTDB_URL}/api/v1/sync",
                    params={"since": "1970-01-01T00:00:00Z"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise ValueError("Antwort ist kein JSON-Objekt")
            except ValueError as e:
                raise FilamentDBImportError(
                    "FilamentDB Sync fehlgeschlagen: ungueltige Antwort (kein JSON-Objekt)",
                    code="sync_failed",
                ) from e
            except httpx.HTTPStatusError as e:
                raise FilamentDBImportError(
                    f"FilamentDB Sync fehlgeschlagen: HTTP {e.response.status_code}",
                    code="sync_failed",
                ) from e
            except httpx.RequestError as e:
                raise FilamentDBImportError(
                    f"Verbindung zur FilamentDB fehlgeschlagen: {e}",
                    code="connection_failed",
                ) from e

        new_id = uuid4().hex
        response_cache.set(
            SYNC_CACHE_KEY,
            {
                "snapshot_id": new_id,
                "synced_at": payload.get("synced_at"),
                "data": payload,
            },
            ttl=SYNC_CACHE_TTL_SECONDS,
        )

        return SyncSnapshot(
            snapshot_id=new_id,
            synced_at=payload.get("synced_at"),
            data=payload,
        )

    # ------------------------------------------------------------------ #
    #  Farben extrahieren
    # ------------------------------------------------------------------ #

    @staticmethod
    def _extract_colors(filaments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Eindeutige Farben (Hex + echter Name) aus FilamentDB-Filamenten extrahieren.

        ``named`` ist False, wenn die FilamentDB keinen echten Namen liefert; solche Eintraege
        werden beim Import einem vorhandenen Eintrag mit gleichem Hex zugeordnet.
        """
        seen: set[tuple[str, str]] = set()
        colors: list[dict[str, Any]] = []
        for fil in filaments:
            for entry in fdb_color_entries(fil):
                key = color_key(entry["hex_code"], entry["name"])
                if key in seen:
                    continue
                seen.add(key)
                colors.append(
                    {
                        "name": entry["name"] or str(entry["hex_code"]).upper(),
                        "hex_code": entry["hex_code"],
                        "named": entry["name"] is not None,
                    }
                )
        return colors

    async def _color_library(self) -> ColorLibrary:
        if self._color_lib is None:
            self._color_lib = await ColorLibrary.load(self.db)
        return self._color_lib

    async def _mark_colors_exist(self, colors: list[dict[str, Any]]) -> None:
        """Je Farbe ``_exists`` setzen: gibt es Hex + Name (bzw. bei unbenannten der Hex) schon?"""
        library = await self._color_library()
        for c in colors:
            c["_exists"] = (
                library.find(c["hex_code"], c["name"]) if c.get("named") else library.find_unnamed(c["hex_code"])
            ) is not None

    # ------------------------------------------------------------------ #
    #  Leichtgewichtige Vorschau (nur Hersteller + Materialien)
    # ------------------------------------------------------------------ #

    async def preview_manufacturers(
        self,
        snapshot_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> ManufacturerPreview:
        """Vorschau: nur Hersteller und Materialien zurueckgeben.

        Filamente werden intern gelesen (fuer ``_filament_count`` und
        ``_material_types``), aber NICHT an den Caller zurueckgegeben.
        Das spart bei 40k+ Filamenten enorm Bandbreite.
        """
        snapshot = await self._fetch_sync_data(
            snapshot_id=snapshot_id,
            force_refresh=force_refresh,
        )
        data = snapshot.data

        manufacturers = copy.deepcopy(data.get("manufacturers", []))
        materials = data.get("materials", [])
        filaments = data.get("filaments", [])

        # -- Duplikat-Abgleich: Manufacturers --
        local_mfrs = list((await self.db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())
        local_mfr_of = local_manufacturer_ids_by_fdb(manufacturers, local_mfrs)
        existing_mfr_names: set[str] = {(m.name or "").lower() for m in local_mfrs}

        for mfr in manufacturers:
            name = (mfr.get("name") or "").strip().lower()
            # Gespeicherte filamentdb_id zuerst, Name als Rueckfall.
            mfr["_exists"] = mfr.get("id") in local_mfr_of or name in existing_mfr_names

        # -- Material-Map fuer Filament-Zaehlung --
        mat_map: dict[int, str] = {}
        for mat in materials:
            mid = mat.get("id")
            mkey = _material_type_from_fdb(mat)
            if mid:
                mat_map[mid] = mkey

        # Filament-Zaehler und Materialtypen pro Manufacturer
        mfr_filament_counts: dict[int, int] = {}
        mfr_material_types: dict[int, set[str]] = {}

        for fil in filaments:
            mfr_id_fdb = _resolve_mfr_id(fil)

            # Material auflösen
            mat_id_fdb = fil.get("material_id")
            mat_nested = fil.get("material")
            if not mat_id_fdb and isinstance(mat_nested, dict):
                mat_id_fdb = mat_nested.get("id")

            material_key = mat_map.get(mat_id_fdb, "PLA")
            if material_key == "PLA" and isinstance(mat_nested, dict):
                material_key = _material_type_from_fdb(mat_nested)

            if mfr_id_fdb:
                mfr_filament_counts[mfr_id_fdb] = (
                    mfr_filament_counts.get(mfr_id_fdb, 0) + 1
                )
                mfr_material_types.setdefault(mfr_id_fdb, set()).add(material_key)

        # Manufacturers anreichern
        for mfr in manufacturers:
            fdb_id = mfr.get("id")
            mfr["_filament_count"] = mfr_filament_counts.get(fdb_id, 0)
            mfr["_material_types"] = sorted(mfr_material_types.get(fdb_id, set()))
        # Inactive catalog manufacturers are never offered as new imports.
        manufacturers = [m for m in manufacturers if m["_exists"] or _is_active(m)]

        return ManufacturerPreview(
            snapshot_id=snapshot.snapshot_id,
            manufacturers=manufacturers,
            materials=copy.deepcopy(materials),
            total_filaments=len(filaments),
        )

    # ------------------------------------------------------------------ #
    #  Filamente fuer ausgewaehlte Hersteller
    # ------------------------------------------------------------------ #

    async def fetch_filaments(
        self,
        manufacturer_ids: list[int],
        snapshot_id: str | None = None,
    ) -> FilamentsByManufacturer:
        """Filamente + Farben fuer die gegebenen Hersteller-IDs laden.

        Filtert die FilamentDB-Daten auf die uebergebenen Manufacturer-IDs
        und reichert jedes Filament mit ``_exists`` und ``_material_key`` an.
        """
        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        data = snapshot.data

        manufacturers = data.get("manufacturers", [])
        materials = data.get("materials", [])
        all_filaments = data.get("filaments", [])

        mfr_id_set = set(manufacturer_ids)

        # Material-Map
        mat_map: dict[int, str] = {}
        for mat in materials:
            mid = mat.get("id")
            mkey = _material_type_from_fdb(mat)
            if mid:
                mat_map[mid] = mkey

        mat_legacy_map = {mat.get("id"): mat.get("key") for mat in materials}

        # Duplikat-Abgleich: Filaments (exakt + fuzzy)
        # Hersteller-Zuordnung wie im Import: gespeicherte filamentdb_id, Name nur als Rueckfall.
        local_mfr_of = local_manufacturer_ids_by_fdb(
            manufacturers,
            list((await self.db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all()),
        )
        existing_fil_result = await self.db.execute(
            select(
                Filament.designation,
                Filament.material_type,
                Filament.manufacturer_id,
                Filament.custom_fields["filamentdb_id"].as_string(),
            ).order_by(Filament.id)
        )
        existing_rows = existing_fil_result.all()
        existing_catalog_ids = {(row[2], str(row[3])) for row in existing_rows if row[3] is not None}
        # A filament linked by ID counts as existing under any local manufacturer.
        existing_catalog_ids_any = {str(row[3]) for row in existing_rows if row[3] not in (None, "")}
        existing_fil_keys: set[tuple[int, str, str]] = set()
        # Index fuer Fuzzy-Lookup: (lokaler Hersteller, material_lower) -> [designation, ...]
        existing_by_mfr_mat: dict[tuple[int, str], list[str]] = defaultdict(list)
        for row in existing_rows:
            # A saved identity must never be reassigned by name/material matching.
            if row[3] not in (None, ""):
                continue
            mfr = row[2]
            desig = (row[0] or "").lower()
            mat = (row[1] or "").lower()
            existing_fil_keys.add((mfr, desig, mat))
            existing_by_mfr_mat[(mfr, mat)].append(row[0] or "")

        # Filamente filtern und anreichern
        filtered_filaments: list[dict[str, Any]] = []
        for fil in all_filaments:
            mfr_id_fdb = _resolve_mfr_id(fil)
            if not mfr_id_fdb or mfr_id_fdb not in mfr_id_set:
                continue

            fil = copy.deepcopy(fil)

            # Material auflösen
            mat_id_fdb = fil.get("material_id")
            mat_nested = fil.get("material")
            if not mat_id_fdb and isinstance(mat_nested, dict):
                mat_id_fdb = mat_nested.get("id")

            material_key = mat_map.get(mat_id_fdb, "PLA")
            if material_key == "PLA" and isinstance(mat_nested, dict):
                material_key = _material_type_from_fdb(mat_nested)

            fil["_material_key"] = material_key
            legacy_key = mat_legacy_map.get(mat_id_fdb)
            if legacy_key is None and isinstance(mat_nested, dict):
                legacy_key = mat_nested.get("key")
            material_keys = _material_type_aliases(material_key, legacy_key)

            # Duplikat-Check: exakt, dann fuzzy
            designation = (fil.get("designation") or "").strip()
            local_mfr = local_mfr_of.get(mfr_id_fdb)
            known = (local_mfr, str(fil.get("id"))) in existing_catalog_ids
            known = known or any(
                (local_mfr, designation.lower(), material) in existing_fil_keys
                for material in material_keys
            )

            if known:
                fil["_exists"] = True
                fil["_match_type"] = "exact"
            else:
                # Fuzzy-Fallback: alle lokalen Filamente desselben Herstellers+Materials
                candidates = [
                    name for material in material_keys
                    for name in existing_by_mfr_mat.get((local_mfr, material), [])
                ]
                best_score = 0.0
                best_name: str | None = None
                await asyncio.sleep(0)  # lange Fuzzy-Schleife: andere Anfragen weiterlaufen lassen
                for local_desig in candidates:
                    score = fuzzy_token_score(local_desig, designation)
                    if score > best_score:
                        best_score = score
                        best_name = local_desig

                if best_score >= FUZZY_THRESHOLD and best_name is not None:
                    fil["_exists"] = True
                    fil["_match_type"] = "fuzzy"
                    fil["_matched_name"] = best_name
                    fil["_match_score"] = round(best_score, 2)
                elif str(fil.get("id")) in existing_catalog_ids_any:
                    fil["_exists"] = True
                    fil["_match_type"] = "exact"
                else:
                    fil["_exists"] = False

            if not fil["_exists"] and not _is_active(fil):
                continue
            filtered_filaments.append(fil)

        colors = self._extract_colors(filtered_filaments)
        await self._mark_colors_exist(colors)

        return FilamentsByManufacturer(
            snapshot_id=snapshot.snapshot_id,
            filaments=filtered_filaments,
            colors=colors,
        )

    # ------------------------------------------------------------------ #
    #  Diff: existierende Filamente mit FDB-Daten vergleichen
    # ------------------------------------------------------------------ #

    # Felder, die verglichen werden (FDB-Feld -> FilaMan-Feld)
    _DIFF_FIELDS: ClassVar[list[tuple[str, str, str]]] = [
        # (fdb_key, filaman_attr, label)
        ("designation", "designation", "designation"),
        ("material_subtype", "material_subgroup", "material_subgroup"),
        ("diameter_mm", "diameter_mm", "diameter_mm"),
        ("color_name", "manufacturer_color_name", "manufacturer_color_name"),
        ("nominal_weight_g", "raw_material_weight_g", "raw_material_weight_g"),
        ("price", "price", "price"),
        ("shop_url", "shop_url", "shop_url"),
        ("density_g_cm3", "density_g_cm3", "density_g_cm3"),
        ("color_mode", "color_mode", "color_mode"),
    ]

    async def _local_colors(self, filament_ids: list[int]) -> dict[int, list[tuple[str, str | None]]]:
        """(Hex, wirksamer Name) je Position pro Filament, eine Abfrage.

        Wirksamer Name = display_name_override, sonst Name des Bibliothekseintrags.
        """
        colors: dict[int, list[tuple[str, str | None]]] = defaultdict(list)
        if not filament_ids:
            return colors
        rows = await self.db.execute(
            select(FilamentColor.filament_id, Color.hex_code, Color.name, FilamentColor.display_name_override)
            .join(Color, Color.id == FilamentColor.color_id)
            .where(FilamentColor.filament_id.in_(filament_ids))
            .order_by(FilamentColor.filament_id, FilamentColor.position)
        )
        for filament_id, hex_code, name, override in rows.all():
            effective = override.strip() if isinstance(override, str) and override.strip() else name
            colors[filament_id].append((hex_code or "", effective))
        return colors

    async def diff_filaments(
        self,
        filament_ids: list[int],
        snapshot_id: str | None = None,
        linked_rows: dict[int, Filament] | None = None,
    ) -> DiffResult:
        """Vergleiche existierende FilaMan-Filamente mit FDB-Daten.

        Args:
            filament_ids: FDB-IDs der zu vergleichenden Filamente.
            snapshot_id: Optionale Snapshot-ID fuer Cache-Reuse.
            linked_rows: Optional vorab gewaehlte Zeilen (FDB-ID -> Filament) des
                Abgleichs aller verknuepften Filamente. Diese werden ohne
                Herstellerbezug verwendet.

        Zuordnung je FDB-ID (Import und Diff muessen dieselbe Zeile waehlen):
        gespeicherte ID im passenden Hersteller, dann Name/Fuzzy bei unverknuepften
        Filamenten des Herstellers, zuletzt eine Zeile mit gespeicherter ID in einem
        anderen Hersteller (nie verschoben).

        Returns:
            DiffResult mit der resolved Snapshot-ID und der Diff-Liste.
        """
        if not filament_ids:
            return DiffResult(snapshot_id=snapshot_id, results=[])

        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        data = snapshot.data
        all_filaments = data.get("filaments", [])
        manufacturers = data.get("manufacturers", [])
        materials = data.get("materials", [])
        spool_profiles = data.get("spool_profiles", [])

        # Maps aufbauen
        fdb_mfr_map: dict[int, str] = {
            m["id"]: (m.get("name") or "").strip() for m in manufacturers if m.get("id")
        }
        mat_map: dict[int, str] = {}
        mat_legacy_map: dict[int, str] = {}
        for mat in materials:
            mid = mat.get("id")
            mkey = _material_type_from_fdb(mat)
            if mid:
                mat_map[mid] = mkey
                mat_legacy_map[mid] = (mat.get("key") or "").lower()

        sp_map: dict[int, dict[str, Any]] = {}
        for sp in spool_profiles:
            sp_id = sp.get("id")
            if sp_id:
                sp_map[sp_id] = sp

        # FDB-Filamente indexieren
        id_set = set(filament_ids)
        requested_ids = {str(fid): fid for fid in id_set}
        fdb_fils: dict[int, dict[str, Any]] = {}
        for f in all_filaments:
            fdb_id = f.get("id")
            if fdb_id and fdb_id in id_set:
                fdb_fils[fdb_id] = f

        # Lokale Filamente laden (ueber custom_fields.filamentdb_id)
        local_by_fdb_id: dict[int, Filament] = {}
        foreign_by_fdb_id: dict[int, Filament] = {}
        for fid, row in (linked_rows or {}).items():
            if fid in fdb_fils:
                local_by_fdb_id[fid] = row

        # Strategie: Alle Filamente mit filamentdb_id laden. Mit vollstaendig uebergebenen
        # ``linked_rows`` entfaellt die Abfrage.
        if len(local_by_fdb_id) < len(fdb_fils):
            local_result = await self.db.execute(
                select(Filament)
                .order_by(Filament.id)
                .options(
                    selectinload(Filament.manufacturer),
                    selectinload(Filament.filament_colors),
                )
                .where(Filament.custom_fields.isnot(None))
            )
            rows_by_fid: dict[int, list[Filament]] = defaultdict(list)
            for fil in local_result.scalars().all():
                cf = fil.custom_fields
                if isinstance(cf, dict) and cf.get("filamentdb_id"):
                    fid = requested_ids.get(str(cf["filamentdb_id"]))
                    if fid is None or fid not in fdb_fils or fid in local_by_fdb_id:
                        continue
                    rows_by_fid[fid].append(fil)
            for fid, group in rows_by_fid.items():
                # Prefer the manufacturer scope used by preview and execution; a row
                # in another manufacturer is only the last resort (lowest local id).
                fdb_mfr_id = _resolve_mfr_id(fdb_fils[fid])
                picked = pick_linked_row(group, fdb_mfr_id, fdb_mfr_map.get(fdb_mfr_id, "") if fdb_mfr_id else "")
                if picked is not None:
                    local_by_fdb_id[fid] = picked
                else:
                    foreign_by_fdb_id.setdefault(fid, group[0])

        # Fallback: Filamente ueber Name+Hersteller+Material matchen
        if len(local_by_fdb_id) < len(fdb_fils):
            missing_ids = id_set - set(local_by_fdb_id.keys())
            catalog_id = cast(Filament.custom_fields["filamentdb_id"].as_string(), String)
            all_local_result = await self.db.execute(
                select(Filament).where(
                    catalog_id.is_(None) | (catalog_id == "")
                ).order_by(Filament.id).options(
                    selectinload(Filament.manufacturer),
                    selectinload(Filament.filament_colors),
                )
            )
            all_local = all_local_result.scalars().all()
            local_index: dict[tuple[str, str, str], Filament] = {}
            # Index fuer Fuzzy-Lookup: (mfr_lower, mat_lower) -> [(designation, Filament)]
            local_by_mfr_mat: dict[tuple[str, str], list[tuple[str, Filament]]] = (
                defaultdict(list)
            )
            for lf in all_local:
                mfr_name = (lf.manufacturer.name if lf.manufacturer else "").lower()
                desig = (lf.designation or "").lower()
                mat = (lf.material_type or "").lower()
                local_index[(mfr_name, desig, mat)] = lf
                local_by_mfr_mat[(mfr_name, mat)].append((lf.designation or "", lf))

            for fdb_id in missing_ids:
                fdb_f = fdb_fils.get(fdb_id)
                if not fdb_f:
                    continue
                mfr_name, designation, materials = _fdb_match_keys(
                    fdb_f, fdb_mfr_map, mat_map, mat_legacy_map
                )

                # Exakter Match
                matched = next(
                    (
                        local_index[key]
                        for m in materials
                        if (key := (mfr_name, designation, m)) in local_index
                    ),
                    None,
                )
                if matched:
                    local_by_fdb_id[fdb_id] = matched
                    continue

                # Fuzzy-Fallback
                await asyncio.sleep(0)  # andere Anfragen weiterlaufen lassen
                fdb_desig_raw = (fdb_f.get("designation") or "").strip()
                candidates = [
                    c for m in materials for c in local_by_mfr_mat.get((mfr_name, m), [])
                ]
                best_fil, best_score = _best_fuzzy(
                    fdb_desig_raw,
                    [(d, f) for d, f in candidates],
                )
                if best_score >= FUZZY_THRESHOLD and best_fil is not None:
                    local_by_fdb_id[fdb_id] = best_fil

        for fid, row in foreign_by_fdb_id.items():
            local_by_fdb_id.setdefault(fid, row)

        local_colors = await self._local_colors([row.id for row in local_by_fdb_id.values()])

        # Diff erstellen
        results: list[dict[str, Any]] = []
        for fdb_id in filament_ids:
            fdb_f = fdb_fils.get(fdb_id)
            if not fdb_f:
                continue

            mfr_id_fdb = _resolve_mfr_id(fdb_f)
            mfr_name = fdb_mfr_map.get(mfr_id_fdb, "?") if mfr_id_fdb else "?"
            designation = fdb_f.get("designation") or "?"

            local = local_by_fdb_id.get(fdb_id)
            if not local:
                results.append(
                    {
                        "fdb_id": fdb_id,
                        "designation": designation,
                        "manufacturer_name": mfr_name,
                        "changes": [],
                        "identical": True,
                        "not_found": True,
                    }
                )
                continue

            if filament_is_protected(local, local.manufacturer):
                # Geschuetzt: erkannt (kein Duplikat), aber nie als Aenderung angeboten.
                results.append(
                    {
                        "fdb_id": fdb_id,
                        "local_id": local.id,
                        "designation": designation,
                        "manufacturer_name": mfr_name,
                        "changes": [],
                        "identical": True,
                        "protected": True,
                    }
                )
                continue

            changes: list[dict[str, Any]] = []
            material = fdb_f.get("material")
            material_id = fdb_f.get("material_id")
            if not material_id and isinstance(material, dict):
                material_id = material.get("id")
            material_type = mat_map.get(material_id)
            if not material_type and isinstance(material, dict) and (
                (material.get("name") or "").strip() or (material.get("key") or "").strip()
            ):
                material_type = _material_type_from_fdb(material)
            # Fehlt das Material in der FDB, bleibt der lokale Wert (kein "PLA"-Fallback).
            if material_type and local.material_type != material_type:
                changes.append({"field": "material_type", "old": local.material_type, "new": material_type})

            # Vergleich der Standard-Felder
            for fdb_key, local_attr, label in self._DIFF_FIELDS:
                fdb_val = fdb_f.get(fdb_key)
                local_val = getattr(local, local_attr, None)

                # Normalisierung
                if isinstance(fdb_val, str):
                    fdb_val = fdb_val.strip() or None
                if isinstance(local_val, str):
                    local_val = local_val.strip() or None

                # Float-Vergleich mit Toleranz
                if isinstance(fdb_val, (int, float)) and isinstance(
                    local_val, (int, float)
                ):
                    if abs(float(fdb_val) - float(local_val)) < 0.001:
                        continue
                elif fdb_val == local_val:
                    continue

                # Leere FDB-Werte sind keine Aenderung: lokale Werte bleiben stehen.
                if fdb_val is None:
                    continue

                changes.append(
                    {
                        "field": label,
                        "old": local_val,
                        "new": fdb_val,
                    }
                )

            for column, fdb_val in _temperature_ranges(fdb_f)[0].items():
                local_val = getattr(local, column, None)
                if fdb_val is not None and fdb_val != local_val:
                    changes.append(
                        {
                            "field": column,
                            "old": local_val,
                            "new": fdb_val,
                        }
                    )

            sp_data = _resolve_spool_profile(fdb_f, sp_map)
            for column, fdb_val in standard_filamentdb_fields(
                {**fdb_f, 'spool_profile': sp_data}, base_url=FILAMENTDB_URL
            ).items():
                local_val = getattr(local, column, None)
                if fdb_val is not None and fdb_val != local_val:
                    changes.append(
                        {
                            "field": column,
                            "old": local_val,
                            "new": fdb_val,
                        }
                    )

            # SpoolProfile-Felder vergleichen
            if sp_data:
                spool_fields = [
                    (
                        "empty_weight_g",
                        "default_spool_weight_g",
                        "default_spool_weight_g",
                    ),
                    (
                        "outer_diameter_mm",
                        "spool_outer_diameter_mm",
                        "spool_outer_diameter_mm",
                    ),
                    ("width_mm", "spool_width_mm", "spool_width_mm"),
                    ("spool_material", "spool_material", "spool_material"),
                ]
                for sp_key, local_attr, label in spool_fields:
                    fdb_val = sp_data.get(sp_key)
                    local_val = getattr(local, local_attr, None)
                    if isinstance(fdb_val, str):
                        fdb_val = fdb_val.strip() or None
                    if fdb_val is None:
                        continue

                    if isinstance(fdb_val, (int, float)) and isinstance(
                        local_val, (int, float)
                    ):
                        if abs(float(fdb_val) - float(local_val)) < 0.001:
                            continue
                    elif fdb_val == local_val:
                        continue

                    changes.append(
                        {
                            "field": label,
                            "old": local_val,
                            "new": fdb_val,
                        }
                    )

            color_change = colors_diff(fdb_f, local_colors.get(local.id, []))
            if color_change is not None:
                changes.append(color_change)

            results.append(
                {
                    "fdb_id": fdb_id,
                    "local_id": local.id,
                    "designation": designation,
                    "manufacturer_name": mfr_name,
                    "changes": changes,
                    "identical": len(changes) == 0,
                }
            )

        return DiffResult(snapshot_id=snapshot.snapshot_id, results=copy.deepcopy(results))

    # ------------------------------------------------------------------ #
    #  Vorschau (komplett — wird intern von execute() genutzt)
    # ------------------------------------------------------------------ #

    async def preview(self, snapshot_id: str | None = None, *, isolate: bool = True) -> ImportPreview:
        """Vorschau: welche Daten wuerden importiert?

        ``isolate=False`` (nur ``execute``): flache Kopie je Zeile statt tiefer Kopie des
        ganzen Katalogs; das Ergebnis darf dann nicht an Aufrufer ausserhalb geliefert werden.

        Fuegt jedem Manufacturer und Filament ein ``_exists``-Flag hinzu,
        das anzeigt, ob der Eintrag bereits in der lokalen DB vorhanden ist.
        Manufacturers bekommen zusaetzlich ``_filament_count`` und
        ``_material_types`` fuer die UI.
        """
        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        data = snapshot.data

        duplicate = copy.deepcopy if isolate else _annotatable
        manufacturers = duplicate(data.get("manufacturers", []))
        materials = data.get("materials", [])
        filaments = duplicate(data.get("filaments", []))
        spool_profiles = duplicate(data.get("spool_profiles", []))
        colors = self._extract_colors(filaments)
        await self._mark_colors_exist(colors)

        # -- Duplikat-Abgleich: Manufacturers --
        local_mfrs = list((await self.db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())
        local_mfr_of = local_manufacturer_ids_by_fdb(manufacturers, local_mfrs)
        existing_mfr_names: set[str] = {(m.name or "").lower() for m in local_mfrs}

        for mfr in manufacturers:
            name = (mfr.get("name") or "").strip().lower()
            # Gespeicherte filamentdb_id zuerst, Name als Rueckfall.
            mfr["_exists"] = mfr.get("id") in local_mfr_of or name in existing_mfr_names

        # -- Material-Map fuer Filament-Anreicherung --
        mat_map: dict[int, str] = {}
        for mat in materials:
            mid = mat.get("id")
            mkey = _material_type_from_fdb(mat)
            if mid:
                mat_map[mid] = mkey

        mat_legacy_map = {mat.get("id"): mat.get("key") for mat in materials}

        # -- Duplikat-Abgleich: Filaments --
        # Lade alle lokalen (manufacturer_name, designation, material_type)
        existing_fil_result = await self.db.execute(
            select(
                Filament.designation,
                Filament.material_type,
                Filament.manufacturer_id,
                Filament.custom_fields["filamentdb_id"].as_string(),
            ).order_by(Filament.id)
        )
        existing_rows = existing_fil_result.all()
        existing_catalog_ids = {(row[2], str(row[3])) for row in existing_rows if row[3] is not None}
        existing_catalog_ids_any = {str(row[3]) for row in existing_rows if row[3] not in (None, "")}
        existing_fil_keys: set[tuple[int, str, str]] = {
            (
                row[2],
                (row[0] or "").lower(),
                (row[1] or "").lower(),
            )
            for row in existing_rows if row[3] in (None, "")
        }

        # Filament-Zaehler und Materialtypen pro Manufacturer
        mfr_filament_counts: dict[int, int] = {}
        mfr_material_types: dict[int, set[str]] = {}

        for fil in filaments:
            # Manufacturer-ID auflösen
            mfr_id_fdb = fil.get("manufacturer_id")
            mfr_nested = fil.get("manufacturer")
            if not mfr_id_fdb and isinstance(mfr_nested, dict):
                mfr_id_fdb = mfr_nested.get("id")

            # Material auflösen
            mat_id_fdb = fil.get("material_id")
            mat_nested = fil.get("material")
            if not mat_id_fdb and isinstance(mat_nested, dict):
                mat_id_fdb = mat_nested.get("id")
            material_key = mat_map.get(mat_id_fdb, "PLA")
            if material_key == "PLA" and isinstance(mat_nested, dict):
                material_key = _material_type_from_fdb(mat_nested)

            fil["_material_key"] = material_key
            legacy_key = mat_legacy_map.get(mat_id_fdb)
            if legacy_key is None and isinstance(mat_nested, dict):
                legacy_key = mat_nested.get("key")
            material_keys = _material_type_aliases(material_key, legacy_key)

            # Zaehler / Material-Sets pro Manufacturer
            if mfr_id_fdb:
                mfr_filament_counts[mfr_id_fdb] = (
                    mfr_filament_counts.get(mfr_id_fdb, 0) + 1
                )
                mfr_material_types.setdefault(mfr_id_fdb, set()).add(material_key)

            # Duplikat-Check
            designation = (fil.get("designation") or "").strip()
            local_mfr = local_mfr_of.get(mfr_id_fdb) if mfr_id_fdb else None
            known = (local_mfr, str(fil.get("id"))) in existing_catalog_ids
            known = known or any(
                (local_mfr, designation.lower(), material) in existing_fil_keys
                for material in material_keys
            )
            # Linked by ID under another local manufacturer: still existing, never a duplicate.
            known = known or str(fil.get("id")) in existing_catalog_ids_any
            fil["_exists"] = known

        # Manufacturers anreichern
        for mfr in manufacturers:
            fdb_id = mfr.get("id")
            mfr["_filament_count"] = mfr_filament_counts.get(fdb_id, 0)
            mfr["_material_types"] = sorted(mfr_material_types.get(fdb_id, set()))

        # Inactive catalog entries are never offered as new imports.
        manufacturers = [m for m in manufacturers if m["_exists"] or _is_active(m)]
        filaments = [f for f in filaments if f["_exists"] or _is_active(f)]

        return ImportPreview(
            snapshot_id=snapshot.snapshot_id,
            manufacturers=manufacturers,
            materials=duplicate(materials),
            filaments=filaments,
            spool_profiles=spool_profiles,
            colors=colors,
        )

    # ------------------------------------------------------------------ #
    #  Abgleich aller verknuepften Filamente
    # ------------------------------------------------------------------ #

    # Herstellerfelder, die die FilamentDB liefert (Name wird nie geaendert).
    _MFR_SPOOL_FIELDS: ClassVar[list[tuple[str, str]]] = [
        ("empty_weight_g", "empty_spool_weight_g"),
        ("outer_diameter_mm", "spool_outer_diameter_mm"),
        ("width_mm", "spool_width_mm"),
        ("spool_material", "spool_material"),
    ]
    _MFR_WRITABLE: ClassVar[frozenset[str]] = frozenset(
        {
            "url",
            "empty_spool_weight_g",
            "spool_outer_diameter_mm",
            "spool_width_mm",
            "spool_material",
            "logo",
            "label_logo",
            "name",
        }
    )
    # Logo-Feld -> (FDB-Flag, URL-Unterordner, lokales Attribut, Dateisuffix)
    _LOGO_KINDS: ClassVar[dict[str, tuple[str, str, str, str]]] = {
        "logo": ("has_web_logo", "web", "logo_file", ".png"),
        "label_logo": ("has_label_logo", "label", "label_logo_file", "_label.png"),
    }
    # Logo-Feld -> (FDB-Zeitstempelfeld, lokaler custom_fields-Key)
    _LOGO_TS: ClassVar[dict[str, tuple[str, str]]] = {
        "logo": ("web_logo_updated_at", "filamentdb_logo_updated_at"),
        "label_logo": ("label_logo_updated_at", "filamentdb_label_logo_updated_at"),
    }

    @classmethod
    def _local_logo_ts(cls, mfr: Manufacturer, kind: str) -> str | None:
        cf = mfr.custom_fields
        val = cf.get(cls._LOGO_TS[kind][1]) if isinstance(cf, dict) else None
        return val if isinstance(val, str) and val else None

    @classmethod
    def _set_logo_ts(cls, mfr: Manufacturer, kind: str, ts: str | None) -> None:
        if not ts:
            return
        cf = dict(mfr.custom_fields) if isinstance(mfr.custom_fields, dict) else {}
        cf[cls._LOGO_TS[kind][1]] = ts
        mfr.custom_fields = cf

    @staticmethod
    def _check_logo_bytes(content: bytes) -> str | None:
        """Fehlertext, wenn die Datei kein gueltiges (PNG, <= 2 MB) Logo ist."""
        if len(content) > LOGO_MAX_BYTES:
            return "Datei groesser als 2 MB"
        if not content.startswith(LOGO_PNG_SIGNATURE):
            return "keine PNG-Datei"
        return None

    @staticmethod
    def _local_logo_sha(mfr: Manufacturer, attr: str) -> str | None:
        name = getattr(mfr, attr, None)
        if not name:
            return None
        path = LOGO_DIR / os.path.basename(name)
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None

    async def _fetch_logo_changes(
        self,
        targets: list[tuple[Manufacturer, dict[str, Any]]],
        warnings: list[str],
        cache: dict[tuple[int, str], bytes],
        ts_cache: dict[tuple[int, str], str],
    ) -> dict[int, list[dict[str, Any]]]:
        """Logos der FDB laden und per SHA-256 mit den lokalen vergleichen."""
        jobs: list[tuple[Manufacturer, str, str, str | None]] = []
        for mfr, fdb_mfr in targets:
            slug = fdb_mfr.get("slug")
            if not slug:
                continue
            for kind, (flag, folder, attr, _suffix) in self._LOGO_KINDS.items():
                if not fdb_mfr.get(flag):
                    continue
                ts = fdb_mfr.get(self._LOGO_TS[kind][0])
                ts = ts if isinstance(ts, str) and ts else None
                if (
                    ts
                    and ts == self._local_logo_ts(mfr, kind)
                    and getattr(mfr, attr) is not None
                    and self._local_logo_sha(mfr, attr) is not None
                ):
                    continue  # unveraendert laut Zeitstempel, kein Download
                jobs.append((mfr, kind, f"{FILAMENTDB_URL}/uploads/logos/{folder}/{slug}.png", ts))
        out: dict[int, list[dict[str, Any]]] = defaultdict(list)
        if not jobs:
            return out
        sem = asyncio.Semaphore(LOGO_CONCURRENCY)

        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=fdb_headers()) as client:

            async def fetch(url: str) -> tuple[bytes | None, str | None]:
                async with sem:
                    try:
                        resp = await client.get(url)
                    except httpx.HTTPError as e:
                        return None, f"fehlgeschlagen: {e}"
                if resp.status_code != 200:
                    return None, f"nicht verfuegbar (HTTP {resp.status_code})"
                err = self._check_logo_bytes(resp.content)
                if err:
                    return None, f"verworfen ({err})"
                return resp.content, None

            fetched = await asyncio.gather(*(fetch(url) for _, _, url, _ in jobs))
        for (mfr, kind, _url, ts), (content, err) in zip(jobs, fetched, strict=True):
            label = "Logo" if kind == "logo" else "Etikett-Logo"
            if content is None:
                warnings.append(f"{label} fuer '{mfr.name}': {err}")
                continue
            new_sha = hashlib.sha256(content).hexdigest()
            old_sha = self._local_logo_sha(mfr, self._LOGO_KINDS[kind][2])
            if old_sha == new_sha:
                if ts and ts != self._local_logo_ts(mfr, kind):
                    self._set_logo_ts(mfr, kind, ts)  # reine Metadaten nachtragen
                continue
            cache[(mfr.id, kind)] = content
            if ts:
                ts_cache[(mfr.id, kind)] = ts
            out[mfr.id].append(
                {
                    "field": kind,
                    "old": "vorhanden" if old_sha else None,
                    "new": new_sha[:12],
                }
            )
        return out

    def _write_logo(self, mfr: Manufacturer, kind: str, content: bytes) -> None:
        """Logo atomar unter festem Namen schreiben und am Hersteller setzen."""
        _flag, _folder, attr, suffix = self._LOGO_KINDS[kind]
        filename = f"{mfr.id}{suffix}"
        LOGO_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=LOGO_DIR, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            os.replace(tmp, LOGO_DIR / filename)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        setattr(mfr, attr, filename)
    _FILAMENT_PROTECTED: ClassVar[frozenset[str]] = frozenset(
        {"id", "manufacturer_id", "custom_fields", "label_field_aliases", "record_token"}
    )

    async def _linked_local_filaments(self, data: dict[str, Any] | None = None) -> tuple[dict[int, Filament], int]:
        """Lokale Filamente mit gueltiger filamentdb_id: (FDB-ID -> Filament, unverknuepft).

        Mehrere lokale Filamente mit derselben FDB-ID gelten alle als verknuepft; fuer
        Schreibzugriffe wird eine Zeile gewaehlt. Mit Snapshot-``data`` bevorzugt sie die
        Zeile im passenden Hersteller (wie ``diff_filaments``), sonst die kleinste ID.
        """
        rows = await self.db.execute(
            select(Filament).order_by(Filament.id).options(selectinload(Filament.manufacturer))
        )
        by_fdb: dict[int, list[Filament]] = defaultdict(list)
        unlinked = 0
        for fil in rows.scalars().all():
            cf = fil.custom_fields
            raw = cf.get("filamentdb_id") if isinstance(cf, dict) else None
            try:
                fdb_id = int(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                fdb_id = None
            if fdb_id is None:
                unlinked += 1
            else:
                by_fdb[fdb_id].append(fil)
        fdb_fils: dict[int, dict[str, Any]] = {}
        fdb_mfr_names: dict[int, str] = {}
        if data is not None:
            fdb_fils = {f["id"]: f for f in data.get("filaments", []) if isinstance(f, dict) and f.get("id")}
            fdb_mfr_names = {
                m["id"]: (m.get("name") or "") for m in data.get("manufacturers", []) if isinstance(m, dict) and m.get("id")
            }
        linked: dict[int, Filament] = {}
        for fdb_id, group in by_fdb.items():
            picked = None
            if len(group) > 1 and fdb_id in fdb_fils:
                mid = _resolve_mfr_id(fdb_fils[fdb_id])
                picked = pick_linked_row(group, mid, fdb_mfr_names.get(mid, "") if mid else "")
            linked[fdb_id] = picked or group[0]
        return linked, unlinked

    @staticmethod
    def _fdb_color_hexes(fil_data: dict[str, Any]) -> list[str]:
        """Farb-Hexwerte (lowercase) eines FDB-Filaments in Positionsreihenfolge."""
        colors = fil_data.get("colors") or []
        if not colors:
            hex_code = fil_data.get("hex_color")
            return [hex_code.lower()] if hex_code else []
        ordered: list[tuple[int, int, str]] = []
        for index, c in enumerate(colors):
            hex_code = c.get("hex_code") if isinstance(c, dict) else None
            if not hex_code:
                continue
            try:
                position = int(c.get("position") or 0)
            except (TypeError, ValueError):
                position = 0
            ordered.append((position if position >= 1 else 10**6, index, hex_code.lower()))
        return [hex_code for _, _, hex_code in sorted(ordered)]

    async def _linked_detail(
        self,
        snapshot_id: str | None = None,
        only_fdb_fils: set[int] | None = None,
        only_fdb_mfrs: set[int] | None = None,
        with_logos: bool = True,
    ) -> dict[str, Any]:
        """Abweichungen aller verknuepften Filamente, nach Hersteller gruppiert.

        Optionaler Filter (fuer Teil-Updates): nur die angefragten FDB-Filament-/Hersteller-IDs
        werden verglichen, Logos nur fuer angefragte Hersteller und nur mit ``with_logos``.
        Pro Eintrag ist das Ergebnis identisch zum ungefilterten Lauf.
        """
        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        data = snapshot.data
        all_mfrs = list((await self.db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())
        # Merged manufacturers in the catalog: follow the redirect before anything is matched.
        redirected = await apply_manufacturer_redirects(
            self.db, parse_manufacturer_redirects(data), all_mfrs
        )
        if redirected["relinked"]:
            await self.db.commit()
        linked, unlinked_count = await self._linked_local_filaments(data)
        # Ueber ALLE verknuepften Filamente (nicht nur das Paket): Pruefen und Uebernehmen
        # muessen dieselben Sammelhersteller erkennen.
        fdb_mfr_of_fil = {f["id"]: _resolve_mfr_id(f) for f in data.get("filaments", []) if f.get("id")}
        fdb_mfr_ids_by_local: dict[int, set[int]] = defaultdict(set)
        for fdb_id, fil in linked.items():
            if fil.manufacturer_id and fdb_mfr_of_fil.get(fdb_id):
                fdb_mfr_ids_by_local[fil.manufacturer_id].add(fdb_mfr_of_fil[fdb_id])
        if only_fdb_fils is not None:
            # Filamente angefragter Hersteller bleiben dabei: ein Hersteller ohne eigene ID wird ueber sie zugeordnet.
            wanted_mfrs = only_fdb_mfrs or set()
            via_mfr = {
                f["id"]
                for f in data.get("filaments", [])
                if f.get("id") and wanted_mfrs and _resolve_mfr_id(f) in wanted_mfrs
            }
            linked = {k: v for k, v in linked.items() if k in only_fdb_fils or k in via_mfr}

        if linked:
            diff = await self.diff_filaments(
                list(linked), snapshot_id=snapshot.snapshot_id, linked_rows=linked
            )
            snapshot = await self._fetch_sync_data(snapshot_id=diff.snapshot_id)
            data = snapshot.data
            diff_results = diff.results
        else:
            diff_results = []
        fdb_fils = {f["id"]: f for f in data.get("filaments", []) if f.get("id")}
        fdb_mfr_all = {m["id"]: m for m in data.get("manufacturers", []) if m.get("id")}
        fdb_mfr_names = {mid: (m.get("name") or "").strip() for mid, m in fdb_mfr_all.items()}
        sp_map = {sp["id"]: sp for sp in data.get("spool_profiles", []) if sp.get("id")}

        found = [r for r in diff_results if not r.get("not_found") and r.get("local_id")]
        found_ids = {r["fdb_id"] for r in found}
        # Broken-payload guard per list: an empty list never turns everything into "missing".
        check_fils = bool(data.get("filaments"))
        check_mfrs = bool(data.get("manufacturers"))
        missing = (
            [
                {
                    "fdb_id": fdb_id,
                    "designation": fil.designation,
                    "manufacturer_name": fil.manufacturer.name if fil.manufacturer else "",
                }
                for fdb_id, fil in linked.items()
                if fdb_id not in found_ids
            ]
            if check_fils
            else []
        )
        conflicted = {c["local_id"]: c for c in redirected["conflicts"]}
        link_issues = await collect_link_issues(
            self.db,
            all_mfrs,
            fil_active={fid: _is_active(f) for fid, f in fdb_fils.items()},
            mfr_active={mid: _is_active(m) for mid, m in fdb_mfr_all.items()},
            mfr_names=fdb_mfr_names,
            conflicted=conflicted,
            check_fils=check_fils,
            check_mfrs=check_mfrs,
        )

        groups: dict[int, dict[str, Any]] = {}
        identical_count = 0
        protected_filaments = 0
        protected_fdb_fils: set[int] = set()
        for r in found:
            fil_data = fdb_fils.get(r["fdb_id"])
            if not fil_data:
                continue
            fdb_mfr_id = _resolve_mfr_id(fil_data)
            if not fdb_mfr_id:
                continue
            group = groups.setdefault(fdb_mfr_id, {"filaments": [], "local_mfr_ids": set()})
            local_fil = linked.get(r["fdb_id"])
            if local_fil is not None and local_fil.manufacturer_id:
                group["local_mfr_ids"].add(local_fil.manufacturer_id)
            if r.get("protected"):
                protected_filaments += 1
                protected_fdb_fils.add(r["fdb_id"])
                continue
            changes = list(r["changes"])
            if not changes:
                identical_count += 1
                continue
            group["filaments"].append(
                {
                    "fdb_id": r["fdb_id"],
                    "local_id": r["local_id"],
                    "designation": r["designation"],
                    "changes": changes,
                }
            )

        # Auch Hersteller ohne verknuepftes Filament pruefen (aktiv, ohne Merge-Konflikt).
        for m in all_mfrs:
            stored_id = _fdb_id_of(m)
            if (
                stored_id is not None
                and stored_id in fdb_mfr_all
                and _is_active(fdb_mfr_all[stored_id])
                and m.id not in conflicted
                and stored_id not in groups
                and (only_fdb_mfrs is None or stored_id in only_fdb_mfrs)
            ):
                groups[stored_id] = {"filaments": [], "local_mfr_ids": {m.id}}
        linked_manufacturer_count = sum(1 for m in all_mfrs if _fdb_id_of(m) is not None)
        # Spulenprofil-IDs je FDB-Hersteller einmal vorab sammeln.
        profile_ids_by_mfr: dict[int, list[int]] = defaultdict(list)
        for f in data.get("filaments", []):
            f_mfr = _resolve_mfr_id(f)
            if not f_mfr:
                continue
            sp = _resolve_spool_profile(f, sp_map)
            if sp and sp.get("id"):
                profile_ids_by_mfr[f_mfr].append(sp["id"])
        name_max = Manufacturer.__table__.c.name.type.length or 255

        manufacturers: list[dict[str, Any]] = []
        pending: list[tuple[int, dict[str, Any], Manufacturer | None, str, list[dict[str, Any]], dict]] = []
        warnings: list[str] = []
        logo_cache: dict[tuple[int, str], bytes] = {}
        logo_ts: dict[tuple[int, str], str] = {}
        sendable_by_mfr: dict[int, list[dict[str, Any]]] = {}
        contrib_status = {
            lid: st
            for lid, st in (
                await self.db.execute(
                    select(FilamentDBContribution.local_id, FilamentDBContribution.status).where(
                        FilamentDBContribution.entity_type == "manufacturer"
                    )
                )
            ).all()
        }
        for fdb_mfr_id, group in groups.items():
            name = fdb_mfr_names.get(fdb_mfr_id, "")
            mfr_changes: list[dict[str, Any]] = []
            fdb_mfr: dict[str, Any] = {}
            mfr = await find_local_manufacturer(
                self.db,
                fdb_mfr_id,
                name,
                group["local_mfr_ids"],
                warnings,
                manufacturers=all_mfrs,
                fdb_mfr_ids_by_local=fdb_mfr_ids_by_local,
            )
            if mfr is not None and mfr.fdb_protected:
                pass  # geschuetzt: weder Aenderungen noch sendbare Felder, nur die Gruppe bleibt
            elif mfr is not None:
                fdb_mfr = next((m for m in data.get("manufacturers", []) if m.get("id") == fdb_mfr_id), {})
                if (
                    _fdb_id_of(mfr) == fdb_mfr_id
                    and _is_active(fdb_mfr)
                    and mfr.id not in conflicted
                    and name
                    and len(name) <= name_max
                    and name != mfr.name
                ):
                    taken = next(
                        (
                            o
                            for o in all_mfrs
                            if o.id != mfr.id and o.name.casefold() == name.casefold()
                        ),
                        None,
                    )
                    if taken is None:
                        mfr_changes.append({"field": "name", "old": mfr.name, "new": name})
                    else:
                        warnings.append(
                            f"FilamentDB-Hersteller '{name}': Der Name wird nicht uebernommen, weil bereits "
                            f"der lokale Hersteller '{taken.name}' (ID {taken.id}) so heisst. "
                            f"Bitte beide Hersteller zusammenfuehren oder einen umbenennen."
                        )
                if _fdb_id_of(mfr) == fdb_mfr_id and _is_active(fdb_mfr) and mfr.id not in conflicted:
                    # Lokale Werte, die von der FilamentDB abweichen (auch wenn dort leer): sendbar.
                    sendable_by_mfr[fdb_mfr_id] = [
                        {"field": fld, "local": local_val, "remote": fdb_val}
                        for fld, local_val, fdb_val in (
                            ("name", mfr.name, fdb_mfr.get("name")),
                            ("url", mfr.url, fdb_mfr.get("website")),
                        )
                        if isinstance(local_val, str)
                        and local_val.strip()
                        and not _same_value(local_val, fdb_val)
                    ]
                website = (fdb_mfr.get("website") or "").strip() or None
                if website and website != mfr.url:
                    mfr_changes.append({"field": "url", "old": mfr.url, "new": website})
                # Haeufigstes Spulenprofil des Herstellers (wie beim Import)
                profile_ids = profile_ids_by_mfr.get(fdb_mfr_id, [])
                if profile_ids:
                    sp_data = sp_map.get(Counter(profile_ids).most_common(1)[0][0]) or {}
                    for sp_key, attr in self._MFR_SPOOL_FIELDS:
                        new = sp_data.get(sp_key)
                        old = getattr(mfr, attr)
                        if new is None:
                            continue
                        if isinstance(new, (int, float)) and isinstance(old, (int, float)):
                            if abs(float(new) - float(old)) < 0.001:
                                continue
                        elif new == old:
                            continue
                        mfr_changes.append({"field": attr, "old": old, "new": new})
            pending.append((fdb_mfr_id, group, mfr, name, mfr_changes, fdb_mfr))

        logo_changes = await self._fetch_logo_changes(
            [
                (m, f)
                for mid, _, m, _, _, f in pending
                if with_logos
                and (only_fdb_mfrs is None or mid in only_fdb_mfrs)
                and m is not None
                and not m.fdb_protected
            ],
            warnings,
            logo_cache,
            logo_ts,
        )
        if self.db.dirty:
            await self.db.commit()
        for fdb_mfr_id, group, mfr, name, mfr_changes, _fdb_mfr in pending:
            if mfr is not None:
                mfr_changes.extend(logo_changes.get(mfr.id, []))
            sendable_fields = sendable_by_mfr.get(fdb_mfr_id, [])
            if not mfr_changes and not group["filaments"] and not sendable_fields:
                continue
            manufacturers.append(
                {
                    "fdb_manufacturer_id": fdb_mfr_id,
                    "local_id": mfr.id if mfr is not None else None,
                    "name": mfr.name if mfr is not None else name,
                    "changes": mfr_changes,
                    "sendable_fields": sendable_fields,
                    "contribution_status": contrib_status.get(mfr.id) if mfr is not None else None,
                    "filaments": group["filaments"],
                }
            )
        manufacturers.sort(key=lambda g: g["name"].lower())
        return {
            "snapshot_id": snapshot.snapshot_id,
            "linked_count": len(linked),
            "linked_manufacturer_count": linked_manufacturer_count,
            "unlinked_count": unlinked_count,
            "identical_count": identical_count,
            "protected": {
                "manufacturers": sum(1 for m in all_mfrs if m.fdb_protected and _fdb_id_of(m) is not None),
                "filaments": protected_filaments,
            },
            "missing_in_db": missing,
            "link_issues": link_issues,
            "relinked": redirected["relinked"],
            "_protected_fdb_fils": protected_fdb_fils,
            "_protected_fdb_mfrs": {_fdb_id_of(m) for m in all_mfrs if m.fdb_protected and _fdb_id_of(m) is not None},
            "manufacturers": manufacturers,
            "warnings": warnings,
            "_logo_cache": logo_cache,
            "_logo_ts": logo_ts,
        }

    @staticmethod
    def _snapshot_maps(data: dict[str, Any]) -> tuple[dict[int, str], dict[int, str], dict[int, str]]:
        """(Hersteller-Namen, Material-Typ, Material-Legacy-Key) je ID aus einem Snapshot."""
        mfr_map = {
            m["id"]: (m.get("name") or "").strip() for m in data.get("manufacturers", []) if m.get("id")
        }
        mat_map: dict[int, str] = {}
        legacy_map: dict[int, str] = {}
        for mat in data.get("materials", []):
            if mat.get("id"):
                mat_map[mat["id"]] = _material_type_from_fdb(mat)
                legacy_map[mat["id"]] = (mat.get("key") or "").lower()
        return mfr_map, mat_map, legacy_map

    @staticmethod
    def _fdb_material_label(fil_data: dict[str, Any], mat_map: dict[int, str]) -> str:
        mat_id = fil_data.get("material_id")
        nested = fil_data.get("material")
        if not mat_id and isinstance(nested, dict):
            mat_id = nested.get("id")
        if mat_id in mat_map:
            return mat_map[mat_id]
        return _material_type_from_fdb(nested) if isinstance(nested, dict) else ""

    async def unlinked_suggestions(self, snapshot_id: str | None = None) -> dict[str, Any]:
        """Je unverknuepftem lokalem Filament den besten FDB-Kandidaten vorschlagen."""
        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        data = snapshot.data
        mfr_map, mat_map, legacy_map = self._snapshot_maps(data)
        linked, _ = await self._linked_local_filaments(data)

        # FDB-Index: (Hersteller lower, Material lower) -> [(Bezeichnung, FDB-Filament)]
        fdb_index: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        # Gleicher Index ueber die FDB-Hersteller-ID (hat Vorrang vor dem Namen).
        fdb_index_by_id: dict[tuple[int, str], list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for f in data.get("filaments", []):
            if not f.get("id") or not _is_active(f):
                continue
            mfr_name, _desig, materials = _fdb_match_keys(f, mfr_map, mat_map, legacy_map)
            fdb_mid = _resolve_mfr_id(f)
            for m in materials:
                fdb_index[(mfr_name, m)].append((f.get("designation") or "", f))
                if fdb_mid:
                    fdb_index_by_id[(fdb_mid, m)].append((f.get("designation") or "", f))

        rows = await self.db.execute(
            select(Filament).order_by(Filament.id).options(selectinload(Filament.manufacturer))
        )
        def _has_catalog_id(fil: Filament) -> bool:
            cf = fil.custom_fields
            raw = cf.get("filamentdb_id") if isinstance(cf, dict) else None
            if raw in (None, ""):
                return False
            try:
                int(raw)
            except (TypeError, ValueError):
                return False
            return True

        # Mehrere lokale Filamente koennen dieselbe FDB-ID tragen; alle gelten als verknuepft.
        # Geschuetzte Filamente werden nicht zur Verknuepfung vorgeschlagen.
        unlinked = [
            fil
            for fil in rows.scalars().all()
            if not _has_catalog_id(fil) and not filament_is_protected(fil, fil.manufacturer)
        ]
        local_colors: dict[int, list[str]] = defaultdict(list)
        if unlinked:
            color_rows = await self.db.execute(
                select(FilamentColor.filament_id, Color.hex_code)
                .join(Color, Color.id == FilamentColor.color_id)
                .where(FilamentColor.filament_id.in_([fil.id for fil in unlinked]))
                .order_by(FilamentColor.filament_id, FilamentColor.position)
            )
            for filament_id, hex_code in color_rows.all():
                local_colors[filament_id].append((hex_code or "").lower())

        items: list[dict[str, Any]] = []
        for fil in unlinked:
            mfr_name = (fil.manufacturer.name if fil.manufacturer else "").lower()
            desig = (fil.designation or "").strip()
            material_lower = (fil.material_type or "").lower()
            stored_mfr_id = _fdb_id_of(fil.manufacturer) if fil.manufacturer else None
            candidates = fdb_index_by_id.get((stored_mfr_id, material_lower), []) if stored_mfr_id else []
            if not candidates:
                candidates = fdb_index.get((mfr_name, material_lower), [])
            suggestion: dict[str, Any] | None = None
            match = next((f for d, f in candidates if d.strip().lower() == desig.lower()), None)
            score = 1.0
            exact = match is not None
            if match is None:
                await asyncio.sleep(0)  # andere Anfragen weiterlaufen lassen
                match, score = _best_fuzzy(desig, candidates)
                if score < FUZZY_THRESHOLD:
                    match = None
            if match is not None:
                fdb_mfr_id = _resolve_mfr_id(match)
                suggestion = {
                    "fdb_id": match["id"],
                    "designation": match.get("designation") or "",
                    "manufacturer_name": mfr_map.get(fdb_mfr_id, "") if fdb_mfr_id else "",
                    "material_type": self._fdb_material_label(match, mat_map),
                    "colors": self._fdb_color_hexes(match),
                    "score": round(score, 4),
                    "exact": exact,
                    "already_linked_to": linked[match["id"]].id if match["id"] in linked else None,
                }
            items.append(
                {
                    "local_id": fil.id,
                    "designation": fil.designation or "",
                    "manufacturer_name": fil.manufacturer.name if fil.manufacturer else "",
                    "material_type": fil.material_type or "",
                    "colors": local_colors.get(fil.id, []),
                    "suggestion": suggestion,
                }
            )
        items.sort(key=lambda i: (i["manufacturer_name"].lower(), i["designation"].lower()))
        return {"snapshot_id": snapshot.snapshot_id, "items": items}

    @_serialized_write
    async def link_filaments(
        self,
        items: list[dict[str, Any]],
        snapshot_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Lokale Filamente mit FDB-Filamenten verknuepfen (setzt nur custom_fields.filamentdb_id).

        Bereits verknuepfte Filamente werden nur mit ``replace=True`` neu verknuepft
        (Verknuepfung pruefen: die alte FilamentDB-ID existiert nicht mehr).
        """
        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        data = snapshot.data
        mfr_map, _, _ = self._snapshot_maps(data)
        fdb_fils = {f["id"]: f for f in data.get("filaments", []) if f.get("id")}
        linked, _ = await self._linked_local_filaments(data)
        warnings: list[str] = []
        done = 0
        claimed: dict[int, int] = {}  # fdb_id -> local_id in diesem Aufruf
        for item in items:
            try:
                local_id = int(item["local_id"])
                fdb_id = int(item["fdb_id"])
            except (KeyError, TypeError, ValueError):
                warnings.append(f"Ungueltiger Eintrag uebersprungen: {item!r}")
                continue
            fil = (
                await self.db.execute(
                    select(Filament)
                    .where(Filament.id == local_id)
                    .options(selectinload(Filament.manufacturer))
                )
            ).scalar_one_or_none()
            if fil is None:
                warnings.append(f"Filament #{local_id} existiert nicht.")
                continue
            if filament_is_protected(fil, fil.manufacturer):
                warnings.append(f"Filament #{local_id} ist vor dem Abgleich geschuetzt, nicht verknuepft.")
                continue
            cf = fil.custom_fields
            if not replace and isinstance(cf, dict) and cf.get("filamentdb_id") not in (None, ""):
                warnings.append(f"Filament #{local_id} ist bereits verknuepft.")
                continue
            fdb_f = fdb_fils.get(fdb_id)
            if fdb_f is None:
                warnings.append(f"FilamentDB-ID {fdb_id} nicht im Snapshot (Filament #{local_id}).")
                continue
            if replace and not _is_active(fdb_f):
                warnings.append(f"FilamentDB-ID {fdb_id} ist inaktiv (Filament #{local_id}).")
                continue
            fdb_mfr_id = _resolve_mfr_id(fdb_f)
            fdb_mfr = mfr_map.get(fdb_mfr_id, "").lower() if fdb_mfr_id else ""
            local_mfr = (fil.manufacturer.name if fil.manufacturer else "").lower()
            # Gespeicherte Hersteller-ID zuerst, Name nur als Rueckfall.
            mfr_by_id = bool(fdb_mfr_id and fil.manufacturer and _fdb_id_of(fil.manufacturer) == fdb_mfr_id)
            if not mfr_by_id and (not fdb_mfr or fdb_mfr != local_mfr):
                warnings.append(f"Hersteller passt nicht fuer Filament #{local_id} (FilamentDB {fdb_id}).")
                continue
            other = linked.get(fdb_id)
            other_id = other.id if other is not None else claimed.get(fdb_id)
            if other_id is not None and other_id != local_id:
                warnings.append(
                    f"FilamentDB-ID {fdb_id} ist bereits mit Filament #{other_id} verknuepft."
                )
            new_cf = dict(cf) if isinstance(cf, dict) else {}
            new_cf["filamentdb_id"] = fdb_id
            fil.custom_fields = new_cf
            claimed.setdefault(fdb_id, local_id)
            await self.db.flush()
            await mark_in_sync(self.db, "filament", local_id)
            done += 1
        await self.db.commit()
        return {"linked": done, "warnings": warnings, "snapshot_id": snapshot.snapshot_id}

    async def diff_linked_filaments(self, snapshot_id: str | None = None) -> dict[str, Any]:
        """Alle mit der FilamentDB verknuepften lokalen Filamente abgleichen."""
        detail = await self._linked_detail(snapshot_id)
        snap = response_cache.get(SYNC_CACHE_KEY)
        if isinstance(snap, dict) and isinstance(snap.get("data"), dict):
            remember_link_check_side(snap["data"])
        for key in ("_logo_cache", "_logo_ts", "_protected_fdb_fils", "_protected_fdb_mfrs"):
            detail.pop(key, None)
        return detail

    @_serialized_write
    async def update_linked_filaments(
        self,
        filaments: list[dict[str, Any]],
        manufacturers: list[dict[str, Any]] | None = None,
        snapshot_id: str | None = None,
    ) -> ImportResult:
        """Ausgewaehlte Felder verknuepfter Filamente/Hersteller aktualisieren.

        ``filaments``: ``[{"fdb_id": int, "fields": [str]}]``,
        ``manufacturers``: ``[{"fdb_manufacturer_id": int, "fields": [str]}]``.
        Der Diff wird serverseitig neu berechnet; geschrieben werden nur dort
        vorhandene Felder mit dem dort berechneten Wert. Es werden weder
        Filamente noch Hersteller angelegt.
        """
        result = ImportResult()
        if not filaments and not manufacturers:
            return result
        self._color_lib = None
        wants_logos = any(
            f in self._LOGO_KINDS for req in manufacturers or [] for f in (req.get("fields") or [])
        )
        detail = await self._linked_detail(
            snapshot_id,
            only_fdb_fils={r.get("fdb_id") for r in filaments or []},
            only_fdb_mfrs={r.get("fdb_manufacturer_id") for r in manufacturers or []},
            with_logos=wants_logos,
        )
        snapshot = await self._fetch_sync_data(snapshot_id=detail["snapshot_id"])
        result.snapshot_id = snapshot.snapshot_id
        fdb_fils = {f["id"]: f for f in snapshot.data.get("filaments", []) if f.get("id")}
        fil_index = {f["fdb_id"]: f for g in detail["manufacturers"] for f in g["filaments"]}
        mfr_index = {g["fdb_manufacturer_id"]: g for g in detail["manufacturers"]}

        for req in filaments or []:
            fdb_id = req.get("fdb_id")
            entry = fil_index.get(fdb_id)
            if fdb_id in detail["_protected_fdb_fils"]:
                result.warnings.append(f"FilamentDB #{fdb_id}: vor dem Abgleich geschuetzt, nicht geschrieben")
                continue
            if entry is None:
                result.warnings.append(
                    f"FilamentDB #{fdb_id}: nicht verknuepft oder ohne Abweichung, ignoriert"
                )
                continue
            known = {c["field"]: c["new"] for c in entry["changes"]}
            wanted = list(dict.fromkeys(req.get("fields") or []))
            unknown = [f for f in wanted if f not in known]
            if unknown:
                result.warnings.append(f"FilamentDB #{fdb_id}: unbekannte Felder ignoriert: {unknown}")
            chosen = {f: copy.deepcopy(known[f]) for f in wanted if f in known}
            if not chosen:
                continue
            try:
                # Savepoint: ein scheiternder Eintrag rollt nicht den ganzen Aufruf zurueck.
                async with self.db.begin_nested():
                    applied = await self._apply_linked_filament_changes(
                        entry["local_id"], fdb_fils[fdb_id], chosen, result
                    )
            except (DataError, IntegrityError, ValueError, TypeError) as exc:
                self._color_lib = None  # koennte Zeilen des zurueckgerollten Savepoints halten
                logger.warning("FilamentDB #%s: Update fehlgeschlagen: %s", fdb_id, exc)
                result.warnings.append(f"FilamentDB #{fdb_id}: nicht aktualisiert ({type(exc).__name__})")
                continue
            if applied:
                result.filaments_updated += 1

        for req in manufacturers or []:
            fdb_mfr_id = req.get("fdb_manufacturer_id")
            group = mfr_index.get(fdb_mfr_id)
            if fdb_mfr_id in detail["_protected_fdb_mfrs"]:
                result.warnings.append(
                    f"FilamentDB-Hersteller #{fdb_mfr_id}: vor dem Abgleich geschuetzt, nicht geschrieben"
                )
                continue
            if group is None or not group.get("local_id") or not group["changes"]:
                result.warnings.append(
                    f"FilamentDB-Hersteller #{fdb_mfr_id}: nicht verknuepft oder ohne Abweichung, ignoriert"
                )
                continue
            known = {c["field"]: c["new"] for c in group["changes"]}
            wanted = list(dict.fromkeys(req.get("fields") or []))
            unknown = [f for f in wanted if f not in known or f not in self._MFR_WRITABLE]
            if unknown:
                result.warnings.append(
                    f"FilamentDB-Hersteller #{fdb_mfr_id}: unbekannte Felder ignoriert: {unknown}"
                )
            chosen = {f: known[f] for f in wanted if f in known and f in self._MFR_WRITABLE}
            if not chosen:
                continue
            try:
                # Savepoint: ein scheiternder Hersteller rollt nicht den ganzen Aufruf zurueck.
                async with self.db.begin_nested():
                    mfr = await self.db.get(Manufacturer, group["local_id"])
                    if mfr is None:
                        continue
                    if mfr.fdb_protected:  # Gegenprobe direkt am Datensatz
                        result.warnings.append(f"Hersteller '{mfr.name}': vor dem Abgleich geschuetzt, nicht geschrieben")
                        continue
                    wrote = False
                    for field_name, value in chosen.items():
                        if field_name == "name":
                            new_name = (value or "").strip()
                            others = (
                                await self.db.execute(
                                    select(Manufacturer.id, Manufacturer.name).where(Manufacturer.id != mfr.id)
                                )
                            ).all()
                            clash = next((n for _i, n in others if n.casefold() == new_name.casefold()), None)
                            if not new_name or clash is not None:
                                result.warnings.append(
                                    f"Name fuer '{mfr.name}' nicht uebernommen: "
                                    f"'{clash or new_name}' ist bereits vergeben"
                                )
                                continue
                            mfr.name = new_name
                            await self.db.flush()
                            wrote = True
                            continue
                        if field_name in self._LOGO_KINDS:
                            content = detail["_logo_cache"].get((mfr.id, field_name))
                            err = self._check_logo_bytes(content) if content is not None else "nicht geladen"
                            if err is None and hashlib.sha256(content).hexdigest()[:12] != value:
                                err = "Inhalt weicht vom Abgleich ab"
                            if err is not None:
                                result.warnings.append(f"Logo fuer '{mfr.name}' nicht geschrieben: {err}")
                                continue
                            self._write_logo(mfr, field_name, content)
                            self._set_logo_ts(mfr, field_name, detail["_logo_ts"].get((mfr.id, field_name)))
                            result.logos_downloaded += 1
                            wrote = True
                            continue
                        setattr(mfr, field_name, value)
                        wrote = True
                    if not wrote:
                        continue
                    await self.db.flush()
                    result.manufacturers_updated += 1
                    await mark_in_sync(self.db, "manufacturer", mfr.id)
            except (DataError, IntegrityError, ValueError, TypeError) as exc:
                logger.warning("FilamentDB-Hersteller #%s: Update fehlgeschlagen: %s", fdb_mfr_id, exc)
                result.warnings.append(
                    f"FilamentDB-Hersteller #{fdb_mfr_id}: nicht aktualisiert ({type(exc).__name__})"
                )

        await self.db.commit()
        return result

    async def _apply_linked_filament_changes(
        self,
        local_id: int,
        fil_data: dict[str, Any],
        chosen: dict[str, Any],
        result: ImportResult,
    ) -> bool:
        """Nur die gewaehlten, im Diff berechneten Felder in ein Filament schreiben.

        False, wenn nichts geschrieben wurde (nicht gefunden oder geschuetzt).
        """
        local = await self.db.get(Filament, local_id)
        if local is None:
            result.errors.append(f"Lokales Filament {local_id} nicht gefunden")
            return False
        if await protected_filament_ids(self.db, [local_id]):
            result.warnings.append(f"Filament {local_id}: vor dem Abgleich geschuetzt, nicht geschrieben")
            return False
        promoted: dict[str, Any] = {}
        for field_name, value in chosen.items():
            if field_name == "colors":
                continue
            # Leere FDB-Werte nie schreiben (die Auswahl des Clients kann veraltet sein).
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if field_name == "material_type":
                if (local.material_type or "").casefold() != (value or "").casefold():
                    await clear_bambu_idx_for_filament(self.db, local.id)
                local.material_type = value
                continue
            if field_name in self._FILAMENT_PROTECTED or not hasattr(Filament, field_name):
                result.warnings.append(f"Feld '{field_name}' wird nicht geschrieben")
                continue
            setattr(local, field_name, value)
            promoted[field_name] = value
        if promoted:
            aliases = catalog_promotion_aliases(
                fil_data, promoted, local.custom_fields, local.label_field_aliases
            )
            if aliases:
                local.label_field_aliases = {**(local.label_field_aliases or {}), **aliases}
        if "colors" in chosen and self._fdb_color_hexes(fil_data):
            # Fehlende Farb-Datensaetze ueber die bestehende Import-Logik anlegen.
            color_map = await self._import_colors(self._extract_colors([fil_data]), ImportResult())
            await self._create_filament_colors(local.id, fil_data, color_map)
        await self.db.flush()
        await mark_in_sync(self.db, "filament", local.id)
        return True

    # ------------------------------------------------------------------ #
    #  Import ausfuehren
    # ------------------------------------------------------------------ #

    @_serialized_write
    async def execute(
        self,
        spool_detail_target: Literal["filament", "manufacturer", "both"] = "filament",
        manufacturer_ids: list[int] | None = None,
        filament_ids: list[int] | None = None,
        update_filament_ids: list[int] | None = None,
        skip_fuzzy_ids: list[int] | None = None,
        snapshot_id: str | None = None,
    ) -> ImportResult:
        """Import aus der FilamentDB ausfuehren.

        Args:
            spool_detail_target: Wohin SpoolProfile-Daten geschrieben werden.
            manufacturer_ids: FilamentDB-IDs der gewaehlten Hersteller.
                              ``None`` importiert alle.
            filament_ids: FilamentDB-IDs der gewaehlten Filamente.
                          ``None`` importiert alle Filamente der gewaehlten Hersteller.
            update_filament_ids: FilamentDB-IDs existierender Filamente,
                                 die aktualisiert werden sollen.
            skip_fuzzy_ids: FilamentDB-IDs, fuer die Fuzzy-Matching
                            uebersprungen wird (User hat Match abgelehnt).
            snapshot_id: Optionale Snapshot-ID fuer Cache-Reuse.
        """
        result = ImportResult()
        self._color_lib = None
        snapshot = await self._fetch_sync_data(snapshot_id=snapshot_id)
        redirected = await apply_manufacturer_redirects(
            self.db, parse_manufacturer_redirects(snapshot.data)
        )
        if redirected["relinked"]:
            await self.db.commit()
        for conflict in redirected["conflicts"]:
            result.warnings.append(
                f"Hersteller '{conflict['name']}' (FilamentDB {conflict['from_id']} -> {conflict['to_id']}): "
                f"Zusammenfuehrung nicht uebernommen, '{conflict['conflict_local_name']}' "
                f"(#{conflict['conflict_local_id']}) ist bereits betroffen."
            )
        preview = await self.preview(snapshot_id=snapshot.snapshot_id, isolate=False)

        # -- Filtern nach Auswahl --
        selected_manufacturers = preview.manufacturers
        if manufacturer_ids is not None:
            mfr_id_set = set(manufacturer_ids)
            selected_manufacturers = [
                m for m in preview.manufacturers if m.get("id") in mfr_id_set
            ]

        selected_filaments = preview.filaments
        if filament_ids is not None:
            fil_id_set = set(filament_ids)
            selected_filaments = [
                f for f in preview.filaments if f.get("id") in fil_id_set
            ]
        elif manufacturer_ids is not None:
            # Alle Filamente der gewaehlten Hersteller
            mfr_id_set = set(manufacturer_ids)
            selected_filaments = [
                f for f in preview.filaments if _resolve_mfr_id(f) in mfr_id_set
            ]

        # Colors nur fuer ausgewaehlte Filamente
        selected_colors = self._extract_colors(selected_filaments)

        # Material-Map: filamentdb_material_id -> material_key
        material_map: dict[int, str] = {}
        for mat in preview.materials:
            mat_id = mat.get("id")
            mat_key = _material_type_from_fdb(mat)
            if mat_id:
                material_map[mat_id] = mat_key

        # SpoolProfile-Map: filamentdb_spool_profile_id -> profile_data
        spool_profile_map: dict[int, dict[str, Any]] = {}
        for sp in preview.spool_profiles:
            sp_id = sp.get("id")
            if sp_id:
                spool_profile_map[sp_id] = sp

        # 1. Manufacturers importieren
        manufacturer_map = await self._import_manufacturers(
            selected_manufacturers, result
        )

        # 2. Colors importieren
        color_map = await self._import_colors(selected_colors, result)

        # 3. Filaments importieren
        await self._import_filaments(
            selected_filaments,
            material_map,
            manufacturer_map,
            color_map,
            spool_profile_map,
            spool_detail_target,
            result,
            update_filament_ids=update_filament_ids,
            skip_fuzzy_ids=skip_fuzzy_ids,
            legacy_material_map={mat.get("id"): mat.get("key") for mat in preview.materials},
        )

        # 4. SpoolProfile auf Manufacturer-Ebene (wenn gewuenscht)
        if spool_detail_target in ("manufacturer", "both"):
            await self._apply_spool_profiles_to_manufacturers(
                selected_filaments, manufacturer_map, spool_profile_map, result
            )

        # 5. Logos herunterladen
        await self._download_manufacturer_logos(
            selected_manufacturers, manufacturer_map, result
        )

        await self.db.commit()

        logger.info(
            "FilamentDB-Import abgeschlossen: "
            "%d Hersteller, %d Filamente, %d Farben, %d Logos",
            result.manufacturers_created,
            result.filaments_created,
            result.colors_created,
            result.logos_downloaded,
        )

        return result

    # ------------------------------------------------------------------ #
    #  Manufacturers importieren
    # ------------------------------------------------------------------ #

    async def _import_manufacturers(
        self, manufacturers: list[dict[str, Any]], result: ImportResult
    ) -> dict[int, int]:
        """Manufacturers importieren. Gibt FilamentDB-ID -> FilaMan-ID."""
        mfr_map: dict[int, int] = {}
        # Herstellerliste einmal laden; neu angelegte Hersteller werden angehaengt.
        local_mfrs = list((await self.db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())

        for mfr_data in manufacturers:
            if not isinstance(mfr_data, dict):
                continue

            fdb_id = mfr_data.get("id")
            name = (mfr_data.get("name") or "").strip()
            if not name:
                continue

            # Zuerst ueber filamentdb_id, dann ueber den Namen suchen
            existing_mfr = await find_local_manufacturer(self.db, fdb_id, name, manufacturers=local_mfrs)

            if existing_mfr:
                if fdb_id:
                    mfr_map[fdb_id] = existing_mfr.id
                result.manufacturers_skipped += 1
                continue

            # Same name, different (or dead) FilamentDB ID: reuse it, keep its link,
            # never run into the unique-name constraint.
            same_name = next((m for m in local_mfrs if (m.name or "").lower() == name.lower()), None)
            if same_name is not None:
                if fdb_id:
                    mfr_map[fdb_id] = same_name.id
                result.manufacturers_skipped += 1
                result.warnings.append(
                    f"Hersteller '{name}' (FilamentDB {fdb_id}): lokaler Hersteller #{same_name.id} "
                    f"hat denselben Namen aber eine andere FilamentDB-ID ({_fdb_id_of(same_name)}); "
                    "wiederverwendet, Verknuepfung unveraendert."
                )
                continue

            new_mfr = Manufacturer(
                name=name,
                url=mfr_data.get("website"),
                custom_fields={"filamentdb_id": fdb_id} if fdb_id else None,
            )
            self.db.add(new_mfr)
            await self.db.flush()
            local_mfrs.append(new_mfr)

            if fdb_id:
                mfr_map[fdb_id] = new_mfr.id
            result.manufacturers_created += 1

        return mfr_map

    # ------------------------------------------------------------------ #
    #  Colors importieren
    # ------------------------------------------------------------------ #

    async def _import_colors(
        self, colors: list[dict[str, Any]], result: ImportResult
    ) -> dict[tuple[str, str], int]:
        """Farben importieren: je (Hex, echter Name) ein Bibliothekseintrag.

        Gibt ``color_key(hex, name)`` -> FilaMan-Color-ID zurueck (Name-Teil leer bei Farben ohne
        echten Namen). Benannte Farben werden zuerst verarbeitet, damit unbenannte Farben mit
        gleichem Hex einen echten Namen bevorzugen. Bestehende Eintraege bleiben unveraendert.
        """
        color_map: dict[tuple[str, str], int] = {}
        library = await self._color_library()
        valid = [c for c in colors if isinstance(c, dict) and c.get("hex_code")]
        valid.sort(key=lambda c: not c.get("named", True))

        for color_data in valid:
            named = color_data.get("named", True)
            name = real_name(color_data.get("name")) if named else None
            key = color_key(color_data["hex_code"], name)
            if key in color_map:
                continue
            color_id, created = await library.resolve(self.db, color_data["hex_code"], name)
            color_map[key] = color_id
            if created:
                result.colors_created += 1
            else:
                result.colors_skipped += 1

        return color_map

    # ------------------------------------------------------------------ #
    #  Filaments importieren
    # ------------------------------------------------------------------ #

    async def _import_filaments(
        self,
        filaments: list[dict[str, Any]],
        material_map: dict[int, str],
        manufacturer_map: dict[int, int],
        color_map: dict[str, int],
        spool_profile_map: dict[int, dict[str, Any]],
        spool_detail_target: Literal["filament", "manufacturer", "both"],
        result: ImportResult,
        update_filament_ids: list[int] | None = None,
        skip_fuzzy_ids: list[int] | None = None,
        legacy_material_map: dict[int, str | None] | None = None,
    ) -> dict[int, int]:
        """Filamente importieren. Gibt FilamentDB-ID -> FilaMan-ID."""
        fil_map: dict[int, int] = {}
        update_id_set = set(update_filament_ids) if update_filament_ids else set()
        skip_fuzzy_set = set(skip_fuzzy_ids) if skip_fuzzy_ids else set()
        catalog_id = cast(Filament.custom_fields["filamentdb_id"].as_string(), String)
        unlinked = catalog_id.is_(None) | (catalog_id == "")
        # Resolve the whole batch before writes can change subsequent matches.
        pending: list[tuple[dict[str, Any], int, str, str, Filament | None]] = []

        for fil_data in filaments:
            if not isinstance(fil_data, dict):
                continue

            fdb_id = fil_data.get("id")

            # Manufacturer auflösen
            mfr_id_fdb = fil_data.get("manufacturer_id")
            # Versuche auch nested manufacturer
            mfr_nested = fil_data.get("manufacturer")
            if not mfr_id_fdb and isinstance(mfr_nested, dict):
                mfr_id_fdb = mfr_nested.get("id")

            filaman_mfr_id = manufacturer_map.get(mfr_id_fdb) if mfr_id_fdb else None
            if not filaman_mfr_id:
                result.warnings.append(
                    f"Filament '{fil_data.get('designation', '?')}' (FDB-ID {fdb_id}): "
                    "Kein Hersteller zugeordnet, uebersprungen"
                )
                result.filaments_skipped += 1
                continue

            # Material auflösen
            material_id_fdb = fil_data.get("material_id")
            # Nested material
            mat_nested = fil_data.get("material")
            if not material_id_fdb and isinstance(mat_nested, dict):
                material_id_fdb = mat_nested.get("id")

            material_key = material_map.get(material_id_fdb, "PLA")
            # Fallback: nested material
            if material_key == "PLA" and isinstance(mat_nested, dict):
                material_key = _material_type_from_fdb(mat_nested)

            designation = (fil_data.get("designation") or "").strip()
            if not designation:
                designation = f"{material_key} (FilamentDB #{fdb_id})"

            legacy_key = (legacy_material_map or {}).get(material_id_fdb)
            if legacy_key is None and isinstance(mat_nested, dict):
                legacy_key = mat_nested.get("key")
            material_keys = _material_type_aliases(material_key, legacy_key)

            # A saved catalog identity survives material/display-name changes.
            existing_matches = []
            if fdb_id:
                linked = await self.db.execute(
                    select(Filament).where(
                        Filament.manufacturer_id == filaman_mfr_id,
                        catalog_id == str(fdb_id),
                    )
                )
                existing_matches = list(linked.scalars())

            # Duplicate-Check: exakt, dann fuzzy
            if not existing_matches:
                existing = await self.db.execute(
                    select(Filament).where(
                        (Filament.manufacturer_id == filaman_mfr_id)
                        & (func.lower(Filament.designation) == designation.lower())
                        & (func.lower(Filament.material_type).in_(material_keys))
                        & unlinked
                    )
                )
                existing_matches = list(existing.scalars())
            if len(existing_matches) > 1:
                result.warnings.append(
                    f"FilamentDB #{fdb_id}: multiple local matches; resolve duplicates before updating."
                )
                result.filaments_skipped += 1
                continue
            existing_fil = existing_matches[0] if existing_matches else None

            # Fuzzy-Fallback wenn kein exakter Match
            if not existing_fil and fdb_id not in skip_fuzzy_set:
                fuzzy_candidates_result = await self.db.execute(
                    select(Filament).where(
                        (Filament.manufacturer_id == filaman_mfr_id)
                        & (func.lower(Filament.material_type).in_(material_keys))
                        & unlinked
                    )
                )
                best_score = 0.0
                best_candidate: Filament | None = None
                # Match preview/diff priority: display name, legacy key, then local ID.
                candidates = sorted(
                    fuzzy_candidates_result.scalars(),
                    key=lambda row: (material_keys.index(row.material_type.lower()), row.id),
                )
                for candidate in candidates:
                    score = fuzzy_token_score(candidate.designation or "", designation)
                    if score > best_score:
                        best_score = score
                        best_candidate = candidate
                if best_score >= FUZZY_THRESHOLD and best_candidate is not None:
                    existing_fil = best_candidate

            # Last resort: linked by ID under another local manufacturer (lowest id,
            # same row the diff picks). Never moved, never duplicated.
            if not existing_fil and fdb_id:
                foreign = await self.db.execute(
                    select(Filament).where(catalog_id == str(fdb_id)).order_by(Filament.id).limit(1)
                )
                existing_fil = foreign.scalars().first()

            pending.append((fil_data, filaman_mfr_id, material_key, designation, existing_fil))

        protected_ids = await protected_filament_ids(self.db)
        claimed_catalog_ids: dict[int, int] = {}
        for fil_data, filaman_mfr_id, material_key, designation, existing_fil in pending:
            fdb_id = fil_data.get("id")
            if existing_fil:
                claimed_id = claimed_catalog_ids.get(existing_fil.id)
                if claimed_id is not None and claimed_id != fdb_id:
                    result.warnings.append(
                        f"FilamentDB #{fdb_id}: local filament #{existing_fil.id} already updated "
                        f"for FilamentDB #{claimed_id}; skipped conflicting match."
                    )
                    result.filaments_skipped += 1
                    continue
                if fdb_id:
                    fil_map[fdb_id] = existing_fil.id

                if existing_fil.id in protected_ids:
                    # Geschuetzt: erkannt (kein Duplikat), aber nie veraendert.
                    if fdb_id and fdb_id in update_id_set:
                        result.warnings.append(
                            f"FilamentDB #{fdb_id}: lokales Filament #{existing_fil.id} ist vor dem Abgleich "
                            "geschuetzt, nicht aktualisiert."
                        )
                    result.filaments_skipped += 1
                    continue

                # Update wenn gewuenscht
                if fdb_id and fdb_id in update_id_set:
                    await self._update_existing_filament(
                        existing_fil,
                        fil_data,
                        material_key,
                        spool_profile_map,
                        spool_detail_target,
                        color_map,
                    )
                    # custom_fields aktualisieren (filamentdb_id sicherstellen)
                    cf = dict(existing_fil.custom_fields or {})
                    cf["filamentdb_id"] = fdb_id
                    existing_fil.custom_fields = cf
                    await self.db.flush()
                    claimed_catalog_ids[existing_fil.id] = fdb_id
                    await mark_in_sync(self.db, "filament", existing_fil.id)
                    result.filaments_updated += 1
                else:
                    result.filaments_skipped += 1
                continue

            # SpoolProfile-Daten fuer Filament-Ebene
            spool_weight_g: float | None = None
            spool_diameter: float | None = None
            spool_width: float | None = None
            spool_material: str | None = None

            sp_data = _resolve_spool_profile(fil_data, spool_profile_map)
            if spool_detail_target in ("filament", "both") and sp_data:
                spool_weight_g = sp_data.get("empty_weight_g")
                spool_diameter = sp_data.get("outer_diameter_mm")
                spool_width = sp_data.get("width_mm")
                spool_material = sp_data.get("spool_material")

            # Farb-Modus
            color_mode = fil_data.get("color_mode", "single")
            multi_color_style = fil_data.get("multi_color_style")

            # Custom-Fields fuer nicht gemappte Daten
            custom: dict[str, Any] = {}
            temperature_ranges, migrated_temperature_keys = _temperature_ranges(
                fil_data
            )
            standard_fields = standard_filamentdb_fields(
                {**fil_data, 'spool_profile': sp_data}, base_url=FILAMENTDB_URL
            )
            if fdb_id:
                custom["filamentdb_id"] = fdb_id
            if fil_data.get("currency") is not None and fil_data.get("price") is not None and "price_currency" not in standard_fields:
                custom["currency"] = fil_data["currency"]
            for temp_key in (
                "temp_nozzle_min",
                "temp_nozzle_max",
                "temp_bed",
            ):
                val = fil_data.get(temp_key)
                if val is not None and temp_key not in migrated_temperature_keys:
                    custom[temp_key] = val
            if "cooling_fan_range_percent" not in standard_fields:
                for fan_key in ("fan_speed_min", "fan_speed_max"):
                    if fil_data.get(fan_key) is not None:
                        custom[fan_key] = fil_data[fan_key]

            new_fil = Filament(
                manufacturer_id=filaman_mfr_id,
                designation=designation,
                material_type=material_key,
                material_subgroup=fil_data.get("material_subtype"),
                diameter_mm=fil_data.get("diameter_mm", 1.75) or 1.75,
                manufacturer_color_name=fil_data.get("color_name"),
                raw_material_weight_g=fil_data.get("nominal_weight_g"),
                default_spool_weight_g=spool_weight_g,
                spool_outer_diameter_mm=spool_diameter,
                spool_width_mm=spool_width,
                spool_material=spool_material,
                price=fil_data.get("price"),
                shop_url=fil_data.get("shop_url"),
                density_g_cm3=fil_data.get("density_g_cm3"),
                **temperature_ranges,
                **standard_fields,
                label_field_aliases=catalog_promotion_aliases(
                    fil_data, {**temperature_ranges, **standard_fields}
                ) or None,
                color_mode=color_mode,
                multi_color_style=multi_color_style,
                custom_fields=custom if custom else None,
            )
            await apply_defaults_to_new_filament(
                self.db, new_fil, await self.db.get(Manufacturer, filaman_mfr_id)
            )
            self.db.add(new_fil)
            await self.db.flush()

            if fdb_id:
                fil_map[fdb_id] = new_fil.id

            # FilamentColor-Zuordnungen
            await self._create_filament_colors(new_fil.id, fil_data, color_map)

            result.filaments_created += 1

        return fil_map

    # ------------------------------------------------------------------ #
    #  Existierendes Filament aktualisieren
    # ------------------------------------------------------------------ #

    async def _update_existing_filament(
        self,
        existing: Filament,
        fil_data: dict[str, Any],
        material_key: str,
        spool_profile_map: dict[int, dict[str, Any]],
        spool_detail_target: Literal["filament", "manufacturer", "both"],
        color_map: dict[str, int],
    ) -> None:
        """Felder eines existierenden Filaments mit FDB-Daten aktualisieren."""
        # Standard-Felder aktualisieren
        existing.designation = (
            fil_data.get("designation") or existing.designation
        ).strip()
        previous_material = (existing.material_type or "").casefold()
        existing.material_type = material_key
        if previous_material != (material_key or "").casefold():
            removed = await clear_bambu_idx_for_filament(self.db, existing.id)
            if removed:
                logger.info(
                    "Cleared %s bambu_idx row(s) after FilamentDB updated filament %s",
                    removed,
                    existing.id,
                )
        existing.material_subgroup = (
            fil_data.get("material_subtype") or existing.material_subgroup
        )
        existing.diameter_mm = fil_data.get("diameter_mm") or existing.diameter_mm
        existing.manufacturer_color_name = (
            fil_data.get("color_name") or existing.manufacturer_color_name
        )
        existing.raw_material_weight_g = (
            fil_data.get("nominal_weight_g")
            if fil_data.get("nominal_weight_g") is not None
            else existing.raw_material_weight_g
        )
        existing.price = (
            fil_data.get("price")
            if fil_data.get("price") is not None
            else existing.price
        )
        existing.shop_url = (
            fil_data.get("shop_url")
            if fil_data.get("shop_url") is not None
            else existing.shop_url
        )
        existing.density_g_cm3 = (
            fil_data.get("density_g_cm3")
            if fil_data.get("density_g_cm3") is not None
            else existing.density_g_cm3
        )
        temperature_ranges, migrated_temperature_keys = _temperature_ranges(fil_data)
        for column, value in temperature_ranges.items():
            setattr(existing, column, value)
        sp_data = _resolve_spool_profile(fil_data, spool_profile_map)
        standard_fields = standard_filamentdb_fields({**fil_data, 'spool_profile': sp_data}, base_url=FILAMENTDB_URL)
        for column, value in standard_fields.items():
            setattr(existing, column, value)
        existing.label_field_aliases = {
            **(existing.label_field_aliases or {}),
            **catalog_promotion_aliases(
                fil_data, {**temperature_ranges, **standard_fields},
                existing.custom_fields, existing.label_field_aliases,
            ),
        } or None
        existing.color_mode = fil_data.get("color_mode", existing.color_mode)
        existing.multi_color_style = (
            fil_data.get("multi_color_style") or existing.multi_color_style
        )

        # SpoolProfile-Daten
        if spool_detail_target in ("filament", "both") and sp_data:
            existing.default_spool_weight_g = (
                sp_data.get("empty_weight_g")
                if sp_data.get("empty_weight_g") is not None
                else existing.default_spool_weight_g
            )
            existing.spool_outer_diameter_mm = (
                sp_data.get("outer_diameter_mm")
                if sp_data.get("outer_diameter_mm") is not None
                else existing.spool_outer_diameter_mm
            )
            existing.spool_width_mm = (
                sp_data.get("width_mm")
                if sp_data.get("width_mm") is not None
                else existing.spool_width_mm
            )
            existing.spool_material = (
                sp_data.get("spool_material") or existing.spool_material
            )

        # Custom-Fields aktualisieren (temp/print-settings)
        # Copy before mutation so JSON changes survive the colors helper's flush.
        custom = dict(existing.custom_fields or {})
        # Field names alone do not prove catalog ownership; retain existing user extras.
        if fil_data.get("currency") is not None and fil_data.get("price") is not None and "price_currency" not in standard_fields:
            custom.setdefault("currency", fil_data["currency"])
        for temp_key in (
            "temp_nozzle_min",
            "temp_nozzle_max",
            "temp_bed",
        ):
            val = fil_data.get(temp_key)
            if val is not None and temp_key not in migrated_temperature_keys:
                custom.setdefault(temp_key, val)
        if "cooling_fan_range_percent" not in standard_fields:
            for fan_key in ("fan_speed_min", "fan_speed_max"):
                if fil_data.get(fan_key) is not None:
                    custom.setdefault(fan_key, fil_data[fan_key])
        existing.custom_fields = custom

        # FilamentColors neu aufbauen (Helper raeumt alte Zuordnungen defensiv auf)
        await self._create_filament_colors(existing.id, fil_data, color_map)

    # ------------------------------------------------------------------ #
    #  FilamentColor-Zuordnungen erstellen
    # ------------------------------------------------------------------ #

    async def _create_filament_colors(
        self,
        filament_id: int,
        fil_data: dict[str, Any],
        color_map: dict[tuple[str, str], int],
    ) -> None:
        """Farb-Zuordnungen fuer ein Filament erstellen (je Farbe der passende Bibliothekseintrag)."""
        # Defensiv alte Zuordnungen entfernen: SQLite kann IDs wiederverwenden,
        # und aeltere Datenbanken koennen dadurch noch verwaiste Farbzeilen haben.
        await self.db.execute(
            delete(FilamentColor).where(FilamentColor.filament_id == filament_id)
        )
        await self.db.flush()

        used_positions: set[int] = set()
        next_position = 1
        # Gleiche Reihenfolge wie colors_diff, sonst bleibt bei position 0 eine Scheinaenderung.
        for entry in fdb_color_entries_ordered(fil_data):
            color_id = color_map.get(color_key(entry["hex_code"], entry["name"]))
            if not color_id:
                continue

            position = entry["position"]
            # Bei doppelter, ungueltiger oder fehlender Position: naechste freie vergeben
            if position < 1 or position in used_positions:
                while next_position in used_positions:
                    next_position += 1
                position = next_position

            used_positions.add(position)
            next_position = max(next_position, position + 1)
            override = entry["override"]
            if isinstance(override, str):
                override = override[:100]

            self.db.add(
                FilamentColor(
                    filament_id=filament_id,
                    color_id=color_id,
                    position=position,
                    display_name_override=override,
                )
            )

        await self.db.flush()

    # ------------------------------------------------------------------ #
    #  SpoolProfile auf Manufacturer-Ebene anwenden
    # ------------------------------------------------------------------ #

    async def _apply_spool_profiles_to_manufacturers(
        self,
        filaments: list[dict[str, Any]],
        manufacturer_map: dict[int, int],
        spool_profile_map: dict[int, dict[str, Any]],
        result: ImportResult,
    ) -> None:
        """SpoolProfile-Daten auf Manufacturer-Ebene uebertragen.

        Verwendet das haeufigste SpoolProfile pro Manufacturer.
        """
        # Sammle SpoolProfile-IDs pro Manufacturer (Hersteller und Profil auch aus verschachtelten Objekten)
        mfr_profiles: dict[int, list[int]] = {}
        profiles_by_id: dict[int, dict[str, Any]] = {}
        for fil in filaments:
            mfr_id_fdb = _resolve_mfr_id(fil)
            profile = _resolve_spool_profile(fil, spool_profile_map)
            sp_id = profile.get("id") if isinstance(profile, dict) else None
            if mfr_id_fdb and sp_id:
                mfr_profiles.setdefault(mfr_id_fdb, []).append(sp_id)
                profiles_by_id.setdefault(sp_id, profile)

        for fdb_mfr_id, sp_ids in mfr_profiles.items():
            filaman_mfr_id = manufacturer_map.get(fdb_mfr_id)
            if not filaman_mfr_id:
                continue

            # Haeufigstes SpoolProfile
            most_common_sp_id = Counter(sp_ids).most_common(1)[0][0]
            sp_data = profiles_by_id.get(most_common_sp_id)
            if not sp_data:
                continue

            # Manufacturer updaten
            mfr_result = await self.db.execute(
                select(Manufacturer).where(Manufacturer.id == filaman_mfr_id)
            )
            mfr = mfr_result.scalar_one_or_none()
            if not mfr or mfr.fdb_protected:
                continue

            # Nur ueberschreiben wenn noch nicht gesetzt
            if mfr.empty_spool_weight_g is None and sp_data.get("empty_weight_g"):
                mfr.empty_spool_weight_g = sp_data["empty_weight_g"]
            if mfr.spool_outer_diameter_mm is None and sp_data.get("outer_diameter_mm"):
                mfr.spool_outer_diameter_mm = sp_data["outer_diameter_mm"]
            if mfr.spool_width_mm is None and sp_data.get("width_mm"):
                mfr.spool_width_mm = sp_data["width_mm"]
            if mfr.spool_material is None and sp_data.get("spool_material"):
                mfr.spool_material = sp_data["spool_material"]

    # ------------------------------------------------------------------ #
    #  Logos herunterladen
    # ------------------------------------------------------------------ #

    async def _download_manufacturer_logos(
        self,
        manufacturers: list[dict[str, Any]],
        manufacturer_map: dict[int, int],
        result: ImportResult,
    ) -> None:
        """Hersteller-Logos von der FilamentDB herunterladen."""
        LOGO_DIR.mkdir(parents=True, exist_ok=True)
        protected_mfrs = await protected_manufacturer_ids(self.db)

        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=fdb_headers()) as client:
            for mfr_data in manufacturers:
                if not isinstance(mfr_data, dict):
                    continue

                fdb_id = mfr_data.get("id")
                slug = mfr_data.get("slug")
                has_logo = mfr_data.get("has_web_logo", False)
                has_label_logo = mfr_data.get("has_label_logo", False)

                if (not has_logo and not has_label_logo) or not slug:
                    continue

                filaman_mfr_id = manufacturer_map.get(fdb_id)
                if not filaman_mfr_id or filaman_mfr_id in protected_mfrs:
                    continue

                # Download web logo
                if has_logo:
                    logo_filename = f"{filaman_mfr_id}.png"
                    logo_path = LOGO_DIR / logo_filename

                    if not logo_path.exists():
                        logo_url = f"{FILAMENTDB_URL}/uploads/logos/web/{slug}.png"
                        try:
                            resp = await client.get(logo_url)
                            if resp.status_code == 200:
                                err = self._check_logo_bytes(resp.content)
                                if err is not None:
                                    result.logos_failed += 1
                                    result.warnings.append(
                                        f"Logo fuer '{mfr_data.get('name', '?')}' nicht geschrieben: {err}"
                                    )
                                else:
                                    mfr = (
                                        await self.db.execute(
                                            select(Manufacturer).where(Manufacturer.id == filaman_mfr_id)
                                        )
                                    ).scalar_one_or_none()
                                    if mfr:
                                        self._write_logo(mfr, "logo", resp.content)
                                        self._set_logo_ts(mfr, "logo", mfr_data.get("web_logo_updated_at"))
                                    result.logos_downloaded += 1
                            else:
                                result.logos_failed += 1
                                result.warnings.append(
                                    f"Logo fuer '{mfr_data.get('name', '?')}' nicht verfuegbar "
                                    f"(HTTP {resp.status_code})"
                                )
                        except httpx.RequestError as e:
                            result.logos_failed += 1
                            result.warnings.append(
                                f"Logo-Download fuer '{mfr_data.get('name', '?')}' "
                                f"fehlgeschlagen: {e}"
                            )

                # Download label logo (grayscale, for label printing)
                if has_label_logo:
                    label_filename = f"{filaman_mfr_id}_label.png"
                    label_path = LOGO_DIR / label_filename

                    if not label_path.exists():
                        label_url = f"{FILAMENTDB_URL}/uploads/logos/label/{slug}.png"
                        try:
                            resp = await client.get(label_url)
                            if resp.status_code == 200:
                                err = self._check_logo_bytes(resp.content)
                                if err is not None:
                                    result.warnings.append(
                                        f"Label-Logo fuer '{mfr_data.get('name', '?')}' nicht geschrieben: {err}"
                                    )
                                else:
                                    mfr = (
                                        await self.db.execute(
                                            select(Manufacturer).where(Manufacturer.id == filaman_mfr_id)
                                        )
                                    ).scalar_one_or_none()
                                    if mfr:
                                        self._write_logo(mfr, "label_logo", resp.content)
                                        self._set_logo_ts(
                                            mfr, "label_logo", mfr_data.get("label_logo_updated_at")
                                        )
                                    result.logos_downloaded += 1
                            else:
                                result.warnings.append(
                                    f"Label-Logo fuer '{mfr_data.get('name', '?')}' nicht verfuegbar "
                                    f"(HTTP {resp.status_code})"
                                )
                        except httpx.RequestError as e:
                            result.warnings.append(
                                f"Label-Logo-Download fuer '{mfr_data.get('name', '?')}' "
                                f"fehlgeschlagen: {e}"
                            )


# ---------------------------------------------------------------------- #
#  Leichter Verknuepfungs-Check fuer die Listen (nur lesend)
# ---------------------------------------------------------------------- #

LINK_CHECK_TTL_SECONDS = 3600
LINK_CHECK_ERROR_TTL_SECONDS = 300
LINK_CHECK_FETCH_TIMEOUT = HTTP_TIMEOUT  # grosse Kataloge brauchen auf kleinen Geraeten laenger; Wartende blockieren nicht
_link_check_cache: dict[str, Any] = {}
# Letzter bekannter Stand (auch abgelaufen): wartende Aufrufer bekommen ihn sofort,
# statt hinter dem laufenden Abruf zu stehen.
_link_check_stale: dict[str, Any] = {}


def reset_link_check_cache() -> None:
    _link_check_cache.clear()
    _link_check_stale.clear()


def _color_names_by_hex(data: dict[str, Any]) -> dict[str, list[tuple[str, int]]]:
    """Echte Farbnamen aktiver DB-Filamente je Hex-Schluessel, haeufigste zuerst (max. 5)."""
    per_hex: dict[str, dict[str, Counter]] = {}
    for fil in data.get("filaments", []):
        if not isinstance(fil, dict) or not _is_active(fil):
            continue
        seen: set[tuple[str, str]] = set()
        for entry in fdb_color_entries(fil):
            name = entry["name"]
            if not name:
                continue
            hk = hex_key(entry["hex_code"])
            ident = (hk, name.casefold())
            if ident in seen:
                continue
            seen.add(ident)
            per_hex.setdefault(hk, {}).setdefault(name.casefold(), Counter())[name] += 1
    out: dict[str, list[tuple[str, int]]] = {}
    for hk, groups in per_hex.items():
        rows: list[tuple[str, int]] = []
        for spellings in groups.values():
            best = min(spellings, key=lambda n: (-spellings[n], n))
            rows.append((best, sum(spellings.values())))
        rows.sort(key=lambda r: (-r[1], r[0].casefold(), r[0]))
        out[hk] = rows[:5]
    return out


def _light_side(data: dict[str, Any]) -> dict[str, Any]:
    """Nur IDs, Aktiv-Flags, Namen und Redirects der DB-Seite behalten (nicht den Snapshot)."""
    return {
        "fils": {f["id"]: _is_active(f) for f in data.get("filaments", []) if f.get("id")},
        "mfrs": {m["id"]: _is_active(m) for m in data.get("manufacturers", []) if m.get("id")},
        "names": {m["id"]: (m.get("name") or "").strip() for m in data.get("manufacturers", []) if m.get("id")},
        "redirects": parse_manufacturer_redirects(data),
        "has_fils": bool(data.get("filaments")),
        "has_mfrs": bool(data.get("manufacturers")),
        "color_names": _color_names_by_hex(data),
    }


def remember_link_check_side(data: dict[str, Any]) -> None:
    """Nach einem frischen Sync (z. B. diff-linked) den leichten Cache auffrischen."""
    _link_check_cache.clear()
    _link_check_cache["side"] = _light_side(data)
    _link_check_cache["expires"] = time.monotonic() + LINK_CHECK_TTL_SECONDS
    _link_check_stale["side"] = _link_check_cache["side"]


async def _link_check_side(db: AsyncSession) -> dict[str, Any] | None:
    now = time.monotonic()
    if _link_check_cache.get("error_until", 0) > now:
        return None
    if _link_check_cache.get("side") is not None and _link_check_cache.get("expires", 0) > now:
        return _link_check_cache["side"]
    lock = _loop_lock("fdb_link_check")
    if lock.locked():
        # Ein anderer Aufrufer laedt gerade: nicht warten, alten Stand bzw. "nicht verfuegbar".
        return _link_check_stale.get("side")
    async with lock:
        now = time.monotonic()
        if _link_check_cache.get("error_until", 0) > now:
            return None
        if _link_check_cache.get("side") is not None and _link_check_cache.get("expires", 0) > now:
            return _link_check_cache["side"]
        try:
            snapshot = await asyncio.wait_for(
                FilamentDBImportService(db)._fetch_sync_data(), timeout=LINK_CHECK_FETCH_TIMEOUT
            )
        except Exception:  # noqa: BLE001 - nie fuer Fehler "missing" melden
            logger.warning("FilamentDB link check: sync failed", exc_info=True)
            _link_check_cache.clear()
            _link_check_cache["error_until"] = time.monotonic() + LINK_CHECK_ERROR_TTL_SECONDS
            return None
        remember_link_check_side(snapshot.data)
        return _link_check_cache["side"]


async def link_issues_overview(db: AsyncSession) -> dict[str, Any]:
    """Tote Verknuepfungen fuer die Listen. ``available`` false: DB nicht erreichbar/leer."""
    empty: dict[str, Any] = {"available": False, "manufacturers": [], "filaments": []}
    mfrs = list(
        (
            await db.execute(
                select(Manufacturer)
                .options(load_only(Manufacturer.id, Manufacturer.name, Manufacturer.custom_fields))
                .order_by(Manufacturer.id)
            )
        ).scalars().all()
    )
    has_mfr_links = any(_fdb_id_of(m) is not None for m in mfrs)
    fil_cfs = (
        await db.execute(select(Filament.custom_fields).where(Filament.custom_fields.isnot(None)))
    ).scalars().all()
    has_fil_links = any(isinstance(cf, dict) and cf.get("filamentdb_id") not in (None, "") for cf in fil_cfs)
    if not has_mfr_links and not has_fil_links:
        return {"available": True, "manufacturers": [], "filaments": []}
    side = await _link_check_side(db)
    if side is None or not (side["has_fils"] or side["has_mfrs"]):
        return empty
    resolved = await apply_manufacturer_redirects(db, side["redirects"], mfrs, write=False)
    conflicted = {c["local_id"]: c for c in resolved["conflicts"]}
    resolvable = {r["local_id"]: r["to_id"] for r in resolved["relinked"]}
    # Hersteller mit aufloesbarem Redirect gelten nicht als Problem.
    checked = [m for m in mfrs if m.id not in resolvable]
    issues = await collect_link_issues(
        db,
        checked,
        fil_active=side["fils"],
        mfr_active=side["mfrs"],
        mfr_names=side["names"],
        conflicted=conflicted,
        check_fils=side["has_fils"],
        check_mfrs=side["has_mfrs"],
    )
    return {
        "available": True,
        "manufacturers": [
            {"local_id": i["local_id"], "fdb_id": i["fdb_id"], "reason": i["reason"]}
            for i in issues
            if i["entity"] == "manufacturer"
        ],
        "filaments": [
            {"local_id": i["local_id"], "fdb_id": i["fdb_id"], "reason": i["reason"]}
            for i in issues
            if i["entity"] == "filament"
        ],
    }


async def color_names_overview(db: AsyncSession, unnamed: list[tuple[int, str]]) -> dict[str, Any]:
    """FilaMan-DB-Namensvorschlaege fuer unbenannte lokale Farben ``(id, hex)``."""
    if not unnamed:
        return {"available": True, "items": []}
    side = await _link_check_side(db)
    if side is None or not side["has_fils"]:
        return {"available": False, "items": []}
    names = side.get("color_names", {})
    items = []
    for color_id, hex_code in unnamed:
        rows = names.get(hex_key(hex_code))
        if rows:
            items.append(
                {"color_id": color_id, "names": [{"name": n, "count": c} for n, c in rows]}
            )
    return {"available": True, "items": items}
