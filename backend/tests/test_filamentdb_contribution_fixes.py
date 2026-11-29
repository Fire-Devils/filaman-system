"""Review-Fixes der FilaMan-DB-Beiträge: Zwischen-Commits, Blöcke, Übernahme, Merge-Weiterleitung, Proxy."""

import json

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1 import filamentdb_proxy
from app.models import FilamentDBContribution, Manufacturer, User
from app.services import filamentdb_contrib_client as client_mod
from app.services import filamentdb_contribution_service as svc
from app.services import filamentdb_import_service
from tests.test_filamentdb_contributions import (  # noqa: F401
    BASE,
    TOKEN,
    TOKEN2,
    FakeDB,
    _h,
    _isolated_key,
    _linked_mfr,
    _save_token,
    _submit,
    _unlink,
    entities,
    fake_db,
)
from tests.test_rbac import _create_session  # noqa: F401


async def _token_user_id(db_session) -> int:
    return await db_session.scalar(select(User.id).where(User.filamentdb_token_enc.is_not(None)))


async def _rows(db_session, entity_type=None):
    stmt = (
        select(FilamentDBContribution)
        .order_by(FilamentDBContribution.id)
        .execution_options(populate_existing=True)
    )
    if entity_type:
        stmt = stmt.where(FilamentDBContribution.entity_type == entity_type)
    return list((await db_session.scalars(stmt)).all())


def _failing_for(fake, failing_type, status=500, calls=None):
    """FakeDB-Handler, der POST /contribute für einen Typ mit ``status`` beantwortet."""
    orig = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/contribute"):
            body = json.loads(request.content)
            if body["type"] == failing_type:
                if calls is not None:
                    calls.append(1)
                return httpx.Response(status, json={"detail": {"code": "boom", "message": "x"}})
        return orig(request)

    return handler


# ─── A3: Zwischen-Commits ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sent_rows_survive_failure_of_later_chain_step(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    profile_id = entities["profile"].id
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(_failing_for(fake_db, "printer_model")))

    resp = await _submit(client, csrf, "print_profile", profile_id)
    assert resp.status_code >= 400
    await db_session.rollback()  # wie das Ende der Session ohne Commit

    rows = {r.entity_type: r for r in await _rows(db_session)}
    # Filament -> Hersteller wurde gesendet: beide Zeilen sind dauerhaft da, inkl. Remote-ID.
    assert rows["manufacturer"].status == "pending" and rows["manufacturer"].remote_submission_id
    assert rows["manufacturer"].payload_hash
    # Nichts Halbes: die nie gesendeten Entwürfe (Filament, Profil, Druckermodell) bleiben nicht stehen.
    assert set(rows) == {"manufacturer"}
    assert [r.status for r in rows.values()] and "draft" not in {r.status for r in rows.values()}

    # Zweiter Versuch sendet den Hersteller nicht noch einmal.
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(fake_db.handler))
    resp = await _submit(client, csrf, "print_profile", profile_id)
    assert resp.status_code == 200, resp.text
    sent = [b["type"] for b in fake_db.sent("POST", "/contribute")]
    assert sent.count("manufacturer") == 1  # nicht noch einmal gesendet
    assert sent.count("printer_model") == 1


# ─── A4: Blöcke à 100 ─────────────────────────────────────────────────────


def _submissions_handler(seen, fail_chunk=None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/me/submissions")
        ids = [int(i) for i in request.url.params["ids"].split(",")]
        seen.append(ids)
        if fail_chunk is not None and len(seen) == fail_chunk:
            return httpx.Response(500, json={"detail": {"code": "boom", "message": "x"}})
        return httpx.Response(200, json=[{"submission_id": i, "status": "in_review"} for i in ids])

    return handler


async def _open_rows(db_session, user_id, count):
    db_session.add_all(
        [
            FilamentDBContribution(
                entity_type="filament",
                local_id=1000 + i,
                status="pending",
                remote_submission_id=5000 + i,
                created_by=user_id,
            )
            for i in range(count)
        ]
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_refresh_queries_submissions_in_chunks_of_100(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    await _open_rows(db_session, user_id, 250)
    seen: list[list[int]] = []
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(_submissions_handler(seen)))

    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code == 200, resp.text
    assert [len(ids) for ids in seen] == [100, 100, 50]
    assert all(r.last_checked_at is not None for r in await _rows(db_session))


@pytest.mark.asyncio
async def test_failing_chunk_keeps_other_results_and_raises(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    await _open_rows(db_session, user_id, 250)
    seen: list[list[int]] = []
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(_submissions_handler(seen, fail_chunk=2)))

    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code == 500  # Fehler wird wie bisher weitergereicht
    assert len(seen) == 3
    await db_session.rollback()
    checked = {r.remote_submission_id for r in await _rows(db_session) if r.last_checked_at is not None}
    assert checked == set(seen[0]) | set(seen[2])


# ─── A5: vorübergehende Fehler in advance_waiting ─────────────────────────


async def _two_waiting_manufacturers(db_session, user_id):
    second = Manufacturer(name="Zweite")
    db_session.add(second)
    await db_session.flush()
    first = (await db_session.scalars(select(Manufacturer).order_by(Manufacturer.id))).first()
    for mfr in (first, second):
        db_session.add(
            FilamentDBContribution(
                entity_type="manufacturer", local_id=mfr.id, status="waiting", created_by=user_id
            )
        )
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 504, 429])
async def test_transient_error_keeps_waiting_and_stops_run(
    auth_client, fake_db, entities, db_session, monkeypatch, status
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    await _two_waiting_manufacturers(db_session, user_id)
    calls: list[int] = []
    monkeypatch.setattr(
        client_mod, "_TRANSPORT", httpx.MockTransport(_failing_for(fake_db, "manufacturer", status, calls))
    )

    await svc.advance_waiting(db_session, TOKEN, user_id)
    rows = await _rows(db_session, "manufacturer")
    assert [r.status for r in rows] == ["waiting", "waiting"]
    assert rows[0].last_error and rows[1].last_error is None
    assert len(calls) == 1  # der Durchlauf endete nach dem ersten Fehler


@pytest.mark.asyncio
async def test_token_error_is_transient(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    await _two_waiting_manufacturers(db_session, user_id)
    orig = fake_db.handler

    def handler(request):
        if request.url.path.endswith("/contribute"):
            return httpx.Response(401, json={"detail": {"code": "invalid_token", "message": "no"}})
        return orig(request)

    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(handler))
    await svc.advance_waiting(db_session, TOKEN, user_id)
    assert [r.status for r in await _rows(db_session, "manufacturer")] == ["waiting", "waiting"]


@pytest.mark.asyncio
async def test_final_error_sets_error_and_run_continues(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    await _two_waiting_manufacturers(db_session, user_id)
    orig = fake_db.handler
    calls = []

    def handler(request):
        if request.method == "POST" and request.url.path.endswith("/contribute"):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(
                    422, json={"detail": {"code": "validation_error", "message": "bad"}}
                )
        return orig(request)

    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(handler))
    await svc.advance_waiting(db_session, TOKEN, user_id)
    rows = await _rows(db_session, "manufacturer")
    assert rows[0].status == "error" and rows[0].last_error == "bad"
    assert rows[1].status == "pending"


# ─── B1: fremde offene Einreichung nicht übernehmen ───────────────────────


@pytest.mark.asyncio
async def test_other_user_cannot_take_over_pending_submission(
    auth_client, normal_user, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    sent = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert sent.status_code == 200
    owner_id = sent.json()["created_by"]
    mfr_id = entities["mfr"].id
    r = await client.post(
        f"{BASE}/contributions/sendable", json={"type": "manufacturer", "local_id": mfr_id}, headers=_h(csrf)
    )
    assert r.json()["sendable"] is True  # fuer den Besitzer steht die Einreichung aus

    client_b, csrf_b = await _create_session(client, db_session, normal_user.id)  # ersetzt die Cookies von client
    await client_b.put(f"{BASE}/token", json={"token": TOKEN2}, headers=_h(csrf_b))
    resp = await _submit(client_b, csrf_b, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "already_submitted"
    assert len(fake_db.sent("POST", "/contribute")) == 1
    row = (await _rows(db_session, "manufacturer"))[0]
    assert row.created_by == owner_id and row.status == "pending"

    r = await client_b.post(
        f"{BASE}/contributions/sendable", json={"type": "manufacturer", "local_id": mfr_id}, headers=_h(csrf_b)
    )
    assert r.status_code == 200, r.text
    assert r.json()["sendable"] is False

    # Besitzer ohne Token: Übernahme erlaubt.
    owner = await db_session.get(User, owner_id)
    owner.filamentdb_token_enc = None
    await db_session.commit()
    resp = await _submit(client_b, csrf_b, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["created_by"] == normal_user.id


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "rejected", "changes_requested", "draft"])
async def test_other_user_can_take_over_non_active_rows(
    auth_client, normal_user, fake_db, entities, db_session, status
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    sent = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    row = (await _rows(db_session, "manufacturer"))[0]
    row.status = status
    await db_session.commit()

    client_b, csrf_b = await _create_session(client, db_session, normal_user.id)
    await client_b.put(f"{BASE}/token", json={"token": TOKEN2}, headers=_h(csrf_b))
    resp = await _submit(client_b, csrf_b, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["created_by"] == normal_user.id != sent.json()["created_by"]


@pytest.mark.asyncio
async def test_other_user_cannot_take_over_pending_edit(auth_client, normal_user, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    fake_db.manufacturers[3] = {"name": "Old", "website": None}
    sent = await _submit(client, csrf, "manufacturer", mfr.id)
    assert sent.status_code == 200 and sent.json()["status"] == "pending"

    client_b, csrf_b = await _create_session(client, db_session, normal_user.id)
    await client_b.put(f"{BASE}/token", json={"token": TOKEN2}, headers=_h(csrf_b))
    resp = await _submit(client_b, csrf_b, "manufacturer", mfr.id)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "already_submitted"


# ─── B2: Freigabe eines Updates nach Trennen ──────────────────────────────


@pytest.mark.asyncio
async def test_approved_edit_after_unlink_deletes_row_instead_of_relinking(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    fake_db.manufacturers[3] = {"name": "Old", "website": None}
    sent = await _submit(client, csrf, "manufacturer", mfr.id)
    sub_id = sent.json()["remote_submission_id"]
    assert sent.json()["remote_entity_id"] == 3

    assert (await _unlink(client, csrf, "manufacturer", mfr.id)).status_code == 200
    assert len(await _rows(db_session, "manufacturer")) == 1  # echte Einreichung bleibt

    fake_db.approve(sub_id, 3)
    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code == 200, resp.text
    assert await _rows(db_session, "manufacturer") == []
    assert "filamentdb_id" not in ((await db_session.get(Manufacturer, mfr.id, populate_existing=True)).custom_fields or {})


@pytest.mark.asyncio
async def test_approved_create_still_links(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    sent = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert sent.json()["remote_entity_id"] is None
    fake_db.approve(sent.json()["remote_submission_id"], 42)
    await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    mfr = await db_session.get(Manufacturer, entities["mfr"].id, populate_existing=True)
    assert mfr.custom_fields["filamentdb_id"] == 42


@pytest.mark.asyncio
async def test_create_send_clears_stale_remote_entity_id(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    db_session.add(
        FilamentDBContribution(
            entity_type="manufacturer", local_id=entities["mfr"].id, status="error", remote_entity_id=77
        )
    )
    await db_session.commit()
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["remote_entity_id"] is None


# ─── B3: Proxy-GET ────────────────────────────────────────────────────────


def _proxy_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_proxy_get_invalid_json_is_502():
    async with _proxy_client(lambda r: httpx.Response(200, content=b"<html>")) as c:
        with pytest.raises(HTTPException) as exc:
            await filamentdb_proxy._proxy_get("/x", client=c)
    assert exc.value.status_code == 502 and exc.value.detail["code"] == "filamentdb_error"


@pytest.mark.asyncio
async def test_proxy_get_upstream_401_is_502_and_404_stays():
    async with _proxy_client(lambda r: httpx.Response(401, json={})) as c:
        with pytest.raises(HTTPException) as exc:
            await filamentdb_proxy._proxy_get("/x", client=c)
    assert exc.value.status_code == 502 and exc.value.detail["code"] == "filamentdb_error"
    async with _proxy_client(lambda r: httpx.Response(404, json={})) as c:
        with pytest.raises(HTTPException) as exc:
            await filamentdb_proxy._proxy_get("/x", client=c)
    assert exc.value.status_code == 404


# ─── B4: Logos beim Vorbereiten ───────────────────────────────────────────

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _patch_logo_fdb(monkeypatch, tmp_path, content, requested):
    monkeypatch.setattr(filamentdb_import_service, "LOGO_DIR", tmp_path)
    orig = httpx.AsyncClient

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, content=content)

    monkeypatch.setattr(
        filamentdb_proxy.httpx,
        "AsyncClient",
        lambda **kw: orig(transport=httpx.MockTransport(handler), **kw),
    )


def _prepare(slug, label=False):
    return filamentdb_proxy.PrepareFilamentRequest(
        manufacturer_name="Logo Brand",
        designation="PLA",
        manufacturer_slug=slug,
        manufacturer_has_web_logo=True,
        manufacturer_has_label_logo=label,
    )


@pytest.mark.asyncio
async def test_prepare_skips_logo_for_invalid_slug_but_creates_filament_data(db_session, monkeypatch, tmp_path):
    requested: list[str] = []
    _patch_logo_fdb(monkeypatch, tmp_path, PNG, requested)
    result = await filamentdb_proxy.prepare_filament(_prepare("../evil/x"), db_session, None)
    assert result.prefilled["manufacturer_id"]
    assert requested == []
    mfr = await db_session.get(Manufacturer, result.prefilled["manufacturer_id"])
    assert mfr.logo_file is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_prepare_discards_non_png_logo(db_session, monkeypatch, tmp_path):
    requested: list[str] = []
    _patch_logo_fdb(monkeypatch, tmp_path, b"<svg onload=alert(1)>", requested)
    result = await filamentdb_proxy.prepare_filament(_prepare("good-slug", label=True), db_session, None)
    mfr = await db_session.get(Manufacturer, result.prefilled["manufacturer_id"])
    assert len(requested) == 2
    assert mfr.logo_file is None and mfr.label_logo_file is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_prepare_writes_valid_png_logos(db_session, monkeypatch, tmp_path):
    requested: list[str] = []
    _patch_logo_fdb(monkeypatch, tmp_path, PNG, requested)
    result = await filamentdb_proxy.prepare_filament(_prepare("good-slug", label=True), db_session, None)
    mfr = await db_session.get(Manufacturer, result.prefilled["manufacturer_id"])
    assert mfr.logo_file == f"{mfr.id}.png" and mfr.label_logo_file == f"{mfr.id}_label.png"
    assert (tmp_path / mfr.logo_file).read_bytes() == PNG
    assert (tmp_path / mfr.label_logo_file).read_bytes() == PNG


# ─── D3: zusammengeführte Hersteller ──────────────────────────────────────


class MergeFakeDB(FakeDB):
    def __init__(self):
        super().__init__()
        self.merged: dict[int, object] = {}  # alte ID -> merged_into (beliebiger Wert)

    def handler(self, request):
        path = request.url.path.removeprefix("/api/v1")
        if path.startswith("/manufacturers/") and request.method == "GET":
            mid = int(path.rsplit("/", 1)[1])
            if mid in self.merged:
                self.requests.append((request.method, path, {}))
                return httpx.Response(
                    404,
                    json={
                        "detail": {
                            "code": "manufacturer_merged",
                            "message": "merged",
                            "merged_into": self.merged[mid],
                        }
                    },
                )
        return super().handler(request)


@pytest.fixture
def merge_db(monkeypatch):
    fake = MergeFakeDB()
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(fake.handler))
    return fake


async def _edit_build(db_session, mfr):
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert b.mode == "edit" and b.entity_id == 3
    return b


@pytest.mark.asyncio
async def test_narrow_edit_follows_merge_read_only(entities, db_session, merge_db):
    mfr = await _linked_mfr(db_session, entities, status="linked")
    merge_db.merged[3] = 7
    merge_db.manufacturers[7] = {"name": "Acme", "website": None}
    b = await _edit_build(db_session, mfr)
    assert await svc.narrow_edit(b, db_session) == "ok"
    assert b.entity_id == 7 and b.payload["website"] == "https://acme.example"
    assert (await db_session.get(Manufacturer, mfr.id, populate_existing=True)).custom_fields["filamentdb_id"] == 3  # nichts geschrieben

    # Ohne db (alter Aufrufer) bleibt es bei "dead".
    b = await _edit_build(db_session, mfr)
    assert await svc.narrow_edit(b) == "dead"


@pytest.mark.asyncio
async def test_merge_chain_up_to_three_hops_and_loops_end_dead(entities, db_session, merge_db):
    mfr = await _linked_mfr(db_session, entities, status="linked")
    merge_db.merged.update({3: 7, 7: 8, 8: 9})
    merge_db.manufacturers[9] = {"name": "Acme", "website": None}
    b = await _edit_build(db_session, mfr)
    assert await svc.narrow_edit(b, db_session) == "ok" and b.entity_id == 9

    # Mehr als drei Spruenge in einem Lauf: dead (3 -> 10 -> 11 -> 12 -> 13).
    merge_db.merged.clear()
    merge_db.merged.update({3: 10, 10: 11, 11: 12, 12: 13})
    merge_db.manufacturers[13] = {"name": "Acme", "website": None}
    b = await _edit_build(db_session, mfr)
    assert await svc.narrow_edit(b, db_session) == "dead"

    merge_db.merged.clear()
    merge_db.merged.update({3: 12, 12: 3})  # Schleife
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert await svc.narrow_edit(b, db_session) == "dead"
    gets = [p for m, p, _b in merge_db.requests if m == "GET" and p.startswith("/manufacturers/")]
    assert len(gets) < 20


@pytest.mark.asyncio
async def test_merge_into_taken_target_or_invalid_value_stays_dead(entities, db_session, merge_db):
    mfr = await _linked_mfr(db_session, entities, status="linked")
    other = Manufacturer(name="Other", custom_fields={"filamentdb_id": 7})
    db_session.add(other)
    await db_session.commit()
    merge_db.merged[3] = 7
    b = await _edit_build(db_session, mfr)
    assert await svc.narrow_edit(b, db_session) == "dead"

    for value in ("x", None, True, -4):
        merge_db.merged[3] = value
        b = await _edit_build(db_session, mfr)
        assert await svc.narrow_edit(b, db_session) == "dead"


@pytest.mark.asyncio
async def test_sendable_reports_merged_as_sendable_without_writing(auth_client, entities, db_session, merge_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities, status="linked")
    merge_db.merged[3] = 7
    merge_db.manufacturers[7] = {"name": "Acme", "website": None}
    resp = await client.post(
        f"{BASE}/contributions/sendable",
        json={"type": "manufacturer", "local_id": mfr.id},
        headers=_h(csrf),
    )
    assert resp.json()["sendable"] is True
    assert (await db_session.get(Manufacturer, mfr.id, populate_existing=True)).custom_fields["filamentdb_id"] == 3


@pytest.mark.asyncio
async def test_submit_sends_to_successor_without_changing_local_link(auth_client, entities, db_session, merge_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    merge_db.merged[3] = 7
    merge_db.manufacturers[7] = {"name": "Acme", "website": None}
    resp = await _submit(client, csrf, "manufacturer", mfr.id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "pending" and resp.json()["remote_entity_id"] == 7
    assert merge_db.sent("POST", "/contribute")[0]["entity_id"] == 7
    assert (await db_session.get(Manufacturer, mfr.id, populate_existing=True)).custom_fields["filamentdb_id"] == 3


@pytest.mark.asyncio
async def test_submit_with_conflicting_merge_target_is_link_dead(auth_client, entities, db_session, merge_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    db_session.add(Manufacturer(name="Other", custom_fields={"filamentdb_id": 7}))
    await db_session.commit()
    merge_db.merged[3] = 7
    resp = await _submit(client, csrf, "manufacturer", mfr.id)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "link_dead"
    assert merge_db.sent("POST", "/contribute") == []


@pytest.mark.asyncio
async def test_link_does_not_orphan_foreign_pending_submission(entities, db_session, normal_user, fake_db):
    normal_user.filamentdb_token_enc = "x"
    mfr_id, other_id = entities["mfr"].id, normal_user.id + 1000
    row = FilamentDBContribution(
        entity_type="manufacturer", local_id=mfr_id, status="pending",
        remote_submission_id=77, created_by=normal_user.id,
    )
    db_session.add(row)
    await db_session.commit()
    with pytest.raises(client_mod.FilamentDBError) as err:
        await svc.link(db_session, other_id, "manufacturer", mfr_id, 42)
    assert err.value.status_code == 409 and err.value.code == "already_submitted"
    await db_session.rollback()
    row = (await _rows(db_session, "manufacturer"))[0]
    assert row.status == "pending" and row.remote_submission_id == 77
    assert not ((await db_session.get(Manufacturer, mfr_id, populate_existing=True)).custom_fields or {}).get("filamentdb_id")
