"""Schutz einzelner Hersteller/Filamente vor dem FilaMan-DB-Abgleich.

Geschuetzte Eintraege werden von KEINEM automatischen oder Sammelweg des Imports veraendert.
Manuelles Bearbeiten, Verknuepfen, Trennen und explizites Einreichen bleiben erlaubt.

Wirksamer Filamentschutz = filament.fdb_protected ODER
(hersteller.fdb_protected UND hersteller.fdb_protect_filaments).
Dies ist die einzige Stelle, an der diese Regel steht (Funktion und SQL-Ausdruck).
"""

from __future__ import annotations

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models import Filament, Manufacturer


def filament_effectively_protected(
    filament_protected: bool | None,
    manufacturer_protected: bool | None,
    manufacturer_protects_filaments: bool | None,
) -> bool:
    return bool(filament_protected) or (bool(manufacturer_protected) and bool(manufacturer_protects_filaments))


def filament_protected_clause() -> ColumnElement[bool]:
    """SQL-Ausdruck derselben Regel; setzt einen Join/Zugriff auf Manufacturer voraus."""
    return or_(
        Filament.fdb_protected.is_(True),
        and_(Manufacturer.fdb_protected.is_(True), Manufacturer.fdb_protect_filaments.is_(True)),
    )


def filament_is_protected(fil: Filament, mfr: Manufacturer | None) -> bool:
    """Wirksamer Schutz eines geladenen Filaments; ``mfr`` explizit uebergeben (kein Lazy-Load)."""
    return filament_effectively_protected(
        fil.fdb_protected,
        mfr.fdb_protected if mfr is not None else False,
        mfr.fdb_protect_filaments if mfr is not None else False,
    )


async def protected_filament_ids(db: AsyncSession, filament_ids: list[int] | None = None) -> set[int]:
    """IDs wirksam geschuetzter Filamente (eine Abfrage); ohne Liste alle."""
    stmt = (
        select(Filament.id)
        .join(Manufacturer, Manufacturer.id == Filament.manufacturer_id)
        .where(filament_protected_clause())
    )
    if filament_ids is not None:
        if not filament_ids:
            return set()
        stmt = stmt.where(Filament.id.in_(filament_ids))
    return {row[0] for row in (await db.execute(stmt)).all()}


async def protected_manufacturer_ids(db: AsyncSession) -> set[int]:
    return {row[0] for row in (await db.execute(select(Manufacturer.id).where(Manufacturer.fdb_protected.is_(True)))).all()}
