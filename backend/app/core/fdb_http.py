"""Gemeinsame Header für Anfragen an die FilaMan-DB."""

import logging
import re
import uuid
from functools import lru_cache
from pathlib import Path

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_settings import AppSettings

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}(?:[-.][0-9A-Za-z.]{1,16})?$")
_INSTANCE_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")

# Zufällige Installationskennung, in jedem Worker aus der DB geladen.
_instance_id: str | None = None


@lru_cache(maxsize=1)
def installed_version() -> str:
    """Installierte Version aus version.txt, sonst ``unknown``."""
    for path in (Path("/app/version.txt"), Path(__file__).resolve().parents[3] / "version.txt"):
        if path.is_file():
            version = path.read_text().strip()
            return version if _VERSION_RE.match(version) else "unknown"
    return "unknown"


def _valid_instance_id(value: object) -> bool:
    return isinstance(value, str) and _INSTANCE_ID_RE.match(value) is not None


async def load_instance_id(db: AsyncSession, preferred: str | None = None) -> str | None:
    """Zufällige Installationskennung aus app_settings laden, bei Bedarf einmalig anlegen.

    Sicher bei gleichzeitigem Start mehrerer Worker: bedingtes UPDATE bzw. INSERT,
    danach wird gelesen und zwischengespeichert, was tatsächlich in der DB steht.
    ``preferred`` ist eine gültige ID, die statt einer neuen verwendet wird (Restore).
    """
    global _instance_id
    new_id = preferred if _valid_instance_id(preferred) else uuid.uuid4().hex

    row = (await db.execute(select(AppSettings.id, AppSettings.instance_id).where(AppSettings.id == 1))).first()
    if row is None or not _valid_instance_id(row.instance_id):
        if row is not None:
            condition = AppSettings.instance_id.is_(None)
            if row.instance_id is not None:
                condition = or_(condition, AppSettings.instance_id == row.instance_id)
            result = await db.execute(
                update(AppSettings).where(AppSettings.id == 1, condition).values(instance_id=new_id)
            )
            await db.commit()
            missing = result.rowcount == 0 and (
                await db.scalar(select(AppSettings.id).where(AppSettings.id == 1))
            ) is None
        else:
            missing = True
        if missing:
            try:
                db.add(AppSettings(id=1, instance_id=new_id))
                await db.commit()
            except IntegrityError:
                await db.rollback()  # Ein anderer Worker war schneller.

    stored = await db.scalar(select(AppSettings.instance_id).where(AppSettings.id == 1))
    _instance_id = stored if _valid_instance_id(stored) else None
    return _instance_id


def fdb_headers() -> dict[str, str]:
    """User-Agent mit der FilaMan-Version und, falls geladen, die zufällige Installationskennung.

    Die Kennung dient der FilaMan-DB nur zum Zählen der Installationen und ist weder
    aus Token noch aus Nutzerdaten abgeleitet. Nur für die FilaMan-DB verwenden.
    """
    headers = {"User-Agent": f"FilaMan/{installed_version()}"}
    if _instance_id:
        headers["X-FilaMan-Instance"] = _instance_id
    return headers
