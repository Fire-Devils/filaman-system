from collections.abc import Collection
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import DBSession, PrincipalDep, RequirePermission
from app.api.v1.printers import (
    pick_bambuddy_driver,
    _is_primary_worker,
    _proxy_to_primary,
)
from app.core.cache import response_cache
from app.core.db_utils import get_next_available_id, get_next_available_ids
from app.api.v1.schemas import PaginatedResponse
from app.api.v1.schemas_spool import (
    AdjustmentRequest,
    BulkSpoolDeleteRequest,
    BulkDryRequest,
    BulkSpoolUpdateRequest,
    BulkStatusChangeRequest,
    ConsumptionRequest,
    DeviceMeasurementRequest,
    DryRequest,
    LocationBulkDelete,
    LocationBulkResult,
    LocationBulkTypeUpdate,
    LocationCreate,
    LocationResponse,
    LocationUpdate,
    MeasurementRequest,
    MoveLocationRequest,
    SpoolBulkCreate,
    SpoolCreate,
    SpoolEventColor,
    SpoolEventResponse,
    SpoolResponse,
    SpoolMetrics,
    SpoolValuation,
    SpoolStatusResponse,
    SpoolUpdate,
    StatusChangeRequest,
)
from app.api.v1.schemas_filament import ColorFilterStop
from app.api.v1.schemas_device import SpoolFullResponse, SpoolFullUserRequest
from app.core.event_bus import event_bus
from app.services.custom_field_values import (
    merge_custom_fields,
    normalize_custom_field_values,
    validate_custom_field_values,
)
from app.services.spool_deletion import SPOOL_DELETED_EVENT, preserve_spool_statistics
from app.services.color_search import filament_color_filter, filament_color_range_filter, filament_has_named_color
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
from app.services.custom_field_search import (
    any_custom_field_matches,
    searchable_custom_field_keys,
)
from app.services.spool_service import (
    OPENING_STATUS_KEYS,
    SpoolEventLogError,
    SpoolFullRuleError,
    SpoolService,
)
from app.services.spool_metrics import spool_metric_expressions
from app.utils.query_params import parse_multi_int, parse_multi_str


async def _reject_driver_managed_create_location(
    db: AsyncSession, spool_data: dict, *, for_move: bool = False
) -> None:
    """Refuse to claim an AMS/slot location while creating or duplicating.

    Driver-managed locations (see `Location.is_driver_managed`) may only be
    claimed by the driver itself, after the spool was physically placed. The
    update endpoints are deliberately not guarded — that is the path drivers
    use to assign and release slots.
    """
    loc_id = spool_data.get("location_id")
    if not loc_id:
        return
    result = await db.execute(select(Location).where(Location.id == loc_id))
    location = result.scalar_one_or_none()
    if location is not None and location.is_driver_managed:
        if for_move:
            message = (
                f"Location {location.name!r} is an AMS slot managed by a printer "
                "driver. Assign the spool via the printer slot instead."
            )
        else:
            message = (
                f"Location {location.name!r} is managed by a printer driver "
                "and is assigned when the driver detects a spool in that "
                "slot. Create the spool without a location instead."
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "driver_managed_location",
                "message": message,
                "location_id": location.id,
            },
        )


router_locations = APIRouter(prefix="/locations", tags=["locations"])

# Offered in the UI out of the box. Anything else is a user write-in.
BUILTIN_LOCATION_TYPES = ("AMS", "Storage")
DRIVER_MANAGED_DEFAULT_TYPE = "AMS"


async def _normalize_location_type(
    db: AsyncSession,
    value: str | None,
    exclude_ids: Collection[int] = (),
) -> str | None:
    """Trim the type and reuse an existing spelling, so "storage" typed into
    the write-in box lands in the same bucket as "Storage"."""
    if value is None:
        return None
    value = value.strip()[:50]
    if not value:
        return None
    folded = value.casefold()
    for builtin in BUILTIN_LOCATION_TYPES:
        if builtin.casefold() == folded:
            return builtin
    stmt = (
        select(Location.location_type)
        .where(Location.location_type.isnot(None))
        .distinct()
        .order_by(Location.location_type)
    )
    if exclude_ids:
        stmt = stmt.where(Location.id.notin_(exclude_ids))
    existing = (await db.execute(stmt)).scalars().all()
    for candidate in existing:
        if candidate and candidate.casefold() == folded:
            return candidate
    return value


def _is_ams_type(value: str | None) -> bool:
    return bool(value) and value.casefold() == DRIVER_MANAGED_DEFAULT_TYPE.casefold()


def _format_location_names(names: Collection[str]) -> str:
    shown = ", ".join(repr(name) for name in list(names)[:5])
    extra = len(names) - 5
    if extra > 0:
        shown = f"{shown} (+{extra})"
    return shown


def _reject_changing_driver_managed_type(
    locations: Collection[Location], new_type: str | None
) -> None:
    """Printer-managed slots are AMS. Their type cannot be changed to or from AMS."""
    managed = [loc.name for loc in locations if loc.is_driver_managed]
    if not managed:
        return
    # An explicit AMS write is a no-op for these slots (and repairs a stored
    # non-AMS value from before the type was locked).
    if _is_ams_type(new_type):
        return
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "code": "driver_managed_type_locked",
            "message": f"Printer-managed locations cannot change type: {_format_location_names(managed)}",
        },
    )


def _effective_location_type(location: Location) -> str | None:
    # Printer-managed slots are AMS even when the stored column is empty or was
    # edited to something else before the type was locked.
    if location.is_driver_managed:
        return DRIVER_MANAGED_DEFAULT_TYPE
    if location.location_type:
        return location.location_type
    return None


def _location_response(location: Location, spool_count: int = 0) -> LocationResponse:
    return LocationResponse(
        id=location.id,
        name=location.name,
        identifier=location.identifier,
        location_type=_effective_location_type(location),
        custom_fields=location.custom_fields,
        airtight=location.airtight,
        spool_count=spool_count,
    )


@router_locations.get("", response_model=PaginatedResponse[LocationResponse])
async def list_locations(
    db: DBSession,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    # Query Locations with Spool Count
    stmt = (
        select(Location, func.count(Spool.id).label("spool_count"))
        .outerjoin(
            Spool,
            (Spool.location_id == Location.id)
            & (
                Spool.status_id
                != select(SpoolStatus.id)
                .where(SpoolStatus.key == "archived")
                .scalar_subquery()
            ),
        )
        .group_by(Location.id)
        .order_by(Location.name)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(stmt)
    rows = result.all()

    items = [_location_response(loc, count) for loc, count in rows]

    count_result = await db.execute(select(func.count()).select_from(Location))
    total = count_result.scalar() or 0

    return PaginatedResponse(items=items, page=page, page_size=page_size, total=total)


@router_locations.post(
    "", response_model=LocationResponse, status_code=status.HTTP_201_CREATED
)
async def create_location(
    data: LocationCreate,
    db: DBSession,
    principal=RequirePermission("locations:create"),
):
    values = data.model_dump()
    values["location_type"] = await _normalize_location_type(db, values.get("location_type"))
    location = Location(**values)
    db.add(location)
    await db.commit()
    await db.refresh(location)
    await event_bus.publish({"event": "locations_changed"})
    return _location_response(location)


@router_locations.patch("/bulk", response_model=LocationBulkResult)
async def bulk_update_location_type(
    data: LocationBulkTypeUpdate,
    db: DBSession,
    principal=RequirePermission("locations:update"),
):
    ids = list(dict.fromkeys(data.location_ids))
    location_type = await _normalize_location_type(db, data.location_type, exclude_ids=ids)
    result = await db.execute(select(Location).where(Location.id.in_(ids)))
    found = {loc.id: loc for loc in result.scalars()}
    updated: list[int] = []
    skipped: list[int] = []
    for loc_id in ids:
        loc = found.get(loc_id)
        if loc is None:
            continue
        if loc.is_driver_managed and not _is_ams_type(location_type):
            skipped.append(loc_id)
            continue
        loc.location_type = location_type
        updated.append(loc_id)
    if updated:
        await db.commit()
        await event_bus.publish({"event": "locations_changed"})
    return LocationBulkResult(
        updated=updated,
        skipped=skipped,
        not_found=[i for i in ids if i not in found],
    )


async def _detach_spools_from_locations(db, location_ids: list[int], principal) -> None:
    """Move every spool at these locations to "no location", one event each."""
    result = await db.execute(select(Spool).where(Spool.location_id.in_(location_ids)))
    service = SpoolService(db)
    now = datetime.now(timezone.utc)
    for spool in result.scalars().all():
        await service.move_location(
            spool,
            None,
            now,
            principal=principal,
            source="system",
            note="Location deleted",
            commit=False,
        )


@router_locations.delete("/bulk", response_model=LocationBulkResult)
async def bulk_delete_locations(
    data: LocationBulkDelete,
    db: DBSession,
    principal=RequirePermission("locations:delete"),
):
    ids = list(dict.fromkeys(data.location_ids))
    result = await db.execute(select(Location).where(Location.id.in_(ids)))
    found = {loc.id: loc for loc in result.scalars()}

    archived_status_id = (
        select(SpoolStatus.id).where(SpoolStatus.key == "archived").scalar_subquery()
    )
    busy_result = await db.execute(
        select(Spool.location_id)
        .where(Spool.location_id.in_(list(found)))
        .where(or_(Spool.status_id != archived_status_id, archived_status_id.is_(None)))
        .distinct()
    )
    busy = set(busy_result.scalars())
    if found:
        printer_rows = await db.execute(
            select(Printer.location_id).where(Printer.location_id.in_(list(found)))
        )
        # A printer pointing at this location would otherwise lose that link when
        # the row is deleted. Keep the location and report it with the rest.
        busy.update(row for row in printer_rows.scalars() if row is not None)
    deletable = [i for i in ids if i in found and i not in busy]

    if deletable:
        # Only archived spools can still point here. Move them through the event
        # log so a rewind of their history stays exact.
        await _detach_spools_from_locations(db, deletable, principal)
        for location_id in deletable:
            await db.delete(found[location_id])
        await db.commit()
        await event_bus.publish({"event": "locations_changed"})

    return LocationBulkResult(
        deleted=deletable,
        skipped=[i for i in ids if i in busy],
        not_found=[i for i in ids if i not in found],
    )


@router_locations.get("/{location_id}", response_model=LocationResponse)
async def get_location(location_id: int, db: DBSession, principal: PrincipalDep):
    result = await db.execute(select(Location).where(Location.id == location_id))
    location = result.scalar_one_or_none()
    if not location:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Location not found"},
        )
    return _location_response(location)


@router_locations.patch("/{location_id}", response_model=LocationResponse)
async def update_location(
    location_id: int,
    data: LocationUpdate,
    db: DBSession,
    principal=RequirePermission("locations:update"),
):
    result = await db.execute(select(Location).where(Location.id == location_id))
    location = result.scalar_one_or_none()
    if not location:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Location not found"},
        )

    values = data.model_dump(exclude_unset=True)
    if values.get("airtight") is None:
        values.pop("airtight", None)
    if "location_type" in values:
        values["location_type"] = await _normalize_location_type(
            db, values["location_type"], exclude_ids=(location_id,)
        )
        _reject_changing_driver_managed_type((location,), values["location_type"])
    if location.is_driver_managed and "identifier" in values:
        incoming = values["identifier"].strip() if isinstance(values["identifier"], str) else None
        incoming = incoming or None
        if incoming != location.identifier:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "driver_managed_identifier",
                    "message": (
                        f"Location {location.name!r} is managed by a printer driver. "
                        "Its identifier is set by the driver and cannot be changed."
                    ),
                },
            )
        values["identifier"] = location.identifier
    for key, value in values.items():
        setattr(location, key, value)

    await db.commit()
    await db.refresh(location)
    await event_bus.publish({"event": "locations_changed"})
    return _location_response(location)


@router_locations.delete("/{location_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_location(
    location_id: int,
    db: DBSession,
    principal=RequirePermission("locations:delete"),
):
    result = await db.execute(select(Location).where(Location.id == location_id))
    location = result.scalar_one_or_none()
    if not location:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Location not found"},
        )

    # Only active spools block deletion — archived spools are not counted in the
    # location's spool_count either (see list_locations), so a location shown as
    # empty must also be deletable.
    archived_status_id = (
        select(SpoolStatus.id).where(SpoolStatus.key == "archived").scalar_subquery()
    )
    result = await db.execute(
        select(Spool)
        .where(Spool.location_id == location_id)
        .where(
            or_(
                Spool.status_id != archived_status_id,
                # No "archived" status seeded — treat every spool as blocking
                archived_status_id.is_(None),
            )
        )
        .limit(1)
    )
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "conflict",
                "message": "Location has spools, cannot delete",
            },
        )

    printer_hit = await db.execute(
        select(Printer.id).where(Printer.location_id == location_id).limit(1)
    )
    if printer_hit.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "conflict",
                "message": "Location is assigned to a printer, cannot delete",
            },
        )

    # Detach archived spools so the FK does not block the delete
    await _detach_spools_from_locations(db, [location_id], principal)

    await db.delete(location)
    await db.commit()
    await event_bus.publish({"event": "locations_changed"})


router_spools = APIRouter(prefix="/spools", tags=["spools"])


class SpoolFilterOption(BaseModel):
    value: str
    label: str


class SpoolColorFilterOption(SpoolFilterOption):
    color_hexes: list[str]
    color_stops: list[ColorFilterStop]


class SpoolFilterScope(BaseModel):
    manufacturers: list[SpoolFilterOption]
    materials: list[str]
    subgroups: list[str]
    locations: list[SpoolFilterOption]
    has_empty_location: bool
    colors: list[SpoolColorFilterOption]
    has_empty_colors: bool


class SpoolFilterOptionsResponse(BaseModel):
    used_status_ids: list[int]
    by_status: dict[str, SpoolFilterScope]


@router_spools.get("/statuses", response_model=list[SpoolStatusResponse])
async def list_spool_statuses(
    db: DBSession,
    principal: PrincipalDep,
):
    cached = response_cache.get("spool_statuses")
    if cached is not None:
        return cached

    result = await db.execute(select(SpoolStatus).order_by(SpoolStatus.sort_order))
    items = result.scalars().all()

    serialized = [SpoolStatusResponse.model_validate(s) for s in items]
    response_cache.set("spool_statuses", serialized, ttl=600)
    return serialized


@router_spools.get("/filter-options", response_model=SpoolFilterOptionsResponse)
async def list_spool_filter_options(db: DBSession, principal: PrincipalDep):
    """Return spool-backed categorical values grouped by status in one query."""
    result = await db.execute(
        select(
            Spool.status_id,
            Filament.manufacturer_id,
            Manufacturer.name,
            Filament.material_type,
            Filament.material_subgroup,
            Spool.location_id,
            Location.name,
            Color.name,
            Color.hex_code,
            Color.id,
            filament_has_named_color(),
        )
        .join(Filament, Filament.id == Spool.filament_id)
        .join(Manufacturer, Manufacturer.id == Filament.manufacturer_id)
        .outerjoin(Location, Location.id == Spool.location_id)
        .outerjoin(FilamentColor, FilamentColor.filament_id == Filament.id)
        .outerjoin(Color, Color.id == FilamentColor.color_id)
        .distinct()
    )

    scopes: dict[int, dict[str, Any]] = {}
    for (
        status_id,
        manufacturer_id,
        manufacturer_name,
        material,
        subgroup,
        location_id,
        location_name,
        color_name,
        color_hex,
        color_id,
        has_named_color,
    ) in result.all():
        scope = scopes.setdefault(
            status_id,
            {
                "manufacturers": {},
                "materials": set(),
                "subgroups": set(),
                "locations": {},
                "has_empty_location": False,
                "colors": {},
                "has_empty_colors": False,
            },
        )
        scope["manufacturers"][manufacturer_id] = manufacturer_name
        if material:
            scope["materials"].add(material)
        if subgroup:
            scope["subgroups"].add(subgroup)
        if location_id is None:
            scope["has_empty_location"] = True
        else:
            scope["locations"][location_id] = location_name
        if color_name:
            scope["colors"].setdefault(color_name, set()).add((color_hex, color_id))
        if not has_named_color:
            scope["has_empty_colors"] = True

    by_status: dict[str, SpoolFilterScope] = {}
    for status_id, scope in scopes.items():
        by_status[str(status_id)] = SpoolFilterScope(
            manufacturers=[
                SpoolFilterOption(value=str(option_id), label=label)
                for option_id, label in sorted(
                    scope["manufacturers"].items(), key=lambda item: item[1].casefold()
                )
            ],
            materials=sorted(scope["materials"], key=str.casefold),
            subgroups=sorted(scope["subgroups"], key=str.casefold),
            locations=[
                SpoolFilterOption(value=str(option_id), label=label)
                for option_id, label in sorted(
                    scope["locations"].items(), key=lambda item: item[1].casefold()
                )
            ],
            has_empty_location=scope["has_empty_location"],
            colors=[
                SpoolColorFilterOption(
                    value=name,
                    label=name,
                    color_hexes=sorted({hex_code for hex_code, _ in stops if hex_code}),
                    color_stops=[ColorFilterStop(id=color_id, hex=hex_code) for hex_code, color_id in sorted(stops)],
                )
                for name, stops in sorted(
                    scope["colors"].items(), key=lambda item: item[0].casefold()
                )
            ],
            has_empty_colors=scope["has_empty_colors"],
        )

    payload = SpoolFilterOptionsResponse(
        used_status_ids=sorted(scopes),
        by_status=by_status,
    )
    return payload


@router_spools.get("", response_model=PaginatedResponse[SpoolResponse])
async def list_spools(
    db: DBSession,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    filament_id: list[str] | None = Query(None),
    status_id: list[str] | None = Query(None),
    location_id: list[str] | None = Query(None),
    location_unassigned: bool = Query(False),
    manufacturer_id: list[str] | None = Query(None),
    color_name: list[str] | None = Query(None),
    color_id: list[int] | None = Query(None),
    color_unassigned: bool = Query(False),
    type: list[str] | None = Query(None),
    material_subgroup: list[str] | None = Query(None),
    is_refill: bool | None = Query(None),
    include_archived: bool = Query(False),
    include_metrics: bool = Query(False),
    include_valuation: bool = Query(False),
    low_or_empty: bool = False,
    remaining_percent_min: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    remaining_percent_max: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    remaining_length_m_min: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    remaining_length_m_max: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    search: str | None = Query(None, max_length=200),
    sort_by: str = Query(
        "id",
        pattern="^(id|filament_id|status_id|location_id|remaining_weight_g|purchase_date|purchase_price|last_used_at|created_at|lot_number|initial_total_weight_g|empty_spool_weight_g|manufacturer|material|material_subgroup|mfr_color|remaining_percent|remaining_length_m|effective_remaining_weight_g|remaining_value)$",
    ),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
):
    # -- Build filter conditions (shared between data query and count query) --
    include_metrics = include_metrics or include_valuation
    metrics = spool_metric_expressions(db.get_bind().dialect.name, include_valuation=include_valuation or sort_by == "remaining_value")
    bounds = {
        "remaining_percent": (remaining_percent_min, remaining_percent_max),
        "remaining_length_m": (remaining_length_m_min, remaining_length_m_max),
    }
    metrics_used = include_metrics or sort_by in metrics or any(
        value is not None for pair in bounds.values() for value in pair
    )
    conditions = []
    if low_or_empty:
        conditions.append(or_(
            Spool.remaining_weight_g <= 0,
            Spool.remaining_weight_g <= Spool.low_weight_threshold_g,
        ))
    for key, (minimum, maximum) in bounds.items():
        if minimum is not None:
            conditions.append(metrics[key] >= minimum)
        if maximum is not None:
            conditions.append(metrics[key] <= maximum)
    needs_filament_join = metrics_used
    needs_status_join = False
    needs_manufacturer_join = False
    filament_ids = parse_multi_int(filament_id, "filament_id")
    status_ids = parse_multi_int(status_id, "status_id")
    location_ids = parse_multi_int(location_id, "location_id")
    manufacturer_ids = parse_multi_int(manufacturer_id, "manufacturer_id")
    material_types = parse_multi_str(type, "type")
    material_subgroups = parse_multi_str(material_subgroup, "material_subgroup")
    color_condition = filament_color_filter(color_name, color_unassigned, db.get_bind().dialect.name, color_ids=color_id)
    if color_condition is not None:
        conditions.append(color_condition)
        needs_filament_join = True

    if manufacturer_ids:
        conditions.append(Filament.manufacturer_id.in_(manufacturer_ids))
        needs_filament_join = True
    if filament_ids:
        conditions.append(Spool.filament_id.in_(filament_ids))
    if material_types:
        conditions.append(Filament.material_type.in_(material_types))
        needs_filament_join = True
    if material_subgroups:
        conditions.append(Filament.material_subgroup.in_(material_subgroups))
        needs_filament_join = True
    if is_refill is not None:
        conditions.append(Spool.is_refill.is_(is_refill))

    if include_archived:
        if status_ids:
            conditions.append(Spool.status_id.in_(status_ids))
        # else: no filter — include all spools (archived + non-archived)
    elif status_ids:
        conditions.append(Spool.status_id.in_(status_ids))
    else:
        conditions.append(SpoolStatus.key != "archived")
        needs_status_join = True

    if location_ids and location_unassigned:
        conditions.append(or_(Spool.location_id.in_(location_ids), Spool.location_id.is_(None)))
    elif location_ids:
        conditions.append(Spool.location_id.in_(location_ids))
    elif location_unassigned:
        conditions.append(Spool.location_id.is_(None))

    if search:
        search_term = f"%{search}%"
        # RFID: match either slot and ignore common hex separators, without
        # changing the spelling stored in either column.
        compact_term = f"%{search.replace(':', '').replace('-', '').replace(' ', '')}%"
        compact_primary = func.replace(
            func.replace(func.replace(Spool.rfid_uid, ":", ""), "-", ""), " ", ""
        )
        compact_secondary = func.replace(
            func.replace(func.replace(Spool.rfid_uid_2, ":", ""), "-", ""), " ", ""
        )
        or_conditions = [
            Filament.designation.ilike(search_term),
            Filament.material_type.ilike(search_term),
            Filament.manufacturer_color_name.ilike(search_term),
            Manufacturer.name.ilike(search_term),
            Spool.lot_number.ilike(search_term),
            Spool.rfid_uid.ilike(search_term),
            Spool.rfid_uid_2.ilike(search_term),
            compact_primary.ilike(compact_term),
            compact_secondary.ilike(compact_term),
        ]

        if include_metrics:
            or_conditions.extend(cast(func.round(value), String).ilike(search_term) for value in metrics.values())

        # Match on the spool ID (optionally entered with a leading '#')
        id_search = search.strip().lstrip("#").strip()
        if id_search.isdigit() and len(id_search) <= 18:
            or_conditions.append(Spool.id == int(id_search))

        # Match on the *values* of extra fields — never on the field keys. A
        # field counts whether it is defined system-wide, only on the record
        # (custom_field_definitions) or not at all, and filament fields count
        # too because the filament is already joined here (issue #147).
        dialect = db.get_bind().dialect.name
        for column, table, target_type in (
            (Spool.custom_fields, "spools", "spool"),
            (Filament.custom_fields, "filaments", "filament"),
        ):
            keys = await searchable_custom_field_keys(
                db, table=table, target_type=target_type
            )
            match = any_custom_field_matches(column, keys, search, dialect=dialect)
            if match is not None:
                or_conditions.append(match)

        conditions.append(or_(*or_conditions))
        needs_filament_join = True
        needs_manufacturer_join = True

    # Sorting — resolve virtual sort keys to joined columns
    # (must run BEFORE building JOINs so that the flags are correct)
    if sort_by in metrics:
        sort_column = metrics[sort_by]
    elif sort_by == "manufacturer":
        sort_column = Manufacturer.name
        needs_filament_join = True
        needs_manufacturer_join = True
    elif sort_by == "material":
        sort_column = Filament.material_type
        needs_filament_join = True
    elif sort_by == "material_subgroup":
        sort_column = Filament.material_subgroup
        needs_filament_join = True
    elif sort_by == "mfr_color":
        sort_column = Filament.manufacturer_color_name
        needs_filament_join = True
    else:
        sort_column = getattr(Spool, sort_by, Spool.id)
    order = sort_column.asc() if sort_order == "asc" else sort_column.desc()
    tie_breaker = Spool.id.asc() if sort_order == "asc" else Spool.id.desc()

    # -- Data query --
    query = select(Spool)
    if include_metrics:
        query = query.add_columns(*(value for key, value in metrics.items() if key != "remaining_value" or include_valuation))
    if needs_filament_join or needs_manufacturer_join:
        query = query.join(Filament, Spool.filament_id == Filament.id, isouter=metrics_used)
    if needs_manufacturer_join:
        query = query.join(
            Manufacturer, Filament.manufacturer_id == Manufacturer.id, isouter=True
        )
    if needs_status_join:
        query = query.join(SpoolStatus, Spool.status_id == SpoolStatus.id)

    for cond in conditions:
        query = query.where(cond)

    query = (
        query.options(
            selectinload(Spool.filament).selectinload(Filament.manufacturer),
            selectinload(Spool.filament)
            .selectinload(Filament.filament_colors)
            .selectinload(FilamentColor.color),
            selectinload(Spool.status), selectinload(Spool.location),
        )
        .order_by(*(
            [sort_column.is_(None).asc(), order, Spool.id.asc()]
            if sort_by in metrics else [order, tie_breaker]
        ))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    result = await db.execute(query)
    items = (
        [_spool_with_metrics(*row) for row in result.unique().all()]
        if include_metrics else list(result.scalars().unique().all())
    )

    # -- Count query (same filters, no eager loading / pagination) --
    count_query = select(func.count()).select_from(Spool)
    if needs_filament_join or needs_manufacturer_join:
        count_query = count_query.join(Filament, Spool.filament_id == Filament.id, isouter=metrics_used)
    if needs_manufacturer_join:
        count_query = count_query.join(
            Manufacturer, Filament.manufacturer_id == Manufacturer.id, isouter=True
        )
    if needs_status_join:
        count_query = count_query.join(SpoolStatus, Spool.status_id == SpoolStatus.id)

    for cond in conditions:
        count_query = count_query.where(cond)

    count_result = await db.execute(count_query)
    total = count_result.scalar() or 0

    return PaginatedResponse(items=items, page=page, page_size=page_size, total=total)


async def _apply_initial_opened_at(db: AsyncSession, spool_data: dict[str, Any]) -> None:
    """Spools created already opened/active/drying start their moisture clock now."""
    if spool_data.get("status_id") is None:
        return
    if spool_data.get("opened_at") is not None and spool_data.get("stocked_in_at") is not None:
        return
    created_status = await db.get(SpoolStatus, spool_data["status_id"])
    if created_status is not None and created_status.key in OPENING_STATUS_KEYS:
        now = datetime.now(timezone.utc)
        if spool_data.get("opened_at") is None:
            spool_data["opened_at"] = now
        if spool_data.get("stocked_in_at") is None:
            spool_data["stocked_in_at"] = now


async def _apply_initial_archived_at(db: AsyncSession, spool_data: dict[str, Any]) -> None:
    """Spools created directly as archived get their archive date now (no event)."""
    spool_data.pop("archived_at", None)
    if spool_data.get("status_id") is None:
        return
    created_status = await db.get(SpoolStatus, spool_data["status_id"])
    if created_status is not None and created_status.key == "archived":
        spool_data["archived_at"] = datetime.now(timezone.utc)


@router_spools.post(
    "", response_model=SpoolResponse, status_code=status.HTTP_201_CREATED
)
async def create_spool(
    data: SpoolCreate,
    db: DBSession,
    principal=RequirePermission("spools:create"),
):
    result = await db.execute(select(Filament).where(Filament.id == data.filament_id))
    filament = result.scalar_one_or_none()
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "validation_error", "message": "Filament not found"},
        )

    if data.status_id:
        result = await db.execute(
            select(SpoolStatus).where(SpoolStatus.id == data.status_id)
        )
    else:
        result = await db.execute(select(SpoolStatus).where(SpoolStatus.key == "new"))
    status_obj = result.scalar_one_or_none()
    if not status_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "validation_error", "message": "Status not found"},
        )

    spool_data = data.model_dump()

    await _reject_driver_managed_create_location(db, spool_data)

    # Cascade fields from Filament if not provided
    if spool_data.get("empty_spool_weight_g") is None:
        spool_data["empty_spool_weight_g"] = (
            filament.default_spool_weight_g
            if filament.default_spool_weight_g is not None
            else 250
        )

    if spool_data.get("spool_outer_diameter_mm") is None:
        spool_data["spool_outer_diameter_mm"] = (
            filament.spool_outer_diameter_mm
            if filament.spool_outer_diameter_mm is not None
            else 200
        )

    if spool_data.get("spool_width_mm") is None:
        spool_data["spool_width_mm"] = (
            filament.spool_width_mm if filament.spool_width_mm is not None else 65
        )

    if spool_data.get("spool_material") is None:
        spool_data["spool_material"] = filament.spool_material

    # Calculate remaining_weight_g from initial_total_weight_g - empty_spool_weight_g
    # when no explicit value was provided (new spool with no usage yet)
    if spool_data.get("remaining_weight_g") is None:
        itw = spool_data.get("initial_total_weight_g")
        esw = spool_data.get("empty_spool_weight_g")
        if itw is not None and esw is not None:
            spool_data["remaining_weight_g"] = max(itw - esw, 0)

    if "status_id" not in spool_data or spool_data["status_id"] is None:
        spool_data["status_id"] = status_obj.id
    await _apply_initial_opened_at(db, spool_data)
    await _apply_initial_archived_at(db, spool_data)

    # RFID slots go through the service: stored as submitted, compared
    # without regard to hex spelling, and stolen from any other owner.
    rfid_primary = spool_data.pop("rfid_uid", None)
    rfid_secondary = spool_data.pop("rfid_uid_2", None)

    next_id = await get_next_available_id(db, Spool)
    spool = Spool(id=next_id, **spool_data)
    db.add(spool)
    await db.flush()
    if rfid_primary or rfid_secondary:
        await SpoolService(db).set_rfid_uids(
            spool, rfid_uid=rfid_primary, rfid_uid_2=rfid_secondary
        )
    await db.commit()
    await event_bus.publish({"event": "spools_changed"})

    # Reload with relationships for schema validation
    result = await db.execute(
        select(Spool)
        .where(Spool.id == spool.id)
        .options(
            selectinload(Spool.filament).selectinload(Filament.manufacturer),
            selectinload(Spool.filament)
            .selectinload(Filament.filament_colors)
            .selectinload(FilamentColor.color),
        )
    )
    return result.scalar_one()


@router_spools.post(
    "/bulk", response_model=list[SpoolResponse], status_code=status.HTTP_201_CREATED
)
async def create_spools_bulk(
    data: SpoolBulkCreate,
    db: DBSession,
    principal=RequirePermission("spools:create"),
):
    result = await db.execute(select(Filament).where(Filament.id == data.filament_id))
    filament = result.scalar_one_or_none()
    if not filament:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "validation_error", "message": "Filament not found"},
        )

    if data.status_id:
        result = await db.execute(
            select(SpoolStatus).where(SpoolStatus.id == data.status_id)
        )
    else:
        result = await db.execute(select(SpoolStatus).where(SpoolStatus.key == "new"))
    status_obj = result.scalar_one_or_none()
    if not status_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "validation_error", "message": "Status not found"},
        )

    spool_data = data.model_dump(exclude={"quantity"})

    await _reject_driver_managed_create_location(db, spool_data)

    # Cascade fields from Filament if not provided
    if spool_data.get("empty_spool_weight_g") is None:
        spool_data["empty_spool_weight_g"] = (
            filament.default_spool_weight_g
            if filament.default_spool_weight_g is not None
            else 250
        )
    if spool_data.get("spool_outer_diameter_mm") is None:
        spool_data["spool_outer_diameter_mm"] = (
            filament.spool_outer_diameter_mm
            if filament.spool_outer_diameter_mm is not None
            else 200
        )
    if spool_data.get("spool_width_mm") is None:
        spool_data["spool_width_mm"] = (
            filament.spool_width_mm if filament.spool_width_mm is not None else 65
        )
    if spool_data.get("spool_material") is None:
        spool_data["spool_material"] = filament.spool_material

    # Calculate remaining_weight_g from initial_total_weight_g - empty_spool_weight_g
    # when no explicit value was provided (new spool with no usage yet)
    if spool_data.get("remaining_weight_g") is None:
        itw = spool_data.get("initial_total_weight_g")
        esw = spool_data.get("empty_spool_weight_g")
        if itw is not None and esw is not None:
            spool_data["remaining_weight_g"] = max(itw - esw, 0)

    if "status_id" not in spool_data or spool_data["status_id"] is None:
        spool_data["status_id"] = status_obj.id
    await _apply_initial_opened_at(db, spool_data)
    await _apply_initial_archived_at(db, spool_data)

    # Unique fields cannot be duplicated across multiple spools
    rfid_primary = spool_data.pop("rfid_uid", None)
    rfid_secondary = spool_data.pop("rfid_uid_2", None)
    if data.quantity > 1:
        rfid_primary = None
        rfid_secondary = None
        spool_data["external_id"] = None

    next_ids = await get_next_available_ids(db, Spool, data.quantity)
    spool_ids = []
    try:
        created: list[Spool] = []
        for i in range(data.quantity):
            spool = Spool(id=next_ids[i], **spool_data.copy())
            db.add(spool)
            created.append(spool)
            spool_ids.append(next_ids[i])

        await db.flush()
        if rfid_primary or rfid_secondary:
            await SpoolService(db).set_rfid_uids(
                created[0], rfid_uid=rfid_primary, rfid_uid_2=rfid_secondary
            )
        await db.commit()
    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "bulk_create_error", "message": str(e)},
        )
    await event_bus.publish({"event": "spools_changed"})

    # Reload all spools with relationships
    result = await db.execute(
        select(Spool)
        .where(Spool.id.in_(spool_ids))
        .options(
            selectinload(Spool.filament).selectinload(Filament.manufacturer),
            selectinload(Spool.filament)
            .selectinload(Filament.filament_colors)
            .selectinload(FilamentColor.color),
        )
    )
    return result.scalars().all()


@router_spools.patch("/bulk", status_code=status.HTTP_200_OK)
async def update_spools_bulk(
    data: BulkSpoolUpdateRequest,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    """Bulk update fields on multiple spools (location, threshold, empty weight, price)."""
    result = await db.execute(
        select(Spool)
        .where(Spool.id.in_(data.spool_ids))
        .options(selectinload(Spool.status), selectinload(Spool.location))
    )
    spools = result.scalars().all()
    if data.custom_fields:
        definitions = (
            await db.execute(select(SystemExtraField).where(SystemExtraField.target_type == "spool"))
        ).scalars().all()
        errors = validate_custom_field_values(data.custom_fields, definitions)
        if errors:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_custom_fields", "errors": errors},
            )
        custom_fields = normalize_custom_field_values(data.custom_fields, definitions)
    new_status = (
        await db.get(SpoolStatus, data.status_id)
        if data.status_id is not None
        else None
    )

    count = 0
    now = datetime.now(timezone.utc)
    service = SpoolService(db)
    for spool in spools:
        target_location = (
            None if data.clear_location else data.location_id
        )
        if (data.clear_location or data.location_id is not None) and (
            spool.location_id != target_location
        ):
            await service.move_location(
                spool, target_location, now, principal=principal, commit=False
            )
        if new_status is not None:
            await service.set_status(spool, new_status, now, principal=principal)
        if data.low_weight_threshold_g is not None:
            spool.low_weight_threshold_g = data.low_weight_threshold_g
        if data.empty_spool_weight_g is not None:
            # Bulk keeps the remaining weight as it is (no gross-weight shift).
            await service.change_tara(
                spool,
                data.empty_spool_weight_g,
                shift_remaining=False,
                principal=principal,
            )
        if data.clear_spool_core_weight:
            spool.spool_core_weight_g = None
        elif data.spool_core_weight_g is not None:
            spool.spool_core_weight_g = data.spool_core_weight_g
        if data.purchase_price is not None:
            spool.purchase_price = data.purchase_price
        if data.resealed is not None:
            spool.resealed = data.resealed
        if data.custom_fields:
            spool.custom_fields = merge_custom_fields(spool.custom_fields, custom_fields)
        count += 1

    await db.commit()
    await event_bus.publish({"event": "spools_changed"})
    return {"success": True, "count": count}


@router_spools.delete("/bulk", status_code=status.HTTP_200_OK)
async def delete_spools_bulk(
    data: BulkSpoolDeleteRequest,
    db: DBSession,
    principal=RequirePermission("spools:delete"),
    archived_only: bool = False,
):
    """Bulk archive or permanently delete multiple spools."""
    if data.permanent:
        if archived_only:
            spool_ids = set(data.spool_ids)
            if db.get_bind().dialect.name == "sqlite":
                # SQLite needs a write transaction before checking the current status.
                await db.execute(
                    update(Spool)
                    .where(Spool.id.in_(spool_ids))
                    .values(updated_at=Spool.updated_at)
                    .execution_options(synchronize_session=False)
                )
            archived = select(SpoolStatus.id).where(SpoolStatus.key == "archived").scalar_subquery()
            locked_ids = await db.scalars(
                select(Spool.id)
                .where(Spool.id.in_(spool_ids), Spool.status_id == archived)
                .order_by(Spool.id)
                .with_for_update()
            )
            if set(locked_ids) != spool_ids:
                await db.rollback()
                raise HTTPException(status_code=409, detail="Selected spools are no longer archived")
        await preserve_spool_statistics(db, data.spool_ids)
        result = await db.execute(delete(Spool).where(Spool.id.in_(data.spool_ids)))
        count = result.rowcount
    else:
        archived_result = await db.execute(
            select(SpoolStatus).where(SpoolStatus.key == "archived")
        )
        archived_status = archived_result.scalar_one_or_none()
        if not archived_status:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "config_error", "message": "Archived status not found"},
            )
        result = await db.execute(
            select(Spool)
            .where(Spool.id.in_(data.spool_ids))
            .options(selectinload(Spool.status), selectinload(Spool.location))
        )
        now = datetime.now(timezone.utc)
        service = SpoolService(db)
        count = 0
        for spool in result.scalars().all():
            await service.set_status(spool, archived_status, now, principal=principal)
            count += 1

    await db.commit()
    await event_bus.publish({"event": "spools_changed"})
    return {"success": True, "count": count}


@router_spools.get("/all-events", response_model=PaginatedResponse[SpoolEventResponse])
async def list_all_spool_events(
    db: DBSession,
    principal=RequirePermission("spool_events:read"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    search: str | None = Query(None, max_length=200),
    sort_by: str = Query(
        "event_at",
        pattern="^(spool|manufacturer|material|mfr_color|location|filament|event_type|event_at|weight|note)$",
    ),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    filters: str | None = Query(None, max_length=10000),
    color_filter: str | None = Query(None, max_length=1000),
    timezone_name: str = Query("UTC", max_length=100),
    include_filament_name: bool = False,
):
    from app.services.spool_event_filters import (
        spool_event_filter_conditions,
        spool_event_text_normalizer,
    )

    weight = func.coalesce(SpoolEvent.measured_weight_g, SpoolEvent.delta_weight_g)
    columns = {
        "spool": (SpoolEvent.spool_id, "number"),
        "manufacturer": (Manufacturer.name, "text"),
        "material": (Filament.material_type, "text"),
        "mfr_color": (Filament.manufacturer_color_name, "text"),
        # Current location of the spool, not the location at event time.
        "location": (Location.name, "text"),
        "event_type": (SpoolEvent.event_type, "text"),
        "event_at": (SpoolEvent.event_at, "date"),
        "weight": ((SpoolEvent.measured_weight_g, SpoolEvent.delta_weight_g), "number"),
        "note": (SpoolEvent.note, "text"),
    }
    if sort_by == "filament" and not include_filament_name:
        raise HTTPException(status_code=422, detail="Filament sorting requires include_filament_name")
    if include_filament_name:
        columns["filament"] = (Filament.designation, "text")
    query = select(SpoolEvent)
    if search or filters or color_filter or sort_by in {"manufacturer", "material", "mfr_color", "location", "filament"}:
        query = (
            query.outerjoin(Spool, SpoolEvent.spool_id == Spool.id)
            .outerjoin(
                Filament,
                Filament.id == func.coalesce(Spool.filament_id, SpoolEvent.filament_id),
            )
            .outerjoin(Manufacturer, Filament.manufacturer_id == Manufacturer.id)
            .outerjoin(Location, Spool.location_id == Location.id)
        )
    lower = await spool_event_text_normalizer(db) if search or filters else func.lower
    query = query.where(*spool_event_filter_conditions(filters, columns, timezone_name, lower))
    if color_filter:
        color_condition = await filament_color_range_filter(db, color_filter)
        if color_condition is not None:
            query = query.where(color_condition)
    if search and search.strip():
        term = search.strip().lower()
        texts = []
        for column, kind in columns.values():
            for value in column if isinstance(column, tuple) else (column,):
                text = cast(value, String)
                if kind == "date":
                    # Drop the invisible fraction of a second, or numbers match it.
                    text = func.substr(text, 1, 19)
                texts.append(text)
        query = query.where(or_(*(lower(text).contains(term, autoescape=True) for text in texts)))
    # Count and paginate the same filtered query; never filter a fetched page.
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    sort_column = weight if sort_by == "weight" else columns[sort_by][0]
    ordering = sort_column.asc() if sort_order == "asc" else sort_column.desc()
    result = await db.execute(
        query.options(
            selectinload(SpoolEvent.spool).selectinload(Spool.location),
            selectinload(SpoolEvent.spool)
            .selectinload(Spool.filament)
            .options(
                selectinload(Filament.manufacturer),
                selectinload(Filament.filament_colors).selectinload(
                    FilamentColor.color
                ),
            ),
            selectinload(SpoolEvent.filament).options(
                selectinload(Filament.manufacturer),
                selectinload(Filament.filament_colors).selectinload(
                    FilamentColor.color
                ),
            ),
        )
        .order_by(ordering, SpoolEvent.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    events = list(result.scalars().all())

    items: list[SpoolEventResponse] = []
    for ev in events:
        resp = SpoolEventResponse.model_validate(ev)
        if ev.spool is not None and ev.spool.location is not None:
            resp.location_name = ev.spool.location.name
        filament = ev.spool.filament if ev.spool else ev.filament
        if filament is None and ev.event_type == SPOOL_DELETED_EVENT and ev.meta:
            resp.manufacturer_name = ev.meta.get("manufacturer")
            resp.material_type = ev.meta.get("material")
        if filament is not None:
            resp.manufacturer_name = (
                filament.manufacturer.name if filament.manufacturer else None
            )
            resp.manufacturer_color_name = filament.manufacturer_color_name
            if include_filament_name:
                resp.filament_name = filament.designation
            resp.material_type = filament.material_type
            resp.colors = [
                SpoolEventColor(
                    hex_code=fc.color.hex_code,
                    name=fc.display_name_override or fc.color.name,
                )
                for fc in sorted(filament.filament_colors, key=lambda c: c.position)
                if fc.color is not None
            ]
        items.append(resp)

    return PaginatedResponse(items=items, page=page, page_size=page_size, total=total)

def _spool_with_metrics(spool, percent, length, effective_weight, *valuation):
    update = {
        "metrics": SpoolMetrics(remaining_percent=percent, remaining_length_m=length, effective_remaining_weight_g=effective_weight),
    }
    if valuation:
        update["valuation"] = SpoolValuation(remaining_value=valuation[0])
    return SpoolResponse.model_validate(spool).model_copy(update=update)


@router_spools.get("/{spool_id}", response_model=SpoolResponse)
async def get_spool(spool_id: int, db: DBSession, principal: PrincipalDep,
                    include_metrics: bool = Query(False),
                    include_valuation: bool = Query(False)):
    include_metrics = include_metrics or include_valuation
    query = select(Spool)
    if include_metrics:
        query = query.add_columns(*spool_metric_expressions(db.get_bind().dialect.name, include_valuation=include_valuation).values()).outerjoin(Filament, Spool.filament_id == Filament.id)
    result = await db.execute(
        query
        .where(Spool.id == spool_id)
        .options(
            selectinload(Spool.filament).selectinload(Filament.manufacturer),
            selectinload(Spool.filament)
            .selectinload(Filament.filament_colors)
            .selectinload(FilamentColor.color),
            selectinload(Spool.status), selectinload(Spool.location),
        )
    )
    row = result.one_or_none()
    spool = row[0] if row else None
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    return _spool_with_metrics(*row) if include_metrics else spool


@router_spools.patch("/{spool_id}", response_model=SpoolResponse)
async def update_spool(
    spool_id: int,
    data: SpoolUpdate,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    update_data = data.model_dump(exclude_unset=True)
    # NOT NULL column: an explicit null means "leave unchanged", never "clear".
    for not_null_key in ("is_refill", "resealed"):
        if update_data.get(not_null_key, True) is None:
            update_data.pop(not_null_key)

    # RFID slots are applied through the service after the plain fields:
    # stored as submitted, deduplicated, stolen from other owners, primary back-filled.
    rfid_kwargs = {
        key: update_data.pop(key)
        for key in ("rfid_uid", "rfid_uid_2")
        if key in update_data
    }

    # Tracked fields go through the service so each change is one event with
    # its previous value (rewind); everything else is plain data.
    service = SpoolService(db)
    now = datetime.now(timezone.utc)
    new_tara_given = "empty_spool_weight_g" in update_data
    new_tara = update_data.pop("empty_spool_weight_g", None)
    new_status_id = update_data.pop("status_id", None)
    location_given = "location_id" in update_data
    new_location_id = update_data.pop("location_id", None)
    date_edits = {
        key: update_data.pop(key)
        for key in ("opened_at", "last_dried_at")
        if key in update_data
    }
    if new_tara_given:
        await service.lock_balance(spool)

    # The edit form resends every field: only a different gross weight counts
    # as the user's own value.
    gross_changed = (
        "initial_total_weight_g" in update_data
        and update_data["initial_total_weight_g"] != spool.initial_total_weight_g
    )

    for key, value in update_data.items():
        setattr(spool, key, value)

    if date_edits:
        await service.log.record(
            spool,
            "manual_adjust",
            event_at=now,
            principal=principal,
            source="ui",
            meta={"adjustment_type": "edit"},
            changes=date_edits,
            skip_if_unchanged=True,
        )

    if new_status_id is not None and new_status_id != spool.status_id:
        new_status = await db.get(SpoolStatus, new_status_id)
        if new_status is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "status_not_found", "message": "Status not found"},
            )
        await service.set_status(spool, new_status, now, principal=principal)

    if location_given and new_location_id != spool.location_id:
        await service.move_location(
            spool, new_location_id, now, principal=principal, commit=False
        )

    if rfid_kwargs:
        await service.set_rfid_uids(spool, **rfid_kwargs)

    # A tara change on a spool with a remaining weight shifts remaining by
    # -delta_tara so the gross weight stays constant.
    if new_tara_given:
        await service.change_tara(
            spool,
            new_tara,
            shift_remaining=True,
            keep_gross=gross_changed,
            principal=principal,
        )

    await db.commit()
    await event_bus.publish({"event": "spools_changed"})

    # Reload with relationships
    result = await db.execute(
        select(Spool)
        .where(Spool.id == spool.id)
        .options(
            selectinload(Spool.filament).selectinload(Filament.manufacturer),
            selectinload(Spool.filament)
            .selectinload(Filament.filament_colors)
            .selectinload(FilamentColor.color),
            selectinload(Spool.status), selectinload(Spool.location),
        )
    )
    return result.scalar_one()


@router_spools.delete("/{spool_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_spool(
    spool_id: int,
    db: DBSession,
    principal=RequirePermission("spools:delete"),
):
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    # Archive the spool by setting status to "archived"
    result = await db.execute(select(SpoolStatus).where(SpoolStatus.key == "archived"))
    archived_status = result.scalar_one_or_none()
    if archived_status:
        await SpoolService(db).set_status(
            spool, archived_status, datetime.now(timezone.utc), principal=principal
        )
    await db.commit()
    await event_bus.publish({"event": "spools_changed"})


@router_spools.delete("/{spool_id}/permanent", status_code=status.HTTP_204_NO_CONTENT)
async def permanently_delete_spool(
    spool_id: int,
    db: DBSession,
    principal=RequirePermission("spools:delete"),
):
    """Permanently delete a spool; its events stay for statistics (spool_id becomes NULL)."""
    result = await db.execute(select(Spool).where(Spool.id == spool_id))
    spool = result.scalar_one_or_none()
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    await preserve_spool_statistics(db, [spool.id])
    await db.delete(spool)
    await db.commit()
    await event_bus.publish({"event": "spools_changed"})


@router_spools.post("/bulk/status", status_code=status.HTTP_200_OK)
async def change_statuses_bulk(
    data: BulkStatusChangeRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_status"),
):
    """Change status for multiple spools (e.g. bulk archiving).

    Requires the same permission as the single-spool POST /{spool_id}/status:
    what a role may not do one spool at a time it may not do in bulk either.
    """
    service = SpoolService(db)

    count = await service.change_statuses_bulk(
        spool_ids=data.spool_ids,
        status_key=data.status,
        principal=principal,
        note=data.note,
    )
    await event_bus.publish({"event": "spools_changed"})
    return {"success": True, "count": count}


@router_spools.post("/dry", status_code=status.HTTP_200_OK)
async def record_drying_bulk(
    data: BulkDryRequest,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    """Log a drying run for several spools at once."""
    service = SpoolService(db)
    result = await db.execute(select(Spool).where(Spool.id.in_(set(data.spool_ids))))
    count = 0
    for spool in result.scalars().all():
        await service.record_drying(
            spool,
            principal=principal,
            temp_c=data.temp_c,
            duration_hours=data.duration_hours,
            note=data.note,
            dried_at=data.dried_at,
            commit=False,
        )
        count += 1
    await db.commit()
    await event_bus.publish({"event": "spools_changed"})
    return {"success": True, "count": count}


@router_spools.post("/{spool_id}/dry", response_model=SpoolEventResponse)
async def record_drying(
    spool_id: int,
    data: DryRequest,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    event = await service.record_drying(
        spool,
        principal=principal,
        temp_c=data.temp_c,
        duration_hours=data.duration_hours,
        note=data.note,
        dried_at=data.dried_at,
    )
    await event_bus.publish({"event": "spools_changed"})
    return event


@router_spools.post("/{spool_id}/measurements", response_model=SpoolEventResponse)
async def record_measurement(
    spool_id: int,
    data: MeasurementRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_measurement"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    event_at = data.event_at or datetime.now(timezone.utc)
    event, _ = await service.record_measurement(
        spool=spool,
        measured_weight_g=data.measured_weight_g,
        event_at=event_at,
        principal=principal,
        note=data.note,
    )
    await event_bus.publish({"event": "spools_changed"})
    return event


@router_spools.post("/{spool_id}/adjustments", response_model=SpoolEventResponse)
async def record_adjustment(
    spool_id: int,
    data: AdjustmentRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_adjustment"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    event_at = data.event_at or datetime.now(timezone.utc)
    event, _ = await service.record_adjustment(
        spool=spool,
        adjustment_type=data.adjustment_type,
        event_at=event_at,
        delta_weight_g=data.delta_weight_g,
        measured_weight_g=data.measured_weight_g,
        principal=principal,
        note=data.note,
    )
    await event_bus.publish({"event": "spools_changed"})
    return event


@router_spools.post("/{spool_id}/consumptions", response_model=SpoolEventResponse)
async def record_consumption(
    spool_id: int,
    data: ConsumptionRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_consumption"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    event_at = data.event_at or datetime.now(timezone.utc)
    try:
        event, _ = await service.record_consumption(
            spool=spool,
            delta_weight_g=data.delta_weight_g,
            event_at=event_at,
            principal=principal,
            note=data.note,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_consumption", "message": str(exc)},
        ) from exc
    await event_bus.publish({"event": "spools_changed"})
    return event


@router_spools.post("/{spool_id}/status", response_model=SpoolEventResponse)
async def change_status(
    spool_id: int,
    data: StatusChangeRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_status"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    event_at = data.event_at or datetime.now(timezone.utc)
    event = await service.change_status(
        spool=spool,
        status_key=data.status,
        event_at=event_at,
        principal=principal,
        note=data.note,
        meta=data.meta,
    )
    await event_bus.publish({"event": "spools_changed"})
    return event


@router_spools.post("/{spool_id}/move", response_model=SpoolEventResponse)
async def move_location(
    spool_id: int,
    data: MoveLocationRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_move_location"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    # Plugins call SpoolService.move_location directly; only the API is guarded.
    if data.location_id != spool.location_id:
        await _reject_driver_managed_create_location(
            db, {"location_id": data.location_id}, for_move=True
        )

    event_at = data.event_at or datetime.now(timezone.utc)
    event = await service.move_location(
        spool=spool,
        to_location_id=data.location_id,
        event_at=event_at,
        principal=principal,
        note=data.note,
    )
    await event_bus.publish({"event": "spools_changed"})
    return event


@router_spools.get(
    "/{spool_id}/events", response_model=PaginatedResponse[SpoolEventResponse]
)
async def list_spool_events(
    spool_id: int,
    db: DBSession,
    principal=RequirePermission("spool_events:read"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    result = await db.execute(
        select(SpoolEvent)
        .where(SpoolEvent.spool_id == spool_id)
        .order_by(SpoolEvent.event_at.desc(), SpoolEvent.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = list(result.scalars().all())

    count_result = await db.execute(
        select(func.count())
        .select_from(SpoolEvent)
        .where(SpoolEvent.spool_id == spool_id)
    )
    total = count_result.scalar() or 0

    return PaginatedResponse(items=items, page=page, page_size=page_size, total=total)


class UndoEventsRequest(BaseModel):
    # Undo this event and every newer one; leave out to undo all events.
    from_event_id: int | None = None
    # The newest event the caller saw (e.g. in its dry run): 409
    # history_changed if a newer one arrived since.
    expected_newest_event_id: int | None = None
    # Starting state after undoing all events (only with from_event_id unset).
    remaining_weight_g: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    status: str | None = None
    # Required for a real undo; a dry run only previews.
    confirm: bool = False
    dry_run: bool = False


class SpoolStateSummary(BaseModel):
    remaining_weight_g: float | None
    status: str | None
    location_id: int | None


class UndoneEvent(BaseModel):
    id: int
    event_type: str
    event_at: datetime


class UndoEventsResponse(BaseModel):
    spool_id: int
    dry_run: bool
    undone_count: int
    # Newest first, the order they were undone in.
    undone: list[UndoneEvent]
    # recorded | deltas | initial | override | unchanged
    weight_source: str
    # e.g. {"code": "location_missing", ...}: a restored location was deleted
    warnings: list[dict[str, Any]] = []
    before: SpoolStateSummary
    after: SpoolStateSummary


@router_spools.post("/{spool_id}/events/undo", response_model=UndoEventsResponse)
async def undo_spool_events(
    spool_id: int,
    data: UndoEventsRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:undo"),
):
    """Undo events newest first, from ``from_event_id`` on or all of them.

    Each event records its fields before and after; undoing it puts "before"
    back and deletes the event. To undo a single wrong booking, pass the newest
    event; automatic events it caused (opened, empty) go with it. Undoing all
    events is meant for a spool assigned by mistake. If ``from_event_id`` is an
    automatic event, the undo starts at the event that triggered it.

    All or nothing. 409 if an event was written before change tracking
    (``not_reversible``, partial undo only), a field no longer holds the value
    the event left (``untracked_change``, e.g. bulk SQL) or a newer event
    arrived (``history_changed``). Use ``dry_run`` to preview; a real undo
    needs ``confirm: true``.
    """
    if not data.dry_run and not data.confirm:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "confirmation_required",
                "message": "Set confirm=true (or dry_run=true to preview)",
            },
        )
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    try:
        result = await service.undo_events(
            spool,
            from_event_id=data.from_event_id,
            expected_newest_event_id=data.expected_newest_event_id,
            remaining_weight_g=data.remaining_weight_g,
            status_key=data.status,
            dry_run=data.dry_run,
        )
    except SpoolFullRuleError as exc:
        code = (
            status.HTTP_409_CONFLICT
            if exc.code == "weight_not_derivable"
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(status_code=code, detail=exc.detail)
    except SpoolEventLogError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    if not data.dry_run:
        await event_bus.publish({"event": "spools_changed"})
    return result


@router_spools.post("/{spool_id}/spool-full", response_model=SpoolFullResponse)
async def spool_full(
    spool_id: int,
    data: SpoolFullUserRequest,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    """Teach the empty-spool weight from a weighed, completely full spool."""
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    # Cache before the service commits (relationships expire afterwards).
    filament_name = spool.filament.designation if spool.filament else None

    try:
        _, new_tara, old_tara = await service.record_spool_full(
            spool=spool,
            measured_weight_g=data.measured_weight_g,
            confirm_overwrite=data.confirm_overwrite,
            principal=principal,
            source="ui",
        )
    except SpoolFullRuleError as exc:
        code = (
            status.HTTP_409_CONFLICT
            if exc.code == "tara_differs"
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        raise HTTPException(status_code=code, detail=exc.detail)

    await db.refresh(spool)
    await event_bus.publish({"event": "spools_changed"})
    return SpoolFullResponse(
        spool_id=spool_id,
        old_tara_g=old_tara,
        new_tara_g=new_tara,
        remaining_weight_g=spool.remaining_weight_g,
        filament_name=filament_name,
    )


@router_spools.post(
    "/{spool_id}/events/{event_id}/undo-spool-full",
    response_model=SpoolEventResponse,
)
async def undo_spool_full(
    spool_id: int,
    event_id: int,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    service = SpoolService(db)
    spool = await service.get_spool(spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    try:
        event = await service.undo_spool_full(spool, event_id, principal=principal)
    except SpoolFullRuleError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if exc.code == "event_not_found"
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(status_code=code, detail=exc.detail)
    await event_bus.publish({"event": "spools_changed"})
    return event


router_spool_measurements = APIRouter(tags=["spool-measurements"])


@router_spool_measurements.post(
    "/spool-measurements", response_model=SpoolEventResponse
)
async def device_measurement(
    data: DeviceMeasurementRequest,
    db: DBSession,
    principal=RequirePermission("spool_events:create_measurement"),
):
    if not data.rfid_uid and not data.external_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "validation_error",
                "message": "rfid_uid or external_id required",
            },
        )

    service = SpoolService(db)
    spool = await service.get_spool_by_identifier(data.rfid_uid, data.external_id)

    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found by identifier"},
        )

    event_at = data.event_at or datetime.now(timezone.utc)
    event, _ = await service.record_measurement(
        spool=spool,
        measured_weight_g=data.measured_weight_g,
        event_at=event_at,
        principal=principal,
        source="device",
    )
    await event_bus.publish({"event": "spools_changed"})
    return event


class DefaultSlicerProfileBody(BaseModel):
    base_name: str = Field(..., min_length=1)


class ModelSlicerProfileBody(BaseModel):
    base_name: str | None = None
    clear_override: bool = False


@router_spools.post("/{spool_id}/slicer-profile/default")
@router_spools.put("/{spool_id}/slicer-profile/default")
async def set_spool_default_slicer_profile(
    spool_id: int,
    body: DefaultSlicerProfileBody,
    request: Request,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    """Set default Bambu cloud slicer profile for a spool (all connected models)."""
    if not _is_primary_worker():
        return await _proxy_to_primary(
            request,
            method="POST",
            path=f"/api/v1/spools/{spool_id}/slicer-profile/default",
            json_body=body.model_dump(),
        )
    spool = await db.get(Spool, spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    _printer_id, driver = await pick_bambuddy_driver(db)
    method = getattr(driver, "set_default_spool_profile", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported",
                "message": "Driver does not support default slicer profiles",
            },
        )
    result = await method(int(spool_id), base_name=body.base_name.strip())
    return result


@router_spools.post("/{spool_id}/slicer-profile/models/{model}")
@router_spools.put("/{spool_id}/slicer-profile/models/{model}")
async def set_spool_model_slicer_profile(
    spool_id: int,
    model: str,
    body: ModelSlicerProfileBody,
    request: Request,
    db: DBSession,
    principal=RequirePermission("spools:update"),
):
    """Set or clear a per-model slicer profile override on a spool."""
    if not _is_primary_worker():
        return await _proxy_to_primary(
            request,
            method="POST",
            path=f"/api/v1/spools/{spool_id}/slicer-profile/models/{model}",
            json_body=body.model_dump(),
        )
    spool = await db.get(Spool, spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    _printer_id, driver = await pick_bambuddy_driver(db)
    method = getattr(driver, "set_spool_profile_for_model", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported",
                "message": "Driver does not support per-model slicer profiles",
            },
        )
    if body.clear_override:
        result = await method(int(spool_id), model.strip().upper(), clear_override=True)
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
            int(spool_id),
            model.strip().upper(),
            base_name=body.base_name.strip(),
            link_others=False,
        )
    return result


class BackfillToFilamentBody(BaseModel):
    apply_to_sibling_spools: bool = False


async def _sibling_spool_counts(db: DBSession, filament_id: int) -> dict[str, int]:
    result = await db.execute(
        select(Spool.id)
        .join(SpoolStatus)
        .where(
            Spool.filament_id == int(filament_id),
            SpoolStatus.key != "archived",
        )
    )
    spool_ids = [row[0] for row in result.all()]
    total = len(spool_ids)
    return {
        "total_count": total,
        "other_count": max(0, total - 1),
        "spool_ids": spool_ids,
    }


@router_spools.get("/{spool_id}/slicer-profile/backfill-preview")
async def preview_backfill_spool_profiles(
    spool_id: int,
    request: Request,
    db: DBSession,
    principal: PrincipalDep,
):
    """Preview copying this spool's slicer profiles to its parent filament."""
    if not _is_primary_worker():
        return await _proxy_to_primary(
            request,
            method="GET",
            path=f"/api/v1/spools/{spool_id}/slicer-profile/backfill-preview",
        )
    spool = await db.get(Spool, spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    _printer_id, driver = await pick_bambuddy_driver(db)
    method = getattr(driver, "preview_backfill_spool_profiles_to_filament", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported",
                "message": "Driver does not support profile backfill preview",
            },
        )
    preview = await method(int(spool_id))
    if preview.get("filament_id"):
        filament_result = await db.execute(
            select(Filament, Manufacturer.name)
            .outerjoin(Manufacturer, Filament.manufacturer_id == Manufacturer.id)
            .where(Filament.id == preview["filament_id"])
        )
        row = filament_result.one_or_none()
        if row:
            filament, mfr_name = row
            preview["filament_designation"] = filament.designation
            preview["filament_manufacturer"] = mfr_name
        siblings = await _sibling_spool_counts(db, int(preview["filament_id"]))
        preview["sibling_spools"] = siblings
    return preview


@router_spools.post("/{spool_id}/slicer-profile/backfill-to-filament")
async def backfill_spool_profiles_to_filament(
    spool_id: int,
    body: BackfillToFilamentBody,
    request: Request,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    """Copy this spool's slicer profiles to its parent filament."""
    if not _is_primary_worker():
        return await _proxy_to_primary(
            request,
            method="POST",
            path=f"/api/v1/spools/{spool_id}/slicer-profile/backfill-to-filament",
            json_body=body.model_dump(),
        )
    spool = await db.get(Spool, spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )
    _printer_id, driver = await pick_bambuddy_driver(db)
    method = getattr(driver, "backfill_spool_profiles_to_filament", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported",
                "message": "Driver does not support profile backfill",
            },
        )
    try:
        result = await method(
            int(spool_id),
            apply_to_sibling_spools=body.apply_to_sibling_spools,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_state", "message": str(e)},
        )
    await event_bus.publish({"event": "filaments_changed"}, {"event": "spools_changed"})
    return result
