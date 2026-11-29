"""Reviewed, atomic color cleanup without changing the existing CRUD contract."""

import hashlib
import json
from contextlib import asynccontextmanager
from collections import Counter
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import DBSession, PrincipalDep, RequirePermission, ensure_any_permission
from app.core.event_bus import event_bus
from app.models import Color, Filament, FilamentColor
from app.services.filamentdb_contribution_service import is_hex_only_name
from app.utils.colors import normalize_hex_color

router = APIRouter()


class ReviewedColor(BaseModel):
    id: int = Field(gt=0)
    token: str = Field(min_length=64, max_length=64)


class CleanupRequest(BaseModel):
    records: list[ReviewedColor] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({record.id for record in self.records}) != len(self.records):
            raise ValueError("Review each color once")
        return self


class MergeRequest(CleanupRequest):
    survivor_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=100)


class CombineRequest(MergeRequest):
    hex_code: str

    @field_validator("hex_code")
    @classmethod
    def normalized_hex(cls, value: str) -> str:
        return normalize_hex_color(value)


class CleanupColor(BaseModel):
    id: int
    name: str
    hex_code: str
    custom_fields: dict[str, JsonValue] | None
    usage_count: int
    token: str


class UnnamedColor(BaseModel):
    id: int
    suggestion: str | None
    filament_count: int


class HiddenName(BaseModel):
    color_id: int
    name: str
    filament_count: int


class CleanupSnapshot(BaseModel):
    items: list[CleanupColor]
    groups: list[list[int]]
    unnamed: list[UnnamedColor] = Field(default_factory=list)
    hidden_names: list[HiddenName] = Field(default_factory=list)


def _real_name(value: str | None) -> str | None:
    """Trimmed value if it is a usable real color name (1..100 chars, not just a hex code)."""
    name = (value or "").strip()
    if not name or len(name) > 100 or is_hex_only_name(name):
        return None
    return name


def _is_unnamed(name: str | None) -> bool:
    return not (name or "").strip() or is_hex_only_name(name)


def is_unnamed_color_name(name: str | None) -> bool:
    """Public: Farbe ohne echten Namen (leer oder nur Hex-Code)."""
    return _is_unnamed(name)


def _most_common(names: list[str]) -> str:
    counts = Counter(names)
    return min(counts, key=lambda n: (-counts[n], n))


class RenameItem(BaseModel):
    id: int = Field(gt=0)
    token: str = Field(min_length=64, max_length=64)
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def real_name(cls, value: str) -> str:
        name = value.strip()
        if not name or is_hex_only_name(name):
            raise ValueError("Enter a real color name")
        return name


class RenameUnnamedRequest(BaseModel):
    items: list[RenameItem] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("Review each color once")
        return self


class AdoptItem(BaseModel):
    color_id: int = Field(gt=0)
    token: str = Field(min_length=64, max_length=64)
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def real_name(cls, value: str) -> str:
        name = value.strip()
        if not name or is_hex_only_name(name):
            raise ValueError("Enter a real color name")
        return name


class AdoptNamesRequest(BaseModel):
    items: list[AdoptItem] = Field(min_length=1, max_length=1000)


class CleanupResult(BaseModel):
    changed: int


def duplicate_key(hex_code: str) -> str | None:
    try:
        normalized = normalize_hex_color(hex_code)
    except ValueError:
        return None
    return normalized[:-2] if len(normalized) == 9 and normalized.endswith("FF") else normalized


async def snapshot(db, ids: list[int] | None = None, *, lock: bool = False) -> CleanupSnapshot:
    query = select(Color).order_by(Color.id).execution_options(populate_existing=True)
    links_query = select(FilamentColor).order_by(FilamentColor.id).execution_options(populate_existing=True)
    if ids is not None:
        query = query.where(Color.id.in_(ids))
        links_query = links_query.where(FilamentColor.color_id.in_(ids))
    if lock:
        query = query.with_for_update()
        links_query = links_query.with_for_update()
    colors = (await db.execute(query)).scalars().all()
    links: dict[int, list] = {}
    for link in (await db.execute(links_query)).scalars():
        links.setdefault(link.color_id, []).append([
            link.id, link.filament_id, link.position, link.display_name_override, str(link.created_at),
        ])
    items = []
    groups: dict[str, list[int]] = {}
    for color in colors:
        assignments = links.get(color.id, [])
        data = {
            "id": color.id, "name": color.name, "hex_code": color.hex_code,
            "custom_fields": color.custom_fields, "usage_count": len(assignments),
        }
        token_data = [data, color.record_token, str(color.created_at), str(color.updated_at), assignments]
        token = hashlib.sha256(json.dumps(token_data, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()
        items.append(CleanupColor(**data, token=token))
        key = duplicate_key(color.hex_code)
        if key is not None:
            groups.setdefault(key, []).append(color.id)
    snap = CleanupSnapshot(items=items, groups=[group for group in groups.values() if len(group) > 1])
    if not lock and ids is None:
        snap.unnamed, snap.hidden_names = await _name_hints(db, colors, links)
    return snap


async def _name_hints(db, colors, links) -> tuple[list[UnnamedColor], list[HiddenName]]:
    # links rows: [link_id, filament_id, position, override, created_at]
    unnamed_colors = [c for c in colors if _is_unnamed(c.name)]
    solo_names: dict[int, list[str]] = {}
    if unnamed_colors:
        filament_ids = {row[1] for c in unnamed_colors for row in links.get(c.id, [])}
        if filament_ids:
            totals: dict[int, int] = {}
            for fid, count in (await db.execute(
                select(FilamentColor.filament_id, func.count()).where(FilamentColor.filament_id.in_(filament_ids)).group_by(FilamentColor.filament_id)
            )).all():
                totals[fid] = count
            names = {fid: name for fid, name in (await db.execute(
                select(Filament.id, Filament.manufacturer_color_name).where(Filament.id.in_(filament_ids))
            )).all()}
            for c in unnamed_colors:
                for row in links.get(c.id, []):
                    real = _real_name(names.get(row[1]))
                    if real and totals.get(row[1]) == 1:
                        solo_names.setdefault(c.id, []).append(real)
    unnamed: list[UnnamedColor] = []
    suggestions: dict[int, str] = {}
    for c in unnamed_colors:
        overrides = [n for n in (_real_name(row[3]) for row in links.get(c.id, [])) if n]
        pool = overrides or solo_names.get(c.id, [])
        suggestion = _most_common(pool)[:100] if pool else None
        if suggestion:
            suggestions[c.id] = suggestion
        unnamed.append(UnnamedColor(id=c.id, suggestion=suggestion, filament_count=len({row[1] for row in links.get(c.id, [])})))
    hidden: list[HiddenName] = []
    for c in colors:
        own = (c.name or "").strip().lower()
        groups: dict[str, list[tuple[str, int]]] = {}
        for row in links.get(c.id, []):
            real = _real_name(row[3])
            if real and real.lower() != own:
                groups.setdefault(real.lower(), []).append((real, row[1]))
        for key, entries in groups.items():
            if suggestions.get(c.id, "").lower() == key:
                continue
            hidden.append(HiddenName(
                color_id=c.id, name=_most_common([e[0] for e in entries]),
                filament_count=len({e[1] for e in entries}),
            ))
    return unnamed, hidden


def conflict():
    return HTTPException(409, detail={"code": "color_review_changed", "message": "Colors changed or are in use. Refresh and review again."})


def name_collision():
    return HTTPException(409, detail={
        "code": "color_name_collision",
        "message": "Another color already has this name and hex. Choose a different name or select that color too.",
    })


def _is_name_collision(error: IntegrityError) -> bool:
    original = error.orig
    message = str(original)
    if message == "UNIQUE constraint failed: colors.name, colors.hex_code":
        return True
    if (getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)) == "23505":
        constraint = getattr(getattr(original, "diag", None), "constraint_name", None) or getattr(original.__cause__, "constraint_name", None)
        return constraint == "uq_colors_name_hex" or message.splitlines()[0].endswith('unique constraint "uq_colors_name_hex"')
    if len(original.args) > 1 and original.args[0] == 1062:
        return str(original.args[1]).rpartition("for key ")[2].split(".")[-1].strip("'`") == "uq_colors_name_hex"
    return False


@asynccontextmanager
async def reviewed_transaction(db, records: list[ReviewedColor]):
    ids = sorted(record.id for record in records)
    try:
        if db.get_bind().dialect.name == "sqlite":
            # Acquire SQLite's writer lock before reading references; preserve review timestamps.
            await db.execute(update(Color).where(Color.id.in_(ids)).values(id=Color.id, updated_at=Color.updated_at))
        current = await snapshot(db, ids, lock=True)
        tokens = {color.id: color.token for color in current.items}
        if any(tokens.get(record.id) != record.token for record in records):
            raise conflict()
        yield current.items
        await db.commit()
    except Exception:
        await db.rollback()
        raise


@router.get("/cleanup", response_model=CleanupSnapshot)
async def preview_cleanup(db: DBSession, principal: PrincipalDep):
    return await snapshot(db)


@router.post("/bulk-delete", response_model=CleanupResult, dependencies=[RequirePermission("colors:delete")])
async def bulk_delete_colors(data: CleanupRequest, db: DBSession):
    async with reviewed_transaction(db, data.records) as colors:
        if any(color.usage_count for color in colors):
            raise conflict()
        await db.execute(delete(Color).where(Color.id.in_([color.id for color in colors])))
    await event_bus.publish({"event": "colors_changed"})
    return CleanupResult(changed=len(colors))


@router.post("/merge", response_model=CleanupResult, dependencies=[
    RequirePermission("colors:delete"), RequirePermission("colors:update"), RequirePermission("filaments:update"),
])
async def merge_colors(data: MergeRequest, db: DBSession):
    return await _merge_reviewed_colors(data, db)


@router.post("/combine", response_model=CleanupResult, dependencies=[
    RequirePermission("colors:delete"), RequirePermission("colors:update"), RequirePermission("filaments:update"),
])
async def combine_colors(data: CombineRequest, db: DBSession):
    return await _merge_reviewed_colors(data, db, hex_code=data.hex_code)


def _merge_custom_fields(sources: list[dict | None]) -> dict:
    fields: dict = {}
    for source in sources:
        for key, value in (source or {}).items():
            if key in fields and json.dumps(fields[key], sort_keys=True, allow_nan=False) != json.dumps(value, sort_keys=True, allow_nan=False):
                raise HTTPException(422, detail={
                    "code": "color_metadata_conflict",
                    "message": "These colors contain conflicting stored data. No colors were changed. Leave them separate or resolve the data in the integration that created it.",
                })
            fields[key] = value
    return fields


async def _merge_reviewed_colors(data: MergeRequest, db, *, hex_code: str | None = None) -> CleanupResult:
    name = data.name.strip()
    async with reviewed_transaction(db, data.records) as colors:
        by_id = {color.id: color for color in colors}
        keys = {duplicate_key(color.hex_code) for color in colors}
        if len(colors) < 2 or data.survivor_id not in by_id or not name or (hex_code is None and (None in keys or len(keys) != 1)):
            raise HTTPException(422, detail={"code": "invalid_merge", "message": "Choose matching colors and a survivor."})
        result_hex = hex_code if hex_code is not None else by_id[data.survivor_id].hex_code
        collision = await db.scalar(select(Color.id).where(
            Color.name == name, Color.hex_code == result_hex,
            Color.id.not_in(list(by_id)),
        ).limit(1))
        if collision is not None:
            raise name_collision()
        fields = _merge_custom_fields([color.custom_fields for color in colors])
        source_ids = [color.id for color in colors if color.id != data.survivor_id]
        affected = select(FilamentColor.filament_id).where(FilamentColor.color_id.in_(list(by_id)))
        # shortcut: MySQL retains whole-second precision; use DATETIME(6) if sub-second sync is required.
        await db.execute(update(Filament).where(Filament.id.in_(affected)).values(updated_at=datetime.now(UTC)))
        await db.execute(update(FilamentColor).where(FilamentColor.color_id.in_(source_ids)).values(color_id=data.survivor_id))
        await db.execute(delete(Color).where(Color.id.in_(source_ids)))
        try:
            await db.execute(update(Color).where(Color.id == data.survivor_id).values(name=name, hex_code=result_hex, custom_fields=fields or None))
        except IntegrityError as exc:
            if _is_name_collision(exc):
                raise name_collision() from exc
            raise
    await event_bus.publish({"event": "colors_changed"}, {"event": "filaments_changed"})
    return CleanupResult(changed=len(source_ids))


@router.post("/rename-unnamed", response_model=CleanupResult, dependencies=[RequirePermission("colors:update")])
async def rename_unnamed_colors(data: RenameUnnamedRequest, db: DBSession, principal: PrincipalDep):
    records = [ReviewedColor(id=item.id, token=item.token) for item in data.items]
    merged = False
    async with reviewed_transaction(db, records) as colors:
        by_id = {color.id: color for color in colors}
        if any(not _is_unnamed(by_id[item.id].name) for item in data.items):
            raise conflict()
        try:
            for item in data.items:
                source = by_id[item.id]
                source_key = duplicate_key(source.hex_code)
                candidates = (await db.execute(
                    select(Color).where(
                        or_(Color.name == item.name, func.lower(Color.name) == item.name.lower()),
                        Color.id != item.id,
                    ).order_by(Color.id).with_for_update().execution_options(populate_existing=True)
                )).scalars().all()
                matching = [
                    c for c in candidates
                    if c.hex_code == source.hex_code or (source_key is not None and duplicate_key(c.hex_code) == source_key)
                ]
                if not matching:
                    await db.execute(update(Color).where(Color.id == item.id).values(name=item.name))
                    continue
                target = min(matching, key=lambda c: (
                    not (c.name == item.name and c.hex_code == source.hex_code), c.name != item.name, c.id,
                ))
                if not merged:
                    for key in ("colors:delete", "filaments:update"):
                        await ensure_any_permission(db, principal, key)
                    merged = True
                fields = _merge_custom_fields([target.custom_fields, source.custom_fields])
                affected = select(FilamentColor.filament_id).where(FilamentColor.color_id == source.id)
                await db.execute(update(Filament).where(Filament.id.in_(affected)).values(updated_at=datetime.now(UTC)))
                await db.execute(update(FilamentColor).where(FilamentColor.color_id == source.id).values(color_id=target.id))
                await db.execute(delete(Color).where(Color.id == source.id))
                if fields != (target.custom_fields or {}):
                    await db.execute(update(Color).where(Color.id == target.id).values(custom_fields=fields or None))
        except IntegrityError as exc:
            if _is_name_collision(exc):
                raise name_collision() from exc
            raise
    events = [{"event": "colors_changed"}]
    if merged:
        events.append({"event": "filaments_changed"})
    await event_bus.publish(*events)
    return CleanupResult(changed=len(data.items))


@router.post("/adopt-names", response_model=CleanupResult, dependencies=[
    RequirePermission("colors:create"), RequirePermission("filaments:update"),
])
async def adopt_names(data: AdoptNamesRequest, db: DBSession):
    tokens: dict[int, str] = {}
    for item in data.items:
        if tokens.setdefault(item.color_id, item.token) != item.token:
            raise conflict()
    records = [ReviewedColor(id=cid, token=token) for cid, token in tokens.items()]
    moved = 0
    async with reviewed_transaction(db, records) as colors:
        by_id = {color.id: color for color in colors}
        now = datetime.now(UTC)
        try:
            for item in data.items:
                source = by_id[item.color_id]
                same_hex = Color.hex_code == source.hex_code
                target_id = await db.scalar(select(Color.id).where(Color.name == item.name, same_hex).limit(1))
                if target_id is None:
                    target_id = await db.scalar(select(Color.id).where(func.lower(Color.name) == item.name.lower(), same_hex).order_by(Color.id).limit(1))
                if target_id is None:
                    target = Color(name=item.name, hex_code=source.hex_code)
                    db.add(target)
                    await db.flush()
                    target_id = target.id
                if target_id == source.id:
                    continue
                links = (await db.execute(select(FilamentColor).where(FilamentColor.color_id == source.id))).scalars().all()
                matching = [link for link in links if (link.display_name_override or "").strip().lower() == item.name.lower()]
                if not matching:
                    continue
                await db.execute(update(Filament).where(Filament.id.in_({link.filament_id for link in matching})).values(updated_at=now))
                await db.execute(update(FilamentColor).where(FilamentColor.id.in_([link.id for link in matching])).values(color_id=target_id))
                moved += len(matching)
        except IntegrityError as exc:
            if _is_name_collision(exc):
                raise name_collision() from exc
            raise
    await event_bus.publish({"event": "colors_changed"}, {"event": "filaments_changed"})
    return CleanupResult(changed=moved)
