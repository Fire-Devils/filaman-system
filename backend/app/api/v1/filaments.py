import hashlib
import logging

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import case, delete, exists, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.orm import selectinload

from app.api.deps import DBSession, PrincipalDep, RequirePermission
from app.api.v1.printers import (
    _is_primary_worker,
    _proxy_to_primary,
    pick_bambuddy_driver,
)
from app.api.v1.schemas import InventoryValuation, PaginatedResponse
from app.api.v1.schemas_filament import (
    BulkFilamentDeleteRequest,
    BulkFilamentUpdateRequest,
    ColorCatalogSnapshot,
    ColorCreate,
    ColorFilterStop,
    ColorResponse,
    ColorUpdate,
    FilamentColorResponse,
    FilamentColorsReplace,
    FilamentCreate,
    FilamentDetailResponse,
    FilamentListItem,
    FilamentResponse,
    FilamentUpdate,
    ManufacturerCreate,
    ManufacturerResponse,
    ManufacturerUpdate,
    ResolveFilamentFromTagRequest,
    ResolveFilamentFromTagResponse,
)
from app.services.spool_deletion import preserve_spool_statistics
from app.services.spool_metrics import remaining_value_expression, spool_metric_expressions
from app.services.bambu_idx import clear_bambu_idx_for_filament
from app.core.config import MANUFACTURER_LOGO_DIR, settings
from app.core.db_utils import get_next_available_id
from app.core.fdb_http import fdb_headers
from app.core.event_bus import event_bus
from app.api.v1.filamentdb_proxy import fetch_fdb_manufacturer
from app.services.filamentdb_contribution_service import record_manufacturer_baseline
from app.services.filamentdb_import_service import _fdb_id_of
from app.services.material_presets import apply_defaults_to_new_filament
from app.models import (
    Color,
    Filament,
    FilamentColor,
    FilamentDBContribution,
    Manufacturer,
    Spool,
    SpoolStatus,
)
from app.utils.colors import normalize_hex_color
from app.services.color_cleanup import router as color_cleanup_router
from app.services.color_search import filament_color_filter, filament_has_named_color
from app.utils.query_params import parse_multi_int, parse_multi_str

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/manufacturers", tags=["manufacturers"])


@router.get("", response_model=PaginatedResponse[ManufacturerResponse])
async def list_manufacturers(
    db: DBSession,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_valuation: bool = Query(False),
):
    # Base query for manufacturers
    query = select(Manufacturer).order_by(Manufacturer.name)

    # Executing the pagination slice
    result = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
    items = list(result.scalars().all())

    mfr_ids = [m.id for m in items]
    fil_counts: dict[int, int] = {}
    active_spool_counts: dict[int, int] = {}
    archived_spool_counts: dict[int, int] = {}
    total_price_available: dict[int, float] = {}
    total_price_all: dict[int, float] = {}
    remaining_price_available: dict[int, float] = {}
    valuations: dict[int, InventoryValuation] = {}
    materials_map: dict[int, list[str]] = {m.id: [] for m in items}

    if mfr_ids:
        # Run the count queries sequentially (same AsyncSession cannot run concurrent queries)

        fc_stmt = (
            select(Filament.manufacturer_id, func.count(Filament.id))
            .where(Filament.manufacturer_id.in_(mfr_ids))
            .group_by(Filament.manufacturer_id)
        )
        types_stmt = (
            select(Filament.manufacturer_id, Filament.material_type)
            .where(Filament.manufacturer_id.in_(mfr_ids))
            .distinct()
        )

        # Comprehensive spool stats query
        # We need sum of prices and counts for both active and archived
        valuation_columns = []
        if include_valuation:
            value = remaining_value_expression(db.get_bind().dialect.name, known_only=True)
            active = SpoolStatus.key != "archived"
            valuation_columns = [
                func.sum(value).filter(active),
                func.count(Spool.id).filter(active) - func.count(value).filter(active),
            ]
        spool_stats_stmt = (
            select(
                Filament.manufacturer_id,
                func.count(Spool.id)
                .filter(SpoolStatus.key != "archived")
                .label("active_count"),
                func.count(Spool.id)
                .filter(SpoolStatus.key == "archived")
                .label("archived_count"),
                func.sum(Spool.purchase_price)
                .filter(SpoolStatus.key != "archived")
                .label("active_price"),
                func.sum(Spool.purchase_price).label("total_price"),
                func.sum(remaining_value_expression(db.get_bind().dialect.name))
                .filter(SpoolStatus.key != "archived")
                .label("remaining_price"),
                *valuation_columns,
            )
            .join(Spool, Spool.filament_id == Filament.id)
            .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
            .where(Filament.manufacturer_id.in_(mfr_ids))
            .group_by(Filament.manufacturer_id)
        )

        fc_result = await db.execute(fc_stmt)
        types_result = await db.execute(types_stmt)
        spool_stats_result = await db.execute(spool_stats_stmt)

        fil_counts = {row[0]: row[1] for row in fc_result.all()}

        for row in types_result.all():
            mfr_id, mat_type = row[0], row[1]
            if mfr_id in materials_map and mat_type:
                materials_map[mfr_id].append(mat_type)

        for row in spool_stats_result.all():
            mfr_id, active_c, archived_c, active_p, total_p, remaining_p, *valuation_values = row
            if include_valuation:
                valuations[mfr_id] = InventoryValuation(
                    remaining_value=0 if not active_c else valuation_values[0],
                    unknown_spool_count=valuation_values[1],
                )
            active_spool_counts[mfr_id] = active_c or 0
            archived_spool_counts[mfr_id] = archived_c or 0
            total_price_available[mfr_id] = active_p or 0.0
            total_price_all[mfr_id] = total_p or 0.0
            remaining_price_available[mfr_id] = float(remaining_p or 0.0)

    items_out = [
        ManufacturerResponse.model_validate(
            {
                **m.__dict__,
                **({"valuation": valuations.get(m.id, InventoryValuation(remaining_value=0, unknown_spool_count=0))} if include_valuation else {}),
                "filament_count": fil_counts.get(m.id, 0),
                "spool_count": active_spool_counts.get(m.id, 0),
                "archived_spool_count": archived_spool_counts.get(m.id, 0),
                "total_price_available": total_price_available.get(m.id, 0.0),
                "remaining_price_available": remaining_price_available.get(m.id, 0.0),
                "total_price_all": total_price_all.get(m.id, 0.0),
                "materials": sorted(materials_map.get(m.id, [])),
            }
        )
        for m in items
    ]

    count_result = await db.execute(select(func.count()).select_from(Manufacturer))
    total = count_result.scalar() or 0

    return PaginatedResponse(
        items=items_out, page=page, page_size=page_size, total=total
    )


@router.post(
    "", response_model=ManufacturerResponse, status_code=status.HTTP_201_CREATED
)
async def create_manufacturer(
    data: ManufacturerCreate,
    db: DBSession,
    principal=RequirePermission("manufacturers:create"),
):
    result = await db.execute(
        select(Manufacturer).where(Manufacturer.name == data.name)
    )
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "conflict",
                "message": "Manufacturer with this name already exists",
            },
        )

    next_id = await get_next_available_id(db, Manufacturer)
    manufacturer = Manufacturer(id=next_id, **data.model_dump())
    db.add(manufacturer)
    await db.commit()
    await db.refresh(manufacturer)
    await event_bus.publish({"event": "manufacturers_changed"})
    return manufacturer


@router.get("/{manufacturer_id}", response_model=ManufacturerResponse)
async def get_manufacturer(
    manufacturer_id: int, db: DBSession, principal: PrincipalDep,
    include_valuation: bool = Query(False),
):
    result = await db.execute(
        select(Manufacturer).where(Manufacturer.id == manufacturer_id)
    )
    manufacturer = result.scalar_one_or_none()
    if not manufacturer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Manufacturer not found"},
        )
    if include_valuation:
        value = remaining_value_expression(db.get_bind().dialect.name, known_only=True)
        total, unknown, count = (await db.execute(
            select(func.sum(value), func.count(Spool.id) - func.count(value), func.count(Spool.id))
            .select_from(Spool)
            .join(Filament, Spool.filament_id == Filament.id)
            .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
            .where(Filament.manufacturer_id == manufacturer_id, SpoolStatus.key != "archived")
        )).one()
        return ManufacturerResponse.model_validate(manufacturer).model_copy(update={
            "valuation": InventoryValuation(remaining_value=0 if count == 0 else total, unknown_spool_count=unknown),
        })
    return manufacturer


# ── Logo endpoints ─────────────────────────────────────────────────


@router.get("/{manufacturer_id}/logo")
async def get_manufacturer_logo(manufacturer_id: int, _principal: PrincipalDep):
    """Serve the manufacturer's brand logo from persistent storage."""
    logo_path = MANUFACTURER_LOGO_DIR / f"{manufacturer_id}.png"
    if not logo_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Logo not found"},
        )
    return FileResponse(
        logo_path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/{manufacturer_id}/label-logo")
async def get_manufacturer_label_logo(manufacturer_id: int, _principal: PrincipalDep):
    """Serve the manufacturer's label-optimised logo (grayscale) from persistent storage."""
    logo_path = MANUFACTURER_LOGO_DIR / f"{manufacturer_id}_label.png"
    if not logo_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Label logo not found"},
        )
    return FileResponse(
        logo_path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


class DownloadLogoRequest(BaseModel):
    slug: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,255}$")
    has_web_logo: bool = True
    has_label_logo: bool = False


@router.post("/{manufacturer_id}/download-logo")
async def download_manufacturer_logo(
    manufacturer_id: int,
    data: DownloadLogoRequest,
    db: DBSession,
    principal=RequirePermission("manufacturers:update"),
):
    """Download a manufacturer's brand logo(s) from the FilamentDB and store locally."""
    result = await db.execute(
        select(Manufacturer).where(Manufacturer.id == manufacturer_id)
    )
    manufacturer = result.scalar_one_or_none()
    if not manufacturer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Manufacturer not found"},
        )

    MANUFACTURER_LOGO_DIR.mkdir(parents=True, exist_ok=True)
    base_url = settings.filamentdb_url.rstrip("/")

    # Keep legacy web-only requests working, including previously ignored false flags.
    download_web = data.has_web_logo or not data.has_label_logo
    if download_web:
        # Download web logo
        logo_url = f"{base_url}/uploads/logos/web/{data.slug}.png"
        try:
            async with httpx.AsyncClient(timeout=15.0, headers=fdb_headers()) as client:
                resp = await client.get(logo_url)
                resp.raise_for_status()
        except (httpx.HTTPStatusError, httpx.HTTPError) as exc:
            logger.warning(
                "Failed to download logo for manufacturer %s (slug=%s): %s",
                manufacturer_id,
                data.slug,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "code": "logo_download_failed",
                    "message": "Could not download logo from FilamentDB",
                },
            )

        # Save web logo to persistent storage
        logo_path = MANUFACTURER_LOGO_DIR / f"{manufacturer_id}.png"
        logo_path.write_bytes(resp.content)
        manufacturer.logo_file = f"{manufacturer_id}.png"

    # Download label logo (grayscale, for label printing) — non-critical
    if data.has_label_logo:
        label_logo_url = f"{base_url}/uploads/logos/label/{data.slug}.png"
        try:
            async with httpx.AsyncClient(timeout=15.0, headers=fdb_headers()) as client:
                label_resp = await client.get(label_logo_url)
                label_resp.raise_for_status()
            label_path = MANUFACTURER_LOGO_DIR / f"{manufacturer_id}_label.png"
            label_path.write_bytes(label_resp.content)
            manufacturer.label_logo_file = f"{manufacturer_id}_label.png"
            logger.info(
                "Downloaded label logo for manufacturer '%s' (id=%s, slug=%s)",
                manufacturer.name,
                manufacturer_id,
                data.slug,
            )
        except (httpx.HTTPStatusError, httpx.HTTPError) as exc:
            logger.warning(
                "Failed to download label logo for manufacturer %s (slug=%s): %s",
                manufacturer_id,
                data.slug,
                exc,
            )
            if not download_web:
                raise HTTPException(status_code=502, detail={
                    "code": "logo_download_failed", "message": "Could not download label logo from FilamentDB",
                })

    await db.commit()
    await db.refresh(manufacturer)
    await event_bus.publish({"event": "manufacturers_changed"})

    logger.info(
        "Downloaded logo for manufacturer '%s' (id=%s) from FilamentDB slug '%s'",
        manufacturer.name,
        manufacturer_id,
        data.slug,
    )

    logo_kind = "logo" if download_web else "label-logo"
    return {"ok": True, "logo_url": f"/api/v1/manufacturers/{manufacturer_id}/{logo_kind}"}


@router.patch("/{manufacturer_id}", response_model=ManufacturerResponse)
async def update_manufacturer(
    manufacturer_id: int,
    data: ManufacturerUpdate,
    db: DBSession,
    principal=RequirePermission("manufacturers:update"),
):
    result = await db.execute(
        select(Manufacturer).where(Manufacturer.id == manufacturer_id)
    )
    manufacturer = result.scalar_one_or_none()
    if not manufacturer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Manufacturer not found"},
        )

    update_data = data.model_dump(exclude_unset=True)
    for flag in ("fdb_protected", "fdb_protect_filaments"):
        if update_data.get(flag, True) is None:
            update_data.pop(flag)  # NOT NULL: ein explizites null aendert nichts

    if "name" in update_data and update_data["name"] != manufacturer.name:
        existing = await db.execute(
            select(Manufacturer).where(Manufacturer.name == update_data["name"])
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "conflict",
                    "message": "Manufacturer with this name already exists",
                },
            )

    old_name, old_url = manufacturer.name, manufacturer.url
    old_link = _fdb_id_of(manufacturer)
    for key, value in update_data.items():
        setattr(manufacturer, key, value)
    if not manufacturer.fdb_protected:
        manufacturer.fdb_protect_filaments = False  # Vererbung wirkt nur bei Herstellerschutz

    new_link = _fdb_id_of(manufacturer)
    if (
        old_link is not None
        and old_link == new_link
        and (manufacturer.name != old_name or manufacturer.url != old_url)
    ):
        # Baseline mit dem alten Stand, damit die Aenderung als Update sendbar ist.
        await record_manufacturer_baseline(
            db, manufacturer, old_name, old_url, getattr(principal, "user_id", None)
        )

    await db.commit()
    await db.refresh(manufacturer)
    await event_bus.publish({"event": "manufacturers_changed"})
    return manufacturer


class FilamentDBLinkRequest(BaseModel):
    fdb_manufacturer_id: int = Field(gt=0, strict=True)


async def _get_manufacturer_or_404(db: DBSession, manufacturer_id: int) -> Manufacturer:
    manufacturer = (
        await db.execute(select(Manufacturer).where(Manufacturer.id == manufacturer_id))
    ).scalar_one_or_none()
    if not manufacturer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Manufacturer not found"},
        )
    return manufacturer


@router.put("/{manufacturer_id}/filamentdb-link")
async def link_manufacturer_to_filamentdb(
    manufacturer_id: int,
    data: FilamentDBLinkRequest,
    db: DBSession,
    principal=RequirePermission("manufacturers:update"),
):
    """Manually link a local manufacturer to a FilamentDB manufacturer by ID.

    Deliberately overwrites an existing link. The local name is never changed.
    """
    manufacturer = await _get_manufacturer_or_404(db, manufacturer_id)
    fdb_id = data.fdb_manufacturer_id

    fdb_mfr = await fetch_fdb_manufacturer(fdb_id)
    if fdb_mfr is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "filamentdb_manufacturer_not_found",
                "message": f"Manufacturer #{fdb_id} does not exist in the FilamentDB",
            },
        )

    for other in (
        await db.execute(select(Manufacturer).where(Manufacturer.id != manufacturer_id))
    ).scalars():
        if _fdb_id_of(other) == fdb_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "conflict",
                    "message": f"FilamentDB manufacturer #{fdb_id} is already linked to \"{other.name}\"",
                },
            )

    custom_fields = dict(manufacturer.custom_fields or {})
    custom_fields["filamentdb_id"] = fdb_id
    # The manufacturer dialog prefers catalog_sources.filamentdb over filamentdb_id.
    sources = custom_fields.get("catalog_sources")
    if isinstance(sources, dict) and isinstance(sources.get("filamentdb"), dict):
        custom_fields["catalog_sources"] = {**sources, "filamentdb": {"id": fdb_id}}
    manufacturer.custom_fields = custom_fields
    await db.commit()
    await db.refresh(manufacturer)
    await event_bus.publish({"event": "manufacturers_changed"})
    return {
        "fdb_manufacturer_id": fdb_id,
        "fdb_name": fdb_mfr.get("name"),
        "custom_fields": manufacturer.custom_fields,
    }


@router.delete("/{manufacturer_id}/filamentdb-link", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_manufacturer_from_filamentdb(
    manufacturer_id: int,
    db: DBSession,
    principal=RequirePermission("manufacturers:update"),
):
    manufacturer = await _get_manufacturer_or_404(db, manufacturer_id)
    custom_fields = dict(manufacturer.custom_fields or {})
    custom_fields.pop("filamentdb_id", None)
    sources = custom_fields.get("catalog_sources")
    if isinstance(sources, dict) and "filamentdb" in sources:
        custom_fields["catalog_sources"] = {k: v for k, v in sources.items() if k != "filamentdb"}
    manufacturer.custom_fields = custom_fields
    stale = await db.scalar(
        select(FilamentDBContribution).where(
            FilamentDBContribution.entity_type == "manufacturer",
            FilamentDBContribution.local_id == manufacturer_id,
            FilamentDBContribution.status.in_(("linked", "approved")),
        )
    )
    if stale is not None:
        await db.delete(stale)  # sonst bliebe eine alte Verknuepfungszeile zurueck
    await db.commit()
    await event_bus.publish({"event": "manufacturers_changed"})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{manufacturer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_manufacturer(
    manufacturer_id: int,
    db: DBSession,
    principal=RequirePermission("manufacturers:delete"),
    force: bool = False,
):
    result = await db.execute(
        select(Manufacturer).where(Manufacturer.id == manufacturer_id)
    )
    manufacturer = result.scalar_one_or_none()
    if not manufacturer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Manufacturer not found"},
        )

    result = await db.execute(
        select(Filament).where(Filament.manufacturer_id == manufacturer_id).limit(1)
    )
    if result.scalar_one_or_none():
        if not force:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "conflict",
                    "message": "Manufacturer has filaments, cannot delete without force flag",
                },
            )
        else:
            # If force is true, we delete the spools first
            # The filament deletion is handled by cascade delete in the DB if configured,
            # or we do it explicitly. SQLAlchemy often handles relationships, but let's be safe:
            filaments_result = await db.execute(
                select(Filament).where(Filament.manufacturer_id == manufacturer_id)
            )
            filaments_to_delete = filaments_result.scalars().all()
            for f in filaments_to_delete:
                # Delete associated spools first
                from app.models import Spool

                spools_result = await db.execute(
                    select(Spool).where(Spool.filament_id == f.id)
                )
                spools_to_delete = spools_result.scalars().all()
                await preserve_spool_statistics(db, [s.id for s in spools_to_delete])
                for s in spools_to_delete:
                    await db.delete(s)
                await db.delete(f)

    await db.delete(manufacturer)
    await db.commit()
    await event_bus.publish({"event": "manufacturers_changed"})

    # Clean up logo files from persistent storage
    for logo_filename in (f"{manufacturer_id}.png", f"{manufacturer_id}_label.png"):
        logo_path = MANUFACTURER_LOGO_DIR / logo_filename
        if logo_path.is_file():
            try:
                logo_path.unlink()
                logger.info(
                    "Deleted logo file %s for manufacturer %s",
                    logo_filename,
                    manufacturer_id,
                )
            except OSError as exc:
                logger.warning(
                    "Could not delete logo file %s for manufacturer %s: %s",
                    logo_filename,
                    manufacturer_id,
                    exc,
                )


router_colors = APIRouter(prefix="/colors", tags=["colors"])
router_colors.include_router(color_cleanup_router)


@router_colors.get("", response_model=PaginatedResponse[ColorResponse])
async def list_colors(
    db: DBSession,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_inventory_counts: bool = Query(False),
):
    # Select colors with usage count
    # Note: FilamentColor links Color to Filament
    query = (
        select(Color, func.count(FilamentColor.id).label("usage_count"))
        .outerjoin(FilamentColor, Color.id == FilamentColor.color_id)
        .group_by(Color.id)
        .order_by(Color.name)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    result = await db.execute(query)
    rows = result.all()

    inventory_counts = {}
    if include_inventory_counts and rows:
        counts_result = await db.execute(
            select(
                FilamentColor.color_id,
                func.count(func.distinct(FilamentColor.filament_id)),
                func.count(func.distinct(case((SpoolStatus.key != "archived", Spool.id)))),
            )
            .outerjoin(Spool, Spool.filament_id == FilamentColor.filament_id)
            .outerjoin(SpoolStatus, SpoolStatus.id == Spool.status_id)
            .where(FilamentColor.color_id.in_([color.id for color, _ in rows]))
            .group_by(FilamentColor.color_id)
        )
        inventory_counts = {color_id: (filaments, spools) for color_id, filaments, spools in counts_result}

    items = []
    for color, usage_count in rows:
        # Convert to dict to include usage_count in the response model validation
        color_dict = {**color.__dict__}
        color_dict["usage_count"] = usage_count
        if include_inventory_counts:
            color_dict["filament_count"], color_dict["spool_count"] = inventory_counts.get(color.id, (0, 0))
        items.append(ColorResponse.model_validate(color_dict))

    count_result = await db.execute(select(func.count()).select_from(Color))
    total = count_result.scalar() or 0

    return PaginatedResponse(items=items, page=page, page_size=page_size, total=total)


@router_colors.get(
    "/discovery/snapshot",
    response_model=ColorCatalogSnapshot,
    responses={304: {"description": "Catalog unchanged"}},
)
async def color_catalog_snapshot(request: Request, db: DBSession, principal: PrincipalDep):
    rows = await db.execute(
        select(Color.id, Color.name, Color.hex_code, func.count(FilamentColor.id).label("usage_count"))
        .outerjoin(FilamentColor, Color.id == FilamentColor.color_id)
        .group_by(Color.id, Color.name, Color.hex_code)
        .order_by(Color.name, Color.id)
    )
    response = JSONResponse({"items": [dict(row) for row in rows.mappings()]})
    etag = '"' + hashlib.sha256(response.body).hexdigest() + '"'
    headers = {"ETag": f"W/{etag}", "Cache-Control": "private, no-cache"}
    validators = request.headers.get("if-none-match", "").split(",")
    if any(value.strip().removeprefix("W/") in (etag, "*") for value in validators):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


async def _ensure_color_unique(
    db, name: str, hex_code: str, exclude_id: int | None = None
) -> None:
    query = select(Color.id).where(Color.name == name, Color.hex_code == hex_code)
    if exclude_id is not None:
        query = query.where(Color.id != exclude_id)
    if (await db.execute(query.limit(1))).first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "color_exists",
                "message": "A color with this name and hex code already exists",
            },
        )


@router_colors.post(
    "", response_model=ColorResponse, status_code=status.HTTP_201_CREATED
)
async def create_color(
    data: ColorCreate,
    db: DBSession,
    principal=RequirePermission("colors:create"),
):
    await _ensure_color_unique(db, data.name, data.hex_code)
    color = Color(**data.model_dump())
    db.add(color)
    await db.commit()
    await db.refresh(color)
    await event_bus.publish({"event": "colors_changed"})
    return color


@router_colors.get("/{color_id}", response_model=ColorResponse)
async def get_color(color_id: int, db: DBSession, principal: PrincipalDep):
    result = await db.execute(
        select(Color, func.count(func.distinct(FilamentColor.filament_id)))
        .outerjoin(FilamentColor, Color.id == FilamentColor.color_id)
        .where(Color.id == color_id)
        .group_by(Color.id)
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Color not found"},
        )
    color, usage_count = row
    return ColorResponse.model_validate({**color.__dict__, "usage_count": usage_count})


@router_colors.patch("/{color_id}", response_model=ColorResponse)
async def update_color(
    color_id: int,
    data: ColorUpdate,
    db: DBSession,
    principal=RequirePermission("colors:update"),
):
    result = await db.execute(select(Color).where(Color.id == color_id))
    color = result.scalar_one_or_none()
    if not color:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Color not found"},
        )

    changes = data.model_dump(exclude_unset=True)
    await _ensure_color_unique(
        db,
        changes.get("name", color.name),
        changes.get("hex_code", color.hex_code),
        exclude_id=color.id,
    )
    for key, value in changes.items():
        setattr(color, key, value)

    await db.commit()
    await db.refresh(color)
    await event_bus.publish({"event": "colors_changed"})
    return color


@router_colors.delete("/{color_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_color(
    color_id: int,
    db: DBSession,
    principal=RequirePermission("colors:delete"),
):
    result = await db.execute(select(Color).where(Color.id == color_id))
    color = result.scalar_one_or_none()
    if not color:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Color not found"},
        )

    result = await db.execute(
        select(FilamentColor).where(FilamentColor.color_id == color_id).limit(1)
    )
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "conflict",
                "message": "Color is used by filaments, cannot delete",
            },
        )

    await db.delete(color)
    await db.commit()
    await event_bus.publish({"event": "colors_changed"})


router_filaments = APIRouter(prefix="/filaments", tags=["filaments"])


def _parse_temp_value(value: float | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            return int(round(value))
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(round(float(stripped)))
        except (ValueError, OverflowError):
            return None
    return None


def _tag_temperature_range(filament: Filament) -> dict[str, int | float | None]:
    temperature_range = dict(filament.extruder_temp_range_c or {})
    for key, endpoint in (("min_temp", "min"), ("max_temp", "max")):
        legacy = _parse_temp_value((filament.custom_fields or {}).get(key))
        if legacy is not None:
            temperature_range[endpoint] = legacy
    return temperature_range


def _parse_diameter_value(value: float | str | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


@router_filaments.post(
    "/resolve-from-tag",
    response_model=ResolveFilamentFromTagResponse,
    status_code=status.HTTP_200_OK,
)
async def resolve_filament_from_tag(
    data: ResolveFilamentFromTagRequest,
    db: DBSession,
    principal=RequirePermission("spools:create"),
):
    brand_raw = (data.brand or "").strip()
    material_type_raw = (data.type or "").strip().upper()

    if not material_type_raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "validation_error",
                "message": "Tag field 'type' is required",
            },
        )

    brand_name = brand_raw or "Generic"
    min_temp = _parse_temp_value(data.min_temp)
    max_temp = _parse_temp_value(data.max_temp)

    if min_temp is not None and max_temp is not None and max_temp < min_temp:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "validation_error",
                "message": "max_temp must be greater than or equal to min_temp",
            },
        )

    manufacturer_created = False
    manufacturer_result = await db.execute(
        select(Manufacturer).where(func.lower(Manufacturer.name) == brand_name.lower())
    )
    manufacturer = manufacturer_result.scalar_one_or_none()
    if manufacturer is None:
        next_mfr_id = await get_next_available_id(db, Manufacturer)
        manufacturer = Manufacturer(id=next_mfr_id, name=brand_name)
        db.add(manufacturer)
        await db.flush()
        manufacturer_created = True

    target_color_hex: str | None = None
    if data.color_hex and str(data.color_hex).strip():
        try:
            target_color_hex = normalize_hex_color(data.color_hex)
        except ValueError:
            target_color_hex = None

    filament = None
    if target_color_hex:
        color_query = (
            select(Filament)
            .join(Filament.filament_colors)
            .join(FilamentColor.color)
            .where(Filament.manufacturer_id == manufacturer.id)
            .where(func.upper(Filament.material_type) == material_type_raw)
            .where(
                or_(
                    func.upper(Color.hex_code) == target_color_hex,
                    func.upper(func.substr(Color.hex_code, 1, 7))
                    == target_color_hex[:7],
                )
            )
            .order_by(Filament.id.asc())
            .limit(1)
        )
        filament_result = await db.execute(color_query)
        filament = filament_result.scalar_one_or_none()

    if filament is None:
        filament_result = await db.execute(
            select(Filament)
            .where(Filament.manufacturer_id == manufacturer.id)
            .where(func.upper(Filament.material_type) == material_type_raw)
            .order_by(Filament.id.asc())
            .limit(1)
        )
        filament = filament_result.scalar_one_or_none()

    filament_created = False
    filament_updated = False
    if filament is None:
        diameter = _parse_diameter_value(data.diameter) or 1.75
        subtype = (data.subtype or "").strip()
        designation = f"{brand_name} {material_type_raw}"
        if subtype:
            designation = f"{designation} {subtype}"

        next_filament_id = await get_next_available_id(db, Filament)
        filament = Filament(
            id=next_filament_id,
            manufacturer_id=manufacturer.id,
            designation=designation,
            material_type=material_type_raw,
            diameter_mm=diameter,
            color_mode="single",
        )
        await apply_defaults_to_new_filament(db, filament, manufacturer)
        db.add(filament)
        await db.flush()
        filament_created = True

        if target_color_hex:
            color_match = await db.execute(
                select(Color)
                .where(
                    or_(
                        func.upper(Color.hex_code) == target_color_hex,
                        func.upper(func.substr(Color.hex_code, 1, 7))
                        == target_color_hex[:7],
                    )
                )
                .limit(1)
            )
            matched_color = color_match.scalar_one_or_none()
            if matched_color is None:
                matched_color = Color(name=target_color_hex, hex_code=target_color_hex)
                db.add(matched_color)
                await db.flush()
            fc = FilamentColor(
                filament_id=filament.id,
                color_id=matched_color.id,
                position=1,
            )
            db.add(fc)
    else:
        designation = filament.designation

    if min_temp is not None or max_temp is not None:
        current_range = _tag_temperature_range(filament)
        temperature_range = {
            "min": min_temp if min_temp is not None else current_range.get("min"),
            "max": max_temp if max_temp is not None else current_range.get("max"),
        }
        custom_fields = dict(filament.custom_fields or {})
        if (
            temperature_range["min"] is not None
            and temperature_range["max"] is not None
            and temperature_range["max"] < temperature_range["min"]
        ):
            # Legacy tag partial updates may cross; keep the native range valid.
            custom_fields.update(
                min_temp=temperature_range["min"], max_temp=temperature_range["max"]
            )
        else:
            if filament.extruder_temp_range_c != temperature_range:
                filament.extruder_temp_range_c = temperature_range
                filament_updated = True
            for key, supplied in (("min_temp", min_temp), ("max_temp", max_temp)):
                if (
                    supplied is not None
                    or _parse_temp_value(custom_fields.get(key)) is not None
                ):
                    custom_fields.pop(key, None)
        if custom_fields != (filament.custom_fields or {}):
            filament.custom_fields = custom_fields or None
            filament_updated = True

    await db.commit()
    await db.refresh(filament)

    notices = []
    if manufacturer_created:
        notices.append({"event": "manufacturers_changed"})
    if filament_created or filament_updated:
        notices.append({"event": "filaments_changed"})
    if notices:
        await event_bus.publish(*notices)

    temperature_range = _tag_temperature_range(filament)
    return ResolveFilamentFromTagResponse(
        filament_id=filament.id,
        filament_created=filament_created,
        filament_updated=filament_updated,
        manufacturer_id=manufacturer.id,
        manufacturer_name=manufacturer.name,
        manufacturer_created=manufacturer_created,
        material_type=material_type_raw,
        designation=filament.designation,
        min_temp=_parse_temp_value(temperature_range.get("min")),
        max_temp=_parse_temp_value(temperature_range.get("max")),
        system_extra_fields_created=[],
    )


# Default filament types (always included in the types list)
DEFAULT_FILAMENT_TYPES = ["PLA", "PETG", "ABS", "ASA", "TPU", "NYLON", "PC"]


class FilterOption(BaseModel):
    value: str
    label: str


class ColorFilterOption(FilterOption):
    color_hexes: list[str]
    color_stops: list[ColorFilterStop]


class FilamentFilterOptionsResponse(BaseModel):
    manufacturers: list[FilterOption]
    types: list[str]
    designations: list[str]
    diameters: list[float]
    finishes: list[str]
    subgroups: list[str]
    spool_counts: list[int]
    colors: list[ColorFilterOption]
    has_empty_colors: bool


@router_filaments.get("/types", response_model=list[str])
async def list_filament_types(db: DBSession, principal: PrincipalDep):
    """Return all known filament types: defaults merged with distinct types from DB, sorted."""
    result = await db.execute(select(Filament.material_type).distinct())
    db_types = {row[0] for row in result.all() if row[0]}

    all_types = sorted(set(DEFAULT_FILAMENT_TYPES) | db_types)
    return all_types


@router_filaments.get("/filter-options", response_model=FilamentFilterOptionsResponse)
async def list_filament_filter_options(db: DBSession, principal: PrincipalDep):
    """Return only values used by at least one filament."""
    facet_result = await db.execute(
        select(
            Filament.manufacturer_id,
            Manufacturer.name,
            Filament.material_type,
            Filament.designation,
            Filament.diameter_mm,
            Filament.finish_type,
            Filament.material_subgroup,
        )
        .join(Manufacturer, Manufacturer.id == Filament.manufacturer_id)
        .distinct()
    )
    color_result = await db.execute(
        select(Color.name, Color.hex_code, Color.id, filament_has_named_color())
        .select_from(Filament)
        .outerjoin(FilamentColor, FilamentColor.filament_id == Filament.id)
        .outerjoin(Color, Color.id == FilamentColor.color_id)
        .distinct()
    )
    active_spool_counts = (
        select(Spool.filament_id, func.count(Spool.id).label("spool_count"))
        .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
        .where(SpoolStatus.key != "archived")
        .group_by(Spool.filament_id)
        .subquery()
    )
    spool_count_result = await db.execute(
        select(func.coalesce(active_spool_counts.c.spool_count, 0))
        .select_from(Filament)
        .outerjoin(
            active_spool_counts,
            active_spool_counts.c.filament_id == Filament.id,
        )
        .distinct()
    )

    manufacturers: dict[int, str] = {}
    types: set[str] = set()
    designations: set[str] = set()
    diameters: set[float] = set()
    finishes: set[str] = set()
    subgroups: set[str] = set()
    colors: dict[str, set[tuple[str, int]]] = {}
    for (
        manufacturer_id,
        manufacturer_name,
        material_type,
        designation,
        diameter_mm,
        finish,
        subgroup,
    ) in facet_result.all():
        manufacturers[manufacturer_id] = manufacturer_name
        if material_type:
            types.add(material_type)
        if designation:
            designations.add(designation)
        if diameter_mm is not None:
            diameters.add(diameter_mm)
        if finish:
            finishes.add(finish)
        if subgroup:
            subgroups.add(subgroup)
    has_empty_colors = False
    for color_name, hex_code, color_id, has_named_color in color_result.all():
        if color_name:
            colors.setdefault(color_name, set()).add((hex_code, color_id))
        if not has_named_color:
            has_empty_colors = True

    payload = FilamentFilterOptionsResponse(
        manufacturers=[
            FilterOption(value=str(manufacturer_id), label=name)
            for manufacturer_id, name in sorted(
                manufacturers.items(), key=lambda item: item[1].casefold()
            )
        ],
        types=sorted(types, key=str.casefold),
        designations=sorted(designations, key=str.casefold),
        diameters=sorted(diameters),
        finishes=sorted(finishes, key=str.casefold),
        subgroups=sorted(subgroups, key=str.casefold),
        spool_counts=sorted(int(row[0]) for row in spool_count_result.all()),
        colors=[
            ColorFilterOption(
                value=name,
                label=name,
                color_hexes=sorted({hex_code for hex_code, _ in stops if hex_code}),
                color_stops=[ColorFilterStop(id=color_id, hex=hex_code) for hex_code, color_id in sorted(stops)],
            )
            for name, stops in sorted(
                colors.items(), key=lambda item: item[0].casefold()
            )
        ],
        has_empty_colors=has_empty_colors,
    )
    return payload


def _counted_weight_query(dialect: str):
    """Sum known grams and count unknown weights for active stock."""
    weight = spool_metric_expressions(dialect)["effective_remaining_weight_g"]
    return (
        select(
            Spool.filament_id.label("filament_id"),
            func.sum(weight).label("total"),
            (func.count(Spool.id) - func.count(weight)).label("unknown_count"),
        )
        .select_from(Spool)
        .join(Filament, Spool.filament_id == Filament.id)
        .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
        .where(SpoolStatus.key.not_in(("archived", "empty")))
        .group_by(Spool.filament_id)
    )


def _in_stock_condition(dialect: str):
    """EXISTS a counted spool (not archived/empty) whose effective weight is > 0 or unknown."""
    weight = spool_metric_expressions(dialect)["effective_remaining_weight_g"]
    status = aliased(SpoolStatus)
    return exists(
        select(Spool.id)
        .join(status, Spool.status_id == status.id)
        .where(
            Spool.filament_id == Filament.id,
            status.key.not_in(("archived", "empty")),
            or_(weight.is_(None), weight > 0),
        )
        .correlate(Filament)
    )


async def _remaining_weight_details(db, filament_ids: list[int]) -> dict[int, tuple[float | None, int]]:
    """Use zero for absent stock and None if every eligible spool has unknown weight."""
    totals: dict[int, tuple[float | None, int]] = {fid: (0.0, 0) for fid in filament_ids}
    if not filament_ids:
        return totals
    query = _counted_weight_query(db.get_bind().dialect.name).where(
        Spool.filament_id.in_(filament_ids)
    )
    for fid, total, unknown_count in (await db.execute(query)).all():
        totals[fid] = (None if total is None else float(total), unknown_count)
    return totals


@router_filaments.get("", response_model=PaginatedResponse[FilamentListItem])
async def list_filaments(
    db: DBSession,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    type: list[str] | None = Query(None),
    manufacturer_id: list[str] | None = Query(None),
    color_name: list[str] | None = Query(None),
    color_id: list[int] | None = Query(None),
    color_unassigned: bool = Query(False),
    search: str | None = Query(None, max_length=200),
    sort_by: str = Query(
        "designation",
        pattern="^(id|designation|material_type|diameter_mm|price|manufacturer_color_name|density_g_cm3|raw_material_weight_g|finish_type|material_subgroup|manufacturer|spool_count|total_remaining_weight_g)$",
    ),
    sort_order: str = Query("asc", pattern="^(asc|desc)$"),
    include_record_token: bool = Query(False),
    filament_id: list[int] | None = Query(None, max_length=50),
    in_stock: bool = Query(False),
    include_remaining_weight_details: bool = Query(False),
):
    # -- Build filter conditions (shared between data query and count query) --
    conditions = []
    needs_manufacturer_join = False
    needs_spool_count_join = False
    spool_count_subquery = None
    types = parse_multi_str(type, "type")
    manufacturer_ids = parse_multi_int(manufacturer_id, "manufacturer_id")
    color_condition = filament_color_filter(color_name, color_unassigned, db.get_bind().dialect.name, color_ids=color_id)
    if color_condition is not None:
        conditions.append(color_condition)

    if types:
        conditions.append(Filament.material_type.in_(types))
    if manufacturer_ids:
        conditions.append(Filament.manufacturer_id.in_(manufacturer_ids))
    if filament_id:
        conditions.append(Filament.id.in_(filament_id))
    if in_stock:
        conditions.append(_in_stock_condition(db.get_bind().dialect.name))

    if search:
        search_term = f"%{search}%"
        conditions.append(
            or_(
                Filament.designation.ilike(search_term),
                Filament.material_type.ilike(search_term),
                Filament.manufacturer_color_name.ilike(search_term),
                Manufacturer.name.ilike(search_term),
            )
        )
        needs_manufacturer_join = True

    # Sorting — resolve virtual sort keys to joined columns
    if sort_by == "manufacturer":
        sort_column = Manufacturer.name
        needs_manufacturer_join = True
    elif sort_by == "spool_count":
        spool_count_subquery = (
            select(
                Spool.filament_id.label("filament_id"),
                func.count(Spool.id).label("spool_count"),
            )
            .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
            .where(SpoolStatus.key != "archived")
            .group_by(Spool.filament_id)
            .subquery()
        )
        sort_column = func.coalesce(spool_count_subquery.c.spool_count, 0)
        needs_spool_count_join = True
    elif sort_by == "total_remaining_weight_g":
        spool_count_subquery = _counted_weight_query(db.get_bind().dialect.name).subquery()
        sort_column = func.coalesce(spool_count_subquery.c.total, 0)
        needs_spool_count_join = True
    else:
        sort_column = getattr(Filament, sort_by, Filament.designation)
    order = sort_column.asc() if sort_order == "asc" else sort_column.desc()
    tie_breaker = Filament.id.asc() if sort_order == "asc" else Filament.id.desc()

    # -- Data query --
    query = select(Filament).options(
        selectinload(Filament.manufacturer),
        selectinload(Filament.filament_colors).selectinload(FilamentColor.color),
    )
    if needs_manufacturer_join:
        query = query.join(
            Manufacturer, Filament.manufacturer_id == Manufacturer.id, isouter=True
        )
    if needs_spool_count_join:
        query = query.outerjoin(
            spool_count_subquery, spool_count_subquery.c.filament_id == Filament.id
        )

    for cond in conditions:
        query = query.where(cond)

    query = (
        query.order_by(order, tie_breaker)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    # -- Count query (same filters, no eager loading / pagination) --
    count_query = select(func.count()).select_from(Filament)
    if needs_manufacturer_join:
        count_query = count_query.join(
            Manufacturer, Filament.manufacturer_id == Manufacturer.id, isouter=True
        )

    for cond in conditions:
        count_query = count_query.where(cond)

    result = await db.execute(query)
    count_result = await db.execute(count_query)

    items = result.scalars().unique().all()
    total = count_result.scalar() or 0

    # Compute spool counts for the fetched filaments (excluding archived spools)
    filament_ids = [f.id for f in items]
    spool_counts: dict[int, int] = {}
    spool_status_ids: dict[int, list[int]] = {}
    weight_details = await _remaining_weight_details(db, filament_ids)
    if filament_ids:
        spool_count_query = (
            select(Spool.filament_id, func.count(Spool.id))
            .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
            .where(Spool.filament_id.in_(filament_ids))
            .where(SpoolStatus.key != "archived")
            .group_by(Spool.filament_id)
        )
        spool_result = await db.execute(spool_count_query)
        spool_counts = {row[0]: row[1] for row in spool_result.all()}

        status_query = (
            select(Spool.filament_id, Spool.status_id)
            .where(Spool.filament_id.in_(filament_ids))
            .distinct()
        )
        status_result = await db.execute(status_query)
        for filament_id, status_id in status_result.all():
            spool_status_ids.setdefault(filament_id, []).append(status_id)

    items_with_count = [
        FilamentListItem.model_validate(
            {
                **f.__dict__,
                "record_token": f.record_token if include_record_token else None,
                "manufacturer": f.manufacturer,
                "spool_count": spool_counts.get(f.id, 0),
                "total_remaining_weight_g": weight_details[f.id][0],
                "unknown_remaining_weight_spool_count": (
                    weight_details[f.id][1] if include_remaining_weight_details else None
                ),
                "spool_status_ids": spool_status_ids.get(f.id, []),
                "colors": sorted(f.filament_colors, key=lambda fc: fc.position),
            }
        )
        for f in items
    ]

    return PaginatedResponse[FilamentListItem](
        items=items_with_count, page=page, page_size=page_size, total=total
    )


@router_filaments.post(
    "", response_model=FilamentDetailResponse, status_code=status.HTTP_201_CREATED
)
async def create_filament(
    data: FilamentCreate,
    db: DBSession,
    principal=RequirePermission("filaments:create"),
):
    # Fetch manufacturer to cascade properties if they are not provided
    m_result = await db.execute(
        select(Manufacturer).where(Manufacturer.id == data.manufacturer_id)
    )
    manufacturer = m_result.scalar_one_or_none()
    if manufacturer:
        if data.default_spool_weight_g is None:
            data.default_spool_weight_g = manufacturer.empty_spool_weight_g
        if data.spool_outer_diameter_mm is None:
            data.spool_outer_diameter_mm = manufacturer.spool_outer_diameter_mm
        if data.spool_width_mm is None:
            data.spool_width_mm = manufacturer.spool_width_mm
        if data.spool_material is None:
            data.spool_material = manufacturer.spool_material

    # Separate colors from the filament data
    color_entries = data.colors or []
    filament_data = data.model_dump(exclude={"colors"})
    next_id = await get_next_available_id(db, Filament)
    filament = Filament(id=next_id, **filament_data)
    await apply_defaults_to_new_filament(db, filament, manufacturer)
    db.add(filament)
    await db.flush()  # get filament.id

    # Create filament_colors
    for entry in color_entries:
        fc = FilamentColor(
            filament_id=filament.id,
            color_id=entry.color_id,
            position=entry.position,
            display_name_override=entry.display_name_override,
        )
        db.add(fc)

    await db.commit()
    await event_bus.publish({"event": "filaments_changed"})

    # Reload with relationships
    result = await db.execute(
        select(Filament)
        .where(Filament.id == filament.id)
        .options(
            selectinload(Filament.manufacturer),
            selectinload(Filament.filament_colors).selectinload(FilamentColor.color),
        )
    )
    filament = result.scalar_one()

    return FilamentDetailResponse.model_validate(
        {
            **filament.__dict__,
            "manufacturer": filament.manufacturer,
            "spool_count": 0,
            "total_remaining_weight_g": 0.0,
            "colors": sorted(filament.filament_colors, key=lambda fc: fc.position),
        }
    )


@router_filaments.get("/{filament_id}", response_model=FilamentListItem)
async def get_filament(
    filament_id: int, db: DBSession, principal: PrincipalDep, include_record_token: bool = False,
):
    result = await db.execute(
        select(Filament)
        .where(Filament.id == filament_id)
        .options(
            selectinload(Filament.manufacturer),
            selectinload(Filament.filament_colors).selectinload(FilamentColor.color),
        )
    )
    filament = result.scalar_one_or_none()
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Filament not found"},
        )

    # Compute spool count (excluding archived spools)
    spool_count_result = await db.execute(
        select(func.count(Spool.id))
        .join(SpoolStatus, Spool.status_id == SpoolStatus.id)
        .where(Spool.filament_id == filament_id)
        .where(SpoolStatus.key != "archived")
    )
    spool_count = spool_count_result.scalar() or 0

    return FilamentListItem.model_validate(
        {
            **filament.__dict__,
            "manufacturer": filament.manufacturer,
            "record_token": filament.record_token if include_record_token else None,
            "spool_count": spool_count,
            "total_remaining_weight_g": (await _remaining_weight_details(db, [filament_id]))[filament_id][0],
            "colors": sorted(filament.filament_colors, key=lambda fc: fc.position),
        }
    )


@router_filaments.patch("/bulk", status_code=status.HTTP_200_OK)
async def update_filaments_bulk(
    data: BulkFilamentUpdateRequest,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    """Bulk update fields on multiple filaments (price, diameter, spool weight, density,
    minimum stock). low_stock_threshold_g is applied whenever it is present in
    the request, so an explicit null clears it; omitted fields stay unchanged."""
    result = await db.execute(
        select(Filament).where(Filament.id.in_(data.filament_ids))
    )
    filaments = result.scalars().all()

    count = 0
    for filament in filaments:
        if data.price is not None:
            filament.price = data.price
        if data.diameter_mm is not None:
            filament.diameter_mm = data.diameter_mm
        if data.default_spool_weight_g is not None:
            filament.default_spool_weight_g = data.default_spool_weight_g
        if data.density_g_cm3 is not None:
            filament.density_g_cm3 = data.density_g_cm3
        if "low_stock_threshold_g" in data.model_fields_set:
            filament.low_stock_threshold_g = data.low_stock_threshold_g
        count += 1

    await db.commit()
    await event_bus.publish({"event": "filaments_changed"})
    return {"success": True, "count": count}


@router_filaments.delete("/bulk", status_code=status.HTTP_200_OK)
async def delete_filaments_bulk(
    data: BulkFilamentDeleteRequest,
    db: DBSession,
    principal=RequirePermission("filaments:delete"),
):
    """Bulk delete multiple filaments. Use force=true to cascade-delete associated spools."""
    filament_ids = list(data.filament_ids)

    # Find which filaments have associated spools
    spool_check = await db.execute(
        select(Spool.filament_id).where(Spool.filament_id.in_(filament_ids)).distinct()
    )
    filament_ids_with_spools = set(spool_check.scalars().all())

    if data.force:
        # Force: delete spools for all filaments that have them, then delete all filaments
        if filament_ids_with_spools:
            doomed = await db.execute(
                select(Spool.id).where(Spool.filament_id.in_(filament_ids_with_spools))
            )
            await preserve_spool_statistics(db, doomed.scalars().all())
            await db.execute(
                delete(Spool).where(Spool.filament_id.in_(filament_ids_with_spools))
            )
        result = await db.execute(delete(Filament).where(Filament.id.in_(filament_ids)))
        count = result.rowcount
    else:
        # Skip filaments that have spools
        ids_to_delete = [
            fid for fid in filament_ids if fid not in filament_ids_with_spools
        ]
        if ids_to_delete:
            result = await db.execute(
                delete(Filament).where(Filament.id.in_(ids_to_delete))
            )
            count = result.rowcount
        else:
            count = 0

    await db.commit()
    await event_bus.publish({"event": "filaments_changed"})
    return {"success": True, "count": count}


@router_filaments.patch("/{filament_id}", response_model=FilamentResponse)
async def update_filament(
    filament_id: int,
    data: FilamentUpdate,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    result = await db.execute(select(Filament).where(Filament.id == filament_id))
    filament = result.scalar_one_or_none()
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Filament not found"},
        )

    updates = data.model_dump(exclude_unset=True)
    if updates.get("fdb_protected", True) is None:
        updates.pop("fdb_protected")  # NOT NULL
    previous_material = (filament.material_type or "").casefold()
    for key, value in updates.items():
        setattr(filament, key, value)
    if "material_type" in updates and previous_material != (filament.material_type or "").casefold():
        removed = await clear_bambu_idx_for_filament(db, filament.id)
        if removed:
            logger.info(
                "Cleared %s bambu_idx row(s) after filament %s changed material",
                removed,
                filament.id,
            )

    await db.commit()
    await db.refresh(filament)
    await event_bus.publish({"event": "filaments_changed"})
    return filament


@router_filaments.put(
    "/{filament_id}/colors", response_model=list[FilamentColorResponse]
)
async def replace_filament_colors(
    filament_id: int,
    data: FilamentColorsReplace,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    """Replace all color assignments for a filament (spec: PUT /filaments/{id}/colors)."""
    result = await db.execute(select(Filament).where(Filament.id == filament_id))
    filament = result.scalar_one_or_none()
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Filament not found"},
        )

    # Update color_mode and multi_color_style on the filament
    filament.color_mode = data.color_mode
    filament.multi_color_style = data.multi_color_style

    # Delete existing filament_colors
    await db.execute(
        delete(FilamentColor).where(FilamentColor.filament_id == filament_id)
    )

    await db.flush()

    # Create new color entries
    new_colors = []
    for entry in data.colors:
        fc = FilamentColor(
            filament_id=filament_id,
            color_id=entry.color_id,
            position=entry.position,
            display_name_override=entry.display_name_override,
        )
        db.add(fc)
        new_colors.append(fc)

    try:
        await db.commit()
    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=400,
            detail={"code": "color_update_failed", "message": str(e)},
        )
    await event_bus.publish({"event": "filaments_changed"})

    # Reload with color relationships
    result = await db.execute(
        select(FilamentColor)
        .where(FilamentColor.filament_id == filament_id)
        .options(selectinload(FilamentColor.color))
        .order_by(FilamentColor.position)
    )
    return result.scalars().all()


@router_filaments.delete("/{filament_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_filament(
    filament_id: int,
    db: DBSession,
    principal=RequirePermission("filaments:delete"),
    force: bool = False,
):
    result = await db.execute(select(Filament).where(Filament.id == filament_id))
    filament = result.scalar_one_or_none()
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Filament not found"},
        )

    from app.models import Spool

    result = await db.execute(
        select(Spool).where(Spool.filament_id == filament_id).limit(1)
    )
    if result.scalar_one_or_none():
        if not force:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "conflict",
                    "message": "Filament has spools, cannot delete without force flag",
                },
            )
        else:
            # Force delete all spools associated with this filament
            spools_result = await db.execute(
                select(Spool).where(Spool.filament_id == filament_id)
            )
            doomed_spools = spools_result.scalars().all()
            await preserve_spool_statistics(db, [s.id for s in doomed_spools])
            for s in doomed_spools:
                await db.delete(s)

    await db.delete(filament)
    await db.commit()
    await event_bus.publish({"event": "filaments_changed"})


class DefaultFilamentSlicerProfileBody(BaseModel):
    base_name: str = Field(..., min_length=1)
    apply_to_existing: bool = False


class ModelFilamentSlicerProfileBody(BaseModel):
    base_name: str | None = None
    clear_override: bool = False


@router_filaments.post("/{filament_id}/slicer-profile/default")
@router_filaments.put("/{filament_id}/slicer-profile/default")
async def set_filament_default_slicer_profile(
    filament_id: int,
    body: DefaultFilamentSlicerProfileBody,
    request: Request,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    """Set default Bambu cloud slicer profile for a filament."""
    if not _is_primary_worker():
        return await _proxy_to_primary(
            request,
            method="POST",
            path=f"/api/v1/filaments/{filament_id}/slicer-profile/default",
            json_body=body.model_dump(),
        )
    filament = await db.get(Filament, filament_id)
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Filament not found"},
        )
    _printer_id, driver = await pick_bambuddy_driver(db)
    method = getattr(driver, "set_default_filament_profile", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported",
                "message": "Driver does not support default slicer profiles",
            },
        )
    result = await method(
        int(filament_id),
        base_name=body.base_name.strip(),
        apply_to_existing=body.apply_to_existing,
    )
    return result


@router_filaments.post("/{filament_id}/slicer-profile/models/{model}")
@router_filaments.put("/{filament_id}/slicer-profile/models/{model}")
async def set_filament_model_slicer_profile(
    filament_id: int,
    model: str,
    body: ModelFilamentSlicerProfileBody,
    request: Request,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    """Set or clear a per-model slicer profile override on a filament."""
    if not _is_primary_worker():
        return await _proxy_to_primary(
            request,
            method="POST",
            path=f"/api/v1/filaments/{filament_id}/slicer-profile/models/{model}",
            json_body=body.model_dump(),
        )
    filament = await db.get(Filament, filament_id)
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Filament not found"},
        )
    _printer_id, driver = await pick_bambuddy_driver(db)
    method = getattr(driver, "set_filament_profile_for_model", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported",
                "message": "Driver does not support per-model slicer profiles",
            },
        )
    if body.clear_override:
        result = await method(
            int(filament_id), model.strip().upper(), clear_override=True
        )
    else:
        if not body.base_name or not body.base_name.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "invalid_params",
                    "message": "base_name is required",
                },
            )
        result = await method(
            int(filament_id),
            model.strip().upper(),
            base_name=body.base_name.strip(),
            link_others=False,
        )
    return result
