"""serialize() liefert das lokale Link-Ziel eines Beitrags (oder None, wenn gelöscht)."""

import pytest
from sqlalchemy import delete

from app.models import FilamentDBContribution, FilamentPrinterProfile, Manufacturer
from app.services import filamentdb_contribution_service as svc
from tests.test_filamentdb_contributions import entities  # noqa: F401


async def _target(db, entity_type, local_id):
    row = FilamentDBContribution(entity_type=entity_type, local_id=local_id, status="pending")
    return (await svc.serialize(db, row, user_names={}))["target"]


@pytest.mark.asyncio
async def test_target_per_entity_type(db_session, entities):  # noqa: F811
    fil, mfr, printer, profile = entities["fil"], entities["mfr"], entities["printer"], entities["profile"]
    assert await _target(db_session, "manufacturer", mfr.id) == {"type": "manufacturer", "id": mfr.id}
    assert await _target(db_session, "filament", fil.id) == {"type": "filament", "id": fil.id}
    assert await _target(db_session, "printer_model", printer.id) == {"type": "printer", "id": printer.id}
    assert await _target(db_session, "printer_model", -profile.id) == {"type": "filament", "id": fil.id}
    assert await _target(db_session, "print_profile", profile.id) == {"type": "filament", "id": fil.id}


@pytest.mark.asyncio
async def test_target_is_none_when_object_deleted(db_session, entities):  # noqa: F811
    profile_id = entities["profile"].id
    await db_session.execute(delete(FilamentPrinterProfile))
    await db_session.commit()
    assert await _target(db_session, "print_profile", profile_id) is None
    assert await _target(db_session, "printer_model", -profile_id) is None
    assert await _target(db_session, "manufacturer", 99999) is None
    assert await _target(db_session, "filament", 99999) is None
    assert await _target(db_session, "printer_model", 99999) is None
