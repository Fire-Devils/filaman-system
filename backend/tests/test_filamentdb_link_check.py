"""Link check: merged manufacturers, dead/inactive IDs, ID-only matching of linked filaments."""

from types import SimpleNamespace

import pytest
from app.api.v1 import filamentdb_proxy
from app.core.cache import response_cache
from app.models import FilamentDBContribution
from app.models.filament import Filament, Manufacturer
from app.services.filamentdb_import_service import (
    SYNC_CACHE_KEY,
    FilamentDBImportService,
    ImportResult,
    apply_manufacturer_redirects,
    parse_manufacturer_redirects,
)
from fastapi import HTTPException
from sqlalchemy import select


@pytest.fixture(autouse=True)
def _clear_cache():
    response_cache.clear()
    yield
    response_cache.clear()


def _payload(**overrides):
    payload = {
        "synced_at": "2026-01-01T00:00:00Z",
        "manufacturers": [{"id": 5, "name": "Acme"}],
        "filaments": [
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Linked PLA",
             "diameter_mm": 1.75, "color_mode": "single"},
        ],
        "materials": [{"id": 6, "key": "PLA"}],
        "spool_profiles": [],
        "colors": [],
    }
    payload.update(overrides)
    response_cache.set(SYNC_CACHE_KEY, {"snapshot_id": "snap", "data": payload})
    return payload


async def _mfr(db, name, fdb_id=None, **cf):
    fields = dict(cf)
    if fdb_id is not None:
        fields["filamentdb_id"] = fdb_id
    mfr = Manufacturer(name=name, custom_fields=fields or None)
    db.add(mfr)
    await db.flush()
    return mfr


async def _fil(db, mfr, designation="Linked PLA", fdb_id=71):
    fil = Filament(
        manufacturer_id=mfr.id, designation=designation, material_type="PLA", diameter_mm=1.75,
        color_mode="single", custom_fields={"filamentdb_id": fdb_id} if fdb_id else None,
    )
    db.add(fil)
    await db.flush()
    return fil


def _issues(out, entity=None):
    return [i for i in out["link_issues"] if entity is None or i["entity"] == entity]


# ---------------------------------------------------------------- redirects


def test_parse_redirects_is_optional_and_resolves_chains():
    assert parse_manufacturer_redirects({}) == {}
    assert parse_manufacturer_redirects({"manufacturer_redirects": "junk"}) == {}
    parsed = parse_manufacturer_redirects(
        {"manufacturer_redirects": [{"from_id": 1, "to_id": 2}, {"from_id": 2, "to_id": 3}, {"from_id": "x"}]}
    )
    assert parsed == {1: 3, 2: 3}


@pytest.mark.asyncio
async def test_redirect_rewrites_id_catalog_sources_and_contribution(db_session):
    mfr = await _mfr(db_session, "Acme", 5, catalog_sources={"filamentdb": {"id": 5}}, note="keep")
    db_session.add(FilamentDBContribution(
        entity_type="manufacturer", local_id=mfr.id, remote_entity_id=5, status="linked",
    ))
    other_contrib = FilamentDBContribution(
        entity_type="manufacturer", local_id=mfr.id + 100, remote_entity_id=5, status="linked",
    )
    db_session.add(other_contrib)
    await db_session.flush()
    out = await apply_manufacturer_redirects(db_session, {5: 9})
    await db_session.commit()
    assert out["relinked"] == [{"local_id": mfr.id, "name": "Acme", "from_id": 5, "to_id": 9}]
    assert out["conflicts"] == []
    await db_session.refresh(mfr)
    assert mfr.custom_fields == {"filamentdb_id": 9, "catalog_sources": {"filamentdb": {"id": 9}}, "note": "keep"}
    rows = (await db_session.execute(select(FilamentDBContribution).order_by(FilamentDBContribution.id))).scalars().all()
    assert rows[0].remote_entity_id == 9
    assert rows[1].remote_entity_id == 5  # another manufacturer's row is untouched


@pytest.mark.asyncio
async def test_redirect_without_write_only_resolves(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    out = await apply_manufacturer_redirects(db_session, {5: 9}, write=False)
    assert out["relinked"][0]["to_id"] == 9
    assert mfr.custom_fields == {"filamentdb_id": 5}


@pytest.mark.asyncio
async def test_redirect_conflict_when_target_already_held(db_session):
    old = await _mfr(db_session, "Old Acme", 5)
    new = await _mfr(db_session, "New Acme", 9)
    out = await apply_manufacturer_redirects(db_session, {5: 9})
    assert out["relinked"] == []
    [conflict] = out["conflicts"]
    assert (conflict["local_id"], conflict["conflict_local_id"], conflict["conflict_local_name"]) == (
        old.id, new.id, "New Acme",
    )
    assert old.custom_fields == {"filamentdb_id": 5} and new.custom_fields == {"filamentdb_id": 9}


@pytest.mark.asyncio
async def test_redirect_conflict_when_two_locals_merge_into_same_target(db_session):
    a = await _mfr(db_session, "A", 5)
    b = await _mfr(db_session, "B", 6)
    out = await apply_manufacturer_redirects(db_session, {5: 9, 6: 9})
    assert out["relinked"] == [] and len(out["conflicts"]) == 2
    assert a.custom_fields == {"filamentdb_id": 5} and b.custom_fields == {"filamentdb_id": 6}


@pytest.mark.asyncio
async def test_redirect_then_update_writes_to_the_right_manufacturer(db_session):
    mfr = await _mfr(db_session, "Locally Renamed", 5)
    fil = await _fil(db_session, mfr)
    bystander = await _mfr(db_session, "Acme", None)
    _payload(
        manufacturers=[{"id": 9, "name": "Acme", "website": "https://acme.example"}],
        filaments=[{"id": 71, "manufacturer_id": 9, "material_id": 6, "designation": "Linked PLA Pro",
                    "diameter_mm": 1.75, "color_mode": "single"}],
        manufacturer_redirects=[{"from_id": 5, "to_id": 9}],
    )
    service = FilamentDBImportService(db_session)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert out["relinked"] == [{"local_id": mfr.id, "name": "Locally Renamed", "from_id": 5, "to_id": 9}]
    assert _issues(out) == []
    [group] = out["manufacturers"]
    assert group["local_id"] == mfr.id and group["fdb_manufacturer_id"] == 9
    result = await service.update_linked_filaments(
        [{"fdb_id": 71, "fields": ["designation"]}],
        [{"fdb_manufacturer_id": 9, "fields": ["url"]}],
        snapshot_id="snap",
    )
    assert result.filaments_updated == 1 and result.manufacturers_updated == 1
    await db_session.refresh(mfr)
    await db_session.refresh(bystander)
    await db_session.refresh(fil)
    assert mfr.url == "https://acme.example" and mfr.name == "Locally Renamed"
    assert mfr.custom_fields["filamentdb_id"] == 9
    assert bystander.url is None
    assert fil.designation == "Linked PLA Pro"


@pytest.mark.asyncio
async def test_execute_applies_redirect_before_matching_manufacturers(db_session):
    mfr = await _mfr(db_session, "Renamed Locally", 5)
    _payload(
        manufacturers=[{"id": 9, "name": "Acme"}],
        filaments=[],
        manufacturer_redirects=[{"from_id": 5, "to_id": 9}],
    )
    result = await FilamentDBImportService(db_session).execute(snapshot_id="snap")
    assert result.manufacturers_created == 0 and result.manufacturers_skipped == 1
    await db_session.refresh(mfr)
    assert mfr.custom_fields["filamentdb_id"] == 9
    assert len((await db_session.execute(select(Manufacturer))).scalars().all()) == 1


# ---------------------------------------------------------------- link check


@pytest.mark.asyncio
async def test_old_server_without_new_fields_reports_only_truly_missing(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    await _fil(db_session, mfr)
    await _fil(db_session, mfr, "Gone", 99)
    ghost = await _mfr(db_session, "Ghost", 77)
    _payload()
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["relinked"] == []
    assert [m["fdb_id"] for m in out["missing_in_db"]] == [99]
    assert {(i["entity"], i["local_id"], i["reason"]) for i in out["link_issues"]} == {
        ("filament", next(i["local_id"] for i in out["link_issues"] if i["fdb_id"] == 99), "missing"),
        ("manufacturer", ghost.id, "missing"),
    }
    fil_issue = _issues(out, "filament")[0]
    assert fil_issue["name"] == "Gone" and fil_issue["manufacturer_name"] == "Acme"


@pytest.mark.asyncio
async def test_every_filament_sharing_a_dead_id_is_reported(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    first = await _fil(db_session, mfr, "Gone A", 99)
    second = await _fil(db_session, mfr, "Gone B", 99)
    _payload()
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert [i["local_id"] for i in _issues(out, "filament")] == [first.id, second.id]


@pytest.mark.asyncio
async def test_empty_linked_still_checks_manufacturers(db_session):
    ghost = await _mfr(db_session, "Ghost", 77)
    _payload()
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["linked_count"] == 0
    assert [(i["local_id"], i["reason"]) for i in out["link_issues"]] == [(ghost.id, "missing")]


@pytest.mark.asyncio
async def test_broken_payload_never_reports_everything_missing(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    await _fil(db_session, mfr)
    service = FilamentDBImportService(db_session)
    _payload(filaments=[])
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert out["missing_in_db"] == [] and _issues(out, "filament") == []
    _payload(manufacturers=[])
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert _issues(out, "manufacturer") == []


@pytest.mark.asyncio
async def test_inactive_entries_are_issues_not_missing(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    fil = await _fil(db_session, mfr)
    _payload(
        manufacturers=[{"id": 5, "name": "Acme", "is_active": False}],
        filaments=[{"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Linked PLA",
                    "diameter_mm": 1.75, "color_mode": "single", "is_active": False}],
    )
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["missing_in_db"] == []
    assert {(i["entity"], i["local_id"], i["reason"]) for i in out["link_issues"]} == {
        ("filament", fil.id, "inactive"), ("manufacturer", mfr.id, "inactive"),
    }


@pytest.mark.asyncio
async def test_merge_conflict_issue_has_target_and_conflicting_manufacturer(db_session):
    old = await _mfr(db_session, "Old Acme", 5)
    new = await _mfr(db_session, "New Acme", 9)
    _payload(
        manufacturers=[{"id": 9, "name": "Acme"}],
        filaments=[],
        manufacturer_redirects=[{"from_id": 5, "to_id": 9}],
    )
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["relinked"] == []
    [issue] = _issues(out)
    assert issue == {
        "entity": "manufacturer", "local_id": old.id, "name": "Old Acme", "fdb_id": 5,
        "reason": "merge_conflict", "target_fdb_id": 9, "target_name": "Acme",
        "conflict_local_id": new.id, "conflict_local_name": "New Acme",
    }


@pytest.mark.asyncio
async def test_linked_filament_under_renamed_manufacturer_is_not_missing(db_session):
    mfr = await _mfr(db_session, "Completely Renamed")  # no stored FDB id, name differs
    fil = await _fil(db_session, mfr)
    _payload()
    service = FilamentDBImportService(db_session)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert out["missing_in_db"] == [] and _issues(out, "filament") == []
    diff = await service.diff_filaments([71], snapshot_id="snap")
    assert diff.results[0]["local_id"] == fil.id and not diff.results[0].get("not_found")


@pytest.mark.asyncio
async def test_diff_endpoint_prefers_matching_manufacturer_then_falls_back(db_session):
    foreign_mfr = await _mfr(db_session, "Other")
    foreign = await _fil(db_session, foreign_mfr)
    acme = await _mfr(db_session, "Acme")
    own = await _fil(db_session, acme)
    _payload()
    service = FilamentDBImportService(db_session)
    assert (await service.diff_filaments([71], snapshot_id="snap")).results[0]["local_id"] == own.id
    # linked compare uses the row _linked_local_filaments picks (lowest local id)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert out["linked_count"] == 1
    await db_session.delete(own)
    await db_session.commit()
    assert (await service.diff_filaments([71], snapshot_id="snap")).results[0]["local_id"] == foreign.id


@pytest.mark.asyncio
async def test_import_recognises_filament_linked_under_other_manufacturer(db_session):
    foreign_mfr = await _mfr(db_session, "Renamed Brand")
    foreign = await _fil(db_session, foreign_mfr)
    _payload()
    service = FilamentDBImportService(db_session)
    preview = await service.preview(snapshot_id="snap")
    assert preview.filaments[0]["_exists"] is True
    selected = await service.fetch_filaments([5], snapshot_id="snap")
    assert selected.filaments[0]["_exists"] is True
    result = await service.execute(filament_ids=[71], update_filament_ids=[71], snapshot_id="snap")
    assert result.filaments_created == 0 and result.filaments_updated == 1
    filaments = (await db_session.execute(select(Filament))).scalars().all()
    assert [f.id for f in filaments] == [foreign.id]
    assert filaments[0].manufacturer_id == foreign_mfr.id  # never moved
    assert filaments[0].custom_fields["filamentdb_id"] == 71


@pytest.mark.asyncio
async def test_import_prefers_row_with_matching_manufacturer(db_session):
    foreign_mfr = await _mfr(db_session, "Other")
    foreign = await _fil(db_session, foreign_mfr)
    acme = await _mfr(db_session, "Acme", 5)
    own = await _fil(db_session, acme, "Something Else")
    _payload()
    await FilamentDBImportService(db_session).execute(
        filament_ids=[71], update_filament_ids=[71], snapshot_id="snap"
    )
    await db_session.refresh(own)
    await db_session.refresh(foreign)
    assert own.designation == "Linked PLA"
    assert foreign.designation == "Linked PLA"  # untouched (same text as before)
    assert foreign.manufacturer_id == foreign_mfr.id


@pytest.mark.asyncio
async def test_inactive_entries_are_not_offered_as_new_imports(db_session):
    _payload(
        manufacturers=[{"id": 5, "name": "Acme"}, {"id": 6, "name": "Dead", "is_active": False}],
        filaments=[
            {"id": 71, "manufacturer_id": 5, "material_id": 6, "designation": "Active", "color_mode": "single"},
            {"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "Retired",
             "color_mode": "single", "is_active": False},
        ],
    )
    service = FilamentDBImportService(db_session)
    preview = await service.preview(snapshot_id="snap")
    assert [m["id"] for m in preview.manufacturers] == [5]
    assert [f["id"] for f in preview.filaments] == [71]
    assert [m["id"] for m in (await service.preview_manufacturers(snapshot_id="snap")).manufacturers] == [5]
    assert [f["id"] for f in (await service.fetch_filaments([5], snapshot_id="snap")).filaments] == [71]
    result = await service.execute(snapshot_id="snap")
    assert result.manufacturers_created == 1 and result.filaments_created == 1


@pytest.mark.asyncio
async def test_inactive_filament_is_no_unlinked_suggestion(db_session):
    mfr = await _mfr(db_session, "Acme")
    await _fil(db_session, mfr, "Retired", None)
    _payload(filaments=[{"id": 72, "manufacturer_id": 5, "material_id": 6, "designation": "Retired",
                         "color_mode": "single", "is_active": False}])
    out = await FilamentDBImportService(db_session).unlinked_suggestions(snapshot_id="snap")
    assert out["items"][0]["suggestion"] is None


# ---------------------------------------------------------------- same-name collision


@pytest.mark.asyncio
async def test_import_manufacturers_reuses_same_name_with_other_id(db_session):
    mfr = await _mfr(db_session, "Acme", 99)
    result = ImportResult()
    mapping = await FilamentDBImportService(db_session)._import_manufacturers(
        [{"id": 5, "name": "ACME"}], result
    )
    assert mapping == {5: mfr.id}
    assert result.manufacturers_created == 0 and result.manufacturers_skipped == 1
    assert mfr.custom_fields == {"filamentdb_id": 99}
    assert len(result.warnings) == 1
    assert len((await db_session.execute(select(Manufacturer))).scalars().all()) == 1


def _prepare_request(**kw):
    return filamentdb_proxy.PrepareFilamentRequest(
        manufacturer_name=kw.pop("name", "Acme"), manufacturer_fdb_id=kw.pop("fdb_id", 9),
        designation="PLA", **kw,
    )


_ADMIN = SimpleNamespace(is_superadmin=True, scopes=None, auth_type="user", user_id=1)


@pytest.mark.asyncio
async def test_prepare_reuses_same_name_with_other_id(db_session, monkeypatch):
    mfr = await _mfr(db_session, "Acme", 99)
    async def no_merge(_id):
        return {"id": 9}
    monkeypatch.setattr(filamentdb_proxy, "fetch_fdb_manufacturer", no_merge)
    result = await filamentdb_proxy.prepare_filament(_prepare_request(), db_session, _ADMIN)
    assert result.manufacturer_id == mfr.id and result.manufacturer_created is False
    await db_session.refresh(mfr)
    assert mfr.custom_fields == {"filamentdb_id": 99}


@pytest.mark.asyncio
async def test_prepare_uses_manufacturer_linked_to_merged_id_and_rewrites(db_session, monkeypatch):
    mfr = await _mfr(db_session, "Old Name", 5)
    async def merged(_id):
        return {"id": 9, "name": "Acme", "merged_ids": [5]}
    monkeypatch.setattr(filamentdb_proxy, "fetch_fdb_manufacturer", merged)
    result = await filamentdb_proxy.prepare_filament(_prepare_request(), db_session, _ADMIN)
    assert result.manufacturer_id == mfr.id and result.manufacturer_created is False
    await db_session.refresh(mfr)
    assert mfr.custom_fields == {"filamentdb_id": 9}


@pytest.mark.asyncio
async def test_prepare_without_update_permission_does_not_rewrite(db_session, monkeypatch):
    mfr = await _mfr(db_session, "Old Name", 5)
    async def merged(_id):
        return {"id": 9, "merged_ids": [5]}
    async def denied(*_a, **_k):
        raise HTTPException(status_code=403)
    monkeypatch.setattr(filamentdb_proxy, "fetch_fdb_manufacturer", merged)
    monkeypatch.setattr(filamentdb_proxy, "ensure_any_permission", denied)
    result = await filamentdb_proxy.prepare_filament(_prepare_request(), db_session, _ADMIN)
    assert result.manufacturer_id == mfr.id
    await db_session.refresh(mfr)
    assert mfr.custom_fields == {"filamentdb_id": 5}


@pytest.mark.asyncio
async def test_prepare_survives_failing_merged_lookup(db_session, monkeypatch):
    async def boom(_id):
        raise HTTPException(status_code=502, detail="down")
    monkeypatch.setattr(filamentdb_proxy, "fetch_fdb_manufacturer", boom)
    result = await filamentdb_proxy.prepare_filament(_prepare_request(), db_session, _ADMIN)
    assert result.manufacturer_created is True


# ---------------------------------------------------------------- link_filaments replace


@pytest.mark.asyncio
async def test_link_filaments_replace_flag(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    fil = await _fil(db_session, mfr, "Linked PLA", 99)
    _payload()
    service = FilamentDBImportService(db_session)
    out = await service.link_filaments([{"local_id": fil.id, "fdb_id": 71}], snapshot_id="snap")
    assert out["linked"] == 0 and "bereits verknuepft" in out["warnings"][0]
    out = await service.link_filaments([{"local_id": fil.id, "fdb_id": 71}], snapshot_id="snap", replace=True)
    assert out["linked"] == 1
    await db_session.refresh(fil)
    assert fil.custom_fields["filamentdb_id"] == 71


# ------------------------------------------------- Hersteller ohne Filament, Name

@pytest.mark.asyncio
async def test_manufacturer_without_filaments_is_listed_and_updatable(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    _payload(manufacturers=[{"id": 5, "name": "Acme", "website": "https://acme.example"}], filaments=[])
    service = FilamentDBImportService(db_session)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert out["linked_count"] == 0 and out["linked_manufacturer_count"] == 1
    [group] = out["manufacturers"]
    assert group["local_id"] == mfr.id and group["filaments"] == []
    assert [c["field"] for c in group["changes"]] == ["url"]
    result = await service.update_linked_filaments(
        [], [{"fdb_manufacturer_id": 5, "fields": ["url"]}], snapshot_id="snap"
    )
    assert result.manufacturers_updated == 1
    await db_session.refresh(mfr)
    assert mfr.url == "https://acme.example"


@pytest.mark.asyncio
async def test_name_is_offered_first_and_applied(db_session):
    mfr = await _mfr(db_session, "acme", 5)
    _payload(manufacturers=[{"id": 5, "name": " Acme ", "website": "https://acme.example"}], filaments=[])
    service = FilamentDBImportService(db_session)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    [group] = out["manufacturers"]
    assert group["changes"][0] == {"field": "name", "old": "acme", "new": "Acme"}
    result = await service.update_linked_filaments(
        [], [{"fdb_manufacturer_id": 5, "fields": ["name"]}], snapshot_id="snap"
    )
    assert result.manufacturers_updated == 1
    await db_session.refresh(mfr)
    assert mfr.name == "Acme" and mfr.url is None


@pytest.mark.asyncio
async def test_name_collision_warns_instead_of_offering_and_never_overwrites(db_session):
    mfr = await _mfr(db_session, "Acme Old", 5)
    other = await _mfr(db_session, "ACME")
    _payload(manufacturers=[{"id": 5, "name": "Acme"}], filaments=[])
    service = FilamentDBImportService(db_session)
    out = await service.diff_linked_filaments(snapshot_id="snap")
    assert all(not g["changes"] for g in out["manufacturers"])
    assert any("'ACME'" in w and "Name" in w for w in out["warnings"])
    # Direkter Aufruf mit erzwungenem Namen-Feld darf trotzdem nicht schreiben.
    result = await service.update_linked_filaments(
        [], [{"fdb_manufacturer_id": 5, "fields": ["name"]}], snapshot_id="snap"
    )
    assert result.manufacturers_updated == 0
    await db_session.refresh(mfr)
    await db_session.refresh(other)
    assert mfr.name == "Acme Old" and other.name == "ACME"


@pytest.mark.asyncio
async def test_inactive_and_conflicted_manufacturers_are_not_listed(db_session):
    await _mfr(db_session, "Old Name", 5)
    await _mfr(db_session, "Target", 9)
    await _mfr(db_session, "Other", 8)
    _payload(
        manufacturers=[
            {"id": 5, "name": "New Name", "website": "https://x.example", "is_active": False},
            {"id": 9, "name": "Target"},
        ],
        filaments=[],
        manufacturer_redirects=[{"from_id": 8, "to_id": 9}],
    )
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["manufacturers"] == []
    assert out["linked_manufacturer_count"] == 3


# ------------------------------------------------- sendable_fields, link-issues

@pytest.mark.asyncio
async def test_sendable_fields_list_local_values_missing_or_different_in_db(db_session):
    mfr = await _mfr(db_session, "Acme", 5)
    mfr.url = "https://local.example"
    await db_session.flush()
    _payload(manufacturers=[{"id": 5, "name": "Acme", "website": None}], filaments=[])
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    [group] = out["manufacturers"]
    assert group["changes"] == [] and group["contribution_status"] is None
    assert group["sendable_fields"] == [{"field": "url", "local": "https://local.example", "remote": None}]
    # identisch -> nicht gelistet
    _payload(manufacturers=[{"id": 5, "name": "Acme", "website": "https://local.example "}], filaments=[])
    out = await FilamentDBImportService(db_session).diff_linked_filaments(snapshot_id="snap")
    assert out["manufacturers"] == []


@pytest.mark.asyncio
async def test_link_issues_overview_is_cached_readonly_and_ignores_redirects(db_session, monkeypatch):
    from app.services import filamentdb_import_service as svc

    svc.reset_link_check_cache()
    await _mfr(db_session, "Ghost", 77)
    moved = await _mfr(db_session, "Moved", 8)
    _payload(manufacturers=[{"id": 9, "name": "Target"}], manufacturer_redirects=[{"from_id": 8, "to_id": 9}])
    response_cache.clear()
    calls = []
    real = FilamentDBImportService._fetch_sync_data

    async def fake_fetch(self, *a, **k):
        calls.append(1)
        return SimpleNamespace(
            snapshot_id="s", synced_at=None,
            data={"manufacturers": [{"id": 9, "name": "Target"}], "filaments": [{"id": 1}],
                  "manufacturer_redirects": [{"from_id": 8, "to_id": 9}]},
        )

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", fake_fetch)
    out = await svc.link_issues_overview(db_session)
    out2 = await svc.link_issues_overview(db_session)
    assert out == out2 and len(calls) == 1
    assert out["available"] is True
    assert [(m["fdb_id"], m["reason"]) for m in out["manufacturers"]] == [(77, "missing")]
    await db_session.refresh(moved)
    assert moved.custom_fields["filamentdb_id"] == 8  # nichts geschrieben
    # DB-Fehler -> available false, nie "missing"
    svc.reset_link_check_cache()

    async def boom(self, *a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", boom)
    assert await svc.link_issues_overview(db_session) == {"available": False, "manufacturers": [], "filaments": []}
    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", real)
    svc.reset_link_check_cache()


# ------------------------------------------------------------ color-names


def _cn_data(filaments):
    return {"manufacturers": [{"id": 5, "name": "Acme"}], "filaments": filaments}


def _cfil(fid, colors, **extra):
    return {"id": fid, "manufacturer_id": 5, "colors": [
        {"hex_code": h, "color_name": n, "position": i + 1} for i, (h, n) in enumerate(colors)], **extra}


def test_color_names_by_hex_counts_spelling_alpha_and_inactive():
    from app.services.filamentdb_import_service import _color_names_by_hex

    data = _cn_data([
        _cfil(1, [("#FF0000", "Red"), ("#ff0000ff", "red")]),  # je Filament Hex+Name einmal
        _cfil(2, [("#FF0000FF", "Red")]),
        _cfil(3, [("#FF0000", "red")]),
        _cfil(4, [("#FF0000", "Crimson")]),
        _cfil(5, [("#FF0000", "Ghost")], is_active=False),
        _cfil(6, [("#FF0000", "#FF0000"), ("#FF000080", "Half")]),
        _cfil(7, [("#00FF00", "B"), ("#00FF00", "a")]),
    ])
    names = _color_names_by_hex(data)
    assert names["#FF0000"] == [("Red", 3), ("Crimson", 1)]
    assert names["#FF000080"] == [("Half", 1)]
    assert names["#00FF00"] == [("a", 1), ("B", 1)]


def test_color_names_by_hex_limits_to_five():
    from app.services.filamentdb_import_service import _color_names_by_hex

    data = _cn_data([_cfil(i, [("#112233", f"N{i}")]) for i in range(1, 9)])
    assert len(_color_names_by_hex(data)["#112233"]) == 5


@pytest.mark.asyncio
async def test_color_names_overview_no_network_without_unnamed(db_session, monkeypatch):
    from app.services import filamentdb_import_service as svc

    svc.reset_link_check_cache()

    async def boom(self, *a, **k):
        raise AssertionError("network")

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", boom)
    assert await svc.color_names_overview(db_session, []) == {"available": True, "items": []}


@pytest.mark.asyncio
async def test_color_names_and_link_issues_share_one_download(db_session, monkeypatch):
    from app.services import filamentdb_import_service as svc

    svc.reset_link_check_cache()
    await _mfr(db_session, "Ghost", 77)
    calls = []

    async def fake_fetch(self, *a, **k):
        calls.append(1)
        return SimpleNamespace(snapshot_id="s", synced_at=None, data=_cn_data([_cfil(1, [("#FF0000", "Red")])]))

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", fake_fetch)
    await svc.link_issues_overview(db_session)
    out = await svc.color_names_overview(db_session, [(3, "#ff0000ff"), (4, "#FF000080"), (5, "#000000")])
    assert out == {"available": True, "items": [{"color_id": 3, "names": [{"name": "Red", "count": 1}]}]}
    assert len(calls) == 1
    svc.reset_link_check_cache()


@pytest.mark.asyncio
async def test_color_names_endpoint(auth_client, db_session, monkeypatch):
    from app.models import Color
    from app.models.plugin import InstalledPlugin
    from app.services import filamentdb_import_service as svc

    http, _csrf = auth_client
    svc.reset_link_check_cache()
    plugin = (await db_session.execute(
        select(InstalledPlugin).where(InstalledPlugin.plugin_key == "filamentdb_import")
    )).scalar_one_or_none()
    if plugin is None:
        plugin = InstalledPlugin(plugin_key="filamentdb_import", name="x", version="1", plugin_type="integration")
        db_session.add(plugin)
    plugin.is_active = False
    await db_session.commit()
    assert (await http.get("/api/v1/filamentdb/color-names")).json() == {"available": False, "items": []}
    plugin.is_active = True
    named = Color(name="Rot", hex_code="#FF0000")
    unnamed = Color(name="#FF0000FF", hex_code="#FF0000FF")
    db_session.add_all([named, unnamed])
    await db_session.commit()
    calls = []

    async def fake_fetch(self, *a, **k):
        calls.append(1)
        return SimpleNamespace(snapshot_id="s", synced_at=None, data=_cn_data([_cfil(1, [("#FF0000", "Red")])]))

    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", fake_fetch)
    body = (await http.get("/api/v1/filamentdb/color-names")).json()
    assert body == {"available": True, "items": [{"color_id": unnamed.id, "names": [{"name": "Red", "count": 1}]}]}

    async def boom(self, *a, **k):
        raise RuntimeError("down")

    svc.reset_link_check_cache()
    monkeypatch.setattr(FilamentDBImportService, "_fetch_sync_data", boom)
    r = await http.get("/api/v1/filamentdb/color-names")
    assert r.status_code == 200 and r.json() == {"available": False, "items": []}
    svc.reset_link_check_cache()


@pytest.mark.asyncio
async def test_color_names_requires_login(client):
    assert (await client.get("/api/v1/filamentdb/color-names")).status_code == 401
