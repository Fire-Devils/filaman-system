"""Archive overview: archived spools with consumption, price and grouping (read-only)."""

from datetime import date, datetime, time, timedelta, timezone
from struct import pack, unpack
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, false, func, or_, select

from app.api.deps import DBSession, PrincipalDep
from app.api.v1.schemas_filament import ColorFilterStop
from app.models import (
    Color,
    Filament,
    FilamentColor,
    Manufacturer,
    Spool,
    SpoolEvent,
    SpoolStatus,
)
from app.services.consumption import CONSUMPTION_EVENT_TYPES, consumed_grams_sql
from app.services.color_search import filament_color_filter, filament_has_named_color
from app.services.spool_event_filters import (
    spool_event_filter_conditions,
    spool_event_text_normalizer,
)

router = APIRouter(prefix="/archive", tags=["archive"])

TOP_FILAMENTS = 10
UNKNOWN = "unknown"
MAX_YEAR = date.max.year
# Newest archive years offered as filter and group; bounds the number of queries.
MAX_YEARS = 50
ARCHIVED_KEY = "archived"
ARCHIVE_PRECISION = 4


class ArchiveColor(BaseModel):
    name: str
    hex: str


class ArchiveItem(BaseModel):
    id: int
    filament_id: int
    filament_name: str
    manufacturer_id: int
    manufacturer_name: str
    material_type: str
    material_subgroup: str | None
    colors: list[ArchiveColor]
    lot_number: str | None
    archived_at: datetime | None
    purchase_date: datetime | None
    purchase_price: float | None
    remaining_weight_g: float | None
    consumed_weight_g: float
    consumed_unknown: bool


class ArchiveSummary(BaseModel):
    spool_count: int
    consumed_weight_g: float
    total_spent: float
    unpriced_count: int
    no_consumption_count: int
    undated_count: int


class ArchiveGroup(BaseModel):
    key: str
    label: str | None
    spool_count: int
    consumed_weight_g: float
    total_spent: float


class ArchiveTopFilament(BaseModel):
    filament_id: int
    filament_name: str
    manufacturer_name: str
    material_type: str
    colors: list[ArchiveColor]
    spool_count: int
    consumed_weight_g: float
    active_spool_count: int


class ArchiveManufacturerOption(BaseModel):
    id: int
    name: str


class ArchiveColorOption(ColorFilterStop):
    name: str


class ArchiveColorOptions(BaseModel):
    stops: list[ArchiveColorOption]
    has_empty: bool


class ArchiveFilterOptions(BaseModel):
    manufacturers: list[ArchiveManufacturerOption]
    materials: list[str]
    years: list[int]
    has_undated: bool
    color_options: ArchiveColorOptions | None = Field(default=None, exclude_if=lambda value: value is None)


class ArchiveResponse(BaseModel):
    items: list[ArchiveItem]
    total: int
    page: int
    page_size: int
    summary: ArchiveSummary
    groups: list[ArchiveGroup]
    top_filaments: list[ArchiveTopFilament]
    filter_options: ArchiveFilterOptions


def _round(value: float | None) -> float:
    return round(float(value or 0.0), ARCHIVE_PRECISION)


def _consumed_weight_filter(column, operator, number, upper=None):
    def at_least(target, *, strict=False):
        # Positive binary64 bit patterns sort by value. Find the first raw weight
        # satisfying Python's rounding so SQL and the response agree even at ties.
        infinity_bits = 0x7FF0000000000000
        lo, hi = 0, infinity_bits
        while lo < hi:
            mid = (lo + hi) // 2
            rounded = _round(unpack(">d", pack(">Q", mid))[0])
            if rounded > target or (rounded == target and not strict):
                hi = mid
            else:
                lo = mid + 1
        if lo == infinity_bits:
            return false()
        return column >= unpack(">d", pack(">Q", lo))[0]

    if operator in ("eq", "neq", "between"):
        end = number if upper is None else upper
        matching = and_(at_least(number), ~at_least(end, strict=True))
        return and_(column.is_not(None), ~matching) if operator == "neq" else matching
    bound = at_least(number, strict=operator in ("gt", "lte"))
    return bound if operator in ("gt", "gte") else and_(column.is_not(None), ~bound)


def _year_bounds(year: int) -> tuple[datetime, datetime]:
    start = datetime(year, 1, 1, tzinfo=timezone.utc)
    if year >= MAX_YEAR:
        return start, datetime.max.replace(tzinfo=timezone.utc)
    return start, datetime(year + 1, 1, 1, tzinfo=timezone.utc)


def _consumption_subquery():
    """Lifetime consumption per archived spool, aggregated in SQL."""
    grams = consumed_grams_sql()
    return (
        select(
            SpoolEvent.spool_id.label("spool_id"),
            func.coalesce(func.sum(grams), 0.0).label("consumed"),
            func.count(grams).label("events"),  # COUNT skips NULL = non-counting events
        )
        .join(Spool, Spool.id == SpoolEvent.spool_id)
        .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
        .where(
            SpoolStatus.key == ARCHIVED_KEY,
            SpoolEvent.event_type.in_(CONSUMPTION_EVENT_TYPES),
        )
        .group_by(SpoolEvent.spool_id)
        # portable (no FILTER clause, MySQL lacks it); spools without a counting event get no row, so they stay "consumption unknown"
        .having(func.count(grams) > 0)
        .subquery()
    )


def _from_clause(consumption):
    return (
        Spool.__table__.join(SpoolStatus.__table__, SpoolStatus.id == Spool.status_id)
        .join(Filament.__table__, Filament.id == Spool.filament_id)
        .join(Manufacturer.__table__, Manufacturer.id == Filament.manufacturer_id)
        .outerjoin(consumption, consumption.c.spool_id == Spool.id)
    )


def _conditions(
    *,
    date_from: date | None,
    date_to: date | None,
    manufacturer_ids: list[int] | None,
    materials: list[str] | None,
    filament_ids: list[int] | None,
    year: str | None,
    search: str | None,
) -> list[Any]:
    conditions: list[Any] = [SpoolStatus.key == ARCHIVED_KEY]
    if date_from is not None or date_to is not None:
        conditions.append(Spool.archived_at.is_not(None))
        if date_from is not None:
            conditions.append(
                Spool.archived_at >= datetime.combine(date_from, time.min, tzinfo=timezone.utc)
            )
        if date_to is not None and date_to < date.max:
            conditions.append(
                Spool.archived_at
                < datetime.combine(
                    date_to + timedelta(days=1), time.min, tzinfo=timezone.utc
                )
            )
    if year is not None:
        if year == UNKNOWN:
            conditions.append(Spool.archived_at.is_(None))
        else:
            lo, hi = _year_bounds(int(year))
            conditions.append(and_(Spool.archived_at >= lo, Spool.archived_at < hi))
    if manufacturer_ids:
        conditions.append(Filament.manufacturer_id.in_(manufacturer_ids))
    if materials:
        conditions.append(Filament.material_type.in_(materials))
    if filament_ids:
        conditions.append(Spool.filament_id.in_(filament_ids))
    if search and search.strip():
        term = search.strip().lower()
        colour_match = (
            select(FilamentColor.id)
            .join(Color, Color.id == FilamentColor.color_id)
            .where(
                FilamentColor.filament_id == Filament.id,
                or_(
                    func.lower(Color.name).contains(term, autoescape=True),
                    func.lower(FilamentColor.display_name_override).contains(term, autoescape=True),
                ),
            )
            .exists()
        )
        conditions.append(
            or_(
                func.lower(Filament.designation).contains(term, autoescape=True),
                func.lower(Manufacturer.name).contains(term, autoescape=True),
                func.lower(Filament.manufacturer_color_name).contains(term, autoescape=True),
                func.lower(Spool.lot_number).contains(term, autoescape=True),
                colour_match,
            )
        )
    return conditions


async def _colors_by_filament(db: DBSession, filament_ids: set[int]) -> dict[int, list[ArchiveColor]]:
    if not filament_ids:
        return {}
    rows = await db.execute(
        select(
            FilamentColor.filament_id,
            Color.name,
            FilamentColor.display_name_override,
            Color.hex_code,
        )
        .join(Color, Color.id == FilamentColor.color_id)
        .where(FilamentColor.filament_id.in_(filament_ids))
        .order_by(FilamentColor.filament_id, FilamentColor.position)
    )
    result: dict[int, list[ArchiveColor]] = {}
    for filament_id, name, override, hex_code in rows:
        result.setdefault(filament_id, []).append(
            ArchiveColor(name=override or name, hex=hex_code)
        )
    return result


@router.get("", response_model=ArchiveResponse)
async def get_archive(
    db: DBSession,
    principal: PrincipalDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
    manufacturer_id: list[int] | None = Query(None),
    material: list[str] | None = Query(None),
    filament_id: list[int] | None = Query(None),
    color_name: Annotated[list[str] | None, Query()] = None,
    color_id: Annotated[list[int] | None, Query()] = None,
    color_unassigned: bool = False,
    include_color_options: bool = False,
    filters: str | None = Query(None, max_length=10000),
    timezone_name: str = Query("UTC", max_length=100),
    year: str | None = Query(None, max_length=10),
    search: str | None = Query(None, max_length=200),
    sort_by: Literal[
        "archived_at", "manufacturer", "filament", "material", "purchase_price", "consumed_weight_g"
    ] = Query("archived_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    group_by: Literal["manufacturer", "material", "year", "filament"] | None = Query(None),
):
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(status_code=422, detail="'from' must not be after 'to'")
    if year is not None and year != UNKNOWN:
        if not (year.isascii() and year.isdigit()) or not 1 <= int(year) <= MAX_YEAR:
            raise HTTPException(status_code=422, detail="'year' must be a year or 'unknown'")

    consumption = _consumption_subquery()
    consumed = func.coalesce(consumption.c.consumed, 0.0)
    dialect = db.get_bind().dialect.name
    source = _from_clause(consumption)
    conditions = _conditions(
        date_from=date_from,
        date_to=date_to,
        manufacturer_ids=manufacturer_id,
        materials=material,
        filament_ids=filament_id,
        year=year,
        search=search,
    )

    color_condition = filament_color_filter(color_name, color_unassigned, dialect, color_ids=color_id)
    if color_condition is not None:
        conditions.append(color_condition)
    if filters:
        columns = {
            "filament": (Filament.designation, "text"),
            "lot": (Spool.lot_number, "text"),
            "archived_at": (Spool.archived_at, "date"),
            "purchase_price": (Spool.purchase_price, "number"),
            "consumed_weight_g": (consumption.c.consumed, "number"),
        }
        conditions.extend(spool_event_filter_conditions(
            filters, columns, timezone_name, await spool_event_text_normalizer(db),
            detail="Invalid Archive column filters",
            max_value_length=255,
            number_filters={"consumed_weight_g": _consumed_weight_filter},
            allow_open_date_range=True,
        ))

    # --- summary over ALL filtered spools ---
    summary_row = (
        await db.execute(
            select(
                func.count(Spool.id),
                func.coalesce(func.sum(consumed), 0.0),
                func.coalesce(func.sum(func.coalesce(Spool.purchase_price, 0.0)), 0.0),
                func.coalesce(func.sum(case((Spool.purchase_price.is_(None), 1), else_=0)), 0),
                func.coalesce(func.sum(case((consumption.c.spool_id.is_(None), 1), else_=0)), 0),
                func.coalesce(func.sum(case((Spool.archived_at.is_(None), 1), else_=0)), 0),
            )
            .select_from(source)
            .where(*conditions)
        )
    ).one()
    summary = ArchiveSummary(
        spool_count=int(summary_row[0]),
        consumed_weight_g=_round(summary_row[1]),
        total_spent=_round(summary_row[2]),
        unpriced_count=int(summary_row[3]),
        no_consumption_count=int(summary_row[4]),
        undated_count=int(summary_row[5]),
    )

    # --- page of items ---
    sort_columns: dict[str, Any] = {
        "archived_at": Spool.archived_at,
        "manufacturer": func.lower(Manufacturer.name),
        "filament": func.lower(Filament.designation),
        "material": func.lower(Filament.material_type),
        "purchase_price": Spool.purchase_price,
        "consumed_weight_g": consumed,
    }
    sort_col = sort_columns[sort_by]
    direction = sort_col.asc() if sort_order == "asc" else sort_col.desc()
    rows = (
        await db.execute(
            select(Spool, Filament, Manufacturer, consumed, consumption.c.events)
            .select_from(source)
            .where(*conditions)
            .order_by(sort_col.is_(None), direction, Spool.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    colors = await _colors_by_filament(db, {filament.id for _, filament, *_ in rows})
    items = [
        ArchiveItem(
            id=spool.id,
            filament_id=filament.id,
            filament_name=filament.designation,
            manufacturer_id=manufacturer.id,
            manufacturer_name=manufacturer.name,
            material_type=filament.material_type,
            material_subgroup=filament.material_subgroup,
            colors=colors.get(filament.id, []),
            lot_number=spool.lot_number,
            archived_at=spool.archived_at,
            purchase_date=spool.purchase_date,
            purchase_price=spool.purchase_price,
            remaining_weight_g=spool.remaining_weight_g,
            consumed_weight_g=_round(consumed_g),
            consumed_unknown=not events,
        )
        for spool, filament, manufacturer, consumed_g, events in rows
    ]

    # --- groups over ALL filtered spools ---
    groups: list[ArchiveGroup] = []
    aggregates = (
        func.count(Spool.id),
        func.coalesce(func.sum(consumed), 0.0),
        func.coalesce(func.sum(func.coalesce(Spool.purchase_price, 0.0)), 0.0),
    )
    if group_by == "year":
        groups = await _year_groups(db, source, conditions, aggregates)
    elif group_by is not None:
        key_cols, label_col = {
            "manufacturer": ((Manufacturer.id,), Manufacturer.name),
            "material": ((Filament.material_type,), Filament.material_type),
            "filament": ((Filament.id, Manufacturer.name), Filament.designation),
        }[group_by]
        group_rows = (
            await db.execute(
                select(*key_cols, label_col, *aggregates)
                .select_from(source)
                .where(*conditions)
                .group_by(*key_cols, label_col)
            )
        ).all()
        groups = [
            ArchiveGroup(
                key=str(row[0]),
                # Designations repeat across manufacturers, so a filament names both.
                label=" · ".join(str(part) for part in row[1:-3]),
                spool_count=int(row[-3]),
                consumed_weight_g=_round(row[-2]),
                total_spent=_round(row[-1]),
            )
            for row in group_rows
        ]
        groups.sort(key=lambda g: (-g.consumed_weight_g, g.label or "", g.key))

    # --- top filaments over ALL filtered spools ---
    consumed_sum = func.sum(consumed)
    top_rows = (
        await db.execute(
            select(
                Filament.id,
                Filament.designation,
                Manufacturer.name,
                Filament.material_type,
                func.count(Spool.id),
                consumed_sum,
            )
            .select_from(source)
            .where(*conditions)
            .group_by(Filament.id, Filament.designation, Manufacturer.name, Filament.material_type)
            .having(consumed_sum > 0)
            .order_by(consumed_sum.desc(), Filament.id.desc())
            .limit(TOP_FILAMENTS)
        )
    ).all()
    top_ids = {row[0] for row in top_rows}
    active_counts: dict[int, int] = {}
    if top_ids:
        active_rows = await db.execute(
            select(Spool.filament_id, func.count(Spool.id))
            .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
            .where(Spool.filament_id.in_(top_ids), SpoolStatus.key != ARCHIVED_KEY)
            .group_by(Spool.filament_id)
        )
        active_counts = {fid: int(count) for fid, count in active_rows}
    top_colors = await _colors_by_filament(db, top_ids)
    top_filaments = [
        ArchiveTopFilament(
            filament_id=row[0],
            filament_name=row[1],
            manufacturer_name=row[2],
            material_type=row[3],
            colors=top_colors.get(row[0], []),
            spool_count=int(row[4]),
            consumed_weight_g=_round(row[5]),
            active_spool_count=active_counts.get(row[0], 0),
        )
        for row in top_rows
    ]

    return ArchiveResponse(
        items=items,
        total=summary.spool_count,
        page=page,
        page_size=page_size,
        summary=summary,
        groups=groups,
        top_filaments=top_filaments,
        filter_options=await _filter_options(db, include_color_options),
    )


async def _archived_years(db: DBSession) -> list[int]:
    """Distinct archive years, newest first.

    Steps from one existing year to the next older one, so a stray date far in the
    past or future costs one query instead of expanding the whole range.
    """
    years: list[int] = []
    conditions = [SpoolStatus.key == ARCHIVED_KEY]
    while len(years) < MAX_YEARS:
        newest = (
            await db.execute(
                select(func.max(Spool.archived_at))
                .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
                .where(*conditions)
            )
        ).scalar_one()
        if newest is None:
            break
        year = newest.astimezone(timezone.utc).year
        years.append(year)
        conditions = [
            SpoolStatus.key == ARCHIVED_KEY,
            Spool.archived_at < _year_bounds(year)[0],
        ]
    return years


async def _year_groups(db: DBSession, source, conditions, aggregates) -> list[ArchiveGroup]:
    """One aggregate query per archive year (plus undated): no GROUP BY on a CASE."""
    years = await _archived_years(db)
    groups: list[ArchiveGroup] = []
    scopes: list[tuple[str, str | None, Any]] = [
        (str(y), str(y), and_(Spool.archived_at >= _year_bounds(y)[0], Spool.archived_at < _year_bounds(y)[1]))
        for y in years
    ]
    scopes.append((UNKNOWN, None, Spool.archived_at.is_(None)))
    for key, label, condition in scopes:
        row = (
            await db.execute(
                select(*aggregates).select_from(source).where(*conditions, condition)
            )
        ).one()
        if int(row[0]) == 0:
            continue
        groups.append(
            ArchiveGroup(
                key=key,
                label=label,
                spool_count=int(row[0]),
                consumed_weight_g=_round(row[1]),
                total_spent=_round(row[2]),
            )
        )
    return groups


async def _filter_options(db: DBSession, include_color_options: bool) -> ArchiveFilterOptions:
    archived = SpoolStatus.key == ARCHIVED_KEY
    manufacturers = (
        await db.execute(
            select(Manufacturer.id, Manufacturer.name)
            .join(Filament, Filament.manufacturer_id == Manufacturer.id)
            .join(Spool, Spool.filament_id == Filament.id)
            .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
            .where(archived)
            .distinct()
        )
    ).all()
    materials = (
        await db.execute(
            select(Filament.material_type)
            .join(Spool, Spool.filament_id == Filament.id)
            .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
            .where(archived)
            .distinct()
        )
    ).scalars().all()
    undated = (
        await db.execute(
            select(Spool.id)
            .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
            .where(archived, Spool.archived_at.is_(None))
            .limit(1)
        )
    ).first()
    color_options = None
    if include_color_options:
        archived_filaments = (
            select(Spool.filament_id)
            .join(SpoolStatus, SpoolStatus.id == Spool.status_id)
            .where(archived)
        )
        colors = (await db.execute(
            select(Color.id, Color.name, Color.hex_code, filament_has_named_color())
            .select_from(Filament)
            .outerjoin(FilamentColor, FilamentColor.filament_id == Filament.id)
            .outerjoin(Color, Color.id == FilamentColor.color_id)
            .where(Filament.id.in_(archived_filaments))
            .distinct()
            .order_by(Color.name, Color.id)
        )).all()
        color_options = ArchiveColorOptions(
            stops=[ArchiveColorOption(id=color_id, name=name, hex=hex_code) for color_id, name, hex_code, _ in colors if name],
            has_empty=any(not has_named for _, _, _, has_named in colors),
        )
    return ArchiveFilterOptions(
        manufacturers=[ArchiveManufacturerOption(id=m[0], name=m[1]) for m in sorted(manufacturers, key=lambda m: (m[1].lower(), m[0]))],
        materials=sorted(materials, key=str.lower),
        years=await _archived_years(db),
        has_undated=undated is not None,
        color_options=color_options,
    )
