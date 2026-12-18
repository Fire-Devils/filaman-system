"""Proxy endpoints for the FilaMan FilamentDB community database.

Provides search/lookup endpoints that proxy requests to db.filaman.app,
and a prepare-filament endpoint that auto-creates missing manufacturers
and colors locally before returning pre-filled data for the create form.
"""

import asyncio
import logging
import re
import time
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Path, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import DBSession, PrincipalDep, RequirePermission, ensure_any_permission
from app.core.config import settings
from app.core.fdb_http import fdb_headers
from app.models import Color, Manufacturer
from app.models.plugin import InstalledPlugin
from app.services.color_cleanup import is_unnamed_color_name
from app.services.fdb_color_library import ColorLibrary, fdb_color_entries
from app.services.extra_field_validation import normalize_numeric_range
from app.services.filamentdb_import_service import (
    _fdb_id_of,
    apply_manufacturer_redirects,
    FilamentDBImportService,
    find_local_manufacturer,
    color_names_overview,
    link_issues_overview,
)
from app.services.filamentdb_field_mapping import standard_filamentdb_fields
from app.utils.search import (
    FUZZY_MATCH_THRESHOLD,
    fuzzy_token_score,
    search_probe_terms,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/filamentdb", tags=["FilamentDB Proxy"])

_TIMEOUT = 15.0  # seconds
_SLUG_PATTERN = r"^[a-zA-Z0-9_-]{1,255}$"
_SLUG_RE = re.compile(_SLUG_PATTERN)
_BASE_URL = property(lambda _: settings.filamentdb_url.rstrip("/"))
_FUZZY_FALLBACK_TIMEOUT = 8.0
_FUZZY_PROBE_PAGE_SIZE = 50
_LOOKUP_TEXT_MAX_DEPTH = 4
_LOOKUP_TEXT_MAX_VALUES = 32
_FILAMENT_LOOKUP_TEXT_KEYS = {
    "color_name",
    "designation",
    "material_key",
    "material_name",
    "material_subtype",
}
_SPOOL_PROFILE_LOOKUP_TEXT_KEYS = {
    "manufacturer_name",
    "name",
    "spool_material",
}


@router.get("/status")
async def filamentdb_status(db: DBSession, _principal: PrincipalDep):
    """Check if the FilamentDB plugin is active."""
    result = await db.execute(
        select(InstalledPlugin).where(
            InstalledPlugin.plugin_key == "filamentdb_import",
        )
    )
    plugin = result.scalar_one_or_none()
    return {"active": plugin is not None and plugin.is_active}


@router.get("/link-issues")
async def list_link_issues(db: DBSession, _principal: PrincipalDep):
    """Tote, inaktive oder konfliktbehaftete FilamentDB-Verknuepfungen (rein lesend).

    Lesen == authentifiziert. Ohne aktives Plugin oder bei nicht erreichbarer DB:
    ``available`` false mit leeren Listen (nie faelschlich "missing").
    """
    empty = {"available": False, "manufacturers": [], "filaments": []}
    plugin = (
        await db.execute(select(InstalledPlugin).where(InstalledPlugin.plugin_key == "filamentdb_import"))
    ).scalar_one_or_none()
    if plugin is None or not plugin.is_active:
        return empty
    try:
        return await link_issues_overview(db)
    except Exception:  # noqa: BLE001
        logger.warning("FilamentDB link-issues failed", exc_info=True)
        return empty


@router.get("/color-names")
async def list_color_names(db: DBSession, _principal: PrincipalDep):
    """Farbnamen-Vorschlaege der FilaMan-DB fuer unbenannte lokale Farben (rein lesend)."""
    empty = {"available": False, "items": []}
    plugin = (
        await db.execute(select(InstalledPlugin).where(InstalledPlugin.plugin_key == "filamentdb_import"))
    ).scalar_one_or_none()
    if plugin is None or not plugin.is_active:
        return empty
    try:
        rows = (await db.execute(select(Color.id, Color.name, Color.hex_code).order_by(Color.id))).all()
        unnamed = [(r.id, r.hex_code) for r in rows if is_unnamed_color_name(r.name)]
        return await color_names_overview(db, unnamed)
    except Exception:  # noqa: BLE001
        logger.warning("FilamentDB color-names failed", exc_info=True)
        return empty


_PRINTER_MODELS_TTL = 3600.0  # 1 Stunde
_printer_models_cache: dict[str, Any] = {"at": 0.0, "url": None, "items": None}


def clear_printer_models_cache() -> None:
    _printer_models_cache.update(at=0.0, url=None, items=None)


@router.get("/printer-models")
async def list_printer_models(db: DBSession, _principal: PrincipalDep):
    """Druckermodelle der FilaMan-DB (1 h im Speicher gecacht).

    Ist das Plugin ``filamentdb_import`` aus oder die FilaMan-DB nicht
    erreichbar, kommt ``{"available": false, "items": []}`` statt eines Fehlers.
    """
    plugin = (
        await db.execute(
            select(InstalledPlugin).where(
                InstalledPlugin.plugin_key == "filamentdb_import",
            )
        )
    ).scalar_one_or_none()
    if plugin is None or not plugin.is_active:
        return {"available": False, "items": []}

    base = settings.filamentdb_url.rstrip("/")
    cache = _printer_models_cache
    now = time.monotonic()
    if (
        cache["items"] is not None
        and cache["url"] == base
        and now - cache["at"] < _PRINTER_MODELS_TTL
    ):
        return {"available": True, "items": cache["items"]}

    try:
        raw_items = await _proxy_get_all_items("/printer-models")
    except HTTPException:
        # Stale-Cache ist besser als nichts, wenn die DB kurz weg ist.
        if cache["items"] is not None and cache["url"] == base:
            return {"available": True, "items": cache["items"]}
        return {"available": False, "items": []}

    items = [
        {
            "id": item.get("id"),
            "manufacturer": item.get("manufacturer"),
            "model": item.get("model"),
            "default_nozzle_mm": item.get("default_nozzle_mm"),
        }
        for item in raw_items
        if isinstance(item.get("id"), int)
    ]
    cache.update(at=now, url=base, items=items)
    return {"available": True, "items": items}


_BUILD_PLATES_TTL = 3600.0  # 1 Stunde
_build_plates_cache: dict[str, Any] = {"at": 0.0, "url": None, "items": None}


def clear_build_plates_cache() -> None:
    _build_plates_cache.update(at=0.0, url=None, items=None)


@router.get("/build-plates")
async def list_build_plates(db: DBSession, _principal: PrincipalDep):
    """Druckplatten der FilaMan-DB (1 h im Speicher gecacht, Stale-Fallback).

    Ohne aktives Plugin oder bei nicht erreichbarer DB (und ohne Cache) kommt
    ``{"available": false, "items": []}`` statt eines Fehlers.
    """
    plugin = (
        await db.execute(
            select(InstalledPlugin).where(
                InstalledPlugin.plugin_key == "filamentdb_import",
            )
        )
    ).scalar_one_or_none()
    if plugin is None or not plugin.is_active:
        return {"available": False, "items": []}

    base = settings.filamentdb_url.rstrip("/")
    cache = _build_plates_cache
    now = time.monotonic()
    if (
        cache["items"] is not None
        and cache["url"] == base
        and now - cache["at"] < _BUILD_PLATES_TTL
    ):
        return {"available": True, "items": cache["items"]}

    try:
        raw_items = await _proxy_get_all_items("/build-plates")
    except HTTPException:
        if cache["items"] is not None and cache["url"] == base:
            return {"available": True, "items": cache["items"]}
        return {"available": False, "items": []}

    items = [
        {"id": item.get("id"), "name": item.get("name")}
        for item in raw_items
        if isinstance(item.get("id"), int)
        and isinstance(item.get("name"), str)
        and item["name"].strip()
    ]
    cache.update(at=now, url=base, items=items)
    return {"available": True, "items": items}


def _api_url(path: str) -> str:
    return f"{settings.filamentdb_url.rstrip('/')}/api/v1{path}"


async def _proxy_get(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> Any:
    """Forward a GET request to the FilamentDB API."""
    url = _api_url(path)

    async def fetch(active_client: httpx.AsyncClient) -> Any:
        resp = await active_client.get(url, params=params, headers=fdb_headers())
        resp.raise_for_status()
        return resp.json()

    try:
        if client is not None:
            return await fetch(client)
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            return await fetch(client)
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={
                "code": "filamentdb_timeout",
                "message": "FilamentDB is not responding",
            },
        )
    except httpx.HTTPStatusError as exc:
        upstream = exc.response.status_code
        # Ein 401 der FilamentDB darf nicht als 401 beim Browser landen (das Frontend loggt dann aus).
        status_code = status.HTTP_502_BAD_GATEWAY if upstream == 401 else upstream
        raise HTTPException(
            status_code=status_code,
            detail={
                "code": "filamentdb_error",
                "message": f"FilamentDB returned {upstream}",
            },
        )
    except httpx.HTTPError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "filamentdb_unreachable",
                "message": "Cannot reach FilamentDB",
            },
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "filamentdb_error",
                "message": "FilamentDB returned invalid JSON",
            },
        )


FDB_MAX_PAGE_SIZE = 200  # die FilaMan-DB lehnt page_size > 200 ab
_FDB_MAX_PAGES = 50


async def _proxy_get_all_items(path: str) -> list[dict[str, Any]]:
    """Alle Seiten einer paginierten FilaMan-DB-Liste einsammeln."""
    collected: list[dict[str, Any]] = []
    for page in range(1, _FDB_MAX_PAGES + 1):
        data = await _proxy_get(path, {"page": page, "page_size": FDB_MAX_PAGE_SIZE})
        items = _response_items(data)
        collected.extend(items)
        total = data.get("total") if isinstance(data, dict) else None
        if len(items) < FDB_MAX_PAGE_SIZE or (
            isinstance(total, int) and len(collected) >= total
        ):
            break
    return collected


def _response_items(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    items = data.get("items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _item_key(
    item: dict[str, Any],
    fallback_index: int,
    text_keys: set[str],
) -> tuple[str, Any]:
    item_id = item.get("id")
    if item_id is not None:
        return ("id", item_id)
    return ("text", _lookup_text(item, text_keys) or fallback_index)


def _lookup_text(item: dict[str, Any], text_keys: set[str]) -> str:
    values: list[str] = []

    def collect(value: Any, key: str | None = None, depth: int = 0) -> None:
        if depth > _LOOKUP_TEXT_MAX_DEPTH or len(values) >= _LOOKUP_TEXT_MAX_VALUES:
            return
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                collect(child_value, child_key, depth + 1)
        elif isinstance(value, list):
            for child_value in value:
                collect(child_value, key, depth + 1)
        elif isinstance(value, str) and key in text_keys:
            values.append(value)

    collect(item)
    return " ".join(values)


async def _search_with_fuzzy_fallback(
    path: str,
    params: dict[str, Any],
    *,
    search: str | None,
    page: int,
    page_size: int,
    text_keys: set[str],
) -> Any:
    direct_data = await _proxy_get(path, params)
    if not search or _response_items(direct_data):
        return direct_data

    probe_terms = search_probe_terms(search)
    if not probe_terms:
        return direct_data

    base_params = {
        key: value
        for key, value in params.items()
        if key not in {"search", "page", "page_size"}
    }
    probe_page_size = min(max(page_size, _FUZZY_PROBE_PAGE_SIZE), 100)
    candidates: dict[tuple[str, Any], dict[str, Any]] = {}

    probe_params_list = [
        {
            **base_params,
            "search": term,
            "page": 1,
            "page_size": probe_page_size,
        }
        for term in probe_terms
    ]

    async def fetch_probe(
        client: httpx.AsyncClient,
        probe_params: dict[str, Any],
    ) -> Any | None:
        try:
            return await _proxy_get(path, probe_params, client=client)
        except HTTPException:
            return None

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            probe_data_list = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        fetch_probe(client, probe_params)
                        for probe_params in probe_params_list
                    )
                ),
                timeout=_FUZZY_FALLBACK_TIMEOUT,
            )
    except TimeoutError:
        return direct_data

    for probe_data in probe_data_list:
        for index, item in enumerate(_response_items(probe_data)):
            candidates.setdefault(_item_key(item, index, text_keys), item)

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for item in candidates.values():
        text = _lookup_text(item, text_keys)
        score = fuzzy_token_score(search, text)
        if score >= FUZZY_MATCH_THRESHOLD:
            label = item.get("designation") or item.get("name") or ""
            scored.append((score, str(label).lower(), item))

    scored.sort(key=lambda entry: (-entry[0], entry[1]))

    start = (page - 1) * page_size
    paged_items = [item for _, _, item in scored[start : start + page_size]]
    if not paged_items:
        return direct_data

    response = dict(direct_data) if isinstance(direct_data, dict) else {}
    response.update(
        {
            "items": paged_items,
            "total": len(scored),
            "page": page,
            "page_size": page_size,
        }
    )
    return response


# ── Search endpoints ───────────────────────────────────────────────


@router.get("/manufacturers")
async def search_manufacturers(
    _principal: PrincipalDep,
    search: str | None = Query(None, min_length=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Search manufacturers in the FilamentDB community database."""
    params: dict[str, Any] = {"page": page, "page_size": page_size}
    if search:
        params["search"] = search
    return await _proxy_get("/manufacturers", params)


async def fetch_fdb_manufacturer(manufacturer_id: int) -> dict[str, Any] | None:
    """Read one FilamentDB manufacturer; None if it does not exist there.

    Other errors (timeout, unreachable, 5xx) propagate unchanged, like in the proxy routes.
    """
    try:
        data = await _proxy_get(f"/manufacturers/{manufacturer_id}")
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            return None
        raise
    return data if isinstance(data, dict) else None


@router.get("/manufacturers/{manufacturer_id}")
async def get_manufacturer(manufacturer_id: int, _principal: PrincipalDep):
    """Read one catalog record without fetching the catalog sync snapshot."""
    return await _proxy_get(f"/manufacturers/{manufacturer_id}")


@router.get("/manufacturer-logos/{slug}/{kind}")
async def manufacturer_logo(
    _principal: PrincipalDep,
    slug: str = Path(pattern=_SLUG_PATTERN),
    kind: str = Path(pattern=r"^(web|label)$"),
):
    url = f"{settings.filamentdb_url.rstrip('/')}/uploads/logos/{kind}/{slug}.png"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=fdb_headers()) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(status_code=404, detail="Logo not found")
    return Response(response.content, media_type="image/png", headers={
        "Cache-Control": "private, max-age=86400",
        "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
    })


@router.get("/filaments/{filament_id}")
async def get_filament(filament_id: int, _principal: PrincipalDep):
    """Read one catalog filament (Detailzeile im Massenabgleich)."""
    return await _proxy_get(f"/filaments/{filament_id}")


@router.get("/filaments")
async def search_filaments(
    _principal: PrincipalDep,
    search: str | None = Query(None, min_length=1),
    manufacturer_id: int | None = Query(None),
    manufacturer_name: str | None = Query(
        None,
        min_length=2,
        description="Resolve manufacturer name to FilamentDB ID, then filter filaments.",
    ),
    material_key: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Search filaments in the FilamentDB community database.

    When *manufacturer_name* is provided (and manufacturer_id is not),
    we first search the FilamentDB manufacturers by name, pick the best
    match, and use its ID to filter filaments.
    """
    # Resolve manufacturer_name → manufacturer_id in FilamentDB
    if manufacturer_name and manufacturer_id is None:
        mfr_data = await _proxy_get(
            "/manufacturers",
            {"search": manufacturer_name, "page_size": 5},
        )
        mfr_items = mfr_data.get("items", [])
        # Prefer exact match (case-insensitive), fall back to first result
        resolved_id = None
        for m in mfr_items:
            if m.get("name", "").lower() == manufacturer_name.lower():
                resolved_id = m["id"]
                break
        if resolved_id is None and mfr_items:
            resolved_id = mfr_items[0]["id"]
        if resolved_id is None:
            # No manufacturer found → return empty result
            return {"items": [], "total": 0, "page": page, "page_size": page_size}
        manufacturer_id = resolved_id

    params: dict[str, Any] = {"page": page, "page_size": page_size}
    if search:
        params["search"] = search
    if manufacturer_id is not None:
        params["manufacturer_id"] = manufacturer_id
    if material_key:
        params["material_key"] = material_key
    return await _search_with_fuzzy_fallback(
        "/filaments",
        params,
        search=search,
        page=page,
        page_size=page_size,
        text_keys=_FILAMENT_LOOKUP_TEXT_KEYS,
    )


@router.get("/spool-profiles")
async def search_spool_profiles(
    _principal: PrincipalDep,
    search: str | None = Query(None, min_length=1),
    manufacturer_id: int | None = Query(None, ge=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Search spool profiles in the FilamentDB community database."""
    params: dict[str, Any] = {"page": page, "page_size": page_size}
    if manufacturer_id is not None:
        params["manufacturer_id"] = manufacturer_id
    if search:
        params["search"] = search
    return await _search_with_fuzzy_fallback(
        "/spool-profiles",
        params,
        search=search,
        page=page,
        page_size=page_size,
        text_keys=_SPOOL_PROFILE_LOOKUP_TEXT_KEYS,
    )


@router.get("/spool-profile-image")
async def proxy_spool_profile_image(
    _principal: PrincipalDep,
    image_file: str = Query(..., min_length=1, max_length=500),
):
    """Proxy a spool profile image from the FilamentDB server.

    Returns the image bytes with appropriate content-type and cache headers.
    """
    # Sanitise: only allow simple filenames (no path traversal)
    if "/" in image_file or "\\" in image_file or ".." in image_file:
        raise HTTPException(status_code=400, detail="Invalid image_file")

    image_url = (
        f"{settings.filamentdb_url.rstrip('/')}/uploads/spool-profiles/{image_file}"
    )
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=fdb_headers()) as client:
            resp = await client.get(image_url)
            resp.raise_for_status()
    except (httpx.HTTPStatusError, httpx.HTTPError):
        raise HTTPException(status_code=404, detail="Image not found")

    content_type = resp.headers.get("content-type", "image/png")
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={
            "Cache-Control": "public, max-age=86400",
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ── Prepare endpoint (creates missing entities locally) ─────────────


class PrepareFilamentRequest(BaseModel):
    """Data from a FilamentDB filament record to prepare locally."""

    # Manufacturer info
    manufacturer_name: str
    manufacturer_fdb_id: int | None = Field(default=None, gt=0)
    manufacturer_website: str | None = None
    manufacturer_slug: str | None = None
    manufacturer_has_web_logo: bool = False
    manufacturer_has_label_logo: bool = False

    # Filament info (for form pre-fill only, not persisted here)
    designation: str
    material_key: str | None = None
    material_name: str | None = None
    material_subtype: str | None = None
    manufacturer_color_name: str | None = None
    diameter_mm: float = 1.75
    density_g_cm3: float | None = None
    temp_nozzle_min: float | None = None
    temp_nozzle_max: float | None = None
    temp_bed: float | None = None
    nominal_weight_g: int | None = None
    price: float | None = None
    currency: str | None = None
    shop_url: str | None = None
    sku: str | None = None
    datasheet_url: str | None = None
    image_url: str | None = None
    image_file: str | None = None
    discontinued: bool | None = None
    dry_temp: float | None = None
    dry_time_hours: float | None = None
    softening_temp: float | None = None
    fan_speed_min: float | None = None
    fan_speed_max: float | None = None
    chamber_temp: float | None = None
    max_volumetric_speed: float | None = None
    flow_ratio: float | None = None
    k_value: float | None = None
    ams_compatible: str | list[str] | None = None
    build_plates: str | list[str] | None = None
    color_mode: str = "single"
    multi_color_style: str | None = None

    # Colors from FilamentDB
    colors: list[dict[str, Any]] = []
    # e.g. [{"hex_code": "#FF0000", "color_name": "Red", "position": 1}]

    # Spool profile info (for spool defaults)
    spool_profile_image_file: str | None = None
    spool_profile_id: int | None = Field(None, gt=0, strict=True)
    spool_profile_empty_weight_g: float | None = None
    spool_profile_outer_diameter_mm: float | None = None
    spool_profile_width_mm: float | None = None
    spool_profile_material: str | None = None


async def _manufacturer_via_merged_ids(db: DBSession, principal: Any, fdb_id: int) -> Manufacturer | None:
    """Local manufacturer still linked to an ID that was merged into ``fdb_id``.

    Rewrites the stored ID only if the principal may update manufacturers.
    Every error of this lookup is swallowed: prepare must not fail because of it.
    """
    try:
        fdb_mfr = await fetch_fdb_manufacturer(fdb_id)
        merged = {int(i) for i in ((fdb_mfr or {}).get("merged_ids") or [])}
        if not merged:
            return None
        manufacturers = list((await db.execute(select(Manufacturer).order_by(Manufacturer.id))).scalars().all())
        found = next((m for m in manufacturers if _fdb_id_of(m) in merged), None)
        if found is None:
            return None
        try:
            await ensure_any_permission(db, principal, "manufacturers:update")
            may_update = True
        except HTTPException:
            may_update = False
        if may_update:
            await apply_manufacturer_redirects(db, dict.fromkeys(merged, fdb_id), manufacturers)
        return found
    except Exception as exc:  # noqa: BLE001 - optional lookup, never fails prepare
        logger.warning("Merged-manufacturer lookup for FilamentDB #%s failed: %s", fdb_id, exc)
        return None


class PrepareFilamentResponse(BaseModel):
    """Result of prepare-filament: local IDs + pre-filled form data."""

    manufacturer_id: int
    manufacturer_created: bool
    color_ids: list[int]
    colors_created: int
    prefilled: dict[str, Any]


@router.post("/prepare-filament", response_model=PrepareFilamentResponse)
async def prepare_filament(
    data: PrepareFilamentRequest,
    db: DBSession,
    principal=RequirePermission("filaments:create"),
):
    """Prepare a filament import from FilamentDB.

    1. Find or create the manufacturer locally (name match, case-insensitive).
    2. Find or create each color locally (hex_code match).
    3. Return local IDs + pre-filled form data.
    """
    temperature_ranges: dict[str, Any] = {}
    if data.temp_nozzle_min is not None or data.temp_nozzle_max is not None:
        try:
            temperature_ranges["extruder_temp_range_c"] = normalize_numeric_range(
                {"min": data.temp_nozzle_min, "max": data.temp_nozzle_max}
            )
        except ValueError:
            pass
    if data.temp_bed is not None:
        try:
            temperature_ranges["bed_temp_range_c"] = normalize_numeric_range(
                data.temp_bed
            )
        except ValueError:
            pass

    # ── 1. Manufacturer ─────────────────────────────────────────────
    manufacturer_created = False
    # Nur suchen: dieser Endpunkt braucht kein manufacturers:update, darf
    # bestehende Hersteller also nicht veraendern. Die ID wird beim Abgleich
    # bzw. Import (Admin) nachgetragen.
    manufacturer = await find_local_manufacturer(
        db, data.manufacturer_fdb_id, data.manufacturer_name, stamp=False
    )

    if manufacturer is None and data.manufacturer_fdb_id:
        manufacturer = await _manufacturer_via_merged_ids(db, principal, data.manufacturer_fdb_id)

    if manufacturer is None:
        # Same name (case-insensitive) but another FilamentDB ID: reuse it, keep its
        # link; an INSERT would hit the unique-name constraint.
        manufacturer = (
            await db.execute(
                select(Manufacturer)
                .where(func.lower(Manufacturer.name) == (data.manufacturer_name or "").lower())
                .order_by(Manufacturer.id)
            )
        ).scalars().first()
        if manufacturer is not None:
            logger.warning(
                "Manufacturer '%s' exists locally (id=%s) with another FilamentDB id; reusing it, link unchanged",
                manufacturer.name,
                manufacturer.id,
            )

    if manufacturer is None:
        manufacturer = Manufacturer(
            name=data.manufacturer_name,
            custom_fields=(
                {"filamentdb_id": data.manufacturer_fdb_id} if data.manufacturer_fdb_id else None
            ),
            url=data.manufacturer_website,
            empty_spool_weight_g=data.spool_profile_empty_weight_g,
            spool_outer_diameter_mm=data.spool_profile_outer_diameter_mm,
            spool_width_mm=data.spool_profile_width_mm,
            spool_material=data.spool_profile_material,
        )
        db.add(manufacturer)
        await db.flush()
        manufacturer_created = True
        logger.info(
            "Auto-created manufacturer '%s' (id=%s)", manufacturer.name, manufacturer.id
        )

        # Download brand logo from FilamentDB (non-blocking: log errors, don't fail)
        slug = data.manufacturer_slug
        if data.manufacturer_has_web_logo and slug:
            if not _SLUG_RE.fullmatch(slug):
                logger.warning(
                    "Skipping logo download for manufacturer '%s': invalid slug %r",
                    manufacturer.name,
                    slug[:80],
                )
            else:
                base_url = settings.filamentdb_url.rstrip("/")
                importer = FilamentDBImportService(db)
                kinds = [("logo", "web")]
                if data.manufacturer_has_label_logo:
                    kinds.append(("label_logo", "label"))
                for kind, folder in kinds:
                    try:
                        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=fdb_headers()) as client:
                            resp = await client.get(f"{base_url}/uploads/logos/{folder}/{slug}.png")
                            resp.raise_for_status()
                        problem = importer._check_logo_bytes(resp.content)
                        if problem:
                            logger.warning(
                                "Discarded %s for manufacturer '%s' (slug=%s): %s",
                                kind,
                                manufacturer.name,
                                slug,
                                problem,
                            )
                            continue
                        importer._write_logo(manufacturer, kind, resp.content)
                        logger.info(
                            "Downloaded %s for auto-created manufacturer '%s' (id=%s, slug=%s)",
                            kind,
                            manufacturer.name,
                            manufacturer.id,
                            slug,
                        )
                    except (httpx.HTTPError, OSError) as exc:
                        logger.warning(
                            "Could not download %s for manufacturer '%s' (slug=%s): %s",
                            kind,
                            manufacturer.name,
                            slug,
                            exc,
                        )

    # ── 2. Colors ────────────────────────────────────────────────────
    color_ids: list[int] = []
    colors_created = 0

    library = await ColorLibrary.load(db)
    for entry in fdb_color_entries({"colors": data.colors, "color_name": data.manufacturer_color_name}):
        # Je (Hex, echter Name) ein Bibliothekseintrag; ohne echten Namen der vorhandene Hex-Eintrag.
        color_id, created = await library.resolve(db, entry["hex_code"], entry["name"])
        if created:
            colors_created += 1
            logger.info("Auto-created color %s (id=%s)", entry["hex_code"], color_id)
        color_ids.append(color_id)

    await db.commit()

    # ── 3. Build pre-filled data ─────────────────────────────────────
    prefilled = {
        "manufacturer_id": manufacturer.id,
        "designation": data.designation,
        "material_type": (data.material_name or data.material_key or "").upper(),
        "diameter_mm": data.diameter_mm,
        "density_g_cm3": data.density_g_cm3,
        "raw_material_weight_g": data.nominal_weight_g,
        "price": data.price,
        "shop_url": data.shop_url,
        "color_mode": data.color_mode,
        "multi_color_style": data.multi_color_style,
        "material_subgroup": data.material_subtype,
        "manufacturer_color_name": data.manufacturer_color_name,
        "default_spool_weight_g": data.spool_profile_empty_weight_g,
        "spool_outer_diameter_mm": data.spool_profile_outer_diameter_mm,
        "spool_width_mm": data.spool_profile_width_mm,
        "spool_material": data.spool_profile_material,
        "color_ids": color_ids,
    }
    prefilled.update(temperature_ranges)
    prefilled.update(
        standard_filamentdb_fields(data.model_dump(), base_url=settings.filamentdb_url)
    )

    return PrepareFilamentResponse(
        manufacturer_id=manufacturer.id,
        manufacturer_created=manufacturer_created,
        color_ids=color_ids,
        colors_created=colors_created,
        prefilled=prefilled,
    )
